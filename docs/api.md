# API, recherche et métadonnées

[← Retour au README](../README.md)

API REST (import, consultation, recherche, ID des assets), métadonnées descriptives et synchronisation de
l'index de recherche. Documentation interactive : `/docs` (Swagger UI) sur l'instance.

## API

### Documentation de l'API (Swagger UI / OpenAPI)

| | URL |
|---|---|
| **Swagger UI** (documentation et essai des appels) | `http://IP_DU_SERVEUR:8000/docs` (local : http://localhost:8000/docs) |
| Schéma OpenAPI 3.1 (JSON) | `http://IP_DU_SERVEUR:8000/openapi.json` |

- **Toujours à jour** : le schéma est généré par FastAPI à partir du code (routes, paramètres, modèles Pydantic, docstrings) ; `mam/api/openapi.py` l'enrichit automatiquement. Les schémas d'authentification et l'**accès** de chaque opération (public, permission `read`/`upload`/`edit`/`delete`, session, administrateur, droit sur un outil ou une action comme `ingest.manage`, jeton média) viennent des dépendances d'autorisation elles-mêmes. Les erreurs communes (401, 403, 404, format `{"detail": …}`) et des exemples de requêtes et réponses sont ajoutés ; les tests vérifient que les exemples respectent le schéma.
- **Essayer un appel** : `POST /auth/login` (bouton *Try it out*), copier `access_token`, bouton **Authorize** → `bearerAuth`, coller le jeton. Pour un script, un token d'API `mam_pat_…` (`POST /tokens`, permissions minimales). Le jeton ne reste que dans l'onglet (`persistAuthorization` désactivé, rien dans le stockage du navigateur) ; `POST /auth/logout` le révoque. Les appels passent par la même origine que l'API : aucune règle CORS ajoutée, droits et audit identiques à l'interface.
- **Sécurité** : fichiers Swagger UI (swagger-ui-dist 5.17.14, Apache-2.0, `mam/api/swagger/`) servis par l'API, **sans CDN** ni script en ligne, sans appel au validateur en ligne ; même politique de sécurité (CSP) que l'interface, styles en ligne permis pour Swagger UI seulement. Le schéma ne contient aucun secret. ReDoc (chargé depuis un CDN par FastAPI) n'est pas proposé. `API_DOCS_ENABLED=false` retire `/docs` et `/openapi.json` (404) si la structure de l'API ne doit pas être exposée sur un réseau.
- **Exporter le schéma** (fichier JSON, sans base ni réseau) :

```bash
python -m mam.cli openapi -o theia-openapi.json                 # depuis le dépôt
docker compose exec api python -m mam.cli openapi > theia-openapi.json   # depuis la pile en service
curl -o theia-openapi.json http://IP_DU_SERVEUR:8000/openapi.json        # depuis le service
```

Tests : `tests/test_openapi.py` (page, en-têtes, schéma valide avec openapi-spec-validator, accès de chaque route, exemples, export, désactivation), parcours e2e « Documentation de l'API » (Swagger UI dans Firefox, *Authorize*, appel réel, aucune violation CSP).

### Réponses compressées et cache

- Réponses de plus de 1 Ko compressées en **gzip** quand le client l'accepte (`Accept-Encoding: gzip`, tous les
  navigateurs) : JSON des listes et de la recherche, interface. Jamais les médias (vidéo, audio, images), les
  téléchargements (`application/octet-stream`) ni les réponses partielles (`206`). Mesuré : arborescence de 2 000
  dossiers 427 Ko → 59 Ko.
- `GET /folders` : **ETag** ; avec `If-None-Match`, `304` sans corps si aucun dossier ni droit n'a changé
  (rechargement 11,6 → 210 req/s à 2 000 dossiers). Détails : [scripts/bench/RESULTS.md](../scripts/bench/RESULTS.md).

### Import

`POST /assets` (multipart) : champs `title`, `file` et `folder_id` (facultatif ; par défaut le dossier `Médias`). Droit `upload` requis sur le dossier, vérifié avant l'envoi vers le stockage. Le nom de fichier, le type MIME et la taille viennent du fichier envoyé. Tous les formats vidéo lisibles par FFmpeg sont acceptés : un type absent ou générique (`application/octet-stream`, fréquent pour les `.MOV` de caméra) est remplacé par celui de l'extension, insensible à la casse (`mam/mediatypes.py` : MOV, MP4, MKV, WebM, AVI, MXF, TS/MTS/M2TS, MPG, VOB, WMV, FLV, 3GP, DV…). À l'indexation, ffprobe a le dernier mot : un fichier au type générique ou à extension média est analysé ; s'il contient de la vidéo, de l'audio ou une image, son type est corrigé (le type annoncé est conservé dans `media_metadata.declared_mime_type`), puis la vignette et le proxy sont générés. Un fichier à extension média illisible passe en échec ; un fichier générique illisible est indexé comme document. Médias déjà indexés sans analyse : `python -m mam.cli reprobe [--dry-run]` les remet en indexation. L'original est stocké sous `originals/{id}` ; l'asset est créé en statut `pending` avec son **ID** (`code`, 6 caractères, voir « ID des assets ») et une tâche d'indexation est mise en file. Si Redis est indisponible, l'import réussit quand même et l'asset reste `pending` (erreur journalisée). Une LUT (`.cube`, `.3dl`, `.cdl`) est refusée (422) : elle s'ajoute à un projet Resolve par `POST /assets/{id}/luts`.

```bash
curl -H "Authorization: Bearer $TOKEN" -F title="Mon clip" -F file=@clip.mp4 [-F folder_id=…] http://localhost:8000/assets
```

| Code | Cause |
|---|---|
| 201 | asset créé : `id` (UUID, identifiant technique des URL de l'API) et `code` (ID court affiché « ID ») |
| 400 | fichier vide ou sans nom |
| 413 | fichier plus grand que `MAX_UPLOAD_BYTES` |
| 507 | espace des médias plein (`MINIO_MAX_SIZE`) : message avec l'espace utilisé et la limite |
| 422 | champ `title` ou `file` manquant ou invalide |
| 401 | session ou token absent ou invalide |
| 403 | droit `upload` absent sur un dossier visible (refus audité) |
| 404 | dossier cible invisible ou inexistant |
| 502 | stockage objet injoignable ou en erreur |

`GET /health` : vivacité, 200 tant que le processus répond (aucune dépendance vérifiée).

`GET /system/workers` (session ou token avec `read`) : état des traitements, affiché par la page Activité. Pour chaque worker (`indexer`, `transcoder`, `search-sync`) : `state` (`ok` : signal de moins de 45 s ; `late` : plus ancien ; `down` : aucune instance), `instances`, `threads`, `busy`, `last_seen_seconds` et ses files Redis (`pending`, `processing`, `failed`, `stale` = tâches en cours dont l'échéance est dépassée, `oldest_processing_seconds`) ; `services` : ingest et storage-mounter en ligne ou non ; `ffmpeg` : conteneurs en cours, limite configurée et maximum absolu (12). Lu dans Redis seulement, sans nom d'hôte ni configuration ; 503 si Redis ne répond pas. Tests : `tests/test_workers_status.py`.

`GET /ready` : disponibilité. Vérifie PostgreSQL (`SELECT 1`), Redis (`PING`) et le stockage objet (accès au bucket ; un bucket absent est accepté, il est créé au premier import). Renvoie 200 `{"status": "ready", "checks": {...}}` ou 503 `not_ready` avec `"error"` pour chaque dépendance en échec. Le détail de l'erreur n'est que dans les logs. Délai de connexion : 5 s par dépendance.

`GET /assets` : recherche limitée aux dossiers où l'on a le droit `read` (tout pour un administrateur connecté par session). Les filtres se combinent (ET).

| Paramètre | Effet |
|---|---|
| `q` | texte libre sur le titre (poids ×3) et le nom de fichier : début de mot, voir ci-dessous ; aussi l'**ID** de l'asset (6 caractères, voir « ID des assets ») |
| `title` / `filename` | même recherche, limitée au titre / au nom de fichier |
| `type` | type MIME exact (`video/mp4`) ou famille (`video`) |
| `status` | `pending`, `processing`, `indexed` ou `failed` |
| `folder_id` | limiter à un dossier (sans ses sous-dossiers) ; un dossier invisible donne une liste vide |
| `field` | `clé=valeur` sur un champ (répétable, 10 au plus, combinés en ET) ; champ Oui / non : `clé=oui` ou `clé=non` |
| `sort` | `relevance` (défaut avec du texte), `newest` (défaut sinon), `oldest`, `title` |

Recherches enregistrées (`/saved-searches`) : mêmes filtres, dont `field` (« clé=valeur ») et `bools` (« clé=oui;clé=non », champs Oui / non).
| `limit` / `offset` | pagination : `limit` de 1 à 100 (défaut 50) ; `offset + limit` ≤ 10 000, sinon 422 |

Chaque résultat porte aussi `thumbnail_ready` (vignette disponible) et `missing_since` : date du scan de stockage où le fichier source n'a pas été trouvé (**haute résolution manquante**), `null` sinon ou pour un média sans emplacement sur un stockage SMB/NFS.

**Comportement de la recherche texte** (testé : `tests/test_search_prefix.py`, contre Elasticsearch et PostgreSQL réels) :

| Règle | Exemples (titre « Réunion équipe déploiement », fichier `réunion_comité-2026.mp4`) |
|---|---|
| Chaque mot saisi doit être le **début d'un mot** du titre ou du nom de fichier, dans n'importe quel ordre | `reu`, `réunion éq`, `eq reu`, `équipe` trouvent la réunion |
| Les noms qui **commencent** par la saisie sont classés en premier | `réunion` : « Réunion équipe… » avant « Compte rendu de la réunion » |
| **Casse** et **accents** indifférents ; ligatures dépliées | `REUNION`, `reunion`, `comite` ; `coeur` = « Cœur » |
| **Espaces** multiples, en début ou en fin : ignorés | `  réunion    équipe  ` = `réunion équipe` |
| Apostrophes et ponctuation (`'` `’` `.` `_` `-` `—`) séparent les mots | `l'interv` et `interv` trouvent « L'interview » ; `été — reportage` trouve « Été 2026 — reportage » |
| Tous les mots sont requis ; un mot peut être dans le titre, le suivant dans le nom de fichier | `ordre comité` ; `réunion xyz` ne trouve rien |
| Les mots entiers gardent la racinisation française | `vidéo` trouve « Les vidéos de l'été » |

**ID des assets** (testé : `tests/test_asset_code.py`, contre Elasticsearch et PostgreSQL réels) : chaque asset reçoit à sa création un ID de **6 caractères, lettres majuscules A-Z et chiffres 0-9** (ex. `K8M3QZ`), unique, tiré au hasard (36⁶ ≈ 2,2 milliards de valeurs, ne révèle ni l'ordre ni le nombre d'assets) et jamais modifié ensuite, quel que soit le chemin de création (dépôt, watchfolder, stockage SMB/NFS, ingest SRT/MXL). Colonne `assets.code` (contrainte d'unicité, migration 0029 : les assets existants reçoivent un ID), champ `code` des réponses de l'API, affiché « ID » dans la fiche, la bibliothèque, l'explorateur et la page Jobs. Recherche : quand `q` a exactement la forme d'un ID (`k8m3qz`, `K8M3QZ`, espaces autour ignorés), l'asset portant cet ID est trouvé et **classé en tête**, en plus des noms correspondants. **ID partiel** : un mot de 3 à 5 lettres ou chiffres (`k8m`, `M3QZ`) trouve aussi les assets dont l'ID le contient, à toute position, classés après l'ID exact et avant les noms ; à 3 caractères, au moins un chiffre (un mot comme « reu » ne remonte pas d'ID au hasard). Repli SQL : même résultat, sans classement en tête. Les droits s'appliquent : connaître l'ID d'un asset d'un dossier **Interdit** ne permet ni de le trouver ni de l'ouvrir. L'ID sert à la recherche et à l'affichage ; les URL de l'API (`/assets/{id}`) gardent l'UUID. **Suppression** : l'asset est effacé de la base, son ID n'est donc plus réservé ; il n'est jamais réattribué volontairement, mais un nouveau tirage peut, très rarement, retomber dessus (1 chance sur 2,2 milliards par création, environ 1 sur 2 000 après un million de créations). Insertion SQL directe (outil, ancien service) : PostgreSQL attribue lui-même un ID libre (`mam_new_asset_code()`, valeur par défaut de la colonne).

```bash
curl -H "Authorization: Bearer $TOKEN" 'http://localhost:8000/assets?q=k8m3qz'
# {"items":[{"id":"…","code":"K8M3QZ","title":"Journal de 20 h",…}], "total":1, …}
```

Index Elasticsearch : sous-champs `title.prefix` / `filename.prefix` (n-grammes de début de mot, 1 à 30 caractères, à l'indexation seulement) et `title.sort` / `filename.sort` (nom normalisé, pour le bonus « commence par »). `MAPPING_VERSION = 4` (ID des assets ; 3 : métadonnées descriptives ; 2 : recherche par préfixe) : **après la mise à jour, lancer `python -m mam.cli reindex`** (reconstruction sans interruption ; d'ici là, l'ancien index sert les recherches avec l'ancien comportement et search-sync journalise `search_index_outdated`). Correctif inclus : les noms de fichiers accentués n'étaient pas découpés correctement (`réunion` donnait `r` + `union`). Passage à la v4 : au démarrage, le champ `code` est ajouté à l'ancien index (ajout seulement) pour que les mises à jour ne soient pas refusées ; la recherche par ID des assets existants n'est complète qu'après `reindex`.

En mode dégradé (repli SQL), chaque mot est cherché n'importe où dans le titre ou le nom de fichier (sous-chaîne), casse et accents indifférents sous PostgreSQL, sans racinisation ni classement par pertinence. Une saisie sans aucun mot (`%`, `_`) est cherchée littéralement.

```bash
curl -H "Authorization: Bearer $TOKEN" 'http://localhost:8000/assets?q=interview%20été&type=video&status=indexed'
# {"items":[...], "total":12, "limit":50, "offset":0, "backend":"elasticsearch", "degraded":false}
```

Moteurs :
- **Elasticsearch** (défaut) : recherche par mots analysés en français (« vidéos de l'été » trouve « Vidéo été »), triée par pertinence. Délai `ES_SEARCH_TIMEOUT_MS`.
- **Repli SQL** : si Elasticsearch est en erreur ou hors délai, la même recherche est faite sur PostgreSQL, par sous-chaîne (« terv » trouve « interview »), sans pertinence (plus récents d'abord). La réponse le signale par `"degraded": true` et l'en-tête `X-Search-Degraded: true`, et l'événement est journalisé (`search_degraded`). Pendant `SEARCH_ES_RETRY_AFTER_SECONDS`, Elasticsearch n'est plus interrogé : pas d'attente répétée.
- `SEARCH_BACKEND=postgres` force le SQL, sans signal de dégradation.
- Dans tous les cas, l'en-tête `X-Search-Backend` indique le moteur utilisé.
- Les résultats sont toujours relus dans PostgreSQL :
  - le statut affiché est à jour ;
  - un asset supprimé mais encore dans l'index n'apparaît pas ;
  - les droits sont revérifiés, même si l'index était en retard.
- `total` vient du moteur utilisé et est plafonné à 10 000. Avec Elasticsearch, il peut brièvement compter un asset supprimé non encore désindexé.

Valeur invalide (statut, tri inconnu, `limit` hors bornes) : 422.

| Route | Droit sur le dossier de l'asset | Effet |
|---|---|---|
| `GET /assets/{id}` | `read` | détail : métadonnées, erreur, dérivés (type, statut, format, dimensions, taille, erreur) ; `location` pour un média indexé en place sur un stockage SMB/NFS (stockage, protocole, chemin, `missing_since` si le fichier était absent au dernier scan) |
| `GET /jobs` | `read` (jobs des seuls assets lisibles) | jobs de vignette et de proxy : `status`, `kind`, `asset_id`, `limit` (≤ 100), `offset` ; tri en cours → en attente → en échec → terminés. Chaque job : état, `progress` (0-100, proxy), `waiting` (en cours, mais sans place FFmpeg), `priority`, tentatives, dernière erreur, asset, `can_retry`, `can_prioritize`. `counts` : nombre de jobs visibles par état |
| `GET /jobs/active` | `read` | nombre de jobs visibles `failed`, `processing` et `pending`, envois « Send to » compris (pastille de la navigation) ; léger, sans compter les jobs terminés |
| `GET /jobs/failures` | `read` | workflows et proxys en échec lancés par l'utilisateur depuis `since` (une heure au plus) ; `until` est à renvoyer dans `since` à l'appel suivant. Un administrateur reçoit aussi ceux sans auteur |
| `PATCH /jobs/{id}`, `PATCH /sends/{id}`, `PATCH /workflow-runs/{id}` | `edit` et `jobs.retry` ; exécutions : `workflows.manage` | `{"priority": "urgent" \| "high" \| "medium" \| null}` : le job passe avant ceux qui attendent avec une priorité plus basse ; 409 sur un job terminé |
| `POST /jobs/{id}/retry` | `edit` | relance un job **en échec** (202). Ligne verrouillée : deux relances simultanées → une seule, la seconde reçoit 409 ; la file refuse aussi un doublon. 409 si le job n'est pas en échec ou si l'indexation du média a échoué ; 404 si l'asset n'est pas lisible ; 403 sans droit `edit`. Audit `job_retried`. 409 aussi si l'original est archivé à distance (raison affichée : restaurer d'abord), sauf pour la forme d'onde |
| `DELETE /jobs/{id}` | `delete` | « Supprimer le job » : **retire le job de la page Jobs, sans rien détruire** (vignette, proxy ou format pivot produits conservés sur la fiche du média) (204). Job **en attente** : annulé (marqué en échec « annulé », la tâche encore en file est ignorée par le worker et le rattrapage ne le relance pas). Job **en cours d'exécution** : refusé (409, attendre sa fin). Une relance, une régénération ou une réindexation fait réapparaître le job. 404 si inconnu, déjà supprimé ou asset illisible ; 403 sans droit `delete` sur le dossier (rôle gestionnaire ou administrateur ; le rôle Modification ne l'a pas). Audit `job_deleted` |
| `DELETE /sends/{id}` | `delete` | « Supprimer l'envoi » (page Jobs, menu contextuel d'un envoi Send to) : **retire l'envoi de l'historique** (page Jobs et fiche du média) (204). Le **fichier déjà livré sur le stockage de playout n'est jamais supprimé**. Envoi **en attente** : annulé (ne démarre pas). Envoi **en cours d'exécution** : refusé (409, attendre sa fin ; suppression conditionnelle : un transcoder qui vient de réclamer l'envoi l'emporte). Mêmes droits que `DELETE /jobs/{id}` : droit `delete` sur le dossier du média et droit « jobs.remove » ; 404 si inconnu ou média illisible, 403 sinon. `GET /sends` et `GET /assets/{id}/sends` renvoient `can_delete`. Audit `send_deleted` |
| `POST /assets/{id}/derivatives/{kind}/regenerate` | `edit` | relance la création de la vignette (`thumbnail`, vidéo ou image) ou du proxy H.264 (`proxy`, vidéo) — menu contextuel des médias. Corps facultatif `{"replace": true}` : obligatoire si le dérivé est déjà prêt (sinon 409 « confirmer son remplacement »). Anti-doublon : 409 si un job équivalent est en attente ou en cours ; passage à `pending` conditionnel (deux demandes simultanées → une seule acceptée) et doublon refusé par la file. 409 aussi si l'asset n'est pas indexé ou si le type de média ne s'y prête pas ; 422 pour un autre type de dérivé ; 404 si l'asset n'est pas lisible ; 403 sans droit `edit` (audité) ; 503 si la file est indisponible (rattrapage). Le job attend son tour dans la file `derive` : la limite globale des conteneurs FFmpeg (`FFMPEG_MAX_CONTAINERS`, **12 au plus**) est appliquée par les workers. Réponse 202 : le job (`JobOut`). Audit `derivative_regenerated`. 409 aussi si l'original est archivé à distance (raison affichée : restaurer d'abord) |
| `POST /assets/{id}/retry` | `edit` | asset `failed` : réindexation ; asset `indexed` : relance des dérivés `failed`. Réponse 202 `{"queued": [...]}`. 409 si rien n'a échoué ou si un traitement est en cours (le rattrapage gère les éléments bloqués). 503 si la file est indisponible : l'état est déjà repassé en `pending`, le rattrapage relancera. 409 aussi si l'original est archivé à distance (raison affichée : restaurer d'abord), sauf si seule la forme d'onde est en échec |
| `GET /assets/{id}/thumbnail` | `read` | vignette JPEG ; 404 si elle n'est pas prête (le détail indique son état) |
| `GET /assets/{id}/proxy` | `read` | proxy vidéo MP4, lecture partielle (`Range` → 206, `Content-Range`), pour lire et se déplacer dans la vidéo sans tout télécharger |
| `GET /assets/{id}/waveform` | `read` | forme d'onde du lecteur (JSON : crêtes audio en dBFS par canal, calculées sur le proxy) ; 404 si elle n'est pas prête ([traitement](media-processing.md#forme-donde-crêtes-audio-du-lecteur)) |
| `GET /assets/{id}/original` | `read` | fichier original tel que déposé, toujours en pièce jointe (`Content-Disposition: attachment`) ; type `application/octet-stream` hors vidéo/image/audio. Audit `asset_downloaded`. **409** si l'original est archivé à distance (brique « Archiver », champ `archive` de l'asset) : à restaurer d'abord |
| `PUT /workflows/order` | `workflows.manage` | ordre de la liste, commun à tous : `ids` |
| `POST /workflow-triggers/{workflow_id}/webhook?sig=…` | aucune session : adresse signée du workflow | déclencheur **Webhook** (adresse affichée aux gestionnaires des workflows, `webhook_url` de `GET /workflows/{id}`) ; corps JSON ≤ 64 Kio → variables `{var.webhook.*}`, `asset_id` / `asset_code` facultatifs, en-têtes `Idempotency-Key` et `X-Theia-Signature: sha256=…` (si un secret est réglé). 202 `{run_id}` ; 200 doublon ; 403, 404, 409, 413, 422, 429. Voir [workflows.md](workflows.md#déclencher-par-un-webhook) |
| `GET/PUT /settings/workflow-constants` | lecture : `settings.manage` ou `workflows.manage` ; écriture : `settings.manage` | variables globales des workflows `{const.<nom>}` : `items` (`name`, `value`, `description`, `used_by`) ; retirer une variable employée : 409 |
| `GET/PUT /settings/workflow-loops` | `settings.manage` | anti-boucle des workflows : `enabled`, `max_runs` (1 à 1000, 5 par défaut), `minutes` (1 à 1440, 5 par défaut) |
| `GET/PUT /settings/delivery-targets`, `POST /settings/delivery-targets/{id}/test` | `settings.manage` | destinations des briques « Livrer » / « Archiver » et des sauvegardes de la base (SFTP, FTPS, FTP, S3), et serveurs TAMS ; secret en écriture seule (`secret_set`), empreinte SFTP `host_key` ; changer de serveur sans ressaisir le secret : 422 sur `secret` ; essai de connexion : `ok`, `message`, `host_key` reçue. `PUT` : 409 si une destination retirée est employée par un workflow ou par les sauvegardes de la base, ou contient des originaux archivés (`used_by`) |
| `GET/PUT /settings/retention`, `GET /settings/retention/preview` | `settings.manage` | conservation des jobs terminés, en jours (0 : toujours) : `jobs_days` (proxys, vignettes, formes d'onde, pivots, envois et scans ; les fichiers restent), `workflow_days` ; l'aperçu compte ce que des durées feraient supprimer, sans rien changer |
| `GET/PUT /settings/tams` | `settings.manage` | API TAMS : `enabled`, `live_days` ([TAMS](#tams)) |
| `GET /workflow-approvals`, `POST /workflow-runs/{id}/steps/{step}/decision` | session, médias lisibles ; décision : `workflows.approve` | jobs en attente d'une validation, et décision (valider ou refuser) |
| `POST /workflow-runs/{id}/retry`, `POST /workflow-runs/{id}/cancel` | `workflows.manage` | relance un job en échec à partir de la brique en échec ; annule un job en cours |
| `GET/PUT /settings/naming`, `/settings/api-endpoints`, `/settings/notify-channels` | écriture : `settings.manage` | conventions de nommage, hôtes d'API et canaux de notification des workflows ; secrets en écriture seule ; changer de serveur sans ressaisir le secret : 422 sur `secret` |
| `GET/PUT /settings/alerts`, `POST /settings/alerts/test` | `settings.manage` | alertes envoyées aux administrateurs et à l'utilisateur dont un traitement échoue ; message d'essai (502 : non envoyé) |
| `GET/PUT /settings/fixity`, `POST /settings/fixity/files` | administrateur | intégrité des médias : réglages, avancement, fichiers en défaut ; relire un fichier ou accepter son contenu actuel |
| `GET/POST /settings/db-backup/restore`, `…/upload`, `…/apply`, `…/cancel`, `…/revert`, `DELETE …/previous/{nom}` | administrateur | restauration de la base : préparation et aperçu, dépôt d'un fichier, échange (mot de passe redemandé), abandon, retour arrière, suppression d'une ancienne base |
| `POST /assets/{id}/move` | `edit` sur le dossier d'origine **et** sur le dossier cible | classe l'asset dans `{"folder_id": ...}` (glisser-déposer de l'interface). Cible invisible : 404 ; droit absent : 403 audité ; même dossier : sans effet. L'index de recherche suit. Audit `asset_moved` |
| `PATCH /assets/{id}` | `edit` | renomme le média : `{"title": ...}` (1 à 255 caractères, espaces réduits ; vide : 422). Le nom de fichier reste celui du dépôt ; l'index de recherche suit. Lecture seule : 403 audité ; invisible : 404. Audit `asset_renamed` |
| `GET /assets/{id}/history` | `read` | historique des actions sur le média, le plus récent d'abord : `items` (`at`, `action` — action d'audit ou `workflow_run` —, `user` {`id`, `username`} ou null pour une action automatique, `via_token`, `details` filtrés : jamais de valeur de métadonnée, noms des seuls dossiers lisibles, nom du stockage d'un Send to) ; `limit` (≤ 100, 50 par défaut), `before` = `next_before` pour la page suivante |
| `GET /assets/{id}/files` | `read` | tous les fichiers du média, l'original d'abord : `id`, `parent` (arborescence), `kind` (`original`, `proxy`, `waveform`, `thumbnail`, `pivot`, `companion`, `work`, `attachment`, `version`), `name`, `storage` (null : stockage de Theia), `path`, `size_bytes`, `status`, `source` (brique et workflow), `attachment_id`, `created_at` |
| `GET /assets/{id}/transcript` | `read` | transcription minutée (`segments` : [début, fin, texte]), ou `null` ; subclip sans transcription propre : extrait de celle du média d'origine |
| `GET /assets/{id}/links`, `POST /assets/{id}/links`, `DELETE /assets/{id}/links/{autre}` | `read` ; écriture : `edit` (et `read` sur l'autre asset) | projets de montage d'un média, ou fichiers d'un projet : logiciel, version, place dans le dossier. `POST` : `{asset_id, path}` ; l'un des deux est un projet, sinon 422 |
| `POST /assets/{id}/luts` | `edit` | ajoute une LUT (`file` : .cube, .3dl, .cdl, 64 Mo au plus ; `path` facultatif, défaut `LUT/<nom>`) à un projet Resolve (201) ; ailleurs : 422. Lecture et suppression : pièces jointes, source `LUT` |
| `GET /assets/{id}/project.zip` | `read` + `assets.download` (jeton média ou en-tête) | le projet, ses LUT et ses fichiers lisibles, avec leur arborescence, en un ZIP produit en flux |
| `GET /assets/{id}/versions` | `read` | historique du fichier original, de la version courante (`current: true`) à la plus ancienne : numéro, nom, type, taille, date et auteur du dépôt, commentaire, date de remplacement ; `can_add` indique si l'utilisateur peut déposer une version. `can_add` : faux si l'original est archivé |
| `POST /assets/{id}/versions` | `edit` | nouvelle version (multipart : `file`, `comment` facultatif ≤ 500 caractères). L'original actuel est **conservé tel quel** (table `asset_versions`, migration 0014) ; le nouveau devient l'original (type déduit comme au dépôt), puis indexation, vignette, proxy et pivot sont refaits (anciens dérivés supprimés). 409 si un traitement est en cours, si le média est indexé sur un stockage SMB/NFS (déposer la version sur le stockage) ou si une autre version vient d'être déposée (une seule à la fois) ; 400 fichier vide ; 413 trop volumineux. Titre, dossier, droits et métadonnées personnalisées sont conservés ; la suppression du média supprime toutes ses versions. Audit `asset_version_added`. 409 aussi si l'original est archivé à distance (raison affichée : restaurer d'abord) |
| `GET /assets/{id}/versions/{n}/original` | `read` (jeton média ou en-tête) | télécharge le fichier de la version `n` (courante ou précédente) ; 404 si elle n'existe pas. Audit `asset_downloaded` avec `version`. 409 pour la version courante si l'original est archivé |
| `PUT /assets/{id}/metadata` | `edit` sur le dossier de l'asset (lecture : `read`, via `GET /assets/{id}` → `custom_metadata`) | remplace les métadonnées personnalisées par `{"items": [{"key": ..., "value": ...}]}` (ordre conservé ; liste vide = tout retirer). Clé : 1 à 64 caractères, sans retour à la ligne ni caractère de contrôle, espaces réduits, unique sans distinction de casse ; valeur : 1 à 2 000 caractères (retours à la ligne permis) ; 50 paires au maximum ; sinon 422. Dernier enregistrement gagnant. Asset invisible : 404 ; lecture seule : 403 audité. Audit `asset_metadata_updated` (nombre de paires, jamais les valeurs). Migration 0009 |
| `GET /metadata-fields` | toute personne connectée (`?include_archived=true` : administrateurs, avec `used_by`) | schéma des métadonnées descriptives : champs TV standards et champs ajoutés (clé, libellé, type, choix, obligatoire, aide, ordre) |
| `POST /metadata-fields`, `PATCH /metadata-fields/{id}`, `DELETE /metadata-fields/{id}` | administrateurs (session) | gestion du schéma (voir « Métadonnées descriptives ») ; audit `metadata_field_created/updated/deleted` |
| `PUT /assets/{id}/fields` | `edit` sur le dossier de l'asset (lecture : `GET /assets/{id}` → `fields`) | valeurs des champs actifs `{"fields": {"programme": "JT 20h", "tags": ["Sport"], ...}}` ; champ absent ou vide = valeur retirée ; erreurs par champ (422, `loc` = `["body", "fields", clé]`) ; asset invisible 404, lecture seule 403 audité ; audit `asset_fields_updated` (clés seulement, jamais les valeurs). Migration 0019 |
| `GET /assets/{id}/markers` | `read` | marqueurs posés par les workflows (brique « Marqueurs ») : `tc`, `duration` (s), `kind` (`black`, `freeze`, `silence`, `pse`, `scene`, `qc`, `ocr`), `label`, `source`, `workflow_id`, triés par timecode. Migration 0042 |
| `DELETE /assets/{id}/markers` | `edit` | efface tous les marqueurs du média (204). Audit `asset_markers_cleared` |
| `GET /assets/{id}/attachments` | `read` | pièces jointes produites par les workflows (brique « Rapport ») : nom, type, taille, source, exécution, date |
| `GET /attachments/{id}/download` | `read` (jeton média ou en-tête) | télécharge la pièce jointe, toujours en pièce jointe (`Content-Disposition: attachment`, jamais affichée dans Theia) |
| `DELETE /attachments/{id}` | `edit` | supprime la pièce jointe (204), en base puis dans le stockage. Audit `asset_attachment_deleted`. Les pièces jointes sont supprimées avec le média |
| `DELETE /assets/{id}` | `delete` | supprime l'asset et ses dérivés en base, puis leurs fichiers dans le stockage : original, dérivés, versions, pièces jointes, fichiers des workflows (à la fin de leur job) et fichiers écrits par Theia à côté d'un original SMB/NFS (l'original, lui, reste sur le partage). Un échec côté stockage laisse un fichier orphelin journalisé, jamais un asset sans fichier |
| `POST /assets/delete` | `delete` | suppression groupée `{"ids": [...]}` (200 au plus) : chaque média traité comme par `DELETE /assets/{id}` (droits, audit), indépendamment des autres ; réponse 200 `{requested, succeeded, failed: [{id, status, detail}]}` — une réussite partielle est signalée comme telle (404 pour un média introuvable ou non visible, 403 sans droit de suppression) |

- Asset invisible ou inexistant : 404, même réponse dans les deux cas. Visible mais droit insuffisant : 403, avec un `access_denied` audité.
- Un asset sans dossier n'est visible que des administrateurs connectés par session.
- Audit : `asset_uploaded`, `asset_retried`, `asset_deleted`, `asset_downloaded`, `asset_moved`, `job_retried`, `job_priority_changed`.
- Sans souris (clavier, lecteur d'écran, tactile) : formulaire « Déplacer vers » de la fiche média, limité aux dossiers autorisés.
- **Avancement des jobs** : le transcoder lit la sortie `-progress` de FFmpeg pendant un proxy et écrit `derivatives.progress` au plus tous les 5 % ou toutes les 2 s (migration 0008). Une vignette passe directement de 0 à 100. L'avancement est remis à zéro quand un job repart en file.
- **Accès aux fichiers des médias** : jamais publics. Les trois routes ci-dessus acceptent l'en-tête `Authorization` (session, ou token d'API avec la permission `read`) ou, pour les balises `<video>` et `<img>` du navigateur qui ne peuvent pas envoyer d'en-tête, un paramètre `access` : jeton média obtenu par `POST /auth/media-token` (session uniquement). Ce jeton est stocké haché dans Redis, expire après `MEDIA_TOKEN_TTL_SECONDS` et ne vaut que tant que la session est valide (déconnexion, révocation, expiration, compte désactivé ou mot de passe à changer : refusé). Les droits du dossier sont revérifiés à chaque requête ; la chaîne de requête n'est jamais journalisée. Réponses `Cache-Control: private`, `X-Content-Type-Options: nosniff`.
- La recherche indique `thumbnail_ready` pour chaque résultat (affichage des vignettes dans la vue « Vignettes »).
- `tests/test_isolation.py` vérifie que **toute** route de l'API, sauf `/health`, `/ready` et `/auth/login`, répond 401 sans authentification. Une nouvelle route non protégée fait échouer ce test.

## Métadonnées descriptives (champs TV standards et schéma configurable)

Chaque média a une section **Informations de production** sur sa fiche : saisie avec le droit **Modification**, lecture avec **Lecture seule**, rien sur un dossier **Interdit** (contrôles faits par l'API). Les champs sont définis dans **Paramètres → Champs de métadonnées** (droit `settings.manage`). Les métadonnées libres clé/valeur restent disponibles à côté (« Métadonnées personnalisées »).

| Point | Comportement |
|---|---|
| Champs TV standards | Fournis à l'installation : Description (texte long), Mots-clés, Émission, Journaliste / auteur, Date de tournage, Lieu de tournage, Droits / copyright. Ni supprimables ni modifiables dans leur clé ou leur type ; libellé, aide, ordre et caractère obligatoire modifiables ; archivables. |
| Champs ajoutés | Types : texte court (500 car.), texte long (5 000), nombre, date (AAAA-MM-JJ), liste de choix (100 choix), mots-clés (30 × 50 car.), oui / non (booléen JSON ; filtre `field=clé=oui` ou `non`). Clé stable (`[a-z][a-z0-9_]`, 2 à 40 caractères, proposée depuis le libellé), 60 champs au plus. |
| Obligatoire | Vérifié quand on enregistre la fiche ; le dépôt, l'ingest et l'indexation des stockages ne sont jamais bloqués. La fiche signale les champs obligatoires vides. |
| Modifier le schéma | Type non modifiable une fois un champ renseigné (créer un autre champ) ; choix encore utilisé non retirable (409, nombre d'assets) ; **archiver** masque le champ (fiche, recherche) en conservant les valeurs, qui réapparaissent à la réactivation ; **supprimer** n'est possible que pour un champ ajouté jamais renseigné. Ordre : ↑ ↓ dans Paramètres. |
| Recherche | `q` (barre de recherche) cherche aussi dans la description, les mots-clés, l'émission, l'auteur, le lieu, les droits et le texte des champs ajoutés (mots entiers, analyse française ; le titre reste prioritaire). Filtres exacts, majuscules et accents indifférents (bloc « Filtres de métadonnées » de la bibliothèque, ou `GET /assets`) : `tag`, `programme`, `author`, `location`, `shot_from` / `shot_to` (date de tournage incluse), `field=clé=valeur` (tout champ, répétable). |
| Index | Champs standards mappés explicitement ; champs ajoutés regroupés dans `meta_text` (plein texte) et `meta_kv` (« clé=valeur », filtres exacts), sans champ Elasticsearch par champ ajouté : mapping strict, aucune explosion du nombre de champs, aucun réindexage quand on ajoute un champ. Archiver ou réactiver un champ resynchronise les assets concernés. Limite : pas de filtre par intervalle sur un nombre ou une date d'un champ ajouté (filtre exact seulement). |
| Repli SQL (Elasticsearch indisponible) | Mêmes filtres sur PostgreSQL (valeurs JSON, casse et accents indifférents) ; `q` cherche les mots en sous-chaîne dans les valeurs des champs texte, sans racinisation. |

Données : table `metadata_fields`, colonne `assets.fields` (JSON), migration 0019 (ajouts seulement). Tests : `tests/test_metadata_fields.py`, parcours e2e « Métadonnées descriptives ». **Déploiement : relancer `python -m mam.cli reindex`** (mapping v3), sinon les documents contenant les nouveaux champs sont refusés par l'ancien index jusqu'à la reconstruction.

## Recherche : synchronisation vers Elasticsearch

Flux : écriture ORM (asset ou dérivé) → ligne `search_outbox` dans la même transaction → relais (dans search-sync) → tâche Redis `search:sync` → relecture de l'asset dans PostgreSQL → document Elasticsearch.

- **Index** : alias `ES_INDEX_ALIAS` vers `<alias>-v1`, créé au démarrage de search-sync s'il n'existe pas.
  - Mapping `strict` : tout champ non déclaré est refusé.
  - Titre analysé en français (élisions, accents, mots vides, racinisation légère), noms de fichiers découpés sur `. _ -`.
  - Champs indexés : titre, nom de fichier, type MIME et famille, type détecté, statut, taille, durée, dimensions, dossier et ses ancêtres (`folder_path`, pour le filtrage par droits), dérivés prêts, dates, version, métadonnées descriptives (champs TV standards sous leur nom ; champs ajoutés dans `meta_text` et `meta_kv`, voir « Métadonnées descriptives »).
  - Jamais le contenu des fichiers ni la clé de stockage.
- **Cohérence** : la version du document est `assets.version`, en versionnement externe `external_gte`. Une synchronisation rejouée en retard ne peut pas écraser une version plus récente. Un asset supprimé est supprimé de l'index.
- **Aucune perte de changement** : une ligne d'outbox n'est supprimée qu'une fois sa tâche mise en file. Si une synchronisation du même asset est déjà en file ou en cours, la ligne est gardée et retentée au tour suivant. Si Redis est indisponible, la transaction est annulée et la ligne reste.
- **Elasticsearch indisponible** : search-sync ne démarre pas (le conteneur redémarre). En cours de route, les tâches échouent après `TASK_MAX_RETRIES` tentatives et vont dans la liste des échecs de la file `search`. L'index reste en retard jusqu'au prochain changement de l'asset ou à la réparation quotidienne (voir ci-dessous). Aucune donnée n'est perdue : PostgreSQL reste la référence.
- **Docker Swarm** : Elasticsearch à un nœud, épinglé sur le nœud `mam.data` (volume local `mam_esdata`) ; tas
  Java 512 Mo, limite 1,5 Go par défaut ; `node.store.allow_mmap=false` évite de régler `vm.max_map_count`.
- **Sécurité** : authentification activée, mot de passe en secret (`ES_PASSWORD` ; Swarm : secret `mam_es_password`). HTTP sans TLS en local, TLS et compte applicatif dédié en production (étape 26). Elasticsearch n'est jamais exposé hors du cluster.

### Reconstruction de l'index

L'index se reconstruit entièrement depuis PostgreSQL :

```bash
python -m mam.cli reindex             # reconstruction complète, sans interruption de la recherche
python -m mam.cli reindex --repair    # réparation différentielle, en place
# options : --batch-size N (défaut 500), --keep-old (garder l'ancien index après la bascule)
docker compose run --rm search-sync python -m mam.cli reindex   # Compose
scripts/swarm.sh reindex                                        # Swarm (job ponctuel)
```

| Mode | Quand | Fonctionnement |
|---|---|---|
| reconstruction | après un changement de mapping (nouvelle `MAPPING_VERSION`), une perte ou une corruption de l'index | voir ci-dessous |
| `--repair` | chaque nuit si planifié (cron du nœud : `scripts/swarm.sh reindex --repair` en Swarm, `docker compose exec -T search-sync python -m mam.cli reindex --repair` en Compose ; docs/deployment.md, chapitre 9), ou après une panne d'Elasticsearch | indexe les assets manquants, met à jour les documents dont la version est inférieure à celle de PostgreSQL, supprime les documents d'assets disparus. Une seconde passe n'écrit rien |

Étapes d'une reconstruction :
1. Création d'un nouvel index `<alias>-v<mapping>-<date>-<suffixe>`, rempli depuis PostgreSQL par lots (pagination par clé, mémoire bornée).
2. Bascule atomique de l'alias : la recherche passe d'un index à l'autre sans interruption.
3. Rattrapage des changements écrits par search-sync dans l'ancien index pendant la construction, par une réparation sur le nouvel index.
4. Suppression des anciens index, sauf avec `--keep-old`.

Garanties :
- Toutes les écritures utilisent les versions externes : la reconstruction ne peut jamais écraser un document plus récent écrit en parallèle par search-sync.
- Si une erreur d'indexation survient pendant la construction, le nouvel index est supprimé **avant** toute bascule : l'index en service reste intact.
- Un verrou Redis (`mam:lock:reindex`, une heure) et `concurrencyPolicy: Forbid` empêchent deux exécutions simultanées.
- Codes de sortie : `0` succès, `1` erreurs d'indexation (détail sur la sortie d'erreur), `2` exécution déjà en cours.
- Pendant la construction, l'ancien et le nouvel index coexistent : prévoir l'espace disque pour deux copies.

## TAMS

Theia parle [TAMS](https://github.com/bbc/tams) 8.2 (Time-addressable Media Store, API ouverte de la BBC) **en lecture seule**, sur `/tams`.
Désactivé par défaut : **Paramètres → TAMS**. Un logiciel compatible se connecte avec un [token d'API](access-control.md) (permission
`read`) ; il ne voit que les dossiers lisibles par le propriétaire du token.

| TAMS | Theia |
|---|---|
| Source | le média ; son identifiant est l'`id` de l'asset. Une Source de plus par piste (image, sons) |
| Flow | une version : **original**, **proxy**, **direct** ; un Flow « multi » qui porte les fichiers, plus un Flow par piste. Tag `_theia_rendition` |
| Segment, objet | un fichier. Original et proxy : un seul segment, du début à la fin. Direct : un segment toutes les 2 s environ, avec segment d'initialisation |
| Tags | `_theia_code`, `_theia_filename`, `_theia_field_<clé>` (métadonnées descriptives) |

- **Rien n'est copié** : les documents sont calculés à la demande, les fichiers servis depuis leur emplacement.
- **Adresses** (`get_urls`) : `theia` (même en-tête `Authorization`) et `theia-presigned` (jeton dans l'adresse, une heure, ce média seulement ;
  il cesse de fonctionner si la session ou le token est révoqué). Sans le droit « Télécharger l'original », ou si le fichier est archivé, l'original
  n'a pas d'adresse ; son proxy en a une.
- **Direct SRT** : le Flow `direct` apparaît dès les premiers segments (`ingesting`) et s'allonge. Ses segments sont supprimés quand le proxy
  définitif est prêt, ou gardés le nombre de jours choisi dans Paramètres → TAMS.
- **Pris en charge** : `/service`, `/service/storage-backends`, `/sources`, `/flows`, `/flows/{id}/segments`, `/objects/{id}`, filtres, tri et
  pages de la norme. Un paramètre inconnu est refusé (400). **Écritures** (PUT, POST, DELETE) : 405 ; **webhooks TAMS** : non proposés (404).
- Les réponses sont vérifiées par les tests avec les schémas JSON officiels. Theia n'a pas encore été essayé avec un logiciel TAMS du commerce.

```bash
curl -H "Authorization: Bearer mam_pat_…" "https://theia.exemple/tams/flows?format=urn:x-nmos:format:multi&limit=20"
```

Envoyer un média à un autre serveur TAMS, ou en importer un : [briques TAMS](workflows.md#tams).
