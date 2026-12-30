// WaystoneOracle Discord Bridge — content script (Manifest V3).
//
// Fonctionnement :
// - Ne s'active que sur le salon Discord Web cible (URL /channels/<guild>/<channel>).
// - Lit les messages DÉJÀ RENDUS dans la page Discord où l'utilisateur est
//   connecté (aucun accès aux cookies, au localStorage, au token ou à l'API
//   Discord interne ; aucune requête vers Discord).
// - Envoie les nouveaux messages au pont local WaystoneOracle :
//   POST http://127.0.0.1:8766/ingest avec l'en-tête X-Waystone-Bridge: 1.
// - Le premier envoi réussi utilise initial: true pour que l'application
//   ignore l'historique (baseline). Les envois suivants utilisent initial: false.
// - Si le pont local est indisponible, les messages restent dans une file
//   d'attente (500 max) et sont réessayés ; initialSent ne passe à true qu'après
//   un envoi réussi.
// - Heartbeat POST /heartbeat toutes les 15 s pour signaler l'onglet ouvert.
//
// IMPORTANT : l'onglet Discord Web du salon doit rester OUVERT (il peut être en
// arrière-plan). Si l'onglet est fermé ou rafraîchi, les messages reçus pendant
// l'absence ne sont pas récupérés (pas d'API ni d'historique).

(() => {
  "use strict";

  // -------------------------------------------------------------------------
  // Configuration (à adapter si le salon ou le port du pont changent)
  // -------------------------------------------------------------------------

  const TARGET_GUILD_ID = "645607528297922560";
  const TARGET_CHANNEL_ID = "1491928227063529542";
  const TARGET_PATH_RE = new RegExp(
    "^/channels/" + TARGET_GUILD_ID + "/" + TARGET_CHANNEL_ID + "(?:/|$)"
  );
  const BRIDGE_BASE = "http://127.0.0.1:8766";

  const BRIDGE_HEADERS = {
    "Content-Type": "application/json",
    "X-Waystone-Bridge": "1",
  };

  const MAX_QUEUE = 500;
  const MAX_BATCH = 100;
  const MAX_SEEN_MEMORY = 5000;
  const MAX_CONTENT_CHARS = 8000;
  const SCAN_DEBOUNCE_MS = 400;
  const SCAN_INTERVAL_MS = 2000;
  const HEARTBEAT_INTERVAL_MS = 15000;
  const EMPTY_BASELINE_SCANS = 3;

  const MESSAGE_ITEM_SELECTOR =
    'li[id^="chat-messages-"], [data-list-item-id^="chat-messages___"]';
  const CONTENT_SELECTOR = '[id^="message-content-"], [class*="messageContent"]';
  const EMBED_SELECTOR =
    '[class*="embedWrapper"], [class*="embedFull"], [class*="embedCard"]';

  // -------------------------------------------------------------------------
  // État en mémoire de la page
  // -------------------------------------------------------------------------

  const seenIds = new Set();
  const seenOrder = [];
  const pending = [];
  let initialSent = false;
  let flushing = false;
  let heartbeatInFlight = false;
  let emptyListScans = 0;
  let lastErrorAt = 0;
  let warnedQueueCap = false;
  let scanTimer = null;
  let wasOnTarget = false;

  // -------------------------------------------------------------------------
  // Utilitaires
  // -------------------------------------------------------------------------

  function isTargetChannel() {
    return TARGET_PATH_RE.test(location.pathname);
  }

  function logError(message, detail) {
    const now = Date.now();
    if (now - lastErrorAt < 10000) return;
    lastErrorAt = now;
    const suffix = detail ? " : " + String(detail) : "";
    console.warn("[WaystoneOracle bridge] " + message + suffix);
  }

  function cleanAuthor(value) {
    return String(value || "").replace(/\s+/g, " ").trim().slice(0, 200);
  }

  function digits(value) {
    const text = String(value || "");
    return /^\d+$/.test(text) ? text : "";
  }

  // -------------------------------------------------------------------------
  // Extraction des messages depuis le DOM Discord
  // -------------------------------------------------------------------------

  function getMessageRoot() {
    const list = document.querySelector(
      'ol[data-list-id="chat-messages"], [data-list-id="chat-messages"]'
    );
    if (list) return { root: list, hasList: true };
    const wrapper = document.querySelector('[class*="messagesWrapper"]');
    if (wrapper) return { root: wrapper, hasList: true };
    const main = document.querySelector("main");
    if (main) return { root: main, hasList: false };
    return { root: document.body, hasList: false };
  }

  function getAuthorElements(scope) {
    const byId = Array.from(scope.querySelectorAll('[id^="message-username-"]'));
    if (byId.length) return byId;
    const inHeading = Array.from(scope.querySelectorAll('h3 [class*="username"]'));
    if (inHeading.length) return inHeading;
    return Array.from(scope.querySelectorAll('[class*="username"]'));
  }

  function outermostMatches(elements, root, selector) {
    return elements.filter((el) => {
      const parent = el.parentElement;
      if (!parent) return true;
      const outer = parent.closest(selector);
      return !outer || !root.contains(outer);
    });
  }

  function messageIdFromItem(item) {
    const dataId = item.getAttribute("data-list-item-id") || "";
    if (dataId.indexOf("chat-messages___") === 0) {
      const parts = dataId.split("___").filter(Boolean);
      const last = digits(parts[parts.length - 1]);
      if (last) return last;
    }
    const elementId = item.id || "";
    const match = elementId.match(/^chat-messages-\d+-(\d+)$/);
    if (match) return match[1];
    const attrId = digits(item.getAttribute("data-message-id"));
    if (attrId) return attrId;
    const numbers = elementId.match(/\d{5,}/g);
    if (numbers && numbers.length) return numbers[numbers.length - 1];
    return "";
  }

  function messageIdFromContent(contentElement, item) {
    const contentId = contentElement.id || "";
    if (contentId.indexOf("message-content-") === 0) {
      const suffix = digits(contentId.slice("message-content-".length));
      if (suffix) return suffix;
    }
    return messageIdFromItem(item);
  }

  function extractMessages() {
    const located = getMessageRoot();
    const root = located.root;
    if (!root) return { messages: [], hasList: false, itemCount: 0 };

    const itemElements = Array.from(root.querySelectorAll(MESSAGE_ITEM_SELECTOR));
    const messages = [];
    const seenInBatch = new Set();
    let lastAuthor = "";
    let lastTimestamp = "";

    for (const item of itemElements) {
      const authorElements = getAuthorElements(item);
      const itemAuthors = authorElements.map((el) => cleanAuthor(el.textContent));

      const contentCandidates = Array.from(item.querySelectorAll(CONTENT_SELECTOR));
      const contentElements = outermostMatches(contentCandidates, item, CONTENT_SELECTOR);

      for (const contentEl of contentElements) {
        const messageId = messageIdFromContent(contentEl, item);
        if (!messageId || seenInBatch.has(messageId)) continue;

        // Auteur : dernier nom précédant ce contenu dans l'item, sinon dernier
        // auteur vu (les messages groupés de Discord n'affichent pas toujours
        // le pseudo sur chaque message).
        let author = "";
        for (let i = 0; i < authorElements.length; i++) {
          const el = authorElements[i];
          if (el === contentEl) continue;
          const rel = el.compareDocumentPosition(contentEl);
          if (rel & Node.DOCUMENT_POSITION_FOLLOWING) {
            author = itemAuthors[i];
          }
        }
        if (!author) author = lastAuthor;

        // Horodatage : time[datetime] précédant le contenu, sinon celui de l'item.
        const timeElements = Array.from(item.querySelectorAll("time[datetime]"));
        let timestamp = "";
        for (const timeEl of timeElements) {
          const rel = timeEl.compareDocumentPosition(contentEl);
          if (rel & Node.DOCUMENT_POSITION_FOLLOWING) {
            timestamp = timeEl.getAttribute("datetime") || timestamp;
          }
        }
        if (!timestamp && timeElements.length) {
          timestamp = timeElements[0].getAttribute("datetime") || "";
        }
        if (!timestamp) timestamp = lastTimestamp;

        const mainText = (contentEl.innerText || contentEl.textContent || "").trim();
        const embedTexts = [];
        const embedCandidates = Array.from(item.querySelectorAll(EMBED_SELECTOR));
        for (const embed of outermostMatches(embedCandidates, item, EMBED_SELECTOR)) {
          const text = (embed.innerText || embed.textContent || "").trim();
          if (!text) continue;
          if (mainText && mainText.indexOf(text) !== -1) continue;
          if (embedTexts.indexOf(text) !== -1) continue;
          embedTexts.push(text);
        }
        let content = [mainText].concat(embedTexts).filter(Boolean).join("\n").trim();
        if (!content) continue;
        if (content.length > MAX_CONTENT_CHARS) content = content.slice(0, MAX_CONTENT_CHARS);

        messages.push({
          id: messageId,
          content,
          author: author || "",
          timestamp: timestamp || "",
        });
        seenInBatch.add(messageId);
      }

      if (itemAuthors.length) {
        const last = itemAuthors[itemAuthors.length - 1];
        if (last) lastAuthor = last;
      }
      const ownTimes = Array.from(item.querySelectorAll("time[datetime]"));
      if (ownTimes.length) {
        const lastTime = ownTimes[ownTimes.length - 1].getAttribute("datetime") || "";
        if (lastTime) lastTimestamp = lastTime;
      }
    }

    return { messages, hasList: located.hasList, itemCount: itemElements.length };
  }

  // -------------------------------------------------------------------------
  // File d'attente et envoi vers le pont local
  // -------------------------------------------------------------------------

  function rememberSeen(id) {
    if (seenIds.has(id)) return false;
    seenIds.add(id);
    seenOrder.push(id);
    while (seenOrder.length > MAX_SEEN_MEMORY) {
      const old = seenOrder.shift();
      seenIds.delete(old);
    }
    return true;
  }

  function trimQueue() {
    while (pending.length > MAX_QUEUE) {
      pending.shift();
      if (!warnedQueueCap) {
        warnedQueueCap = true;
        console.warn(
          "[WaystoneOracle bridge] file d'attente pleine (" +
            MAX_QUEUE +
            "), messages les plus anciens abandonnés"
        );
      }
    }
  }

  async function postJson(path, payload) {
    const response = await fetch(BRIDGE_BASE + path, {
      method: "POST",
      credentials: "omit",
      headers: BRIDGE_HEADERS,
      body: JSON.stringify(payload),
    });
    if (!response.ok) {
      throw new Error("HTTP " + response.status);
    }
    let data = null;
    try {
      data = await response.json();
    } catch (_err) {
      data = null;
    }
    if (data && data.ok === false) {
      throw new Error(String(data.error || "payload refusé"));
    }
    return data;
  }

  async function sendIngest(messages, initial) {
    try {
      await postJson("/ingest", {
        channel_id: TARGET_CHANNEL_ID,
        initial: Boolean(initial),
        messages,
      });
      lastErrorAt = 0;
      return true;
    } catch (err) {
      logError(
        "envoi des messages au pont local impossible",
        err && err.message ? err.message : err
      );
      return false;
    }
  }

  async function flushPending() {
    if (flushing || pending.length === 0) return;
    flushing = true;
    try {
      // Tout l'historique présent au premier envoi reste une baseline, même
      // découpé en plusieurs lots.
      let baselineLeft = initialSent ? 0 : pending.length;
      while (pending.length > 0) {
        const initial = !initialSent;
        const batch = pending.slice(
          0,
          initial && baselineLeft > 0 ? Math.min(MAX_BATCH, baselineLeft) : MAX_BATCH
        );
        const ok = await sendIngest(batch, initial);
        if (!ok) return;
        const sentIds = new Set(batch.map((msg) => msg.id));
        for (let i = pending.length - 1; i >= 0; i--) {
          if (sentIds.has(pending[i].id)) pending.splice(i, 1);
        }
        if (initial) {
          baselineLeft -= batch.length;
          if (baselineLeft <= 0) initialSent = true;
        }
      }
    } finally {
      flushing = false;
    }
  }

  async function sendEmptyBaseline() {
    if (flushing || initialSent) return;
    flushing = true;
    try {
      const ok = await sendIngest([], true);
      if (ok) initialSent = true;
    } finally {
      flushing = false;
    }
  }

  async function sendHeartbeat() {
    if (!isTargetChannel() || heartbeatInFlight) return;
    heartbeatInFlight = true;
    try {
      await postJson("/heartbeat", { channel_id: TARGET_CHANNEL_ID });
      lastErrorAt = 0;
    } catch (err) {
      logError(
        "heartbeat vers le pont local impossible",
        err && err.message ? err.message : err
      );
    } finally {
      heartbeatInFlight = false;
    }
  }

  // -------------------------------------------------------------------------
  // Scan du DOM (debounce sur mutations + intervalle périodique + SPA)
  // -------------------------------------------------------------------------

  function scan() {
    const onTarget = isTargetChannel();
    if (onTarget && !wasOnTarget) {
      emptyListScans = 0;
      sendHeartbeat();
    }
    wasOnTarget = onTarget;
    if (!onTarget) {
      emptyListScans = 0;
      return;
    }

    const extracted = extractMessages();
    for (const message of extracted.messages) {
      if (!rememberSeen(message.id)) continue;
      pending.push(message);
    }
    trimQueue();

    if (!initialSent) {
      if (pending.length > 0) {
        emptyListScans = 0;
      } else if (extracted.hasList && extracted.itemCount === 0) {
        emptyListScans += 1;
      } else {
        emptyListScans = 0;
      }
    }

    if (pending.length > 0) {
      flushPending();
    } else if (!initialSent && emptyListScans >= EMPTY_BASELINE_SCANS) {
      sendEmptyBaseline();
    }
  }

  function scheduleScan(delay) {
    if (scanTimer !== null) return;
    scanTimer = setTimeout(() => {
      scanTimer = null;
      scan();
    }, typeof delay === "number" ? delay : SCAN_DEBOUNCE_MS);
  }

  function startObserver() {
    if (typeof MutationObserver === "undefined") return;
    const observer = new MutationObserver(() => {
      if (isTargetChannel()) scheduleScan(SCAN_DEBOUNCE_MS);
    });
    const target = document.body || document.documentElement;
    if (!target) {
      setTimeout(startObserver, 500);
      return;
    }
    observer.observe(target, {
      childList: true,
      subtree: true,
      characterData: true,
    });
  }

  window.addEventListener("popstate", () => {
    wasOnTarget = false;
    scheduleScan(100);
    if (isTargetChannel()) scan();
  });
  window.addEventListener("hashchange", () => {
    wasOnTarget = false;
    scheduleScan(100);
    if (isTargetChannel()) scan();
  });

  startObserver();
  scan();
  setInterval(scan, SCAN_INTERVAL_MS);
  setInterval(sendHeartbeat, HEARTBEAT_INTERVAL_MS);
})();
