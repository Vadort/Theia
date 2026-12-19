# Mesures de performance et d'images — avant / après (2026-11-26)

Mesures réalisées sur le serveur de déploiement (4 vCPU, 7,6 Go, Ubuntu 24.04, Docker 29), dans une pile
**jetable et isolée** (`scripts/bench/compose.yml` : réseau interne, aucun port publié, ressources bornées),
pendant que Theia de production tournait sur la même machine (il est resté disponible : `/ready` en
5 à 15 ms pendant les mesures). Les chiffres absolus dépendent de cette charge ; la comparaison avant/après
est faite dans les mêmes conditions, sur les mêmes données.

- **Avant** : commit `d70ca2d` (image `mam-bench:before`).
- **Après** : ce commit (images `runtime` pour l'API, `media` pour l'indexation).
- **Données** (`seed.py`, fictives) : 10 000 médias, 17 048 dérivés, 42 dossiers (droits hérités et une
  exception « Interdit »), 200 enregistrements d'ingest ; index Elasticsearch reconstruit.
- **Charge** (`load.py`) : compte opérateur (non administrateur, droits par dossier), 8 clients en
  parallèle, 15 s par scénario, API limitée à 1 CPU (un processus uvicorn).

## Goulots d'étranglement identifiés

| Constat (mesuré) | Cause | Correction |
|---|---|---|
| Liste des jobs 10× plus lente que les autres routes (17,9 req/s, p99 1,3 s) | tri `CASE` sur toutes les lignes jointes, colonnes lourdes de l'asset (JSON des métadonnées) traînées dans le tri ; total recalculé par une 3e requête | tri sur des colonnes étroites puis chargement des seules lignes affichées (`load_only`) ; total déduit des compteurs quand seul l'état filtre |
| Indexation proportionnelle à la taille du fichier (11 s pour 1 Go) | copie complète de l'original (stockage objet ou partage SMB/NFS) avant ffprobe | ffprobe lit l'original en place : chemin monté, ou URL signée de courte durée lue par requêtes partielles ; copie complète seulement en repli |
| Image unique de 1,03 Go pour tous les services, FFmpeg compris | FFmpeg dans l'API, search-sync, le lanceur ; pilotes OpenGL/LLVM tirés par le paquet Debian | images par rôle (Dockerfile multi-étapes) ; pilotes non liés par ffmpeg/ffprobe retirés |
| Avec plusieurs réplicas du transcoder, aucune limite globale des traitements FFmpeg | le pool Redis n'était utilisé qu'en mode « conteneurs dédiés » | même pool Redis en mode local : réplicas × FFMPEG_CONCURRENCY ≤ FFMPEG_MAX_CONTAINERS ≤ 8 |

Vérifié sans gain à chercher : aucune requête SQL répétée (N+1) sur les routes principales (5 à 8 requêtes
par appel) ; recherche Elasticsearch ≈ 6 ms, droits ≈ 1 ms, relecture PostgreSQL ≈ 1,5 ms ; la date
d'activité de session n'est déjà écrite qu'à intervalle.

## Charge HTTP (req/s · p50 / p95 / p99 en ms)

| Scénario | Avant | Après |
|---|---|---|
| **Jobs (50)** | 17,9 · 398 / 800 / 1 279 | **58,0 · 124 / 204 / 268** (×3,2 en débit) |
| **Jobs en échec (5)** | 59,4 · 116 / 205 / 292 | **88,1 · 92 / 120 / 176** |
| Recherche « reu » | 85,9 · 93 / 139 / 199 | 102,1 · 75 / 123 / 154 |
| Recherche 2 mots | 102,4 · 75 / 116 / 140 | 104,3 · 73 / 117 / 144 |
| Liste d'un dossier (récents) | 100,8 · 75 / 126 / 166 | 102,4 · 74 / 124 / 147 |
| Liste filtrée (échecs) | 105,9 · 73 / 111 / 141 | 103,0 · 74 / 126 / 147 |
| Fiche média | 159,2 · 47 / 82 / 123 | 157,3 · 48 / 77 / 117 |
| Dossiers | 167,0 · 46 / 72 / 106 | 169,4 · 45 / 70 / 106 |
| Enregistrements d'ingest | 126,0 · 62 / 85 / 120 | 116,3 · 65 / 118 / 155 |
| Session (`/auth/me`) | 284,0 · 24 / 47 / 80 | 271,8 · 25 / 53 / 88 |

Seules les deux routes des jobs ont changé de code : les écarts des autres lignes (±10 %) sont la
variation de mesure due à l'activité de production. Aucune erreur dans les deux séries.

Profil SQL d'un appel (`sql_profile.py`) : jobs (50) 29–32 ms de SQL → 15 ms ; jobs en échec 13,7 → 10,6 ms.

## Indexation d'un fichier de 1 Go (`index_bench.py`, 3 mesures)

| | Avant | Après |
|---|---|---|
| Durée (médiane) | 11,25 s (15,04 · 11,25 · 11,16) | **0,12 s** (0,24 · 0,10 · 0,12) |
| Copie temporaire sur disque | 1 Go | aucune |

Le temps ne dépend plus de la taille du fichier (ffprobe ne lit que l'en-tête et l'index).

## Images

| Image | Rôle | Taille (`docker image ls`) | Décompressée | pip |
|---|---|---|---|---|
| avant : image unique | tous les services | 1,03 Go | 721 Mo | présent |
| `runtime` | API, search-sync, lanceur FFmpeg | 399 Mo | **278 Mo (−61 %)** | absent |
| `media` | indexer, transcoder, ingest, jobs FFmpeg | 754 Mo | **516 Mo (−28 %)** | absent |
| `mounter` | storage-mounter | 461 Mo | 321 Mo | absent |

Dans `media`, `libllvm19`, `libz3-4`, `mesa-libgallium` et `libgl1-mesa-dri` (≈ 200 Mo) sont retirés : aucun
n'est lié par `ffmpeg` ni `ffprobe` (vérifié par `ldd`, contrôle intégré au build). Tous les traitements
FFmpeg de Theia ont été exécutés dans l'image réduite (`ffmpeg_smoke.sh`) : ffprobe, proxy H.264/AAC,
vignette, pivots MXF XDCAM HD422 et DNxHR HQ, ProRes 422, HLS fMP4 du proxy en direct, protocole SRT.

Démarrage (import de l'API, médiane de 5 démarrages à froid) : 1 428 ms → 1 374 ms, soit l'ordre de la
variation de mesure : l'image d'avant contenait déjà le bytecode précompilé par pip. Le temps est celui du
chargement des bibliothèques (boto3, SQLAlchemy, Elasticsearch, OpenTelemetry).

## Sécurité des conteneurs (vérifiée sur l'image `runtime`)

API démarrée avec racine en lecture seule (`--read-only`, `/tmp` en tmpfs), **aucune capacité Linux**
(`CapEff = 0`), `no-new-privileges` : recherche, jobs, dépôt d'un fichier de 3 Mo (fichiers temporaires),
suppression et métriques fonctionnent.

## Non mesuré ici

- Transcodage : paramètres FFmpeg inchangés (preset `veryfast`, CRF 28) ; non comparé.

## Nouvelle mesure (2026-12-19)

Même banc et mêmes données, sur une autre machine (manager du cluster, CPU à 1,4 GHz, production active) : toutes
les routes sont environ 3,5× plus lentes en valeur absolue (`/auth/me` : 284 → 71 req/s). Comparaison faite en
rapport à `/auth/me`. Toutes les routes sont au niveau du 26 novembre, sauf la liste des jobs :

| Constat (mesuré) | Cause | Correction |
|---|---|---|
| Jobs (50) : 63 requêtes SQL par appel, 8,4 req/s | ID court de l'asset (`code`, ajouté le 2026-12-03) absent du `load_only` : rechargé asset par asset (N+1) | `Asset.code` dans `load_only` : **13 requêtes, 168 → 72 ms, 14,3 req/s (+70 %)** |
| Droits du compte lus 2 fois par appel des jobs | `has_capability` relisait les droits à chaque vérification | droits gardés sur le `Principal` pour la durée de la requête |

Recherche à deux mots juste après la reconstruction de l'index : 2,9 req/s (cache Elasticsearch froid) ; une fois
chaud, 28 req/s et 8 ms côté Elasticsearch, comme en novembre. Indexation non mesurée (pas de FFmpeg sur le manager).

## PostgreSQL 18 et Valkey 9 (2026-12-19)

Même banc, même image de Theia, 4 passages en alternance (ancien, nouveau, ancien, nouveau) pour séparer l'écart
du bruit de mesure. Charge HTTP en req/s, sans erreur sur aucun passage :

| Route | PG 16 + Redis 7.4 | PG 18 + Valkey 9 |
|---|---|---|
| Jobs (50) | 14,5 / 14,8 | **16,1 / 16,1** (+10 %) |
| Jobs en échec | 22,0 / 22,3 | 22,8 / 23,8 |
| Recherche « reu » | 30,9 / 28,7 | 34,9 / 27,2 |
| Liste d'un dossier | 35,1 / 34,9 | 37,3 / 34,8 |
| Fiche média | 55,5 / 55,6 | 55,3 / 56,0 |
| Session | 75,2 / 74,3 | 74,9 / 72,7 |

File de tâches (`queue_load.py 20 8` : 8 producteurs, 8 consommateurs) : Redis 7.4.12, 1 008 / 1 010 mises en file
par seconde et 251 / 245 tâches traitées de bout en bout par seconde ; Valkey 9.2.2, 1 014 / 1 008 et 248 / 249.
Aucune régression ; la liste des jobs (requête SQL la plus lourde) gagne 10 % avec PostgreSQL 18.

## Cache des droits, 200 comptes et jusqu'à 2 000 dossiers (2026-12-19)

`seed_scale.py` ajoute aux données du banc 200 comptes, 20 groupes (chaque compte dans 2 ou 3 groupes, chaque
groupe avec des accès sur 25 dossiers), des accès directs, et des dossiers jusqu'au nombre demandé. L'opérateur du
banc est membre de 3 groupes. `rights_cost.py` mesure le calcul des droits sur tous les dossiers.

| | 42 dossiers | 500 dossiers | 2 000 dossiers |
|---|---|---|---|
| Droits : calcul direct | 4,5 ms | 12,1 ms | 36,4 ms |
| Droits : cache Valkey / copie en mémoire | 2,0 / 1,1 ms | 2,2 / 0,8 ms | 3,1 / 0,8 ms |
| Recherche, sans → avec cache (req/s) | 34,0 → 30,8 | 22,4 → **45,0** | 12,1 → **40,1** |
| Liste d'un dossier | 41,8 → 39,6 | 22,8 → **54,4** | 13,2 → **58,6** |
| Arborescence des dossiers | 55,8 → 72,5 | 20,5 → **38,0** | 10,2 → **18,7** |
| Fiche média (non concernée) | 53,4 → 53,9 | 55,9 → 55,0 | 56,1 → 55,4 |

Sans cache, le calcul (Python surtout : 4 ms de SQL sur 36 à 2 000 dossiers) faisait perdre jusqu'à 82 % du débit
aux routes qui listent. Avec le cache, son coût ne dépend plus du nombre de dossiers. Un seul compte charge le
banc : avec 200 comptes, chacun recalcule une fois après chaque changement de droits. L'arborescence reste la plus
lente à 2 000 dossiers (construction et envoi de l'arbre complet).

## Arborescence : ETag et gzip (2026-12-19)

`GET /folders` porte un ETag (version des droits et compte) : un navigateur qui recharge une arborescence inchangée
reçoit `304` sans corps, sans lecture des dossiers ni JSON. Réponses JSON de plus de 1 Ko compressées en gzip (jamais
les médias). Banc à 2 000 dossiers et 200 comptes (`folders_load.py 10 8`, 2 passages, écart < 10 %) :

| | Opérateur (435 dossiers) | Administrateur (2 000 dossiers) |
|---|---|---|
| Taille JSON / en gzip | 87 Ko / 14 Ko | 427 Ko / 59 Ko |
| Chargement complet | 42 req/s, p50 180 ms | 11,6 req/s, p50 670 ms |
| Chargement complet en gzip | 41 req/s, p50 195 ms | 10 à 11 req/s, p50 700 à 800 ms |
| Rechargement inchangé (304) | **225 req/s, p50 33 ms**, 0 octet | **210 req/s, p50 35 ms**, 0 octet |

Le 304 rend le rechargement 5 fois (opérateur) à 19 fois (administrateur) plus rapide, quel que soit le nombre de
dossiers. Le gzip coûte quelques pour cent de CPU sur le banc (réseau interne, transfert gratuit) et divise par 6 à
7 les octets envoyés, ce qui compte en Wi-Fi ou à distance. Le premier chargement d'un administrateur sur 2 000
dossiers reste lent (construction de 2 000 entrées avec leurs droits).

## Reproduire

```bash
cd scripts/bench && cp .env.example .env   # puis remplacer les trois mots de passe
docker build -t mam-bench:after --target runtime ../..
BENCH_IMAGE=mam-bench:after docker compose up -d
docker compose exec -T api python /bench/seed.py 10000 && docker compose exec -T api python -m mam.cli reindex
docker compose exec -T api python /bench/sql_profile.py
docker compose run --rm --no-deps -T api python /bench/load.py http://api:8000 15 8
docker compose exec -T api python /bench/seed_scale.py 500      # 200 comptes, 20 groupes, 500 dossiers
docker compose exec -T api python /bench/rights_cost.py         # coût des droits (direct, Valkey, mémoire)
docker compose run --rm --no-deps -T api python /bench/folders_load.py http://api:8000 10 8   # arborescence : complet, gzip, 304
docker compose exec -T api python /bench/queue_load.py 20 8     # charge de la file de tâches (vide Valkey)
docker compose down -v                       # suppression complète
```
