# WaystoneOracle (PoE 2 v1.0)

Assistant desktop léger pour **trier et estimer rapidement les Waystones T15/T16 Corrupted** dans *Path of Exile 2 (v1.0 — Conquerors of Wraeclast)*. Fonctionne sous **Windows** et **Linux (CachyOS/Arch, X11/XWayland)** avec **Python 3.11+ et la bibliothèque standard uniquement** (Tkinter pour l'interface) : **aucune dépendance `pip`**.

> **Lecture seule :** l'outil lit l'API non documentée trade2 et presse-papiers/écran, affiche des overlays visuels click-through et ne clique jamais à votre place ; seul le scan d'inventaire par survol envoie Ctrl+Alt+C au jeu. Il ne lit pas la mémoire du client.
>
> **Une exception, à connaître :** le « Survol d'inventaire » (Windows, désactivé tant que vous ne l'activez pas) envoie au jeu le raccourci de copie `Ctrl+Alt+C` quand la souris survole une case. C'est une touche injectée par un programme : GGG peut la considérer comme une automatisation. Ne l'activez que si vous acceptez ce risque.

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
- **Assistant de démarrage interactif** : 5 étapes au premier lancement (hors `--minimized`), configure réellement compte, onglet, connexion et overlay, rouvrable via Paramètres → Maintenance → « Revoir le guide ».

## Assistant de démarrage interactif (premier lancement)

Au premier lancement (hors mode `--minimized`), tant que `setup_wizard_completed` vaut `false`, l'application ouvre un assistant interactif en **5 étapes** (fenêtre dimensionnée à l'écran, corps défilant). Il applique réellement la configuration saisie (ce n'est pas un simple guide consultatif) :

1. **Bienvenue** : tri/pricing des Waystones T15/T16 Corrupted avant l'Ange (Merchant's Tab), aucun suivi de ventes, lecture seule, notions de palier, fourchette et niveau de confiance.
2. **Compte & onglet** : saisie du compte PoE 2 et de l'onglet cible (prérempli avec le premier onglet configuré, sinon `temp_tab_name`, sinon `~price 1 mirror`). Le bouton **« Détecter mes onglets »** interroge l'API et remplit une liste déroulante des onglets publics détectés ; la validation (compte et onglet requis) et les erreurs s'affichent inline.
3. **Connexion** : **mode direct** simple par défaut, ou ajout optionnel d'IP externes HTTP/HTTPS (une par ligne, formats de proxy habituels). Si des IP externes sont déjà configurées, elles sont conservées et affichées (aucune suppression forcée). Les erreurs de format sont affichées inline.
4. **Overlay** : choix de la grille `12x12` ou `24x24`, avec la case **« Ouvrir le calibrateur d'overlay à la fin (recommandé) »** cochée par défaut.
5. **Récapitulatif** : résumé du compte, de l'onglet cible, de la connexion et de l'overlay. Le bouton **« Terminer »** valide puis applique la configuration : `account_name`, `temp_tab_name`, `stash_tabs` (ajout de l'onglet cible sans doublon), `stash.grid_type`, `egress_routes` et `multi_ip_enabled` (via le pool de routes). La configuration est sauvegardée, l'interface mise à jour (champs, onglet actif, boutons, overlay), un toast de confirmation s'affiche et le calibrateur d'overlay s'ouvre si demandé.

**Navigation :** boutons **« Précédent »** (désactivé à l'étape 1), **« Suivant »** puis **« Terminer »** à la dernière étape ; **« Passer »**, `Échap` ou la fermeture de la fenêtre (`X`) équivaut à passer (marque l'assistant terminé sans configurer). Les validations et erreurs sont affichées inline dans l'assistant, sans popups. Si l'application des routes échoue lors de « Terminer », un **rollback** restaure l'ancienne configuration (compte, onglet, grille, overlay, routes) et l'erreur reste affichée inline.

**Mémorisation et réouverture :**

- Nouvelle clé `setup_wizard_completed` (booléen, défaut `false`) : l'assistant est proposé tant qu'elle est `false`.
- À la fin complète : `setup_wizard_completed = true`, `guide_onboarding_completed = true` (compatibilité) et `onboarding_completed = true`.
- En cas de passage (`Passer`, `Échap`, `X`) : `setup_wizard_completed = true` et `guide_onboarding_completed = true` sont enregistrés sans appliquer de configuration ; `onboarding_completed` n'est pas modifié.
- L'ancien assistant « IP externes » n'est plus déclenché automatiquement ; la gestion des IP externes reste accessible via le bouton **« ＋ IP externes »** et son gestionnaire.
- L'assistant peut être rouvert à tout moment via **Paramètres → Maintenance → « Revoir le guide »** (méthode `_settings_open_setup`, alias `_settings_open_guide`), prérempli avec la configuration actuelle : compte, onglet, grille et routes existantes.

## Interface responsive

- **Fenêtre principale** : dimensionnée selon l'écran (taille désirée bornée à la zone utile avec marges, minimums adaptés), centrée ; pas besoin d'être en plein écran.
- **Barres et contrôles fluides** : barres d'outils, options, filtres, totaux, actions groupées et pieds de dialogue s'appuient sur `FlowFrame` : les contrôles passent automatiquement à la ligne selon la largeur disponible et restent visibles.
- **Textes longs** : la bannière d'analyse et la barre de statut recalculent leur retour à la ligne (`wraplength`) à la largeur de la fenêtre.
- **Panneau droit défilant** : le détail de la Waystone, les comparables et l'historique « Derniers Ctrl+C » sont dans un canevas avec défilement vertical.
- **Tableaux** : le tableau principal (gauche) et les tables de comparables/historique (droite), comme la liste d'inventaire, disposent de barres de défilement verticales et horizontales ; les colonnes s'adaptent (extension et largeur minimale).
- **Fenêtres secondaires** : Paramètres, assistant IP externes, diagnostics, liste d'inventaire et calibrateurs s'ouvrent avec des tailles bornées à l'écran. Les formulaires et listes longues ont un corps défilant (ou une zone de texte/tableau défilante) et un pied de page toujours visible ; les calibrateurs restent bornés aux dimensions de l'écran.

## Fin d'analyse évidente

- **Bandeau persistant vert** : à la fin d'une analyse, la bannière affiche `✅ ANALYSE TERMINÉE — N Waystone(s) · onglet « … » · il y a … · X peu fiable(s)`, ou `✅ ANALYSE TERMINÉE — aucun Waystone · onglet « … » · il y a …` s'il n'y a aucun Waystone. Elle reste affichée après la fin de l'analyse (fond vert).
- **Titre de fenêtre** : préfixé `✅` (`✅ Analyse terminée — …` ; pour « Tout analyser », variantes avec erreurs ou annulation), puis restauré à l'état normal quand l'état de complétion est effacé.
- **Statut explicite** : la barre de statut indique `✅ Analyse terminée : …` pour un onglet, et pour « Tout analyser » le bilan `N/M onglet(s) analysé(s)` avec le nombre d'erreurs éventuelles ou « Analyse annulée ».
- **Toast non modal** : un toast topmost sans vol de focus (6 s) confirme la fin ; il est **vert** en cas de succès et **ambre** en cas d'erreurs ou d'annulation pour « Tout analyser ».
- **« Tout analyser »** : le bouton devient **« Annuler »** pendant l'analyse séquentielle ; le bilan final précise `N/M onglet(s) analysé(s)`, les erreurs et l'annulation éventuelle.
- **Vérification live ciblée** : « Vérifier ce waystone en live » met à jour l'estimation et affiche « Vérifié en live : … » ; elle ne déclenche pas à tort l'état « Analyse terminée » (ni bandeau, ni titre, ni toast de fin d'analyse).
- **Effacement de l'état** : changer d'onglet, restaurer un snapshot ou lancer une nouvelle analyse efface l'état de complétion (bandeau, titre et toast de fin ne restent pas affichés indûment).

## Performances et lag

- **Polling Tk allégé** : file d'événements UI drainée toutes les **200 ms** (`UI_QUEUE_POLL_MS`) ; presse-papiers toutes les **200 ms** (`CLIPBOARD_POLL_INTERVAL_MS`), avec lecture `clipboard_get()` uniquement quand le numéro de séquence Windows change (ou au premier passage), et lecture classique de secours quand `seq = 0` (Linux) ; actions des raccourcis globaux toutes les **200 ms** (`HOTKEY_ACTION_POLL_MS`).
- **Statut des routes et bannière sans écritures inutiles** : le statut des routes est rafraîchi toutes les **1 s**, mais les widgets Tk ne sont reconfigurés que si le texte ou la couleur change (cache par route, santé et diagnostic). La bannière d'analyse suit le même principe : texte et style ne sont réécrits qu'en cas de changement.
- **Fallback clavier Windows sans hook** : si le hook `WH_KEYBOARD_LL` ne peut pas être installé, la boucle `GetAsyncKeyState` vérifie d'abord Ctrl et ne teste les lettres A–Z que si Ctrl est enfoncé, avec un intervalle par défaut de **25 ms** (`fallback_poll_interval = 0.025`). Au repos, cela représente environ 4 appels modificateurs au lieu de ~30 (balayage systématique des lettres évité).
- **Veille cache ISP suspendue en jeu** : la veille garde son intervalle `warmer_interval_seconds` (**120 s** par défaut), mais elle est automatiquement mise en pause quand Path of Exile est au premier plan (`is_game_foreground`) : aucun tick de veille ne lance de requête réseau de fond pendant le jeu. Les scans, `Ctrl+C` et mises à jour manuels restent inchangés. Elle peut être désactivée via la case Paramètres « Veille cache ISP en arrière-plan (ancres + sites) » / `background_anchor_warmer_enabled` (nom exact dans `config.example.json`).
- **Overlay multi-écrans** : le suivi du moniteur est vérifié toutes les **3000 ms** (`MONITOR_POLL_MS`), uniquement quand l'overlay stash est visible. Sous Windows, l'énumération des fenêtres filtre d'abord par titre : seules les fenêtres dont le titre contient « Path of Exile » ou la fenêtre au premier plan sont inspectées (rectangle, PID, processus) ; les autres fenêtres et celles de WaystoneOracle sont ignorées avant `GetWindowRect`/`OpenProcess`. Les API Win32 (`ctypes`, signatures `argtypes`/`restype`) sont mises en cache et réutilisées entre les polls.
- **Diagnostic en cas de lag** : tester successivement l'application fermée, l'overlay masqué vs affiché, puis la veille cache désactivée pour isoler la cause. Le trafic de fond de l'application est très faible (quelques requêtes d'entretien toutes les 2 min, désormais suspendues en jeu), mais il peut coïncider avec des micro-pics sur une connexion fragile ; l'application n'est pas garantie sans aucun impact. Si le lag persiste application fermée, regarder côté connexion/FAI/serveur de jeu.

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

### Modèle de proximité (1.5.0)

Dès que la base locale contient au moins **400 annonces** comparables (`model_min_listings`) de moins de **72 h** (`model_max_age_hours`), le prix vient des **8 vendeurs aux stats les plus proches**, qu'ils soient un peu meilleurs ou un peu moins bons (médiane pondérée par la distance, un vote par vendeur). La fourchette et la confiance découlent de l'écart à ces voisins et de leur désaccord. En dessous de ce volume, ou sans voisin proche, l'ancienne logique décrite ci-dessous s'applique. Une vérification en ligne prime toujours sur ce modèle (dès 3 vendeurs, pendant 60 minutes). Une estimation locale de 5c ou plus est marquée « à vérifier ». `comparables_model_enabled: false` désactive le modèle.

Mesure sur 2 519 annonces, **chaque recherche cachée en entier** (les prix **demandés**, pas des ventes ; les chiffres publiés en 1.5.0 étaient trop optimistes) :

| | Sans modèle | Avec modèle |
|---|---|---|
| Erreur médiane | ×2,25 | ×1,30 |
| Prix à ±25 % | 26 % | 49 % |
| Bon palier de couleur | 66 % | 87 % |
| « Fiable » à ±25 % | 49 % | 72 % |

Ces chiffres valent pour les données d'un instant donné (T15/T16 corrompues) ; pour les vôtres : `python -m waystone_oracle.backtest`.

### Modèle local et bornes monotones

- SQLite (`cache/market.db`, tables `floor_quotes`, `listings`, `price_calibration`) stocke les planchers de requêtes et les annonces Instant Buyout.
- **Borne basse `L`** : meilleur prix à afficher sous la majorité (voir « Prix conseillé ») des requêtes `securable` en chaos satisfaites par l'item (`q ≤ item`).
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

### Overlay multi-écrans (stash et calibrateur)

- **Détection du moniteur du jeu** : l'overlay stash et le calibrateur recherchent le moniteur affichant la fenêtre *Path of Exile 2*. Sous Windows via Win32 (`EnumDisplayMonitors`/`GetMonitorInfoW` et `EnumWindows`, fenêtre du jeu au premier plan prioritaire, sinon plus grande intersection) ; sous Linux en best-effort via `xrandr`/X11.
- **Translation et bornage** : la géométrie calibrée est translatée relativement au moniteur du jeu (selon le moniteur d'origine déduit de la calibration) puis bornée dans ses limites, y compris lorsque le moniteur a une origine négative (écran placé à gauche ou au-dessus du principal).
- **Suivi périodique** : pendant que l'overlay stash est visible, le moniteur cible est revérifié environ toutes les **3 s** (3000 ms, `MONITOR_POLL_MS`) pour suivre un déplacement de la fenêtre du jeu ou un changement d'écran ; l'overlay reste aligné et le suivi s'arrête au masquage/destruction.
- **Repli** : si le jeu ou le moniteur cible n'est pas détecté, les coordonnées d'origine sont utilisées.
- **Calibration en coordonnées écran absolues** : le calibrateur enregistre toujours la position écran absolue de la grille ; le payload sauvegardé reste inchangé (`grid_type`, `x`, `y`, `width`, `height`).
- **Transparence Linux/X11** : sous X11/XWayland, le masque SHAPE est appliqué au **wrapper Tk toplevel** (fenêtre réellement mappée, enfant direct de la racine X11) **et** à la fenêtre interne retournée par `winfo_id()`. Le wrapper est résolu par `XQueryTree` en remontant les parents (`XFree` libère les listes d'enfants, repli sur `window_id` si indisponible/échec, via `window_targets()`). `XShapeCombineRectangles` (lié à `libXext`) applique la forme de dessin aux éléments visibles et une forme d'entrée vide pour le click-through, avec `XFlush`/`XSync` ; `apply_click_through` utilise les mêmes cibles. L'opération est réappliquée après `deiconify`/redraw dans `show()` (overlays stash et inventaire). Si le backend SHAPE est indisponible ou échoue, les overlays click-through retombent sur `-alpha 0.35` (jamais le toast ni le calibrateur), ce qui évite le fond noir opaque sous Linux/X11/XWayland.
- **Limites honnêtes** : Wayland natif et configurations multi-écrans Linux ne sont pas garantis ; **X11/XWayland est recommandé**. Sous Linux, la détection des moniteurs est best-effort et le repli sur les coordonnées d'origine s'applique si la fenêtre du jeu n'est pas identifiable.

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
- **Proxies** : HTTP/HTTPS uniquement (`urllib` stdlib ne gère pas SOCKS). Formats acceptés : `http://user:pass@host:port`, `https://…`, `user:pass@host:port`, `host:port:user:pass`, `host:port`, `host:port@user:pass`, IPv6 `[addr]:port` ; `host:port` sans schéma est préfixé en `http://`. Une ligne texte simple crée `route-1`, `route-2`, … Le gestionnaire « ＋ IP externes » (et l'étape Connexion de l'assistant de démarrage pour l'ajout optionnel) parse, masque les mots de passe et reconstruit le pool à chaud. Les identifiants sont stockés en clair dans `config.json`.
- **Priorité (`priority`, plus petit = préféré)** : seules les routes de la meilleure priorité sont utilisées tant que leur attente reste ≤ `fallback_max_wait_seconds` (défaut 10 s) ; les priorités inférieures (ex. `direct` avec `priority: 10`) servent de secours. Les routes parallèles n'utilisent pas `direct` tant qu'une route préférée répond ; le préchauffage de cache n'utilise jamais `direct`.
- **Sticky (`multi_ip_sticky: true`)** : le `/search` et son `/fetch` restent sur la même route ; la route épinglée n'est abandonnée que si son attente dépasse celle d'une autre route de plus de `sticky_max_wait_seconds` (défaut 1,5 s). `false` laisse chaque requête choisir la route la moins chargée.
- **Parallélisme (`multi_ip_parallel: true`, défaut)** : les vagues de requêtes de prix et les lots `/fetch` du scan stash partent en parallèle, une requête par route préférée, sans consommer plus de recherches.
- **Rotation de session sticky (`rotate_on_429`)** : si le `proxy` contient `{session}` (ex. `user-session-{session}`), une erreur 429/403/503/réseau/non-JSON/407/502/504 crée une nouvelle session (souvent une nouvelle IP sur un gateway rotatif), limitée à `max_route_rotations_per_request` (défaut 2) par requête. **L'état du limiteur et un cooldown 429 actif sont conservés** (l'IP réelle n'est pas vérifiable) ; la route reste bloquée jusqu'à expiration du `Retry-After`.
- **Préchauffage de cache en arrière-plan** (`background_anchor_warmer_enabled`, intervalle `warmer_interval_seconds` 120 s) : rafraîchit les ancres de base périmées et les buckets site en cache, au maximum un job search+fetch par route ISP utilisable et par passe (`warmer_max_anchors_per_pass`, `warmer_site_refresh_per_pass`, `warmer_site_max_age_hours`, `warmer_refresh_fraction`). Le préchauffage est **strictement réservé aux proxies ISP** (jamais `direct`), ne dort pas sur une route bloquée, et est automatiquement suspendu quand Path of Exile est au premier plan (`is_game_foreground`). Il peut être désactivé dans Paramètres via la case « Veille cache ISP en arrière-plan (ancres + sites) » (`background_anchor_warmer_enabled`).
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

## Nouveautés 1.4.0

- **Limiteur de débit corrigé** : chaque requête n'est plus comptée deux fois et un ancien compteur élevé ne bloque plus les requêtes suivantes.
- **Prix** : la « vente rapide » ne dépasse plus le prix marché ; un plancher prouvé « ≥ 1c » n'est plus classé Gris ; le dernier taux de change réel prime sur le taux manuel ; après un refus 401/403, l'endpoint exchange n'est retenté que 6 h plus tard.
- **Stash** : les positions en cache expirent après 10 minutes (`stash_cache_ttl_minutes`) ; un scan incomplet est signalé.
- **Interface** : « Copier la note de prix » (bouton, clic droit, `Ctrl+Maj+C`), tri des prix décroissant au premier clic, double-clic pour ouvrir trade2, `Entrée` pour vérifier en live.
- **Fiabilité** : résultats d'une vérification live rattachés au bon onglet, survol d'inventaire, lecture de `config.json`, écrans à gauche ou au-dessus de l'écran principal, objets « Twice Corrupted », veille Discord.
- **Extension Discord** : passée en 1.1.0, à recharger à la main dans le navigateur.
- **Linux** : la mise à jour depuis 1.3.1 peut retirer le droit d'exécution du lanceur ; relancer `chmod +x launcher/waystone-oracle.sh`.

## Prix conseillé : juste sous la majorité (1.7.0)

La vérification en ligne cherche les Waystones aux stats **au moins égales** aux vôtres, en achat instantané, et garde une annonce par vendeur.

- Un prix compte quand **assez de vendeurs le tiennent** : au moins 3, et 40 % des annonces, à moins de 20 % d'écart. Les quelques annonces bradées sous ce groupe sont ignorées.
- Si les prix sont trop étalés pour former un groupe, les annonces à moins de 80 % du prix médian sont ignorées.
- La colonne **« À afficher »** (copiée dans la note) se place juste sous ce groupe : 2 % (1c minimum) à partir de 5c, 0,5c entre 2c et 5c. **« Prix »** est le prix typique du groupe.

Sans vérification en ligne, le prix reste une estimation locale, souvent très loin du marché pour les objets chers : **vérifiez avant de vendre**.

## Taux Divine et Exalted (1.7.1)

Les taux viennent du flux public officiel de GGG des échanges de monnaie **réellement conclus** (`web.poecdn.com/api/currency-exchange/poe2`), sans compte. L'application le vérifie **toutes les 30 minutes** (`currency_rates_ttl_minutes`) ; GGG le publie **une fois par heure**, avec l'heure précédente. Les annonces déjà enregistrées en Divine ou Exalted sont reconverties au nouveau taux.

## Sélection, vérification lente et nouveautés (1.8.0)

- **Ctrl+clic** ou **glisser** sur la liste pour choisir plusieurs Waystones ; « Vérifier en ligne (N) » ne contrôle qu'elles.
- **« Vérifier lentement les incertains »** : une recherche toutes les 20 s environ (`slow_verify_delay_seconds`), les plus chères d'abord ; pause de 10 min si le site limite les requêtes.
- **« Notes à la chaîne »** : après chaque Ctrl+V, la note suivante est copiée et sa case est entourée sur l'overlay.
- Un prix vérifié en ligne reste valable **6 heures** (`live_quote_valid_hours`).
- **Quoi de neuf** : un panneau s'affiche une fois après chaque mise à jour (`waystone_oracle/whats_new.py`).

## Interface 1.6.0

- **Barre principale allégée** : onglet, Analyser, Tout analyser, overlay, Paramètres et **? Aide**. Les outils d'inventaire et les IP externes sont sous « Inventaire et outils ▾ ».
- **Premier lancement** : la liste vide indique les étapes, une légende explique `?`, `≈`, `≥` et `c`, et « ? Aide » détaille les prix, la confiance et les raccourcis.
- **Fin d'analyse honnête** : le bandeau dit combien de Waystones ont été vérifiées en ligne, combien viennent des annonces déjà collectées et pourquoi la vérification s'est arrêtée.
- **« Vérifier les incertains »** : vérifie le lot suivant de l'onglet affiché.

## Taux de change et devise d'affichage

- Au démarrage puis toutes les 30 minutes (`currency_rates_ttl_minutes`), l'app lit le flux officiel des échanges conclus (voir « Taux Divine et Exalted »). Taux = Chaos échangés / Divines (ou Exalted) échangées. L'exchange `trade2` ne sert que de secours si le flux est muet.
- Les taux courants sont affichés dans la barre « Taux (live) : 1 divine ≈ … · 1 exalted ≈ … » et persistés dans `cache/currency_rates.json` (réutilisé hors-ligne). Chaque jambe (Divine/Exalted) a sa propre fraîcheur et un backoff en cas d'échec (`currency_rates_retry_minutes`, défaut 7 min).
- En cas d'échec réseau : le dernier taux réel reste utilisé jusqu'à 7 jours, puis les ratios de secours `divine_to_chaos_ratio` et `exalted_to_chaos_ratio` de `config.json`. `auto_currency_rates: false` désactive l'appel réseau.
- `display_currency` : `auto` (devise native de l'estimation), `chaos`, `divine` ou `exalted`. Le sélecteur « Affichage prix : » enregistre immédiatement le choix ; tableau, détail, overlay, toast et liste d'inventaire sont convertis avec les taux courants. Les calculs internes et bornes restent en chaos.

## Mise à jour GitHub

- Version locale : fichier `VERSION` à la racine et `waystone_oracle/__init__.__version__` (actuellement **1.8.0**). Les deux doivent être incrémentés ensemble.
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
- **Overlays stash et inventaire** : sur Linux/X11, la transparence/click-through utilise l'extension **SHAPE** (`XShapeCombineRectangles` via `libX11`/`libXext`) appliquée au **wrapper Tk toplevel et à la fenêtre interne** : `window_targets()` résout le wrapper réellement mappé avec `XQueryTree` (remontée des parents, `XFree`, repli sur `window_id`), puis applique la forme de dessin limitée aux éléments visibles et la forme d'entrée vide pour laisser passer les clics, avec `XFlush`/`XSync`. Le click-through et le shape sont réappliqués après `deiconify`/redraw dans `show()`, ce qui élimine le fond noir opaque du wrapper. Si le backend SHAPE est indisponible ou échoue, seuls les overlays click-through retombent sur `-alpha 0.35` (pas le toast ni le calibrateur). **X11/XWayland est recommandé** (transparence et click-through fiables) ; sous Wayland natif ces mécanismes ne sont pas garantis. La détection multi-écrans (xrandr) est best-effort : Wayland natif et multi-écrans Linux ne sont pas garantis, et les coordonnées d'origine servent de repli si le jeu n'est pas détecté.
- **Ouverture de dossiers/liens** : `xdg-open` pour le dossier de l'extension Discord (repli `webbrowser`), `webbrowser` pour les liens web ; redémarrage après mise à jour via un helper détaché POSIX (`start_new_session`).
- **Limite honnête du survol d'inventaire** : la copie automatique `Ctrl+Alt+C` et la lecture du presse-papiers Win32 sont **Windows uniquement**. Sous Linux, le bouton « Survol inventaire » est désactivé avec le message « Survol inventaire automatique indisponible sous Linux (Windows uniquement) » ; le calibrateur et l'overlay d'inventaire restent disponibles.
- **État de validation** : compatible X11/XWayland ; les briques Linux (launcher, hotkeys X11, overlays SHAPE, autostart, instance unique) sont validées par tests unitaires et vérifications WSL (dont `bash -n` du lanceur). La transparence Linux fait l'objet de `tests/test_linux_transparency.py` et d'une validation X11 réelle dans WSL (wrapper toplevel résolu via `XQueryTree`, bounding rects exacts, input shape vide), pas d'un test sur une installation CachyOS réelle.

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
| `warmer_interval_seconds`, `warmer_refresh_fraction`, `warmer_max_anchors_per_pass`, `warmer_site_refresh_per_pass`, `warmer_site_max_age_hours`, `warmer_use_isp_only` | Réglages de la veille cache (intervalle 120 s, rafraîchissement à 50 % du TTL, 3 ancres / 2 sites max par passe, âge site max 12 h, proxys ISP uniquement — toujours appliqué) ; la veille est suspendue automatiquement quand Path of Exile est au premier plan. |
| `max_auto_searches_per_scan` | Budget de recherches live par scan/onglet (12). |
| `waystone_mod_count_filter` | Ajoute le filtre optionnel nombre de mods à la requête site (false). |
| `exact_search_min_chaos`, `sell_threshold_chaos`, `max_auto_live_per_scan` | Réglages historiques/compatibilité : seuil d'ancienne recherche exacte (10), seuil de vente/masquage overlay (0), ancienne limite live (3). Le budget live actuel est `max_auto_searches_per_scan`. |
| `live_check_fetch_ids`, `live_check_max_wait_seconds`, `live_check_allow_direct_fallback`, `comparables_fetch_ids` | Vérification live/Ctrl+C : 10 IDs fetch, attente max 2 s, secours `direct` autorisé (true) ; IDs fetch des recherches standard (10). |
| `inventory_live_initial_batch`, `inventory_live_followup_batch`, `inventory_live_followup_delay_seconds` | Affinage live de l'inventaire (Windows) : 12, 3, 60 s. |
| `setup_wizard_completed`, `guide_onboarding_completed`, `onboarding_completed` | Suivi de l'onboarding (tous `false` par défaut) : `setup_wizard_completed` = assistant de démarrage interactif en 5 étapes déjà vu/terminé (seuil d'ouverture automatique) ; `guide_onboarding_completed` = clé de compatibilité passée à `true` en même temps que `setup_wizard_completed` (fin ou passage de l'assistant) ; `onboarding_completed` = ancien assistant « IP externes » déjà vu, passé à `true` uniquement à la fin complète de l'assistant (l'ancien assistant n'est plus déclenché automatiquement, la gestion des IP externes reste via « ＋ IP externes »). |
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
