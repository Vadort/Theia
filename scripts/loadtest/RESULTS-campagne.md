# Campagne de performance — rupture, pic, endurance (2026-12-09)

Campagne exécutée **uniquement sur la pile jetable locale** `mamload` (`scripts/loadtest/run.sh`), jamais sur le
serveur en service. Les sections **Mesures** ne contiennent que des valeurs relevées ; **Analyse** et
**Recommandations** sont signalées comme telles.

## Environnement et limites de la mesure

| | |
|---|---|
| Poste | Intel i7-9700F 8 cœurs, 31 Go, NVMe ; générateur de charge et pile testée **sur la même machine** |
| Pile testée | code du dépôt, configuration par défaut de `docker-compose.yml` : API **2 processus** (`API_WORKERS`), `API_MEMORY=1g`, pool PostgreSQL 5 + 10 par processus, transcodage CPU |
| Générateur | `scripts/loadtest/loadtest.py` (Python, connexions persistantes, temps de réflexion 1 à 3 s) ; CPU mesuré à chaque palier : **14 % au plus**, il n'est jamais le facteur limitant |
| Scénario utilisateur | identique au test de charge du 2026-12-02 (`RESULTS.md`) : liste, recherche, filtres, fiche, lecture (jeton, vignette, 1er Mo du proxy), dossiers, jobs, ingest ; 20 médias déposés pendant le test (indexation, vignette, proxy FFmpeg réels) |

Le serveur de production (6 vCPU, 9,6 Go) n'a pas été testé : les **valeurs absolues** ne s'y transposent pas
directement ; les **mécanismes** (saturation, interblocage, correctifs) sont indépendants de la machine.

## Profils et arrêt d'urgence

`run.sh --profile load|stress|spike|soak` (voir l'en-tête de `loadtest.py`). Arrêts automatiques :

- **point de rupture** (profil `stress`) : p95 > `--abort-p95-ms` (2 000) ou 5xx/délais > `--abort-error-pct` (5 %)
  sur deux fenêtres de 20 s consécutives, **ou blocage** (presque plus de réponses alors que des utilisateurs attendent) ;
- **urgence** : `/health` sans réponse correcte `--health-fails` (5) fois de suite ; mémoire du poste < 3 Gio ;
  espace disque sous la limite fixée au départ ;
- **manuel** : Ctrl+C ou `touch <dossier de travail>/STOP` (affiché au démarrage).

Dans tous les cas, la pile, ses volumes et ses fichiers sont supprimés, et ce nettoyage est vérifié.

## Mesures — test de rupture (paliers de +50 utilisateurs par minute)

### Avant correctif (code `3e14425`)

| Utilisateurs | Req/s | p50 (ms) | p95 (ms) | p99 (ms) | Erreurs | CPU API (moy. / max) | Mémoire API (max) |
|---:|---:|---:|---:|---:|---:|---:|---:|
| 200 | 121,0 | 12,3 | 38,4 | 89,3 | 0,07 % | 94 / 117 % | 670 Mio |
| 300 | 180,1 | 18,9 | 105,8 | 225,1 | 0,06 % | 157 / 181 % | 865 Mio |
| 400 | **230,0** | 74,5 | 300,0 | 436,6 | 0,04 % | 198 / 252 % | 1 024 Mio |
| 450 | 156,7 | 119,8 | 545,9 | **60 059,7** | 2,08 % | 139 / 239 % | 1 024 Mio |

À 450 utilisateurs : **effondrement brutal**. Requêtes bloquées 30 puis 60 s, 151 erreurs
`QueuePool limit of size 5 overflow 10 reached` en 500, `/health` sans réponse → **arrêt d'urgence**.

Même test avec `API_WORKERS=4`, `API_MEMORY=2g` : **pas mieux**, effondrement entre 350 et 400 utilisateurs
(191 req/s au plus, 97 erreurs de pool).

### Après correctif

| Utilisateurs | Req/s | p50 (ms) | p95 (ms) | p99 (ms) | Erreurs | CPU API (moy. / max) | Mémoire API (max) |
|---:|---:|---:|---:|---:|---:|---:|---:|
| 200 | 120,7 | 12,6 | 42,5 | 94,0 | 0,11 % | 89 / 103 % | 565 Mio |
| 300 | 179,9 | 20,0 | 115,0 | 271,5 | 0,06 % | 143 / 163 % | 725 Mio |
| 400 | 228,7 | 84,4 | 335,9 | 555,0 | 0,03 % | 209 / 240 % | 974 Mio |
| 450 | **240,9** | 200,9 | 518,9 | 676,0 | 0,02 % | 216 / 239 % | 1 020 Mio |
| 500 | 241,0 | 418,7 | 873,1 | 1 070,3 | 0,04 % | 219 / 259 % | 1 024 Mio |
| 600 | 219,1 | 1 084,6 | 1 713,8 | 1 924,5 | 0,00 % | 214 / 236 % | 1 022 Mio |
| 700 | 168,6 | 2 147,6 | 2 593,5 | 2 808,5 | 0,03 % | 149 / 209 % | 1 022 Mio |

Arrêt au **point de rupture défini** (p95 > 2 s) à ~700 utilisateurs, **sans erreur 5xx ni délai dépassé** ;
`/health` p95 ≤ 116 ms jusqu'au bout ; PostgreSQL ≤ 75 % d'un cœur, 39 connexions, ≤ 4 requêtes actives.
Médias déposés pendant le test : 18/18 traités, délai dépôt → proxy p50 12 s, max 18 s.

| | Avant | Après |
|---|---|---|
| Débit maximal | 230 req/s (400 utilisateurs) | **241 req/s** (450-500 utilisateurs) |
| Au-delà de la capacité | effondrement : 60 s, 500, `/health` muet | **dégradation progressive** : latence qui monte, 0 erreur |
| p95 < 500 ms jusqu'à | 400 utilisateurs | 400 utilisateurs (≈ 450) |
| p95 < 2 s jusqu'à | 400 utilisateurs (puis chute) | **650 utilisateurs** |

## Mesures — pic (50 → 600 utilisateurs d'un coup pendant 90 s, 10 dépôts simultanés)

| Phase | Utilisateurs | Req/s | p50 | p95 | p99 | Max | 5xx | Délais | /health p95 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| base | 50 | 29,7 | 12 ms | 27 ms | 322 ms | 538 ms | 0 | 0 | 2 ms |
| pic | 600 | 181 | 1,3 s | 3,9 s | 4,3 s | 5,4 s | 0 | 0 | 61 ms |
| récupération | 50 | 30,9 | 11 ms | 21 ms | 510 ms | 1,6 s | 0 | 0 | 2 ms |

- Les ~30 premières secondes du pic (550 connexions dans la même seconde) : p95 ≈ 4–4,5 s, ~110 req/s ; ensuite
  ≈ 220 req/s à p95 ≈ 1,5 s. Erreurs : 0,16 %, uniquement des 404 attendus du scénario ; aucun 503, aucun 5xx.
- Récupération : p95 revenu à ~19 ms dans les 10 s qui suivent la fin du pic.
- Dépôts : 20/20 acceptés. Les 10 envois simultanés pendant le pic ont pris ~4,3 s (≈ 100 ms au calme) ; proxys
  prêts ~40 s après. Délai dépôt → proxy : p50 17 s, max 45 s.

## Mesures — endurance (400 utilisateurs pendant 30 min, 2 ingests SRT, 30 dépôts)

| Tranche | Req/s | p95 (médiane des fenêtres) | Erreurs |
|---|---:|---:|---:|
| 2–6 min | 222 | 418 ms | 46 (montée) |
| 7–11 min | 211 | 632 ms | 18 |
| 12–16 min | 190 | 842 ms | 7 |
| 17–21 min | 194 | 755 ms | 3 |
| 22–26 min | 189 | 801 ms | 3 |
| 27–31 min | 177 | 1 008 ms | 0 |

Ensemble du palier : 197 req/s, p50 358 ms, p95 964 ms, p99 1,3 s ; 0 5xx, 0 délai, 0,02 % d'erreurs (404) ;
/health toujours 200 (p95 44 ms) ; aucun redémarrage, aucun arrêt d'urgence. 30/30 dépôts, proxys en 13–16 s.

- **Mémoire de l'API : pas de fuite.** Les deux processus montent à ~480 et ~565 Mio dans les 4 premières minutes,
  puis restent plats jusqu'à la fin (± 5 Mio sur 40 min). Le conteneur reste à ~1 000 Mio sur 1 024 : sans marge.
  PostgreSQL, Redis, indexer, transcoder : stables. Elasticsearch et MinIO montent puis se stabilisent (cache).
- **Débit en baisse sur 30 min (−20 %), expliquée par une seconde endurance instrumentée** (mêmes conditions, palier
  de 25 min, relevés machine toutes les 10 s, redémarrage à chaud des processus de l'API à la 22ᵉ minute) :
  - **pas la machine** : fréquence CPU constante (4,5 GHz), 61–66 °C, calcul de référence stable (~170 ms) ;
  - **pas l'état interne de l'API** : après le redémarrage (mémoire des processus revenue de ~500 à ~200 Mio), le
    débit ne remonte pas (191 req/s avant, 191–197 après) ;
  - **le catalogue de test grossit pendant le test** : les 30 dépôts sont étalés de 0 à 22 min, donc les réponses
    de liste, de recherche, de filtre et de jobs grossissent (liste : 1,9 Ko à 2 min → 8,8 Ko à 17 min, puis
    stable ; jobs : 10,8 → 25,7 Ko). Le coût CPU de l'API passe de 9,7 à ~10,5 ms par requête (+8 %), puis
    reste plat une fois le catalogue complet. Débit de la seconde endurance : 208 → ~191 req/s, stable sur les 10
    dernières minutes.
  - L'écart plus fort de la première endurance (jusqu'à 177 req/s) vient en partie d'une autre activité sur la
    même machine (suite de tests du projet et ses conteneurs Grafana pendant les dernières minutes).
  - Conclusion : aucune dégradation dans la durée. Le coût d'une page suit le nombre d'éléments affichés,
    plafonné par la pagination (`limit` ≤ 100, 50 par défaut).

## Analyse

1. **Goulot n° 1 — interblocage pool de threads ↔ pool de connexions (corrigé).** Les routes synchrones de FastAPI
   passent par plusieurs fils du pool de threads (dépendances, route, fermeture de session). Une requête authentifiée
   gardait sa connexion PostgreSQL en attendant un fil, pendant que tous les fils attendaient une connexion
   (30 = 2 × (5 + 10)). Observé directement : CPU de l'API à 1-2 %, 30 connexions « idle in transaction » depuis
   30 à 100 s, dernière requête `SELECT users…` (authentification). C'est pourquoi 4 processus n'aidaient pas.
2. **Goulot n° 2 — CPU de l'API (limite actuelle).** Après correctif, les deux processus plafonnent à ~110 % chacun
   (verrou global de Python + parties en C) : 241 req/s. PostgreSQL, Redis, Elasticsearch et MinIO restent loin de
   leur limite.
3. **Mémoire de l'API à sa limite.** 1 Gio atteint vers 450 utilisateurs (~510 Mio par processus). Elle croît avec
   la charge ; l'endurance montre qu'elle se stabilise (~480–565 Mio par processus), sans fuite.
4. **Coût mesuré d'une piste abandonnée** : terminer la transaction juste après l'authentification doublait les
   transactions PostgreSQL (459 contre 193 par seconde au même palier) et dégradait le p95 (≈ 1 s à 250
   utilisateurs) ; retiré.

## Correctifs livrés (commit de cette campagne)

| Correctif | Fichier | Effet |
|---|---|---|
| Contrôle d'admission : au plus `API_MAX_CONCURRENCY` requêtes en cours par processus (défaut = taille du pool), attente ≤ `API_QUEUE_TIMEOUT` s puis 503 + `Retry-After` | `mam/api/admission.py` | interblocage impossible : chaque requête admise a sa connexion |
| Session ouverte/fermée dans la boucle d'événements (`get_db` asynchrone) | `mam/api/deps.py` | la fermeture n'attend plus de fil en gardant sa connexion |
| Connexion rendue avant tout streaming de média, et avant la lecture du fichier d'un dépôt | `media_routes.py`, `mxl_routes.py`, `asset_routes.py`, `version_routes.py` | un transfert ou un envoi lent ne garde plus de connexion |
| `/health` asynchrone | `mam/api/main.py` | la vivacité ne dépend plus du pool de threads |
| Pool épuisé → 503 immédiat (`DB_POOL_TIMEOUT`, 10 s) au lieu de 500 après 30 s | `mam/api/main.py`, `mam/db.py` | réessai conseillé au client, fils libérés |

Tests : `tests/test_api_saturation.py`.

## Recommandations (hypothèses, à valider)

1. **`API_WORKERS` 2 → 4 et `API_MEMORY` 1g → 2g** sur le serveur (6 vCPU) : le correctif lève le blocage qui rendait
   ce réglage inutile ; gain à mesurer par `run.sh --profile stress` avec `LOADTEST_ENV_EXTRA`. Connexions
   PostgreSQL au pire : 4 × 15 = 60 pour l'API, compatible avec `POSTGRES_MAX_CONNECTIONS=200`.
2. Pool de connexions S3 de l'API (10, saturé sous charge : « Connection pool is full ») : essayer un pool plus
   grand (`max_pool_connections` du client) et mesurer le gain sur les lectures de vignettes et de proxys.
3. Alerte Grafana sur les 503 « service momentanément saturé » et sur `mam_http_in_flight` proche de la limite.

## Relancer

```bash
# rupture (configuration par défaut)
LOADTEST_KEEP_IMAGES=1 scripts/loadtest/run.sh --profile stress --start-users 50 --step-users 50 --step-seconds 60 \
  --max-users 1500 --media 20 --ingests 0 --out /tmp/lt-stress
# même test avec un autre réglage de la pile testée
LOADTEST_ENV_EXTRA=$'API_WORKERS=4\nAPI_MEMORY=2g' scripts/loadtest/run.sh --profile stress ... --out /tmp/lt-w4
# pic : 50 utilisateurs, puis 600 d'un coup pendant 90 s avec 10 dépôts simultanés
scripts/loadtest/run.sh --profile spike --spike-base 50 --spike-peak 600 --spike-seconds 90 --spike-uploads 10 --media 20 --ingests 0
# endurance : 400 utilisateurs pendant 30 min, 2 ingests SRT
scripts/loadtest/run.sh --profile soak --users 400 --soak-seconds 1800 --media 30 --ingests 2
python3 scripts/loadtest/report_campaign.py /tmp/lt-stress > synthese.md
```
