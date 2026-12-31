# API, recherche et métadonnées

[← Retour au README](../README.md)

Tout ce que fait l'interface passe par l'API REST. Cette page explique comment l'utiliser, puis comment marchent la recherche et les
métadonnées. **La référence complète, toujours à jour, est sur votre instance : `/docs`** (Swagger UI).

- [Démarrer](#démarrer)
- [Déposer un média](#import)
- [Chercher](#chercher-des-médias)
- [Routes principales](#routes-principales)
- [Métadonnées descriptives](#métadonnées-descriptives)
- [Index de recherche](#recherche--synchronisation-vers-elasticsearch)
- [TAMS](#tams)

## Démarrer

### S'authentifier

- **Dans un script** : un token d'API (`mam_pat_…`), créé dans **Mon compte** avec les seules permissions utiles.
- **Pour un essai** : `POST /auth/login` renvoie un `access_token` de session.

```bash
curl -H "Authorization: Bearer $TOKEN" 'http://localhost:8000/assets?q=interview&type=video'
```

### Documentation de l'API (Swagger UI / OpenAPI)

| | Adresse |
|---|---|
| Swagger UI : lire et essayer | `http://IP_DU_SERVEUR:8000/docs` |
| Schéma OpenAPI 3.1 | `http://IP_DU_SERVEUR:8000/openapi.json` |

Le bouton **Authorize** reçoit le jeton. Chaque route indique le droit demandé. Le schéma est généré depuis le code, sans CDN ni
appel extérieur. `API_DOCS_ENABLED=false` retire ces deux pages.

```bash
python -m mam.cli openapi -o theia-openapi.json                          # exporter le schéma depuis le dépôt
docker compose exec api python -m mam.cli openapi > theia-openapi.json   # depuis la pile en service
```

### Règles communes

| Réponse | Sens |
|---|---|
| 401 | session ou token absent, ou invalide |
| 403 | l'élément est visible, mais le droit manque (refus audité) |
| 404 | inexistant **ou** invisible pour vous : la réponse est la même |
| 409 | l'état ne permet pas l'action (déjà en cours, déjà fait, original archivé…) ; la raison est dans `detail` |
| 422 | valeur invalide, avec le champ en cause |
| 503 | service momentanément indisponible : réessayer |

- **Compression** : les réponses JSON de plus de 1 Ko sont compressées si le client l'accepte ; les médias ne le sont jamais.
- **Dossier INGEST** : `POST /folders/ingest` (droit `upload`, session ou token) rend le dossier où dépose l'[agent d'ingest](../ingest-agent/README.md) ; il est
  créé dans « Médias » s'il n'existe pas. Répéter l'appel rend le même dossier ; 403 si l'on ne peut pas y déposer.
- **Installeurs de l'agent** : `GET /integrations/ingest-agent` (liste), puis `GET /integrations/ingest-agent/{filename}`. Sans connexion.
- **Postes d'ingest** : l'agent s'annonce par `PUT /ingest/agents/{id}` (token, droit `upload`) et joint `agent_id` à `POST /uploads`. Administrateurs :
  `GET /ingest/agents`, `POST /ingest/agents/{id}/kill` (révoque son token), `DELETE /ingest/agents/{id}`.
- **Cache** : `GET /folders` renvoie un `ETag` ; avec `If-None-Match`, la réponse est `304` si rien n'a changé.
- **Pages** : `limit` et `offset` ; `limit` va jusqu'à 100, et `offset + limit` jusqu'à 10 000.

### Santé

| Route | Rôle |
|---|---|
| `GET /health` | le processus répond (aucune dépendance vérifiée) |
| `GET /ready` | PostgreSQL, Redis et le stockage objet répondent ; sinon 503 avec le service en cause |
| `GET /system/workers` | état des workers, des files et des conteneurs FFmpeg (droit `read`) |

## Import

```bash
curl -H "Authorization: Bearer $TOKEN" -F title="Mon clip" -F file=@clip.mp4 http://localhost:8000/assets
```

`POST /assets` reçoit `title`, `file` et, au choix, `folder_id` (dossier `Médias` par défaut). Il faut le droit `upload` sur le
dossier. L'import réussit même si la file de tâches est arrêtée : le traitement partira à son retour.

| Code | Cause |
|---|---|
| 201 | média créé : `id` (UUID, pour les adresses de l'API) et `code` (l'ID court affiché) |
| 400 | fichier vide ou sans nom |
| 413 | fichier plus grand que `MAX_UPLOAD_BYTES` |
| 422 | champ manquant ou invalide ; une LUT s'ajoute à un projet Resolve, pas ici |
| 502 | stockage objet injoignable |
| 507 | espace des médias plein (`MINIO_MAX_SIZE`) |

**Type du fichier.** Tous les formats lus par FFmpeg sont acceptés. À l'indexation, ffprobe a le dernier mot : le type annoncé est
corrigé s'il est faux. Un média illisible passe en échec ; un autre fichier est indexé comme document.
`python -m mam.cli reprobe` relance l'analyse des médias indexés sans elle.

## Chercher des médias

`GET /assets` ne renvoie que les médias des dossiers lisibles. Les filtres se combinent (ET).

| Paramètre | Effet |
|---|---|
| `q` | texte dans le titre, le nom de fichier et les métadonnées, ou **ID** du média |
| `title`, `filename` | même recherche, limitée au titre ou au nom de fichier |
| `type` | type exact (`video/mp4`), famille (`video`, MXF compris), `subclip` ou `project` (Premiere Pro, After Effects, Resolve) |
| `status` | `pending`, `processing`, `indexed` ou `failed` |
| `folder_id` | un seul dossier, sans ses sous-dossiers |
| `tag`, `programme`, `author`, `location` | champs descriptifs |
| `shot_from`, `shot_to` | date de tournage, bornes comprises |
| `field` | `clé=valeur` sur n'importe quel champ, 10 au plus ; champ Oui / non : `clé=oui` ou `clé=non` |
| `where` | recherche avancée, voir ci-dessous |
| `sort` | `relevance` (par défaut avec du texte), `newest` (par défaut sinon), `oldest`, `title` |
| `limit`, `offset` | page (50 résultats par défaut) |

Les recherches enregistrées (`/saved-searches`) gardent les mêmes filtres.

**Recherche avancée (`where`).** Critères `champ:opérateur:valeur` séparés par `;`, tous obligatoires (20 au plus). Dans une
valeur, `;` s'écrit `%3B` et `%` s'écrit `%25`. Un critère illisible donne une réponse 422.

```bash
curl -G -H "Authorization: Bearer $TOKEN" http://localhost:8000/assets \
  --data-urlencode 'where=type:not:subclip;resolution:gte:1080;duration:lt:600'
```

| Champs | Opérateurs | Valeur |
|---|---|---|
| `type`, `status` | `is`, `not` | comme les filtres du même nom |
| `title`, `filename` | `contains`, `lacks` | mots |
| `resolution`, `duration`, `size` | `eq`, `ne`, `gt`, `gte`, `lt`, `lte` | lignes, secondes, octets |
| `created`, `shot_date` | les mêmes | `AAAA-MM-JJ` ; `created` accepte aussi un instant ISO avec fuseau |
| `tag`, `programme`, `author`, `location`, `f.<clé>` | `is`, `not` | valeur exacte, `oui` ou `non` |

`not` et `lacks` gardent les médias où le champ est vide. Les comparaisons, `ne` compris, écartent ceux dont la valeur est
inconnue : un son n'a pas de résolution.

### Règles de la recherche par texte

| Règle | Exemple |
|---|---|
| Chaque mot saisi est le **début d'un mot**, dans n'importe quel ordre | `eq reu` trouve « Réunion équipe » |
| **Tous** les mots sont requis, dans le titre ou le nom de fichier | `réunion xyz` ne trouve rien |
| Casse, accents et espaces en trop sont ignorés | `REUNION` = « réunion » ; `coeur` = « Cœur » |
| La ponctuation sépare les mots | `interv` trouve « L'interview » |
| Les formes d'un mot français se valent | `vidéo` trouve « Les vidéos de l'été » |
| Un titre qui **commence** par la saisie passe devant | « Réunion équipe » avant « Compte rendu de la réunion » |

### ID des médias

Chaque média a un ID de **6 lettres majuscules et chiffres** (`K8M3QZ`), unique et jamais modifié. Chercher un ID place ce média en
tête ; 3 à 5 caractères suffisent pour une recherche partielle. Connaître un ID ne donne aucun droit. Les adresses de l'API
gardent l'UUID (`id`).

### Quand Elasticsearch ne répond pas

La même recherche se fait dans PostgreSQL, sans classement par pertinence. La réponse le signale par `"degraded": true` et l'en-tête
`X-Search-Degraded: true`. `SEARCH_BACKEND=postgres` force ce mode.

Dans tous les cas, les résultats sont relus dans PostgreSQL : statut à jour, médias supprimés écartés, droits revérifiés.

## Routes principales

Le droit indiqué porte sur le dossier du média. La liste complète est dans `/docs`.

### Médias

| Route | Droit | Effet |
|---|---|---|
| `GET /assets/{id}` | `read` | fiche complète |
| `PATCH /assets/{id}` | `edit` | renomme (`title`) |
| `POST /assets/{id}/move` | `edit` sur les deux dossiers | change de dossier (`folder_id`) |
| `DELETE /assets/{id}` | `delete` | supprime la fiche et les fichiers de Theia ; l'original d'un partage SMB/NFS reste |
| `POST /assets/delete` | `delete` | jusqu'à 200 médias, chacun traité à part ; la réponse détaille les échecs |
| `GET /assets/{id}/history` | `read` | qui a fait quoi |
| `GET /assets/{id}/files` | `read` | tous les fichiers du média et leur chemin |
| `GET /assets/{id}/transcript` | `read` | transcription minutée |

### Fichiers

| Route | Droit | Effet |
|---|---|---|
| `GET /assets/{id}/original` | `read` et téléchargement | fichier d'origine ; 409 s'il est archivé |
| `GET` et `POST /assets/{id}/archive` | `read` ; `edit`, et `assets.archive` | action possible et dernier job ; lance `archive`, `restore` ou `restore_part` (subclip) |
| `POST /uploads`, `PUT /uploads/{id}/parts/{n}`, `POST /uploads/{id}/complete` | `upload` | envoi d'un gros fichier par morceaux ; `GET /uploads/{id}` donne ceux déjà reçus ; 24 h pour finir |
| `GET /assets/{id}/proxy` | `read` | proxy MP4, lecture partielle possible (`Range`) |
| `GET /assets/{id}/thumbnail`, `/waveform` | `read` | vignette, forme d'onde ; 404 si elles ne sont pas prêtes |
| `GET` et `POST /assets/{id}/versions` | `read` ; `edit` | versions de l'original ; en déposer une refait les dérivés et garde l'ancienne |
| `GET /assets/{id}/versions/{n}/original` | `read` et téléchargement | une version précise |
| `GET /assets/{id}/attachments`, `GET` et `DELETE /attachments/{id}…` | `read` ; `edit` | rapports joints par les workflows |

Une nouvelle version est refusée (409) pendant un traitement, pour un original archivé, et pour un média indexé sur un partage : la déposer alors
sur le partage.

**Lecture dans un navigateur.** `<video>` et `<img>` n'envoient pas d'en-tête : `POST /auth/media-token` donne un jeton court à passer
dans `?access=`. Il cesse de fonctionner avec la session, et les droits sont revérifiés à chaque lecture.

### Métadonnées et marqueurs

| Route | Droit | Effet |
|---|---|---|
| `PUT /assets/{id}/fields` | `edit` | champs descriptifs ; un champ absent ou vide est retiré |
| `PUT /assets/{id}/metadata` | `edit` | paires libres clé / valeur, 50 au plus ; remplace toute la liste |
| `GET /metadata-fields` | connecté | schéma des champs |
| `POST`, `PATCH`, `DELETE /metadata-fields…` | administrateur | gestion du schéma |
| `GET` et `DELETE /assets/{id}/markers` | `read` ; `edit` | marqueurs posés par les workflows |

### Jobs et envois

| Route | Droit | Effet |
|---|---|---|
| `GET /jobs` | `read` | vignettes, proxys, pivots : état, avancement, erreur, compteurs |
| `GET /home` | session | contenu de l'accueil ; `tz` : décalage horaire du navigateur, en minutes |
| `PUT /assets/{id}/view` | session | noter l'ouverture d'un média, et `position_seconds` s'il est lu (« Reprendre ») |
| `GET /jobs/active` | `read` | seulement les nombres en échec, en cours et en attente ; ceux des workflows à part (`workflows`) |
| `GET /jobs/failures?since=` | `read` | échecs récents de vos propres traitements |
| `POST /jobs/{id}/retry` | `edit` | relance un job en échec, jamais deux fois |
| `PATCH /jobs/{id}`, `/sends/{id}` | `edit` et `jobs.retry` | `priority` : `urgent`, `high`, `medium` ou `null` |
| `DELETE /jobs/{id}`, `/sends/{id}` | `delete` | retire la ligne et garde les fichiers ; annule un job en attente ; 409 s'il est en cours |
| `POST /assets/{id}/retry` | `edit` | relance ce qui a échoué sur un média |
| `POST /assets/{id}/derivatives/{kind}/regenerate` | `edit` | refait la vignette ou le proxy ; `replace: true` s'il existe déjà |
| `POST /assets/{id}/sends` | lecture et dépôt | envoi vers le playout ([ingest.md](ingest.md#send-to-envoi-vers-le-playout)) |

### Projets de montage

| Route | Droit | Effet |
|---|---|---|
| `GET`, `POST` et `DELETE /assets/{id}/links…` | `read` ; `edit` | fichiers d'un projet |
| `POST /assets/{id}/luts` | `edit` | ajoute une LUT à un projet Resolve, 64 Mo au plus |
| `GET /assets/{id}/project.zip` | `read` et téléchargement | le projet et tous ses fichiers lisibles |

### Conduites

| Route | Droit | Effet |
|---|---|---|
| `GET /rundowns`, `/rundowns/{id}` | `rundowns.view` | conduites reçues par MOS, et leurs sujets |
| `PUT` et `DELETE /rundowns/wanted/{id}` | `rundowns.edit` | associe un média à une vidéo attendue, ou l'en retire |

### Workflows

| Route | Droit | Effet |
|---|---|---|
| `POST /workflow-triggers/{id}/webhook?sig=…` | adresse signée | lance un workflow depuis l'extérieur ([workflows.md](workflows.md#déclencher-par-un-webhook)) |
| `GET /workflow-runs?asset_id=` | `workflows.view` | jobs d'un média ; pour un subclip, aussi ceux lancés depuis son média d'origine |
| `POST /workflow-runs/{id}/retry`, `/cancel` | `workflows.manage` | relance depuis la brique en échec ; annule |
| `PATCH /workflow-runs/{id}` | `workflows.manage` | priorité |
| `GET /workflow-approvals`, `POST …/decision` | `workflows.approve` pour décider | validations en attente |
| `POST /workflows/script-tests`, `GET` et `DELETE …/{id}` | administrateur | essaie le code d'une brique Script sans l'enregistrer |
| `PUT /workflows/order` | `workflows.manage` | ordre de la liste, commun à tous |

### Réglages

`GET` et `PUT`, avec le droit `settings.manage`. Les secrets s'écrivent mais ne se relisent jamais ; changer de serveur demande de les
ressaisir.

| Route `/settings/…` | Réglage |
|---|---|
| `workflow-constants` | variables `{const.nom}` ; 409 si une variable retirée est employée |
| `encode-profiles` (et `/{id}`) | profils d'encodage personnels : `POST` crée, `PUT` modifie (jobs suivants), `DELETE` supprime ; 409 si un workflow l'emploie |
| `airlog` | journal de diffusion : `GET` et `PUT` (stockage, dossier, chaîne, fuseau, colonnes) |
| `mos` | rédactions reliées par MOS : `GET` et `PUT` |
| `logos` (et `/{id}`, `/{id}/image`) | logos de la brique « Incrustation » : `POST` ajoute un PNG ou un JPEG (10 Mo au plus), `PATCH` renomme, `PUT …/image` remplace l'image, `DELETE` supprime ; 409 si un workflow l'emploie |
| `workflow-loops` | protection contre les boucles de workflows |
| `delivery-targets` (et `/{id}/test`) | destinations SFTP, FTPS, FTP, S3, TAMS et Aspera |
| `pad-qc` | contrôle PAD et état du GPU ; `POST pad-qc/gpu-check` refait l'essai, terminé quand `state.refresh.id` vaut l'identifiant renvoyé |
| `naming`, `api-endpoints`, `notify-channels` | nommage, hôtes d'API, canaux de notification |
| `alerts` (et `/test`) | alertes envoyées |
| `retention` (et `/preview`) | conservation des jobs ; l'aperçu compte ce qui serait supprimé |
| `tams` | API TAMS |
| `fixity` (administrateur) | intégrité des médias |
| `db-backup/restore…` (administrateur) | restauration de la base |

## Métadonnées descriptives

La fiche d'un média a une section **Informations de production**. Ses champs se règlent dans **Paramètres → Champs de métadonnées**.
Les métadonnées libres clé / valeur restent disponibles à côté.

| | Champs TV standards | Champs ajoutés |
|---|---|---|
| Lesquels | description, mots-clés, émission, auteur, date et lieu de tournage, droits | 60 au plus : texte court ou long, nombre, date, liste de choix, mots-clés, oui / non |
| Modifiable | libellé, aide, ordre, obligatoire | tout, sauf le type une fois le champ rempli |
| Supprimable | non, archivable | seulement s'il n'a jamais été rempli ; sinon archivable |

- **Archiver** masque un champ et garde ses valeurs, qui reviennent à la réactivation.
- **Obligatoire** est vérifié à l'enregistrement de la fiche. Un dépôt ou un ingest n'est jamais bloqué.
- Un choix encore utilisé ne peut pas être retiré d'une liste.
- Ajouter un champ ne demande aucun réindexage. Un nombre ou une date ajoutés se filtrent par valeur exacte, pas par intervalle.

## Recherche : synchronisation vers Elasticsearch

PostgreSQL est la référence ; Elasticsearch n'est qu'un index, reconstructible à tout moment.

```
modification ─▶ PostgreSQL + ligne « à indexer » (même transaction) ─▶ search-sync ─▶ relecture ─▶ Elasticsearch
```

- **Rien ne se perd** : une ligne n'est effacée qu'une fois sa tâche mise en file. Un document plus ancien ne remplace jamais un plus
  récent.
- **Panne d'Elasticsearch** : la recherche passe par PostgreSQL. Après la panne, `reindex --repair` rattrape les retards.
- **Contenu de l'index** : titre, nom, type, statut, durée, dossier et métadonnées. Jamais le contenu des fichiers.
- **Sécurité** : accès par mot de passe, jamais exposé hors du cluster.

### Reconstruction de l'index

| Commande | Quand |
|---|---|
| `reindex` | après une mise à jour qui change l'index (elle le signale), une perte ou une corruption |
| `reindex --repair` | après une panne d'Elasticsearch, ou chaque nuit : ne corrige que les écarts |

```bash
scripts/swarm.sh reindex                                        # Swarm
docker compose run --rm search-sync python -m mam.cli reindex   # Compose
```

La recherche reste disponible : le nouvel index est rempli à côté, puis remplace l'ancien d'un coup. En cas d'erreur, l'ancien reste en
service. Prévoir l'espace disque de deux index. Options : `--batch-size N` (500 par défaut), `--keep-old`. Codes de sortie : `0`
succès, `1` erreurs, `2` déjà en cours.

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
