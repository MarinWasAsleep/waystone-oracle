# WaystoneOracle (PoE 2 v1.0)

Assistant desktop léger (Windows, Python 3.11+ stdlib uniquement, zéro dépendance externe) dédié au **tri et pricing rapide des Waystones T15/T16 Corrupted** dans *Path of Exile 2 (v1.0 — Conquerors of Wraeclast)*.

> **100 % conforme aux ToS Grinding Gear Games :** lecture seule + overlay visuel click-through (`WS_EX_TRANSPARENT`). N'envoie jamais de clics, de touches ou d'actions au jeu et ne lit pas la mémoire du client.

## Fonctionnalités

- **Classification en 4 tranches** avec marge de sécurité vers le haut :
  - **Gris (`< 1c`)** : Tier ≤ 14 (0 appel API) ou prix < 1c
  - **Bleu (`1–10c`)** : `1c – 8c`
  - **Vert (`10–20c`)** : `> 8c – < 18c`
  - **Or (`20c+`)** : `≥ 18c`, prix en Divine, rareté réelle, ou gros pic de stats
- **Table locale SQLite (`market.db`) + Bornes Monotones `[L, U]`** :
  - Stocke les planchers de requêtes (`floor_quotes`) et les annonces Instant Buyout (`listings`).
  - Calcule localement en `< 1 ms` la borne basse `L` et la borne haute `U` (avec asymétrie stricte `clean` vs `brick` et élargissement selon l'âge des données).
  - **Scan en cascade plafonné** (max 6 `/search` auto par scan) : chaque requête live (`collapse: true`, exclusion de ses propres annonces) enrichit SQLite et recalcule tout l'onglet.
  - Badge **`?`** + bouton **« Vérifier cette map en live »** en 1 clic pour les maps encore ambiguës.
- **Mode 1 — Scan d'onglet public temporaire + Overlay `(x, y)`** :
  - Filtre automatiquement côté serveur lorsque l'onglet utilise un prix global (ex. `~price 1 mirror`).
  - Calibrateur interactif `12x12` ou `24x24` Quad Tab, bordures colorées, prix affiché sur les cases **Or**, badge rouge **`!`** si mod brick majeur.
- **Mode 2 — Écoute passive `Ctrl+C`** : toast discret sans voler le focus du jeu.
- **Rate Limiter persistant** : lit dynamiquement les headers `X-Rate-Limit-*` et `Retry-After`, protège les fenêtres courtes (75 %) et multi-heures (95 %) sans jamais faire de retry en boucle sur `429`.
- **Démarrage Windows optionnel (`--minimized`)** + préchauffage doux des 7 ancres de base (≤ 1 requête / 5 min si > 1 h).

## Démarrage rapide

```powershell
# 1. Copier la configuration exemple (ou laisser l'app la créer au premier lancement)
Copy-Item config.example.json config.json

# 2. Lancer l'application (Python 3.11+ requis, aucune dépendance pip nécessaire)
python -m waystone_oracle.main
```

### Compiler le lanceur Windows `.exe` (optionnel)

```powershell
C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe /target:winexe /platform:x64 /optimize+ /codepage:65001 /out:WaystoneOracle.exe /r:System.Windows.Forms.dll launcher\WaystoneOracleLauncher.cs
```

### Lancer les tests unitaires

```powershell
pytest tests/test_waystone_oracle.py -v
```
