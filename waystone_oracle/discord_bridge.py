"""Pont HTTP local entre l'extension navigateur Discord et WaystoneOracle.

Alternative à l'API bot Discord : l'extension Chrome/Edge (dossier
``discord_bridge_extension/``) lit les messages rendus dans l'onglet Discord Web
où l'utilisateur est déjà connecté, puis les envoie à ce serveur local
(``127.0.0.1`` uniquement par défaut). Aucun bot, aucun token utilisateur et
aucun cookie ne sont requis ni manipulés. Le parsing, le filtrage et les
notifications réutilisent :mod:`waystone_oracle.discord_watch`.

Points clés :
- :class:`DiscordBridgeServer` : serveur HTTP multi-thread sur boucle locale.
- :func:`validate_ingest_payload` / :func:`format_bridge_status` : helpers purs.
- Endpoints : ``POST /ingest``, ``POST /heartbeat``, ``GET /status``, ``OPTIONS``.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from waystone_oracle.discord_watch import (
    DEFAULT_CHANNEL_URL,
    DiscordDeal,
    DiscordFilter,
    filter_deals,
    parse_channel_id,
    parse_discord_deals,
)

DEFAULT_BRIDGE_HOST = "127.0.0.1"
DEFAULT_BRIDGE_PORT = 8766

MAX_MESSAGES_PER_INGEST = 500
MAX_SEEN_IDS = 2000
MAX_BODY_BYTES = 2 * 1024 * 1024
HEARTBEAT_TIMEOUT_SECONDS = 45.0

MAX_MESSAGE_ID_CHARS = 128
MAX_MESSAGE_CONTENT_CHARS = 8000
MAX_MESSAGE_AUTHOR_CHARS = 200
MAX_MESSAGE_TIMESTAMP_CHARS = 100

BRIDGE_HEADER_NAME = "X-Waystone-Bridge"
BRIDGE_HEADER_VALUE = "1"

ALLOWED_ORIGINS = frozenset(
    {
        "https://discord.com",
        "https://ptb.discord.com",
        "https://canary.discord.com",
    }
)

_STATUS_STOPPED = "Arrêté"
_STATUS_WAITING = "En attente de l'extension — ouvre le salon Discord Web et rafraîchis la page"
_STATUS_CONNECTED = "Extension connectée sur le salon"
_STATUS_CONNECTED_EVENT = "Extension connectée sur le salon."
_STATUS_STARTED_TEMPLATE = (
    "Pont Discord local démarré sur http://{host}:{port} — en attente de l'extension."
)
_STATUS_STOPPED_EVENT = "Pont Discord local arrêté."

_ROUTES = ("/ingest", "/heartbeat", "/status")


# ---------------------------------------------------------------------------
# Helpers purs
# ---------------------------------------------------------------------------


def _clean_text_field(value: Any, *, name: str, max_len: int) -> tuple[str | None, str | None]:
    if value is None:
        return "", None
    if not isinstance(value, str):
        return None, f"Le champ {name} doit être une chaîne de caractères."
    return value[:max_len], None


def validate_ingest_payload(payload: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Valide et normalise un payload ``/ingest``.

    Renvoie ``(payload_normalise, None)`` si valide, sinon ``(None, erreur)``.
    Les messages sans identifiant ou sans contenu (après ``strip``) sont ignorés.
    """
    if not isinstance(payload, dict):
        return None, "Payload JSON invalide (objet attendu)."

    raw_channel = payload.get("channel_id")
    if not isinstance(raw_channel, str) or not raw_channel.strip():
        return None, "Le champ channel_id doit être une chaîne non vide."
    channel_id = raw_channel.strip()
    if len(channel_id) > 64:
        return None, "Le champ channel_id est trop long."

    if "initial" not in payload or not isinstance(payload["initial"], bool):
        return None, "Le champ initial doit être un booléen."
    initial = payload["initial"]

    raw_messages = payload.get("messages")
    if not isinstance(raw_messages, list):
        return None, "Le champ messages doit être une liste."
    if len(raw_messages) > MAX_MESSAGES_PER_INGEST:
        return None, f"Trop de messages (maximum {MAX_MESSAGES_PER_INGEST})."

    messages: list[dict[str, str]] = []
    for index, item in enumerate(raw_messages):
        if not isinstance(item, dict):
            return None, f"Message {index} invalide (objet attendu)."

        raw_id = item.get("id")
        if raw_id is None:
            raw_id = ""
        if not isinstance(raw_id, str):
            return None, f"Message {index} : le champ id doit être une chaîne de caractères."
        msg_id = raw_id.strip()
        if len(msg_id) > MAX_MESSAGE_ID_CHARS:
            return None, f"Message {index} : le champ id est trop long."

        content, error = _clean_text_field(
            item.get("content"), name="content", max_len=MAX_MESSAGE_CONTENT_CHARS
        )
        if error is not None or content is None:
            return None, f"Message {index} : {error or 'contenu invalide.'}"

        author, error = _clean_text_field(
            item.get("author"), name="author", max_len=MAX_MESSAGE_AUTHOR_CHARS
        )
        if error is not None or author is None:
            return None, f"Message {index} : {error or 'auteur invalide.'}"

        timestamp, error = _clean_text_field(
            item.get("timestamp"), name="timestamp", max_len=MAX_MESSAGE_TIMESTAMP_CHARS
        )
        if error is not None or timestamp is None:
            return None, f"Message {index} : {error or 'horodatage invalide.'}"

        if not msg_id or not content.strip():
            continue
        messages.append(
            {
                "id": msg_id,
                "content": content,
                "author": author,
                "timestamp": timestamp,
            }
        )

    return {"channel_id": channel_id, "initial": initial, "messages": messages}, None


def _is_old_message(message_id: str) -> bool:
    """``True`` si l'ID Discord (snowflake) date de plus de 10 minutes."""
    if not message_id.isdigit():
        return False
    snowflake = int(message_id)
    if snowflake < 10**17:  # trop court pour être un snowflake réel
        return False
    created = ((snowflake >> 22) + 1_420_070_400_000) / 1000.0
    return time.time() - created > 600.0


def format_bridge_status(running: bool, extension_connected: bool) -> str:
    """Résumé français court de l'état du pont pour l'interface."""
    if not running:
        return _STATUS_STOPPED
    if extension_connected:
        return _STATUS_CONNECTED
    return _STATUS_WAITING


# ---------------------------------------------------------------------------
# Serveur HTTP
# ---------------------------------------------------------------------------


class _BridgeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32
    # Sur Windows, SO_REUSEADDR autorise deux sockets à écouter sur le même
    # port ; on le désactive pour détecter proprement un port déjà utilisé.
    allow_reuse_address = os.name != "nt"

    def __init__(
        self,
        server_address: tuple[str, int],
        handler: type[BaseHTTPRequestHandler],
        bridge: DiscordBridgeServer,
    ) -> None:
        self.bridge = bridge
        super().__init__(server_address, handler)


class _BridgeHandler(BaseHTTPRequestHandler):
    server_version = "WaystoneOracleBridge/1.0"
    sys_version = ""
    protocol_version = "HTTP/1.0"

    # -- journalisation silencieuse ----------------------------------------

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def log_error(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    @property
    def _bridge(self) -> DiscordBridgeServer:
        return self.server.bridge  # type: ignore[attr-defined]

    # -- utilitaires --------------------------------------------------------

    def _route(self) -> str:
        raw = urlsplit(self.path or "/").path or "/"
        if raw != "/":
            raw = raw.rstrip("/") or "/"
        return raw

    def _check_origin(self) -> tuple[bool, str | None]:
        origin = self.headers.get("Origin")
        if origin is None:
            return True, None
        origin = origin.strip()
        if origin in ALLOWED_ORIGINS:
            return True, origin
        return False, None

    @staticmethod
    def _cors_headers(origin: str | None) -> dict[str, str]:
        if not origin:
            return {}
        return {
            "Access-Control-Allow-Origin": origin,
            "Vary": "Origin",
            "Access-Control-Allow-Methods": "POST, GET, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type, X-Waystone-Bridge",
            "Access-Control-Max-Age": "600",
            "Access-Control-Allow-Private-Network": "true",
        }

    def _write_headers(
        self,
        status: int,
        *,
        content_type: str | None,
        content_length: int,
        origin: str | None,
        close: bool = False,
    ) -> None:
        self.send_response(status)
        if content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(content_length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in self._cors_headers(origin).items():
            self.send_header(name, value)
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        origin: str | None = None,
        close: bool = False,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._write_headers(
            status,
            content_type="application/json; charset=utf-8",
            content_length=len(body),
            origin=origin,
            close=close,
        )
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    def _send_empty(self, status: int, *, origin: str | None = None) -> None:
        self._write_headers(status, content_type=None, content_length=0, origin=origin)

    def _send_error_json(
        self, status: int, message: str, *, origin: str | None = None, close: bool = False
    ) -> None:
        self._send_json(status, {"ok": False, "error": message}, origin=origin, close=close)

    # -- méthodes HTTP ------------------------------------------------------

    def do_OPTIONS(self) -> None:  # noqa: N802
        try:
            allowed, origin = self._check_origin()
            if not allowed:
                self._send_error_json(403, "Origine non autorisée.")
                return
            if self._route() not in _ROUTES:
                self._send_error_json(404, "Route inconnue.", origin=origin)
                return
            self._send_empty(204, origin=origin)
        except Exception:
            self._safe_internal_error()

    def do_GET(self) -> None:  # noqa: N802
        try:
            allowed, origin = self._check_origin()
            if not allowed:
                self._send_error_json(403, "Origine non autorisée.")
                return
            if self._route() != "/status":
                self._send_error_json(404, "Route inconnue.", origin=origin)
                return
            self._send_json(200, self._bridge.status_snapshot(), origin=origin)
        except Exception:
            self._safe_internal_error()

    def do_POST(self) -> None:  # noqa: N802
        origin: str | None = None
        try:
            allowed, origin = self._check_origin()
            if not allowed:
                self._send_error_json(403, "Origine non autorisée.")
                return
            route = self._route()
            if route not in ("/ingest", "/heartbeat"):
                self._send_error_json(404, "Route inconnue.", origin=origin)
                return
            if self.headers.get(BRIDGE_HEADER_NAME, "").strip() != BRIDGE_HEADER_VALUE:
                self._send_error_json(
                    403,
                    f"En-tête {BRIDGE_HEADER_NAME}: {BRIDGE_HEADER_VALUE} requis.",
                    origin=origin,
                )
                return

            content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                self._send_error_json(
                    415,
                    "Content-Type application/json requis.",
                    origin=origin,
                )
                return

            raw_length = self.headers.get("Content-Length")
            if raw_length is None:
                self._send_error_json(400, "Content-Length manquant.", origin=origin)
                return
            try:
                length = int(raw_length)
            except (TypeError, ValueError):
                length = -1
            if length < 0:
                self._send_error_json(400, "Content-Length invalide.", origin=origin)
                return
            if length > MAX_BODY_BYTES:
                self._send_error_json(
                    413,
                    "Requête trop volumineuse (maximum 2 Mo).",
                    origin=origin,
                    close=True,
                )
                return

            raw_body = self.rfile.read(length) if length else b""
            if len(raw_body) != length:
                self._send_error_json(400, "Corps de requête incomplet.", origin=origin)
                return
            try:
                text = raw_body.decode("utf-8")
                payload = json.loads(text) if text.strip() else None
            except (UnicodeDecodeError, ValueError):
                self._send_error_json(400, "JSON invalide.", origin=origin)
                return

            if route == "/ingest":
                status, result = self._bridge.ingest_payload(payload, origin=origin or "")
            else:
                status, result = self._bridge.record_heartbeat(payload, origin or "")
            self._send_json(status, result, origin=origin)
        except Exception:
            self._safe_internal_error(origin=origin)

    def _safe_internal_error(self, *, origin: str | None = None) -> None:
        try:
            self._send_error_json(
                500,
                "Erreur interne du pont Discord.",
                origin=origin,
                close=True,
            )
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Serveur / logique métier
# ---------------------------------------------------------------------------


class DiscordBridgeServer:
    """Serveur HTTP local qui reçoit les messages Discord depuis l'extension.

    Le serveur n'écoute que sur ``host`` (``127.0.0.1`` par défaut). Les messages
    reçus sont dédupliqués (IDs vus en mémoire + fichier d'état atomique), parsés
    et filtrés via :mod:`waystone_oracle.discord_watch`, puis transmis à
    ``on_deals``. ``initial=True`` enregistre les IDs sans notifier (baseline).
    """

    def __init__(
        self,
        host: str = DEFAULT_BRIDGE_HOST,
        port: int = DEFAULT_BRIDGE_PORT,
        channel_url: str = DEFAULT_CHANNEL_URL,
        deal_filter: DiscordFilter | None = None,
        state_path: Path | None = None,
        on_deals: Callable[[list[DiscordDeal]], None] | None = None,
        on_status: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._channel_id = parse_channel_id(channel_url)
        self._host = str(host or DEFAULT_BRIDGE_HOST).strip() or DEFAULT_BRIDGE_HOST
        try:
            requested_port = int(port)
        except (TypeError, ValueError):
            raise ValueError("Port du pont Discord invalide.") from None
        if not (0 <= requested_port <= 65535):
            raise ValueError("Port du pont Discord invalide.")
        self._requested_port = requested_port
        self._port = requested_port

        self._deal_filter = deal_filter if deal_filter is not None else DiscordFilter()
        self._state_path: Path | None = (
            Path(state_path).expanduser() if state_path is not None else None
        )
        self._on_deals = on_deals
        self._on_status = on_status
        self._clock = clock

        self._lock = threading.RLock()
        self._ingest_lock = threading.RLock()
        self._lifecycle_lock = threading.Lock()
        self._server: _BridgeHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._running = False

        self._seen_order: list[str] = []
        self._seen_ids: set[str] = set()
        self._last_heartbeat_at: float | None = None
        self._last_ingest_at: float | None = None
        self._was_connected = False

        self._load_state()

    # -- propriétés ---------------------------------------------------------

    @property
    def channel_id(self) -> str:
        return self._channel_id

    @property
    def port(self) -> int:
        with self._lock:
            return self._port

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._is_running_locked()

    def __repr__(self) -> str:
        return (
            f"DiscordBridgeServer(host={self._host!r}, port={self.port}, "
            f"channel_id={self._channel_id!r}, running={self.is_running})"
        )

    # -- callbacks ----------------------------------------------------------

    @staticmethod
    def _sanitize_status(message: str) -> str:
        return str(message).replace("\r", " ").replace("\n", " ")[:300]

    def _emit_status(self, message: str) -> None:
        callback = self._on_status
        if callback is None:
            return
        try:
            callback(self._sanitize_status(message))
        except Exception:
            pass

    def _emit_deals(self, deals: list[DiscordDeal]) -> None:
        callback = self._on_deals
        if callback is None:
            return
        try:
            callback(list(deals))
        except Exception as exc:
            detail = self._sanitize_status(str(exc)) or type(exc).__name__
            self._emit_status(f"Erreur du callback deals du pont Discord : {detail}")

    # -- état persistant ----------------------------------------------------

    def _load_state(self) -> None:
        path = self._state_path
        if path is None or not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(data, dict):
            return
        if str(data.get("channel_id") or "") != self._channel_id:
            # Changement de canal : on repart d'une base vierge.
            return
        raw_ids = data.get("seen_ids")
        if not isinstance(raw_ids, list):
            return
        order: list[str] = []
        seen: set[str] = set()
        for raw in raw_ids:
            if not isinstance(raw, str):
                continue
            mid = raw.strip()
            if not mid or len(mid) > MAX_MESSAGE_ID_CHARS or mid in seen:
                continue
            seen.add(mid)
            order.append(mid)
        if len(order) > MAX_SEEN_IDS:
            order = order[-MAX_SEEN_IDS:]
            seen = set(order)
        self._seen_order = order
        self._seen_ids = seen

    def _persist_state_locked(self) -> str | None:
        """Écrit l'état atomiquement ; renvoie un détail d'erreur ou ``None``."""
        path = self._state_path
        if path is None:
            return None
        payload = {"channel_id": self._channel_id, "seen_ids": list(self._seen_order)}
        tmp_path = path.with_name(
            f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            os.replace(tmp_path, path)
        except Exception as exc:
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass
            return self._sanitize_status(str(exc)) or type(exc).__name__
        return None

    def _remember_locked(self, message_id: str) -> bool:
        if message_id in self._seen_ids:
            return False
        self._seen_ids.add(message_id)
        self._seen_order.append(message_id)
        if len(self._seen_order) > MAX_SEEN_IDS:
            excess = len(self._seen_order) - MAX_SEEN_IDS
            for old in self._seen_order[:excess]:
                self._seen_ids.discard(old)
            del self._seen_order[:excess]
        return True

    # -- état / connexion ---------------------------------------------------

    def _is_running_locked(self) -> bool:
        thread = self._thread
        return bool(
            self._running
            and self._server is not None
            and thread is not None
            and thread.is_alive()
        )

    def _connected_locked(self, now: float) -> bool:
        """``True`` si un heartbeat ou un ingest a eu lieu il y a moins de 45 s."""
        latest: float | None = None
        for stamp in (self._last_heartbeat_at, self._last_ingest_at):
            if stamp is not None and (latest is None or stamp > latest):
                latest = stamp
        if latest is None:
            return False
        return (now - latest) <= HEARTBEAT_TIMEOUT_SECONDS

    def _mark_activity_locked(
        self,
        now: float,
        *,
        heartbeat: bool = False,
        ingest: bool = False,
    ) -> str | None:
        if not self._connected_locked(now):
            self._was_connected = False
        if heartbeat:
            self._last_heartbeat_at = now
        if ingest:
            self._last_ingest_at = now
        connected = self._connected_locked(now)
        if connected and not self._was_connected:
            self._was_connected = True
            return _STATUS_CONNECTED_EVENT
        if not connected:
            self._was_connected = False
        return None

    def status_snapshot(self) -> dict[str, Any]:
        """Instantané sérialisable de l'état du pont (utilisé par ``GET /status``)."""
        with self._lock:
            running = self._is_running_locked()
            now = float(self._clock())
            connected = self._connected_locked(now)
            return {
                "running": running,
                "port": self._port,
                "channel_id": self._channel_id,
                "extension_connected": connected,
                "last_heartbeat_at": self._last_heartbeat_at,
                "last_ingest_at": self._last_ingest_at,
                "seen_count": len(self._seen_ids),
                "message": format_bridge_status(running, connected),
            }

    # -- ingestion ----------------------------------------------------------

    def ingest_payload(self, payload: Any, *, origin: str = "") -> tuple[int, dict[str, Any]]:
        """Traite un lot de messages envoyé par l'extension (ou en test direct)."""
        normalized, error = validate_ingest_payload(payload)
        if error is not None or normalized is None:
            return 400, {"ok": False, "error": error or "Payload invalide."}

        baseline = bool(normalized["initial"])
        if normalized["channel_id"] != self._channel_id:
            # Lot d'un autre salon : ignoré silencieusement, sans fuite ni état modifié.
            return 200, {
                "ok": True,
                "accepted": 0,
                "matched": 0,
                "new": 0,
                "baseline": baseline,
            }

        messages: list[dict[str, str]] = normalized["messages"]
        accepted = len(messages)
        new_count = 0
        matched_count = 0
        callbacks: list[list[DiscordDeal]] = []
        status_messages: list[str] = []

        with self._ingest_lock:
            with self._lock:
                now = float(self._clock())
                changed = False

                for message in messages:
                    message_id = message["id"]
                    if message_id in self._seen_ids:
                        continue
                    if self._remember_locked(message_id):
                        new_count += 1
                        changed = True
                    if baseline:
                        # Baseline : on enregistre l'historique sans notifier.
                        continue
                    if _is_old_message(message_id):
                        # Remontée dans l'historique : ce n'est pas une nouvelle offre.
                        continue
                    deals = parse_discord_deals(
                        message["content"],
                        message_id=message_id,
                        author=message["author"],
                        channel_id=self._channel_id,
                        timestamp=message["timestamp"],
                    )
                    matched = filter_deals(deals, self._deal_filter)
                    if matched:
                        matched_count += len(matched)
                        callbacks.append(matched)

                persist_error = self._persist_state_locked() if changed else None
                transition = self._mark_activity_locked(now, ingest=True)
                if transition:
                    status_messages.append(transition)
                if persist_error is not None:
                    status_messages.append(
                        f"Erreur d'enregistrement de l'état du pont Discord : {persist_error}"
                    )

            for status_message in status_messages:
                self._emit_status(status_message)
            for matched in callbacks:
                self._emit_deals(matched)

        return 200, {
            "ok": True,
            "accepted": accepted,
            "matched": matched_count,
            "new": new_count,
            "baseline": baseline,
        }

    def record_heartbeat(self, payload: Any, origin: str = "") -> tuple[int, dict[str, Any]]:
        """Enregistre un battement de cœur de l'extension (onglet Discord ouvert)."""
        if not isinstance(payload, dict):
            return 400, {"ok": False, "error": "Payload JSON invalide (objet attendu)."}
        raw_channel = payload.get("channel_id")
        if not isinstance(raw_channel, str) or not raw_channel.strip():
            return 400, {"ok": False, "error": "Le champ channel_id doit être une chaîne non vide."}
        if raw_channel.strip() != self._channel_id:
            return 200, {"ok": True, "ignored": True, "channel_match": False}

        status_messages: list[str] = []
        with self._lock:
            now = float(self._clock())
            transition = self._mark_activity_locked(now, heartbeat=True)
            if transition:
                status_messages.append(transition)
        for status_message in status_messages:
            self._emit_status(status_message)
        return 200, {"ok": True, "channel_match": True}

    # -- cycle de vie -------------------------------------------------------

    def start(self) -> tuple[bool, str]:
        """Démarre le serveur HTTP en arrière-plan (thread daemon)."""
        with self._lifecycle_lock:
            with self._lock:
                if self._is_running_locked():
                    return True, f"Pont Discord déjà démarré sur le port {self._port}."
                host = self._host
                requested_port = self._requested_port
            try:
                server = _BridgeHTTPServer((host, requested_port), _BridgeHandler, self)
            except OSError as exc:
                detail = str(exc).strip() or type(exc).__name__
                return False, (
                    f"Impossible de démarrer le pont Discord sur {host}:{requested_port} — "
                    f"le port est peut-être déjà utilisé ({detail})."
                )
            except Exception as exc:
                detail = str(exc).strip() or type(exc).__name__
                return False, (
                    f"Impossible de démarrer le pont Discord sur {host}:{requested_port} "
                    f"({detail})."
                )

            actual_port = int(server.server_address[1])
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.1},
                name="DiscordBridgeServer",
                daemon=True,
            )
            with self._lock:
                self._server = server
                self._thread = thread
                self._port = actual_port
                self._running = True
                self._was_connected = False
            try:
                thread.start()
            except Exception as exc:
                with self._lock:
                    self._server = None
                    self._thread = None
                    self._running = False
                try:
                    server.server_close()
                except Exception:
                    pass
                return False, (
                    f"Impossible de démarrer le pont Discord sur {host}:{actual_port} "
                    f"({exc})."
                )

        message = _STATUS_STARTED_TEMPLATE.format(host=host, port=actual_port)
        self._emit_status(message)
        return True, message

    def stop(self) -> None:
        """Arrête proprement le serveur HTTP (idempotent)."""
        with self._lifecycle_lock:
            with self._lock:
                server = self._server
                thread = self._thread
                was_running = bool(self._running or server is not None)
                self._server = None
                self._thread = None
                self._running = False
                self._was_connected = False
                # La session de l'extension est terminée avec le serveur : on
                # repart d'un état « en attente » propre au prochain démarrage.
                self._last_heartbeat_at = None
                self._last_ingest_at = None
            if server is not None:
                try:
                    server.shutdown()
                except Exception:
                    pass
                try:
                    server.server_close()
                except Exception:
                    pass
            if thread is not None and thread is not threading.current_thread():
                try:
                    thread.join(timeout=3.0)
                except Exception:
                    pass
            with self._lock:
                if self._thread is thread:
                    self._thread = None
        if was_running:
            self._emit_status(_STATUS_STOPPED_EVENT)
