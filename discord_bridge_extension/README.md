# WaystoneOracle Discord Bridge — extension navigateur

Alternative **sans bot Discord** à la surveillance par API : cette extension Chrome/Edge lit les messages **déjà affichés** dans ton onglet Discord Web (où tu es connecté avec ton compte) et les envoie au pont local de WaystoneOracle (`http://127.0.0.1:8766`). L'application parse, filtre et notifie les offres T15 exactement comme avec le mode bot.

- Aucun bot à créer, aucune permission serveur à demander : tu utilises simplement le salon que tu peux déjà voir dans ton navigateur.
- Aucun token utilisateur / self-bot, aucun cookie, aucun `localStorage` n'est lu ni extrait. Le script ne fait que parcourir le DOM de la page Discord ouverte et poster vers `127.0.0.1`.
- Aucune requête n'est envoyée vers Discord ou Internet par l'extension : uniquement vers le pont local.

## Prérequis

1. **Chrome ou Edge** (extension Manifest V3, non empaquetée).
2. Être connecté à **Discord Web** et avoir accès au salon :
   `https://discord.com/channels/645607528297922560/1491928227063529542`
3. WaystoneOracle lancé en **mode Extension** (le pont local écoute sur `127.0.0.1:8766`).

## Installation (Chrome / Edge)

1. Ouvre `chrome://extensions` (ou `edge://extensions`).
2. Active le **Mode développeur** (Developer mode), en haut à droite.
3. Clique sur **Charger l'extension non empaquetée** (Load unpacked).
4. Sélectionne le dossier `discord_bridge_extension/` (celui qui contient `manifest.json`).
5. L'extension « WaystoneOracle Discord Bridge » apparaît ; tu peux l'épingler pour voir son icône.

> Après une modification de `content.js` ou `manifest.json`, clique sur le bouton **Actualiser** (↻) de l'extension dans `chrome://extensions`.

## Utilisation

1. Démarre WaystoneOracle et active le **mode Extension** (démarre le pont local, port `8766` par défaut).
2. Ouvre **Discord Web** dans un onglet et va sur le salon cible :
   `https://discord.com/channels/645607528297922560/1491928227063529542`
3. **Rafraîchis l'onglet Discord (F5)** après avoir démarré l'application ou chargé/actualisé l'extension.
4. **Laisse cet onglet ouvert** : il peut rester en arrière-plan ou dans un autre onglet, mais ne le ferme pas. Le pont affiche alors « Extension connectée sur le salon ».
5. Les messages déjà affichés au chargement sont traités comme l'historique (baseline) : ils ne déclenchent **aucune alerte**. Seuls les nouveaux messages reçus ensuite sont analysés et notifiés.

L'onglet n'a pas besoin d'être au premier plan : le script continue de fonctionner en arrière-plan tant que l'onglet Discord Web reste ouvert (évite la mise en veille de l'ordinateur).

## Fonctionnement détaillé

- **Scan du DOM** : le script cherche les messages rendus (`li[id^="chat-messages-"]`, `[data-list-item-id^="chat-messages___"]`), leur contenu (`[id^="message-content-"]`, `[class*="messageContent"]`), l'auteur (`[id^="message-username-"]`, `[class*="username"]`), l'horodatage (`time[datetime]`) et le texte des embeds. Il gère les messages groupés (pseudo affiché seulement sur le premier message du groupe).
- **Déclenchement** : un `MutationObserver` sur la page (debounce 400 ms) + un scan périodique toutes les 2 s + détection des changements d'URL (navigation SPA).
- **Déduplication** : les IDs de messages déjà vus sont gardés en mémoire dans la page.
- **Envoi** : `POST http://127.0.0.1:8766/ingest` avec les en-têtes `Content-Type: application/json` et `X-Waystone-Bridge: 1`. Le premier envoi réussi porte `initial: true` (baseline silencieuse côté application) ; les suivants `initial: false`.
- **File d'attente** : si le pont local est indisponible (application pas encore démarrée, port occupé…), les messages restent dans une file (500 messages max) et sont réessayés automatiquement. La baseline n'est marquée comme envoyée qu'après une réponse réussie du pont.
- **Heartbeat** : `POST /heartbeat` toutes les 15 s avec `{"channel_id": "1491928227063529542"}` pour que l'application sache que l'extension est connectée. Sans heartbeat ni envoi pendant 45 s, l'application affiche « En attente de l'extension ».

## Limites importantes

- **L'onglet Discord Web doit rester ouvert.** Si l'onglet est fermé, si tu changes de salon, ou si l'ordinateur se met en veille, les messages reçus pendant ce temps sont **perdus** : il n'y a pas d'API ni d'historique, donc rien n'est rattrapé à la réouverture.
- Si tu rafraîchis l'onglet ou recharges l'extension, le script repart de zéro : les messages alors affichés sont considérés comme l'historique (baseline) et ne déclenchent pas d'alerte.
- Seul **Discord Web** dans Chrome/Edge est pris en charge (pas l'application de bureau Discord).
- Discord modifie parfois son interface : si les messages ne remontent plus, les sélecteurs du DOM dans `content.js` sont à ajuster (ou l'extension à mettre à jour).
- Le salon et le port sont codés en haut de `content.js` (`TARGET_GUILD_ID`, `TARGET_CHANNEL_ID`, `BRIDGE_BASE`) et dans `manifest.json` (`matches`). Si tu changes de salon ou de port dans WaystoneOracle, adapte ces constantes puis actualise l'extension.

## Dépannage

- **« En attente de l'extension — ouvre le salon Discord Web et rafraîchis la page »**
  - Vérifie que l'onglet est bien sur l'URL exacte du salon cible (guild `645607528297922560`, channel `1491928227063529542`), pas sur un autre serveur/salon ni sur l'application bureau.
  - Vérifie que l'extension est activée dans `chrome://extensions` et que l'onglet a été rafraîchi (F5) après le démarrage de l'application.
  - Vérifie que le pont local tourne (statut de l'application, port `8766`).
- **Erreurs dans la console du navigateur** : ouvre les outils de développement (F12) sur l'onglet Discord, onglet Console ; les erreurs de l'extension commencent par `[WaystoneOracle bridge]` et sont limitées (une toutes les 10 s).
- **Le port 8766 est déjà utilisé** : ferme l'autre programme/instance, ou change le port dans l'application ET la constante `BRIDGE_BASE` dans `content.js` (puis actualise l'extension et rafraîchis l'onglet Discord).
- **HTTP 403** : l'en-tête `X-Waystone-Bridge: 1` est requis pour `/ingest` et `/heartbeat`, et seules les origines Discord (`https://discord.com`, `ptb`, `canary`) sont acceptées par le pont. Ne modifie pas ces en-têtes.
- **HTTP 413** : lot trop volumineux (limite 2 Mo) ; l'extension envoie par lots de 500 messages maximum.
- **Rien ne se passe après avoir chargé l'extension** : ouvre `chrome://extensions`, vérifie qu'il n'y a pas d'erreur sur l'extension, puis rafraîchis l'onglet Discord.

## Sécurité et vie privée

- Aucun bot Discord, aucun token (bot ou utilisateur), aucun cookie et aucune donnée de session ne sont lus, stockés ou transmis par l'extension.
- Le pont local écoute uniquement sur `127.0.0.1` par défaut et n'accepte que les requêtes portant `X-Waystone-Bridge: 1` (POST) provenant de Discord Web ou d'un client local sans en-tête `Origin`.
- Les messages sont traités localement par WaystoneOracle ; rien n'est envoyé à un service tiers.
- Utilise ton navigateur et ta session Discord normalement, comme tu le ferais pour lire le salon à la main (pas d'automatisation de compte ni de contournement des règles Discord).

## Fichiers

- `manifest.json` — manifeste Manifest V3 (matches Discord, permission d'hôte `127.0.0.1`/`localhost`).
- `content.js` — script de contenu (extraction DOM, file d'attente, envoi `/ingest` et `/heartbeat`).
- `README.md` — ce guide.
