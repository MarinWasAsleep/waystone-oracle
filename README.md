# WaystoneOracle (PoE 2 v1.0)

Assistant desktop léger pour **trier et estimer rapidement les Waystones T15/T16 Corrupted** dans *Path of Exile 2 (v1.0 — Conquerors of Wraeclast)*. Fonctionne sous **Windows** et **Linux (CachyOS/Arch, X11/XWayland)** avec **Python 3.11+ et la bibliothèque standard uniquement** (Tkinter pour l'interface) : **aucune dépendance `pip`**.

> **Lecture seule, conforme aux ToS GGG :** l'outil lit l'API publique trade2 et presse-papiers/écran, affiche des overlays visuels click-through et n'envoie jamais de clics, de touches ou d'actions au jeu. Il ne lit pas la mémoire du client.

## Vue d'ensemble

- **Pricing T15/T16** : estimation locale instantanée depuis SQLite + affinage live optionnel via l'API trade2, avec bornes monotones et niveaux de confiance explicites.
- **4 paliers de prix** : Gris `< 1c`, Bleu `1–10c`, Vert `> 10c – < 20c`, Or `≥ 20c`.
- **Scan de stash et multi-onglets** : onglet public temporaire ou onglets configurés, cache persistant des items, détection automatique des onglets, bouton « Tout analyser » séquentiel.
- **Overlay stash** : grille calibrée `12x12` ou `24x24`, en-tête d'onglets, cadres colorés, pastilles de prix et marqueurs d'incertitude.
- **Écoute `Ctrl+C`** : toast déplaçable, historique consultable et vérification live forcée.
- **Survol d'inventaire (Windows)** : balayage automatique de l'inventaire, overlay par cases et liste des Waystones détectées.
- **Multi-IP / proxies HTTP(S)** : pool de sorties avec limiteur et fichier d'état par IP, priorité, sticky, parallélisme, rotation de session et préchauffage de cache.
- **Taux de change automatiques** Divine/Exalted → Chaos et devise d'affichage au choix.
- **Veille Discord** : mode extension navigateur sans bot (pont local) ou mode bot avec token.
- **Mise à jour GitHub intégrée** : bouton `↻ MAJ`, vérification au démarrage, sauvegarde et rollback.
- **Diagnostics** : panneau « Statut des IP » dans l'application et outil CLI de test des routes.
- **Guide de démarrage** : assistant en 5 étapes au premier lancement, consultable à tout moment via Paramètres → Maintenance → « Revoir le guide ».

## Guide de démarrage (premier lancement)

Au premier lancement (hors mode `--minimized`), l'application affiche un dialogue sombre **720×560** (non minimisé) qui présente le fonctionnement de l'outil en **5 étapes** :

1. **Bienvenue** : tri/pricing des Waystones T15/T16 avant l'Ange, aucun suivi de ventes, lecture seule conforme aux ToS, et présentation des notions de palier, fourchette et confiance.
2. **Configuration** : renseigner le compte PoE 2, les onglets, utiliser « Détecter mes onglets » et déclarer éventuellement les IP externes.
3. **Analyse** : « Analyser l'onglet » ou « Tout analyser », cache persistant, passe locale puis recherches live (12 par onglet par défaut), avec toutes les stats exactes ainsi que le tier, la rareté, la corruption et les revives.
4. **Lecture des résultats** : paliers Gris `< 1c`, Bleu `1–10c`, Vert `> 10c – < 20c`, Or `≥ 20c` ; niveaux de confiance Fiable / À confirmer / Peu fiable ; boutons « Pourquoi ce prix », « Vérifier ce waystone en live » et « Ouvrir sur trade2 ».
5. **Overlays et raccourcis** : overlay stash `12x12` ou `24x24`, `Ctrl+C` avec toast, survol d'inventaire Windows uniquement, bouton « ↻ MAJ », et rappel de la réouverture du guide via Paramètres → Maintenance → « Revoir le guide ».

Navigation : boutons **« Passer »**, **« Précédent »**, **« Suivant »** puis **« Commencer »** ; `Échap` ou la fermeture de la fenêtre (`X`) équivaut à passer. À la fin (ou au passage), la clé `guide_onboarding_completed` passe à `true` et la configuration est sauvegardée. Si nécessaire, l'**assistant optionnel « IP externes »** s'enchaîne ensuite pour configurer les proxys (mémorisé séparément par `onboarding_completed`). Le guide peut être rouvert à tout moment via **Paramètres → Maintenance → « Revoir le guide »**.

## Paliers de prix

| Palier | Règle | Couleur |
|---|---|---|
| **Gris** | Tier ≤ 14 (0 appel API) ou prix `< 1c` | gris |
| **Bleu** | `1c ≤ prix ≤ 10c` | bleu |
| **Vert** | `10c < prix < 20c` | vert |
| **Or** | `prix ≥ 20c` | or |

Les seuils sont configurables dans `thresholds` (`tier_gray_max_chaos` = 1, `tier_blue_max_chaos` = 10, `tier_gold_min_chaos` = 20). Un prix Or n'est affiché comme tel que lorsqu'il est prouvé ou estimé de façon cohérente ; les paliers ne sont jamais forcés vers le haut.

## Règle de prix actuelle et fiabilité

### Recherche officielle trade2 (« site-default »)

Pour chaque Waystone T15/T16, la requête de prix officielle reproduit la recherche par défaut du site trade :

- **tier exact** (`min = max = tier`), **rareté exacte** (`normal`/`magic`/`rare`/`unique`), **corruption exacte** ;
- **revives** : `max: 0` si l'item a 0 revive, sinon `min: 1` ;
- **toutes les stats d'en-tête positives exactes** comme minimums : Item Rarity, Pack Size, Monster Rarity, Monster Effectiveness et Waystone Drop Chance — pas seulement un top-2, pas d'arrondi et pas de seuil de ratio ;
- toutes les devises sont incluses, statut `securable` (annonces avec buyout), catégorie `map.waystone` ;
- filtre d'affixes optionnel via `waystone_mod_count_filter` (nombre de mods, désactivé par défaut).

**Fail-closed :** si les métadonnées trade2 nécessaires manquent (groupe de filtres, tier, revives ou identifiant d'une stat demandée), aucune requête n'est envoyée et une erreur explicite est levée. Les identifiants de filtres/stats sont résolus dynamiquement depuis l'API (`/data/leagues`, `/data/filters`, `/data/stats`) et mis en cache 24 h (`cache/trade2_metadata_cache.json`).

Le **kNN local** (comparables SQLite) et l'**estimation live** filtrent eux aussi chaque candidat sur **toutes ces stats minimales** du bucket site. Les annonces de votre propre compte sont exclues.

L'URL du contexte « Recherche site » dans l'interface et le bouton **« Ouvrir sur trade2 ↗ »** sont construits à partir de ce même bucket, donc strictement identiques à la requête utilisée pour l'estimation live. Le bouton **« Vérifier ce waystone en live »** relance une requête fraîche sur ce bucket.

### Modèle local et bornes monotones

- SQLite (`cache/market.db`, tables `floor_quotes`, `listings`, `price_calibration`) stocke les planchers de requêtes et les annonces Instant Buyout.
- **Borne basse `L`** : meilleur plancher F3 (`#3` vendeur distinct, médiane `#3..#8`) des requêtes `securable` en chaos satisfaites par l'item (`q ≤ item`).
- **Borne haute `U`** : prix du `min_distinct_sellers`-ième vendeur distinct (défaut 3) parmi les annonces fraîches qui dominent l'item sur les 5 stats.
- **Élargissement selon l'âge** : marge de 5 % (données fraîches) à 20 % à l'âge du TTL, plafonnée à 30 % ; `L' = L × (1 − m)` et `U' = U × (1 + m)`. Des bornes incohérentes (`L > U`) sont signalées et écartées.
- **Comparables kNN** : distance asymétrique sur les 5 stats, déduplication par vendeur, médiane pondérée, détection de dispersion extrême (`> 80 %` ou rapport `max/min > 4`) qui bascule vers un quantile prudent, et fourchette de prix par quantiles pondérés (repli ±35 %).
- Les mods « dangereux » (less recovery, max res, penetration, Temporal Chains) ne sont **pas** des bricks de pricing : ils sont traités de façon neutre.
- Les bornes seules sont affichées avec un préfixe `≥`, `≤` ou `≈`. Un prix GOLD prouvé par `L' ≥ 20c` est affiché avec sa borne basse.

### Niveaux de confiance

Chaque estimation porte un niveau **Fiable**, **À confirmer** ou **Peu fiable**, une **fourchette** en chaos, un vendeur/une annonce de référence et des lignes d'explication (« Pourquoi ce prix » / « Confiance … »).

| Niveau | Signification pratique |
|---|---|
| **Fiable** | Preuve locale (plancher GOLD ou plafond GRAY), fourchette locale étroite (`ratio ≤ 1,5`), ou au moins 3 vendeurs proches avec dispersion maîtrisée et sans conflit de prix lointain. |
| **À confirmer** | Estimation numérique cohérente mais incomplète : bornes larges, fourchette locale non étroite, dispersion élevée, comparables un peu éloignés ou partition de repli. |
| **Peu fiable** | Comparables insuffisants/relâchés, cache suspect, aucun comparable exploitable, ou repli heuristique. Un `?` et des pointillés signalent ces cas dans l'overlay. |

**Garde-fous contre un cache local biaisé :**

- **GOLD local suspect** (`local_gold_max_lower_ratio`, défaut `4.0`) : une estimation GOLD locale supérieure à 4× la borne basse/plancher connue est rejetée ; l'item bascule vers une estimation prudente **Peu fiable** (base heuristique/plancher) au lieu de faire confiance à un cache biaisé.
- **T15 bas mono-devise** (`local_near_floor_max_chaos`, défaut `2.0`) : un T15 estimé à ≤ 2c par un kNN local mono-devise, sans quote site récente pour son bucket exact, ne peut pas être **Fiable** ; il reste numérique mais passe **Peu fiable** et une vérification live est requise.
- **Grappe chère minoritaire** : la présence de vendeurs distincts nettement moins chers au-delà de la distance comparable disqualifie le statut Fiable.
- **Dispersion extrême** : le centre de prix est abaissé vers un quantile prudent et la confiance ne peut pas rester Fiable.

Un prix numérique est toujours fourni pour un T15/T16 (jamais de `UNKNOWN` affiché) : les éléments non résolus restent **Peu fiable** jusqu'à un affinage live.

### Cascade live et budget

1. Passe locale instantanée sur tout l'onglet depuis SQLite.
2. Pour les items T15+ encore incertains, sélection de buckets site officiels ; les buckets identiques sont mutualisés en une seule requête.
3. Priorisation par score composite de stats, avec bonus T16 et pics évidents ; l'ordre alterne environ **2 buckets T16 pour 1 T15** afin que le budget limité couvre les T16 à forte valeur **et** les meilleurs T15.
4. Budget live plafonné par `max_auto_searches_per_scan` (défaut **12**). Les requêtes indépendantes peuvent partir en vague parallèle, une par route IP préférée.
5. Chaque item directement interrogé est estimé à partir des annonces fraîches capturées (mêmes règles que `Ctrl+C`, 7 premiers résultats bruts `live_results` et `total_matches`) ; les autres items bénéficient des annonces ingérées via le kNN local.

**Gestion des erreurs :** l'échec transitoire d'un bucket (erreur réseau ponctuelle, réponse invalide) est ignoré et le scan continue avec les buckets suivants. Un **429 / cooldown / rate-limit global** arrête proprement la cascade live et conserve les estimations locales (« Mode local conservé »).

Pour `Ctrl+C` et « Vérifier ce waystone en live », la requête est forcée immédiatement sur le bucket site, de préférence via les routes ISP (proxy) ; la route `direct` n'est utilisée qu'en secours explicite si `live_check_allow_direct_fallback` est vrai. Le chemin rapide utilise 10 IDs de fetch (`live_check_fetch_ids`), les taux/métadonnées en cache et une attente maximale de 2 s (`live_check_max_wait_seconds`).

## Scan de stash, cache et onglets

- **Onglet public temporaire** : renseignez `account_name` et `temp_tab_name` (ex. `~price 1 mirror`). La recherche côté API cible les Waystones corrompues de ce compte, puis un post-filtre strict par nom d'onglet côté client fait foi (les items à prix individuel du même onglet restent inclus).
- **Filtre serveur tier minimum** : `stash_scan_min_tier` (défaut **15**) ajoute un filtre serveur `min tier` ; `0` le désactive.
- **Partitionnement complet** : l'API search plafonne une réponse à 50 IDs même si `total` est plus grand. Le client partitionne automatiquement sur tier, drop chance, IIR, pack size, monster effectiveness, monster rarity et revives, avec des **pivots médians** déduits du cache (`stash_items_cache.json` et snapshots) pour réduire le nombre de recherches tout en couvrant l'ensemble du stash. Limite `stash_max_partition_searches` (défaut config `150`), `max_items` par défaut 1000.
- **Cache persistant des items** : `cache/stash_items_cache.json` (clé = ID de listing). Au chargement, il est amorcé depuis `last_scan.json` et `tabs_last_scan.json` ; seuls les IDs inconnus présents dans la recherche courante sont récupérés par `/fetch` (lots de 10 par query id). Les réponses partielles valides sont conservées et signalées (segments de recherche échoués, lots `/fetch` échoués, IDs demandés non renvoyés, troncature éventuelle).
- **Routes du scan stash** : avec `stash_scan_use_all_routes: true` (défaut), les recherches de partition et les fetches sont répartis sur **toutes les routes configurées, y compris `direct`** ; sinon seules les routes de la priorité active sont utilisées, avec repli sur toutes les routes si besoin.
- **Détection des onglets** : « Détecter mes onglets » liste les onglets publics contenant des Waystones corrompues (dialogue à cases à cocher) et les enregistre dans `stash_tabs`.
- **Analyse** : bouton par onglet ou **« Tout analyser »** qui enchaîne séquentiellement tous les onglets configurés. Chaque onglet dispose de son propre budget live (`max_auto_searches_per_scan`, 12 par défaut **par onglet**) et alimente le cache par onglet.
- **Snapshots** : `cache/last_scan.json` conserve la dernière analyse (items + estimations, restauration au démarrage sans afficher l'overlay automatiquement) et `cache/tabs_last_scan.json` conserve le dernier résultat par onglet (affichage immédiat au changement d'onglet, avec âge). « Vider la table locale » efface SQLite, le snapshot et le cache par onglet.

## Overlays, toast, inventaire et raccourcis

### Overlay stash

- Calibrateur interactif déplaçable/redimensionnable pour grille **`12x12`** ou **`24x24`** (configuration `stash`).
- Cadres colorés par palier (Gris ignoré), cadre renforcé avec halo pour Or, **pointillés** si l'estimation est peu fiable.
- **Pastille de prix** mesurée pour tenir dans la case (Or, et cas hérités `UNKNOWN`), avec suffixe `?` pour les estimations peu fiables ; légende dans l'en-tête.
- **En-tête d'onglets** en pilules au-dessus de la grille (onglet actif surligné, débordement `+N`), placé au-dessus des cases pour ne pas les masquer ; réglage `toast_position` distinct pour le toast.
- Seuil de vente `sell_threshold_chaos` : masque les cases sous ce montant en chaos (0 = désactivé).

### Toast `Ctrl+C` et historique

- L'écoute globale `Ctrl+C` n'accepte qu'un vrai chord `Ctrl+C` (les `Ctrl+E` ou changements de presse-papiers parasites sont ignorés) et déclenche une vérification live forcée.
- Toast discret sans voler le focus, **déplaçable** (position enregistrée dans `toast_position`, bouton « Recentrer le toast Ctrl+C ») ; masquage automatique après 15 s pour un résultat d'estimation.
- **Historique « Derniers Ctrl+C »** dans la fenêtre principale : cliquer une ligne réaffiche le détail et la route utilisée. L'historique est activable/désactivable via « Écoute Ctrl+C » (`clipboard_watcher_enabled`).

### Survol d'inventaire (Windows uniquement)

- Calibrateur de la zone d'inventaire (`12×5` par défaut, `inventory_overlay`), overlay click-through par cases avec marqueurs, grille, pastilles de prix et en-tête récapitulatif.
- Le scanner envoie périodiquement `Ctrl+Alt+C` quand la souris survole une Waystone de l'inventaire (jeu au premier plan), lit le presse-papiers Win32 et met à jour liste + overlay.
- Affinage live par lots (`inventory_live_initial_batch` 12, `inventory_live_followup_batch` 3, délai `inventory_live_followup_delay_seconds` 60), bouton « Affiner les incertains », filtres de liste (tous / à vérifier / fiables).
- **Sous Linux, le survol automatique est désactivé** avec un message explicite (« Windows uniquement ») car il dépend de `SendInput` et du presse-papiers Win32. Le calibrateur et l'overlay d'inventaire restent disponibles.

### Raccourcis globaux

| Raccourci | Action |
|---|---|
| `Ctrl+C` (jeu) | Copie avancée de l'item → estimation live + toast + historique |
| `Ctrl+Alt+I` | Activer/désactiver le mode survol inventaire (Windows) |
| `Ctrl+Alt+X` | Effacer les Waystones scannées de l'inventaire (Windows) |

Sous Windows, ces raccourcis passent par un hook clavier bas niveau (`WH_KEYBOARD_LL`) avec repli `GetAsyncKeyState`. Sous Linux, ils sont détectés par interrogation X11 `XQueryKeymap` (X11/XWayland ; **limite : Wayland natif non fiable**).

## Veille Discord

Désactivée par défaut (`discord_watch_enabled`). Deux modes (`discord_watch_mode`) :

- **`extension` (défaut, recommandé, sans bot)** : une extension Chrome/Edge Manifest V3 située dans `discord_bridge_extension/` lit les messages **déjà affichés** dans votre onglet Discord Web connecté et les poste au pont local `http://127.0.0.1:8766` (`discord_bridge_port`). Aucun bot, aucun token utilisateur, aucun cookie. Le pont n'accepte que les requêtes locales avec l'en-tête `X-Waystone-Bridge: 1` et les origines Discord ; endpoints `/ingest`, `/heartbeat`, `/status`. L'onglet Discord Web doit rester ouvert et être rafraîchi après démarrage ; seuls les nouveaux messages (après la baseline) déclenchent des alertes. Voir `discord_bridge_extension/README.md` pour l'installation.
- **`bot`** : polling REST de l'API Discord v10 avec un **token de bot** (`discord_bot_token`, jamais un token utilisateur/self-bot).

Les messages sont parsés pour extraire les offres T15 (maps par Divine), filtrés par `discord_min_maps_per_divine` (défaut 15), `discord_include_sold` et `discord_require_non_corrupted`, avec intervalle `discord_poll_interval_seconds` (10–300 s, défaut 15). L'interface affiche un historique des deals, un test de détection et masque le token dans les libellés/logs.

## Rate limiting et multi-IP

Le limiteur lit dynamiquement les en-têtes `X-Rate-Limit-Rules`, `X-Rate-Limit-{Rule}`, `X-Rate-Limit-{Rule}-State` et `Retry-After`, persiste règles/compteurs/cooldowns sur disque et survit aux redémarrages.

- **Budgets** : par défaut 75 % de chaque fenêtre GGG avec marge de sécurité de 2 requêtes ; une route `dedicated: true` (IP utilisée uniquement par l'app) monte à 95 % avec marge de 1 requête. Espacement minimal : search 2,0 s, fetch 0,5 s, data 0,4 s, exchange 1,5 s (dédiée : 1,2 / 0,25 / 0,2 / 0,6 s). Un tampon de 2 s est ajouté au roll-off des fenêtres.
- **429 sans boucle de retry** : un `429` bloque la route pour toutes les politiques, lit `Retry-After` (secondes ou date HTTP) ; s'il est absent/invalide, cooldown conservateur de `600 s + 2 s`. Un `Retry-After: 0` valide conserve une petite grâce anti-boucle de 0,5 s. La requête ne réessaie jamais la même route bloquée : elle bascule sur une autre route disponible, sinon remonte l'erreur.
- **Pacing global** : `global_min_spacing_seconds` (défaut 0,5 s) espace toutes les requêtes HTTP réelles, tous threads et toutes routes confondus, pour éviter les rafales multi-IP.
- **Pool de sorties (`multi_ip_enabled`, désactivé par défaut)** : chaque route a son propre limiteur et son fichier d'état `cache/rate_limit_state_<id>.json` (la route `direct` garde `cache/rate_limit_state.json`). Un `id` représente une IP de sortie stable : changer d'IP derrière le même `id` conserve les compteurs ; utilisez un nouvel `id` pour repartir de zéro.
- **Proxies** : HTTP/HTTPS uniquement (`urllib` stdlib ne gère pas SOCKS). Formats acceptés : `http://user:pass@host:port`, `https://…`, `user:pass@host:port`, `host:port:user:pass`, `host:port`, `host:port@user:pass`, IPv6 `[addr]:port` ; `host:port` sans schéma est préfixé en `http://`. Une ligne texte simple crée `route-1`, `route-2`, … Le gestionnaire « ＋ IP externes » et l'assistant optionnel « IP externes » du premier lancement parsent, masquent les mots de passe et reconstruisent le pool à chaud. Les identifiants sont stockés en clair dans `config.json`.
- **Priorité (`priority`, plus petit = préféré)** : seules les routes de la meilleure priorité sont utilisées tant que leur attente reste ≤ `fallback_max_wait_seconds` (défaut 10 s) ; les priorités inférieures (ex. `direct` avec `priority: 10`) servent de secours. Les routes parallèles n'utilisent pas `direct` tant qu'une route préférée répond ; le préchauffage de cache n'utilise jamais `direct`.
- **Sticky (`multi_ip_sticky: true`)** : le `/search` et son `/fetch` restent sur la même route ; la route épinglée n'est abandonnée que si son attente dépasse celle d'une autre route de plus de `sticky_max_wait_seconds` (défaut 1,5 s). `false` laisse chaque requête choisir la route la moins chargée.
- **Parallélisme (`multi_ip_parallel: true`, défaut)** : les vagues de requêtes de prix et les lots `/fetch` du scan stash partent en parallèle, une requête par route préférée, sans consommer plus de recherches.
- **Rotation de session sticky (`rotate_on_429`)** : si le `proxy` contient `{session}` (ex. `user-session-{session}`), une erreur 429/403/503/réseau/non-JSON/407/502/504 crée une nouvelle session (souvent une nouvelle IP sur un gateway rotatif), limitée à `max_route_rotations_per_request` (défaut 2) par requête. **L'état du limiteur et un cooldown 429 actif sont conservés** (l'IP réelle n'est pas vérifiable) ; la route reste bloquée jusqu'à expiration du `Retry-After`.
- **Préchauffage de cache en arrière-plan** (`background_anchor_warmer_enabled`, intervalle `warmer_interval_seconds` 120 s) : rafraîchit les ancres de base périmées et les buckets site en cache, au maximum un job search+fetch par route ISP utilisable et par passe (`warmer_max_anchors_per_pass`, `warmer_site_refresh_per_pass`, `warmer_site_max_age_hours`, `warmer_refresh_fraction`). Le préchauffage est **strictement réservé aux proxies ISP** (jamais `direct`) et ne dort pas sur une route bloquée.
- **Diagnostics** : `python -m waystone_oracle.diagnostics [--app-dir DIR] [--timeout 10]` teste chaque route sur `GET /data/leagues` (OK/KO, latence, erreur Cloudflare/429) avec identifiants masqués. Dans l'application, le panneau **« STATUT DES IP »** affiche une ligne par route (directe + chaque IP), rafraîchie chaque seconde : hôte/identifiants masqués, priorité/dédiée, état (`Prête`, `Attente …`, `Bloquée 429 — cooldown …`, `Proxy en erreur …`) et budgets `search`/`fetch` utilisés/max par fenêtre GGG.

Exemple de configuration :

```json
{
  "multi_ip_enabled": true,
  "multi_ip_sticky": true,
  "multi_ip_parallel": true,
  "max_route_rotations_per_request": 2,
  "sticky_max_wait_seconds": 1.5,
  "fallback_max_wait_seconds": 10.0,
  "egress_routes": [
    { "id": "isp-1", "proxy": "http://user:pass@host1:8080", "priority": 1, "dedicated": true },
    { "id": "isp-2", "proxy": "http://user:pass@host2:8080", "priority": 1, "dedicated": true },
    { "id": "rotatif", "proxy": "http://user-session-{session}:pass@gateway:port", "rotate_on_429": true },
    { "id": "direct", "proxy": "", "priority": 10 }
  ]
}
```

> Cloudflare peut bloquer les IP de datacenter/VPN (`403/503`) ; l'usage de proxys pour contourner les limites de l'API trade reste sous votre responsabilité vis-à-vis des ToS GGG.

## Taux de change et devise d'affichage

- Au démarrage (thread de fond ~1,5 s après le lancement) puis toutes les `currency_rates_ttl_minutes` (défaut 30 min), l'app interroge `POST /api/trade2/exchange/poe2/{league}` (sources officielles trade2 exchange) :
  - **Divine** : moyenne du meilleur **ask** liquide (`have: ["chaos"]`, `want: ["divine"]`, stock ≥ 50, dans ±50 % de la médiane) et du meilleur **bid** liquide (`have: ["divine"]`, `want: ["chaos"]`, dans ±50 % de l'ask). Exemple de marché courant : bid 20,6c / ask 24c → **22,3c**.
  - **Exalted** : sens `have: ["exalted"]`, `want: ["chaos"]` (combien d'Exalted pour 1 Chaos), offres saines dans ±50 % de la médiane, trades liquides à l'unité (1 chaos, stock ≥ 50), meilleur ask le plus bas, puis inverse : `exalted_to_chaos = 1 / ratio`. Exemple 1 chaos = 18 exalted → **0,0556c**.
- Les taux courants sont affichés dans la barre « Taux (live) : 1 divine ≈ … · 1 exalted ≈ … » et persistés dans `cache/currency_rates.json` (réutilisé hors-ligne). Chaque jambe (Divine/Exalted) a sa propre fraîcheur et un backoff en cas d'échec (`currency_rates_retry_minutes`, défaut 7 min).
- En cas d'échec réseau : cache même expiré, puis ratios de secours `divine_to_chaos_ratio` (22,3) et `exalted_to_chaos_ratio` (0,0556) de `config.json`. `auto_currency_rates: false` désactive l'appel réseau.
- `display_currency` : `auto` (devise native de l'estimation), `chaos`, `divine` ou `exalted`. Le sélecteur « Affichage prix : » enregistre immédiatement le choix ; tableau, détail, overlay, toast et liste d'inventaire sont convertis avec les taux courants. Les calculs internes et bornes restent en chaos.

## Mise à jour GitHub

- Version locale : fichier `VERSION` à la racine et `waystone_oracle/__init__.__version__` (actuellement **1.2.0**). Les deux doivent être incrémentés ensemble.
- Bouton **`↻ MAJ`** dans la barre principale ; vérification automatique au démarrage si `check_updates_on_startup` est vrai (défaut), ~4 s après le lancement.
- Dépôt configurable via `update_repo` (défaut `MarinWasAsleep/waystone-oracle`, format `owner/name` validé).
- Vérification : lecture de `https://raw.githubusercontent.com/<repo>/main/VERSION` et comparaison numérique avec la version locale.
- Installation : téléchargement de `https://github.com/<repo>/archive/refs/heads/main.zip`, validation stricte de l'archive (refus des chemins absolus/`..`/antislash/`:`/doublons/liens symboliques/entrées non régulières, fichiers requis `waystone_oracle/main.py`, `waystone_oracle/__init__.py`, `VERSION`, version de l'archive conforme à la version attendue).
- Seuls les fichiers d'exécution **whitelistés** sont remplacés : `waystone_oracle/`, `discord_bridge_extension/`, `launcher/`, `README.md`, `config.example.json`, `VERSION`. `config.json`, `cache/`, `tests/`, `__pycache__`, `.git`, `.pytest_cache` et les `.pyc/.pyo/.exe` sont ignorés.
- Avant remplacement, les fichiers existants sont sauvegardés dans `cache/update_backup/<horodatage>_v<version>/`. En cas d'échec, rollback automatique des fichiers restaurés/supprimés. L'interface propose ensuite de **redémarrer** l'application (helper détaché POSIX ou Windows).
- CLI :

```bash
python -m waystone_oracle.updater --check
python -m waystone_oracle.updater --apply [--app-dir DIR] [--repo OWNER/REPO]
```

`--check` (défaut) affiche versions locale/distante et disponibilité ; `--apply` vérifie puis installe si une mise à jour existe.

**Publier une release :** incrémenter `VERSION` et `waystone_oracle/__init__.__version__`, puis pousser sur la branche `main` du dépôt configuré.

## Installation et lancement

### Windows

```powershell
# 1. Copier la configuration exemple (ou laisser l'app la créer au premier lancement)
Copy-Item config.example.json config.json

# 2. Lancer l'application (Python 3.11+ requis, aucune dépendance pip)
python -m waystone_oracle.main
# ou en démarrage réduit :
python -m waystone_oracle.main --minimized
```

**Compiler le lanceur Windows `.exe` (optionnel) :**

```powershell
C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe /target:winexe /platform:x64 /optimize+ /codepage:65001 /out:WaystoneOracle.exe /r:System.Windows.Forms.dll launcher\WaystoneOracleLauncher.cs
```

`WaystoneOracle.exe` retrouve le dossier de l'app, lance `pythonw.exe -m waystone_oracle.main` (ou Python de `~/.local/bin`) et transmet les arguments, dont `--minimized`. La case de démarrage automatique écrit la clé registre `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` (lanceur `.exe --minimized` si présent, sinon `pythonw -m … --minimized`).

### Linux / CachyOS (Arch)

Paquets nécessaires : **Tkinter** est fourni par le paquet `tk` sur Arch (pas de paquet `python-tkinter` séparé) ; `libx11` et `libxext` servent aux hotkeys/overlays X11, `xdg-utils` à l'ouverture de dossiers/liens.

```bash
sudo pacman -S --needed python tk libx11 libxext xdg-utils
```

Lancement :

```bash
python -m waystone_oracle.main            # ou python3
python -m waystone_oracle.main --minimized
./launcher/waystone-oracle.sh             # chmod +x launcher/waystone-oracle.sh si besoin
./launcher/waystone-oracle.sh --minimized
```

Le script `launcher/waystone-oracle.sh` résout `APP_DIR` depuis son propre emplacement, `cd` à la racine du projet, choisit `python3` sinon `python`, vérifie l'import de `tkinter` (message d'aide `pacman` sinon) et exécute `exec "$PY" -m waystone_oracle.main "$@"`.

- **Démarrage automatique** : la case de démarrage dans Paramètres écrit `waystone-oracle.desktop` dans `$XDG_CONFIG_HOME/autostart` (ou `~/.config/autostart`) avec `Exec=<python> -m waystone_oracle.main --minimized` et `Path=<dossier app>`.
- **Instance unique** : verrou `flock` POSIX dans `$XDG_RUNTIME_DIR/waystone-oracle.lock` (repli dossier temporaire `waystone-oracle-<uid>.lock`) ; mutex Windows côté Windows.
- **`Ctrl+C` global** : interrogation X11 `XQueryKeymap` via `libX11` (X11/XWayland). **Limite : Wayland natif** ne garantit pas la détection globale des raccourcis ; préférez une session X11 ou XWayland.
- **Overlays stash et inventaire** : sur Linux, la transparence/click-through utilise l'extension X11 **SHAPE** (`XShapeCombineRectangles` via `libX11`/`libXext`) : forme de dessin limitée aux éléments visibles et forme d'entrée vide pour laisser passer les clics. **X11/XWayland est recommandé** (transparence et click-through fiables) ; si `DISPLAY` ou les bibliothèques X11 manquent, l'overlay retombe sur une fenêtre Tk ordinaire sans click-through.
- **Ouverture de dossiers/liens** : `xdg-open` pour le dossier de l'extension Discord (repli `webbrowser`), `webbrowser` pour les liens web ; redémarrage après mise à jour via un helper détaché POSIX (`start_new_session`).
- **Limite honnête du survol d'inventaire** : la copie automatique `Ctrl+Alt+C` et la lecture du presse-papiers Win32 sont **Windows uniquement**. Sous Linux, le bouton « Survol inventaire » est désactivé avec le message « Survol inventaire automatique indisponible sous Linux (Windows uniquement) » ; le calibrateur et l'overlay d'inventaire restent disponibles.
- **État de validation** : compatible X11/XWayland ; les briques Linux (launcher, hotkeys X11, overlays SHAPE, autostart, instance unique) sont validées par tests unitaires et vérifications WSL (dont `bash -n` du lanceur), pas par un test sur une installation CachyOS réelle.

## Configuration (`config.json`)

`config.json` est créé depuis les valeurs par défaut au premier lancement ou copié depuis `config.example.json` ; les clés inconnues sont conservées et les valeurs invalides retombent sur les défauts.

> **Sécurité :** `config.json` peut contenir des identifiants de proxy et un token de bot Discord. Il est ignoré par git (`.gitignore`) et ne doit **jamais** être partagé. Le dossier `cache/` contient également des données locales (base SQLite, snapshots, logs API).

| Clé / bloc | Rôle (défauts) |
|---|---|
| `account_name`, `league`, `temp_tab_name`, `stash_tabs` | Compte PoE 2, ligue (`auto` = ligue softcore active), onglet public temporaire (`~price 1 mirror`), onglets configurés. |
| `divine_to_chaos_ratio`, `exalted_to_chaos_ratio` | Taux de secours (22,3 et 0,0556). |
| `auto_currency_rates`, `currency_rates_ttl_minutes`, `currency_rates_retry_minutes`, `display_currency` | Taux auto (true), TTL 30 min, backoff d'échec 7 min, devise d'affichage (`auto`). |
| `user_agent`, `metadata_cache_hours` | User-Agent HTTP et durée du cache métadonnées trade2 (24 h). |
| `clipboard_watcher_enabled`, `start_with_windows`, `background_anchor_warmer_enabled` | Écoute `Ctrl+C`, démarrage auto (Windows/Linux), veille cache en arrière-plan. |
| `anchor_ttl_minutes`, `listing_ttl_minutes` | TTL des planchers (60 min) et annonces (120 min). |
| `warmer_interval_seconds`, `warmer_refresh_fraction`, `warmer_max_anchors_per_pass`, `warmer_site_refresh_per_pass`, `warmer_site_max_age_hours`, `warmer_use_isp_only` | Réglages de la veille cache (intervalle 120 s, rafraîchissement à 50 % du TTL, 3 ancres / 2 sites max par passe, âge site max 12 h, proxys ISP uniquement — toujours appliqué). |
| `max_auto_searches_per_scan` | Budget de recherches live par scan/onglet (12). |
| `waystone_mod_count_filter` | Ajoute le filtre optionnel nombre de mods à la requête site (false). |
| `exact_search_min_chaos`, `sell_threshold_chaos`, `max_auto_live_per_scan` | Réglages historiques/compatibilité : seuil d'ancienne recherche exacte (10), seuil de vente/masquage overlay (0), ancienne limite live (3). Le budget live actuel est `max_auto_searches_per_scan`. |
| `live_check_fetch_ids`, `live_check_max_wait_seconds`, `live_check_allow_direct_fallback`, `comparables_fetch_ids` | Vérification live/Ctrl+C : 10 IDs fetch, attente max 2 s, secours `direct` autorisé (true) ; IDs fetch des recherches standard (10). |
| `inventory_live_initial_batch`, `inventory_live_followup_batch`, `inventory_live_followup_delay_seconds` | Affinage live de l'inventaire (Windows) : 12, 3, 60 s. |
| `guide_onboarding_completed`, `onboarding_completed` | Suivi de l'onboarding : `guide_onboarding_completed` (false) = guide de démarrage en 5 étapes déjà vu ; `onboarding_completed` (false) = assistant optionnel « IP externes » déjà vu. Deux clés distinctes : terminer le guide n'empêche pas l'enchaînement sur l'assistant IP externes s'il est requis. |
| `check_updates_on_startup`, `update_repo` | Vérification auto des mises à jour (true) et dépôt GitHub (`MarinWasAsleep/waystone-oracle`). |
| `stash_scan_min_tier`, `stash_scan_use_all_routes`, `stash_max_partition_searches` | Filtre serveur tier min (15, `0` désactive), scan stash sur toutes les routes y compris `direct` (true), plafond de recherches de partition (150). |
| `local_gold_max_lower_ratio`, `local_near_floor_max_chaos` | Garde-fous de confiance : rejet d'un GOLD local > 4× borne basse (4,0) et T15 bas mono-devise ≤ 2c non Fiable sans quote site récente (2,0). |
| `multi_ip_enabled`, `multi_ip_sticky`, `multi_ip_parallel`, `max_route_rotations_per_request`, `sticky_max_wait_seconds`, `fallback_max_wait_seconds`, `global_min_spacing_seconds`, `egress_routes` | Pool multi-IP : activation (false), sticky (true), parallèle (true), rotations max 2, tolérance sticky 1,5 s, attente fallback 10 s, pacing global 0,5 s, liste des routes (`egress_routes` : `id`, `proxy`, `priority`, `dedicated`, `rotate_on_429`). |
| `stash` | Calibration overlay stash : `grid_type` (`12x12` ou `24x24`), `x`, `y`, `width`, `height`. |
| `inventory_overlay` | Calibration zone inventaire : `x`, `y`, `width`, `height`, `cols` (12), `rows` (5). |
| `toast_position` | Position du toast `Ctrl+C` (`x`/`y`, `null` = position par défaut). |
| `thresholds` | Bloc de seuils : `max_res_brick_max` (-6), `tier_gray_max_chaos` (1), `tier_blue_max_chaos` (10), `tier_gold_min_chaos` (20), `min_distinct_sellers` (3), et les sous-blocs de stats `anchor_mono_stats`, `floor_stats`, `peak_stats`, `t16_high_stats` (seuils Eff/IIR/MRar/Pack/Drop utilisés pour le score, les ancres et les pics évidents). |
| `discord_watch_enabled`, `discord_watch_mode`, `discord_bridge_port`, `discord_channel_url` | Veille Discord : activation (false), mode `extension` ou `bot`, port du pont local (8766), salon cible. |
| `discord_bot_token`, `discord_min_maps_per_divine`, `discord_include_sold`, `discord_require_non_corrupted`, `discord_poll_interval_seconds` | Token du bot (mode `bot` uniquement), seuil maps/Divine (15), inclure les ventes (false), exiger non corrompu (false), intervalle de polling (15 s). |

Les blocs `thresholds`, `stash`, `inventory_overlay` et `egress_routes` sont fusionnés/normalisés au chargement ; voir `config.example.json` pour un exemple complet.

## Tests et vérifications

```bash
# Suite de tests unitaires (pytest via uv, ou pytest déjà installé)
uv run --with pytest python -m pytest -q
# ou
pytest -q

# Vérification de compilation Python
python -m compileall -q waystone_oracle

# Vérification syntaxique du lanceur Linux (exemple via WSL)
bash -n launcher/waystone-oracle.sh
```

Les tests couvrent le parseur, pricing/bornes/confiance, trade2, rate limiter multi-IP, scan stash et cache, snapshots, overlays, hotkeys Linux/Windows, UI, Discord et updater. L'application ne nécessite aucune installation `pip` pour fonctionner.
