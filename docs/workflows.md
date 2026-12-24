# Workflows

Un **workflow** automatise un traitement répétitif en posant des **briques** sur un **canevas** et en les reliant
(à la manière de n8n ou Node-RED) : un **déclencheur** (quand le workflow démarre), puis des briques d'action reliées
par des liens courbes. Une brique peut avoir plusieurs suites : les branches s'exécutent en parallèle. Exemple :
« quand une vidéo est prête dans *Rushes*, renseigner le programme *Journal* et, en parallèle, écrire un log ; puis
la classer dans *Prêts* et l'envoyer au playout ».

Page **Workflows** de l'interface (menu de gauche), service `workflow` (`python -m mam.workflows.engine`), API
`/workflows` et `/workflow-runs` (tag `workflows` de la [documentation OpenAPI](api.md)).

Sommaire : [Briques](#briques) · [Réglages et syntaxe des briques](#réglages-et-syntaxe-des-briques) · [Créer un workflow](#créer-un-workflow) · [Jobs](#jobs-exécutions) ·
[Droits](#droits) · [Fiabilité](#fiabilité) · [Charge](#charge) · [Réglages](#réglages) · [Ajouter une brique](#ajouter-une-brique)

---

## Briques

| Brique | Type | Paramètres | Effet |
|---|---|---|---|
| **Média prêt** | déclencheur | dossier surveillé, sous-dossiers inclus (oui par défaut), type de média (tous, vidéos, sons, images) | démarre quand un média déposé, enregistré (ingest) ou trouvé sur un stockage indexé est **prêt** (indexation terminée). Une exécution par version du fichier : relancer l'indexation ne relance pas le workflow ; une nouvelle version du fichier le relance |
| **Recherche enregistrée** | déclencheur | recherche enregistrée (la sienne ou une partagée), mot-clé anti-boucle | démarre pour chaque média **prêt** qui correspond à la recherche (évaluée toutes les `WORKFLOW_SEARCH_SECONDS`, 30 s par défaut). Le mot-clé est posé sur le média au lancement : il ne correspond plus et ne repart pas en boucle. Voir [Déclencher par une recherche](#déclencher-par-une-recherche-enregistrée) |
| **Planifié** | déclencheur | toutes les N minutes, heures ou jours (10 minutes au plus souvent, 30 jours au plus) ; exécuter **sans média** ou sur **chaque média prêt d'un dossier** (sous-dossiers, type de média) | à intervalle régulier, échéances calées sur l'horloge UTC (toutes les heures : 10 h 00, 11 h 00… ; chaque jour : minuit UTC). La première échéance suit l'enregistrement du workflow (pas de rattrapage à l'activation) ; une seule exécution par échéance, même avec plusieurs réplicas (clé `schedule:<échéance>`). Sans média : les briques qui agissent sur un média sont refusées à l'enregistrement. Dossier : 500 médias au plus par échéance, les plus anciens d'abord, lisibles par le propriétaire du workflow. Évalué par le service workflow toutes les `WORKFLOW_SEARCH_SECONDS` (30 s) |
| **Webhook** | déclencheur | secret de signature (facultatif), appels au plus par minute (60 par défaut), nouvelle adresse | démarre quand un système extérieur appelle l'**adresse secrète** du workflow (`POST`, sans session). Voir [Déclencher par un webhook](#déclencher-par-un-webhook) |
| **Watch folder** | déclencheur | stockage SMB ou NFS surveillé, sous-dossier, sous-dossiers inclus, extensions, stabilité (30 s), fréquence (60 s), destination (Theia ou stockage SMB/NFS en écriture), original laissé en place ou supprimé, lecture du fichier XML ou JSON du même nom | démarre quand un fichier arrive dans le dossier : importé, indexé, puis workflow lancé sur le nouvel asset. Voir [Watch folder](#watch-folder) |
| **Lancement manuel** | déclencheur | — | uniquement à la demande : bouton **Lancer** (média choisi par son ID court), ou clic droit sur un média → **Envoyer vers un workflow…**, ou plusieurs médias cochés sur la page Médias → **Envoyer vers un workflow…** dans la barre de sélection (un job par média ; tout workflow, quel que soit son déclencheur) |
| **Retirer des mots-clés** | action | mots-clés (séparés par des virgules) ; case « mots-clés anti-boucle des workflows Recherche enregistrée » ; champ Oui / non à décocher (facultatif, ex. PAD) | décoche le champ choisi (« non ») et retire ces mots-clés du média (casse et accents indifférents). Avec la case : le média redevient candidat des workflows « Recherche enregistrée » à leur prochain passage s'il correspond encore à la recherche (changer d'abord une métadonnée pour éviter une boucle) |
| **Écrire des métadonnées** | action | valeurs des champs descriptifs (Paramètres → champs de métadonnées) | remplit les champs choisis ; les autres champs ne changent pas. Valeurs validées comme sur la fiche (liste de choix, date, nombre…) |
| **Lire une métadonnée** | métadonnées | champ, condition (est égal à, contient, est renseigné, est vide), valeur | oriente le job : sortie **oui** si la condition est vraie, **non** sinon (majuscules et accents indifférents ; mots-clés : l'un d'eux) |
| **Attendre une métadonnée** | métadonnées | champ, condition, valeur, délai maximal (0 : sans limite, 720 h au plus) | met le job **en pause** jusqu'à ce que le champ remplisse la condition (relu toutes les 15 s) : sortie **condition remplie**, ou **délai dépassé** |
| **Renommer (convention)** | métadonnées | convention de nommage | donne au média le titre défini par la convention choisie ([Paramètres → Conventions de nommage](#conventions-de-nommage)). Titre vide (champ non renseigné) : échec avec la raison |
| **Déplacer le média** | médias | dossier cible | classe le média dans un autre dossier (comme le glisser-déposer) |
| **Send to** | médias | stockage de playout, **faire le PAD** (oui par défaut), sous-dossier, remplacer un fichier du même nom | crée un envoi Send to, comme le bouton de la fiche. Avec le PAD : livraison au profil PAD et contrôle de conformité. Sans le PAD (le contrôle est fait par une brique **Contrôle qualité** placée avant) : comme « Envoyer quand même », format pivot déjà produit (ou produit pendant l'envoi) ou original tel quel, sans transcodage ni contrôle PAD ; le transcodage se fait sur le **worker FFmpeg**, jamais dans le moteur. Un nom déjà pris sans « remplacer » : l'étape échoue avec la raison |
| **Relancer proxy / forme d'onde / vignette** | médias | cases proxy, forme d'onde, vignette | remet les fichiers choisis en file (comme le clic droit **Relancer**) ; transcodage sur le worker. Déjà en cours ou sans objet pour ce type de média : ignoré (noté dans l'étape). Média pas encore indexé : l'étape attend (« en attente », 2 h au plus) ; indexation en échec : échec. Droit « Relancer les traitements » requis |
| **Déplacer un dossier** | médias | dossier à déplacer (celui du média, ou un dossier choisi), dossier de destination | déplace le dossier avec ses sous-dossiers et ses médias ; les droits hérités suivent le nouvel emplacement. Droits : gestion du dossier déplacé, modification sur la destination. Refusé dans lui-même ou si un dossier du même nom existe déjà |
| **Supprimer** | médias | l'asset seulement, ou l'asset et ses fichiers | voir [Supprimer](#supprimer). Droit « supprimer des médias » et droit de suppression sur le dossier requis |
| **Attendre** | contrôle | délai (1 s à 24 h) | met le job **en pause** avant la brique suivante (sans occuper de fil) |
| **Transcoder**, **Contrôle qualité**, **Créer un asset**, **Copie physique**, **Copie virtuelle**, **Déposer sur un stockage** | traitements | voir [Traitements](#traitements-transcodage-contrôle-qualité-copies-dépôt) | exécutés sur le nœud media |
| **Livrer (SFTP / FTP / S3)** | intégrations | destination (Paramètres → Destinations), fichier (original, proxy, dernier produit), sous-dossier et nom (variables), si le nom existe : échouer, remplacer, renommer | envoie le fichier depuis le worker. Voir [Livrer, archiver, restaurer](#livrer-archiver-restaurer) |
| **Archiver** / **Restaurer** | médias | archive : destination distante ou stockage SMB/NFS en écriture, sous-dossier ; restaurer : garder ou supprimer la copie archivée | voir [Livrer, archiver, restaurer](#livrer-archiver-restaurer) |
| **Envoyer vers TAMS** | intégrations | serveur TAMS (Paramètres → Destinations), fichier, découpage et durée visée d'un segment, titre | envoie le média à un serveur TAMS, sans réencodage. Voir [TAMS](#tams) |
| **Importer depuis TAMS** | intégrations | serveur TAMS, Flow ou Source (variable possible), dossier, titre | télécharge et assemble un média d'un serveur TAMS, sans réencodage. Voir [TAMS](#tams) |
| **Pistes audio** | traitements | pistes de sortie (une ligne par piste : `1+2`, `3`, `stereo`, `silence`), une piste mono par canal, image copiée ou retirée, conteneur (même que la source, MOV, MXF, MP4, MKV, WAV), son PCM 24 bits ou AAC | réorganise, extrait ou mixe les canaux son (canaux de la source numérotés à partir de 1, toutes ses pistes à la suite) ; image copiée sans réencodage ; exécuté sur le worker |
| **Texte à l'image (OCR)** | traitements | fichier (proxy par défaut), une image toutes les N s ou une par plan, zone (image entière, tiers bas, tiers haut, centre), langues (français, anglais), confiance minimale, poser en marqueurs et / ou dans un champ | lit les textes incrustés (synthés, titres, noms) avec **Tesseract** sur le CPU du worker (1 500 images au plus, environ 10 à 25 min de CPU ; média plus long que 50 min à 2 s : images espacées automatiquement pour le lire jusqu'au bout). Textes identiques consécutifs fusionnés ; sorties **texte trouvé** / **aucun texte** ; variables `found`, `count`, `text`, `first`. Indicatif |
| **Appel d'API**, **Script** | intégrations | voir [Intégrations](#intégrations-appel-dapi-et-script) | appel d'un hôte autorisé ; script Python des administrateurs, isolé |
| **Validation par une personne** | contrôle | question (avec variables), délai maximal (0 : sans limite) | met le job **en pause** jusqu'à une décision prise dans **À valider** (page Workflows) : sorties **validé**, **refusé**, **délai dépassé**. La décision (qui, commentaire) est gardée dans l'historique du job |
| **Fin** | contrôle | issue (terminé ou en échec), message | termine l'exécution ici ; les autres branches encore en cours sont **abandonnées** |
| **Logs** | journal | niveau (information, avertissement, erreur), message | écrit le message dans les logs (Loki, `event="workflow_log"`) et dans l'historique de l'exécution |

Les messages (Logs, Fin, Validation), les valeurs des conditions et les conventions de nommage acceptent des
variables : `{asset.code}`, `{asset.title}`, `{asset.filename}`, `{asset.ext}`, `{asset.id}`, `{asset.kind}`,
`{asset.fields.<clé>}`, `{workflow.name}`, `{run.id}`, `{date}`, `{time}`, et pour un job lancé sur un subclip
`{subclip.title}`, `{subclip.in}`, `{subclip.out}` (HH:MM:SS.mmm), `{subclip.duration}` (secondes ; vides sinon).
Une variable inconnue est refusée à l'enregistrement.

**Variables globales** (Paramètres → **Variables**, droit « Gérer les paramètres ») : valeurs fixes réutilisables
dans toutes les briques sous la forme `{const.<nom>}` (client, chemin de livraison, adresse d'un service…). Une nouvelle
valeur s'applique aux étapes suivantes de tous les workflows, sans les retoucher. Un nom inconnu est refusé à
l'enregistrement du workflow ; une variable employée par un workflow ne peut pas être retirée (la page indique
lesquels l'emploient). Les gestionnaires des workflows les lisent pour construire leurs briques. Pas de secret : les
valeurs apparaissent dans l'historique des jobs (mots de passe et jetons : hôtes d'API et destinations, chiffrés).

### Déclencher par une recherche enregistrée

1. **Médias** : filtrer (par exemple *Émission* = *Journal*, type vidéo), puis **Enregistrer la recherche**
   (personnelle, ou partagée avec tous les comptes ; chacun n'y voit que les médias qu'il peut lire).
2. **Workflows** : déclencheur **Recherche enregistrée**, choisir la recherche.
3. Le moteur évalue la recherche toutes les 30 s (`WORKFLOW_SEARCH_SECONDS`) **en SQL, avec les droits du
   propriétaire du workflow**, sur les médias **prêts** (indexés). Pour chaque média trouvé (100 au plus par passage),
   dans une même transaction : le **mot-clé anti-boucle** est ajouté à ses mots-clés et le job est créé. Le média ne
   correspond plus à la recherche du workflow : il ne repart pas en boucle, même si une brique change ensuite ses
   métadonnées.
4. Retirer le mot-clé d'un média le rend de nouveau candidat (le workflow repartira).

Le mot-clé est choisi automatiquement (`wf-xxxxxx`) si on le laisse vide, et reste le même aux enregistrements
suivants (le changer rendrait tous les médias déjà traités de nouveau candidats). Lettres sans accent, chiffres,
`_ . -`. Plusieurs réplicas du moteur n'évaluent jamais un même workflow en même temps (verrou sur le workflow). Une
recherche utilisée par un workflow ne peut pas être supprimée.

### Déclencher par un webhook

L'adresse s'affiche dans l'inspecteur quand on choisit le déclencheur (comptes **Gérer les workflows** seulement),
avec un bouton **Copier** :

```
curl -X POST -H 'Content-Type: application/json' \
     -H 'Idempotency-Key: commande-42' \
     -d '{"asset_code": "AB12CD", "client": "ACME"}' \
     'https://<theia>/workflow-triggers/<workflow>/webhook?sig=…'
```

- **Corps** : JSON de 64 Kio au plus. Ses champs deviennent des variables `{var.webhook.<clé>}` (un corps non JSON :
  `{var.webhook.text}` ; un tableau : `{var.webhook.body}`). Plus de 50 niveaux d'imbrication : refusé (422).
- **Média facultatif** : `asset_id` ou `asset_code` dans le corps, lisible par le propriétaire du workflow (sinon 404).
  Sans média, l'appel est refusé (422) si une brique du workflow agit sur un média.
- **Idempotency-Key** (en-tête, facultatif) : un appel rejoué avec la même clé ne relance pas (200, même exécution).
- **Secret de signature** (facultatif) : l'appelant signe le corps, en-tête `X-Theia-Signature: sha256=<HMAC-SHA256
  du corps en hexadécimal>`. Le secret n'est jamais renvoyé par l'API ni mis dans l'export JSON.
- Réponses : **202** `{run_id}` ; 403 adresse ou signature invalide ; 409 workflow désactivé ; 413 corps trop gros ;
  429 au-delà du nombre d'appels par minute. Chaque appel accepté est noté dans le journal d'audit
  (`workflow_webhook_triggered`).
- L'adresse (clé propre au workflow, signée avec `MAM_SECRET_KEY`) se renouvelle : **Modifier**, cocher **Nouvelle
  adresse à l'enregistrement**, **Enregistrer** ; l'ancienne est aussitôt refusée. Un workflow importé reçoit une
  nouvelle adresse.

### Watch folder

Surveille un sous-dossier d'un **stockage SMB ou NFS** (Paramètres → Stockages), indépendamment de l'indexation de ce
stockage :

- **Pas d'interférence avec l'indexation** : le dossier surveillé est retiré de l'indexation du stockage (comme les
  dossiers d'ingest) ; un fichier n'est jamais pris à la fois par l'indexeur du stockage et par le workflow. La racine du
  stockage ne peut pas être surveillée.
- **Jamais les sauvegardes de la base** : leur dossier est refusé (et réciproquement dans Paramètres), et un fichier de
  sauvegarde de Theia n'est jamais importé, où qu'il soit : il contient tous les comptes.
- **Fichier stable** : pris quand sa taille et sa date n'ont pas bougé depuis N secondes (30 par défaut). Fichiers
  cachés, liens symboliques et fichiers temporaires (`.part`, `.tmp`, `.crdownload`…) ignorés ; extensions filtrables.
- **Destination** : dans Theia (stockage objet, dossier choisi ; droit de dépôt requis) ou **copié sur un stockage
  SMB/NFS en écriture** (sous-dossier, nom déjà pris : renommer, échouer ou remplacer) où l'asset est créé en place.
- **Original** : laissé en place (par défaut) ou **supprimé après l'import** (stockage surveillé en écriture seulement,
  et seulement si le fichier n'a pas changé pendant l'import).
- Le workflow est lancé sur le nouvel asset (les briques attendent son indexation), avec les variables
  `{var.watch.path}`, `{var.watch.name}`, `{var.watch.size}`, `{var.watch.storage}`.
- **Fichier XML ou JSON d'accompagnement** : `sujet.xml` ou `sujet.mxf.xml` (de même en `.json`) à côté de `sujet.mxf`
  remplit les **métadonnées de l'asset dès l'import**, avant la première brique. Il n'est jamais importé comme média.
  - *Oui, s'il est là* : attendu 60 s au plus (réglable), puis import sans lui. *Oui, attendre qu'il arrive* : pas d'import
    sans lui. *Non* : les XML et JSON sont des fichiers comme les autres (workflows enregistrés avant ce réglage).
  - Sans correspondance saisie, sont reprises les balises ou clés qui portent la **clé ou le libellé d'un champ** (accents et
    majuscules ignorés), le titre (`title`, `titre`), et les fichiers écrits par Theia. Sinon une ligne `champ = chemin` :
    `programme = Programme/Titre`, `author = //Journaliste`, `title = Sujet/@nom` ; JSON : `programme = prod.nom`.
  - Dates acceptées : `2026-12-20`, `20261220`, `20/12/2026`. Une valeur refusée par un champ, ou un fichier illisible en mode
    *s'il est là*, n'empêche pas l'import : la raison est dans `{var.watch.sidecar_note}` et dans les logs.
  - Original supprimé après l'import : le fichier d'accompagnement l'est aussi, sauf s'il a posé un problème de lecture ou
    s'il sert à un autre média du même nom.
  - Variables : `{var.watch.sidecar}`, `{var.watch.sidecar_fields}`, `{var.watch.sidecar_note}`.
- **Une seule fois** : chaque fichier est suivi (table `workflow_watch_files`). Il n'est repris que s'il change ;
  un import en échec est retenté 3 fois (5 min, 10 min, 15 min).
- Exécuté par le **service transcoder** (nœud media, qui a les montages SMB/NFS) ; plusieurs réplicas ne traitent
  jamais un même workflow en même temps (verrou PostgreSQL). 5 fichiers au plus par passage.

### Livrer, archiver, restaurer

**Paramètres → Destinations** (droit « Gérer les paramètres ») : serveurs **SFTP**, **FTPS** (TLS explicite, canal de
données chiffré), **FTP** (en clair, à éviter) et seaux **S3** (AWS, MinIO, Ceph, Garage… ; adresse du service vide :
AWS ; classe de stockage au choix, Glacier compris). Mot de passe, clé privée SSH (OpenSSH ou PEM sans phrase de passe)
ou clé secrète S3 : chiffrés en base (`MAM_SECRET_KEY`), jamais réaffichés. Dossier de base SFTP / FTP sans `/` au
début : relatif au dossier du compte ; `/chemin` : absolu. **Tester** essaie la connexion ; en SFTP il affiche
l'**empreinte de la clé du serveur** (`SHA256:…`) : **Faire confiance** puis **Enregistrer** — aucun envoi tant
qu'elle n'est pas enregistrée, et une clé qui change est refusée (faux serveur, interception). Une destination
employée par un workflow, ou qui contient des originaux archivés, ne peut pas être retirée. Changer le type, l'adresse ou
le port demande de **ressaisir le secret** : il n'est jamais envoyé à un autre serveur que celui pour lequel il a été saisi.
Les serveurs SFTP qui ne connaissent que la signature `ssh-rsa` (SHA-1, OpenSSH antérieur à 7.2) sont refusés.

- **Livrer** : le fichier est lu en flux et envoyé **depuis le worker** sous un nom caché temporaire, taille vérifiée,
  puis renommé (S3 : objet visible seulement complet). Réseau coupé : nouvel essai automatique ; identifiants refusés,
  clé inconnue, nom déjà pris : échec avec la raison.
- **Archiver** : l'original est envoyé à l'archive (nom `<ID court>_<nom d'origine>`, jamais écrasé), vérifié, puis
  **retiré du stockage objet de Theia** ; proxy, vignettes, forme d'onde et métadonnées restent, le média porte la
  mention **Archivé** (fiche, listes, vignettes, dossiers). Archive distante : télécharger l'original, le traiter ou l'envoyer (Send to) est refusé (409, raison
  affichée) jusqu'à la restauration. Archive sur un **NAS SMB/NFS** : l'original y reste lisible (le média devient
  « indexé en place » sur ce stockage). Refusé si une copie virtuelle ou une version désigne le même original.
  L'étape attend que la vignette, le proxy et les autres traitements de l'original soient finis (12 h au plus). Tant que
  l'original est sur une archive distante, déposer une nouvelle version, copier le média ou refaire son proxy ou sa
  vignette est refusé.
- **Restaurer** : l'original revient dans Theia (taille vérifiée) et le média porte la mention **Restauré**, jusqu'à un nouvel
  archivage ou une nouvelle version du fichier ; les versions précédentes restent intactes ; la copie
  archivée est gardée, ou supprimée si choisi, seulement une fois le retour de l'original enregistré. S3 **Glacier /
  Deep Archive** : la restauration est demandée au service, l'étape reste **en pause** et réessaie toutes les 30 min (quelques heures chez AWS).

### TAMS

[TAMS](https://github.com/bbc/tams) (Time-addressable Media Store) est l'API ouverte de la BBC pour partager des médias découpés en
segments. L'API de Theia en lecture seule est décrite dans [api.md](api.md#tams) ; les deux briques échangent avec un **autre** serveur
TAMS, à ajouter dans **Paramètres → Destinations**, type **TAMS** : adresse de l'API, puis jeton (Bearer) ou identifiant et mot de
passe. **Tester** lit la version annoncée par le serveur.

- **Envoyer vers TAMS** : H.264, H.265 ou MPEG-2 avec son AAC, MPEG ou AC-3 sont découpés en segments MPEG-TS **sur leurs images
  clés**, par copie des flux. Les autres formats (ProRes, DNxHD, PCM…) partent en un seul segment, fichier inchangé. Rien n'est jamais
  réencodé. Un fichier à plusieurs pistes donne un Flow « multi » et un Flow par piste. Nouvel essai après une coupure : seuls les
  segments manquants sont envoyés. Un subclip demande un format découpable : sinon, « Transcoder » avant. Variables : `flow_id`,
  `source_id`, `segments`, `url`.
- **Importer depuis TAMS** : identifiant d'un **Flow**, ou d'une **Source** (la version la moins compressée est prise). Image et sons
  séparés sont réunis. Un montage qui n'emploie qu'une partie d'un fichier est coupé sur l'image clé la plus proche. Un Flow en cours
  d'enregistrement est refusé. La brique s'emploie avec un déclencheur **Webhook** (`{var.webhook.flow_id}`), **Planifié** ou à la main.
- **Sécurité** : le jeton n'est envoyé qu'au serveur configuré, jamais aux autres hôtes que ses réponses désignent ; les adresses qui
  viseraient la machine ou les services internes de Theia sont refusées.

### Conventions de nommage

**Paramètres → Conventions de nommage** (droit « Paramètres → Gérer ») : une liste de gabarits de titre, par exemple
`{asset.fields.programme}_{date}_{asset.code}` → `JT20_2026-12-20_K5L5WP`, avec un aperçu. Chaque convention a un
identifiant stable : un workflow la désigne par cet identifiant, renommer la convention ne le casse pas. Une
convention retirée fait échouer la brique « Renommer » avec la raison, jusqu'à correction.

### Supprimer

| Choix | Effet |
|---|---|
| **L'asset seulement** | fiche, métadonnées et fichiers du stockage de Theia supprimés (proxy, vignette, forme d'onde, sous-titres, rapports, versions, fichiers des workflows) ; sur le **stockage SMB/NFS**, l'original et les fichiers écrits à côté de lui restent. Refusé (échec avec la raison) pour un original déposé dans le stockage de Theia : le garder sans fiche le rendrait introuvable |
| **L'asset et ses fichiers** | fiche et tous les fichiers du stockage de Theia (original, versions, dérivés, sous-titres, rapports, fichiers des workflows). Original sur un **stockage SMB/NFS** : supprimé **du partage** aussi, avec les fichiers que Theia avait écrits à côté de lui (voir ci-dessous) |

Purge sur un stockage SMB/NFS (choix « L'asset et ses fichiers ») : le fichier est supprimé **d'abord**, par le
service transcoder du nœud media (seul à monter les stockages en écriture), puis la fiche. Le stockage doit être
configuré **en écriture** : en lecture seule, l'étape échoue et le média reste intact. Une purge refusée (droits du
partage) laisse aussi le média intact ; **Relancer** refait la purge. Un fichier déjà absent n'est pas une erreur.
Theia n'écrit sur un stockage SMB/NFS que par une action choisie : cette purge, les briques Déposer, Écrire un fichier compagnon, Copie physique et
Archiver, Send to, l'ingest et le watch folder (destination, original supprimé si demandé). Le bouton **Supprimer** de l'interface, lui, ne touche
jamais à l'original sur le partage (un nouveau scan le réindexerait).

Fichiers écrits par Theia **à côté de l'original** (sous-titres, XML, proxy…) : supprimés du partage par le bouton
**Supprimer** et par « L'asset et ses fichiers ». Gardés, avec un avertissement dans les journaux : un fichier modifié à
la main depuis, ou un stockage passé en lecture seule. Les fichiers de travail des workflows partent dès que leur job est
terminé (10 min au plus), sans attendre la rétention. Les fichiers **livrés ailleurs** (Send to, Livrer, Déposer sur un
stockage choisi, archive) ne sont jamais supprimés.

Un fichier encore désigné par une **copie virtuelle** n'est jamais supprimé (ni du stockage de Theia, ni du partage) :
il part avec le dernier asset qui le désigne. Les fichiers du stockage de Theia sont supprimés **après** la
validation de l'étape ; un fichier qui n'a pas pu l'être est signalé dans les logs (`event="storage_orphans"`).

### Traitements (transcodage, contrôle qualité, copies, dépôt)

Le travail lourd n'est jamais fait par le service workflow ni sur le manager : l'étape crée un **travail média**
(table `workflow_media_jobs`) pris par le service **transcoder du nœud media**, avec les mêmes conteneurs FFmpeg
dédiés, la même limite globale (12 au plus) et la même détection NVIDIA que les proxys. Tant que le travail attend
le service transcoder ou une place FFmpeg, l'étape est **en attente** (rien n'est encore fait) ; dès que le
traitement commence elle passe **en action** (avancement affiché dans le job) et reprend dès la fin du travail. Un service arrêté reprend le travail (signe de vie
au-delà de 3 min) ; une erreur passagère est retentée 3 fois. Un long transfert ou un conteneur sans
progression mesurable (gros fichier, transcription, script) donne aussi son signe de vie ; un travail repris 8 fois sans
aboutir passe en échec.

| Brique | Effet |
|---|---|
| **Transcoder** | produit un fichier. **Profil** (ProRes 422 HQ / 422 / LT / Proxy / 4444 en MOV, DNxHR HQ en MXF, DNxHR SQ en MOV, XDCAM HD422, H.264 web, H.264 4:2:2 10 bits, H.265, AV1 MP4 (8 et 10 bits) et WebM, VP9 WebM, FFV1 archivage, WAV broadcast, MP3 320) qui remplit tous les réglages ; en modifier un repasse en « Personnalisé ». L'éditeur ne propose que ce qui va ensemble : codecs permis par le conteneur, puis les réglages du codec choisi (profil ProRes ou DNxHR, formats de pixels, canaux et fréquences possibles) ; un choix devenu impossible prend le premier choix permis. Réglages : conteneur (MP4, MOV, MXF OP1a, MKV, WebM, MPEG-TS, WAV, MP3, M4A, FLAC, Ogg), vidéo (H.264, H.265, ProRes Proxy à 4444, DNxHR LB à 444, XDCAM HD422 1080i25, MPEG-2, VP9, AV1, FFV1, Motion JPEG, copie sans réencodage, aucune), qualité constante ou débit cible, préréglage, résolution (UHD à 360p, SD 16:9 anamorphique, personnalisée ; ajuster, remplir, étirer), cadence, format de pixels, désentrelacement, audio (AAC, PCM 16/24 bits, MP3, Opus, AC-3, FLAC, MP2, copie, aucun), débit, fréquence, canaux, pistes, normalisation de la sonie (EBU R 128, ATSC A/85, Web −16 LUFS), extrait (début, durée). H.264/H.265 4:2:0 sur NVIDIA (NVENC) si disponible, sinon processeur (bascule automatique). AV1 : toujours encodé par le processeur (SVT-AV1), plus lent que H.264. Les combinaisons impossibles sont refusées à l'enregistrement. Aucune option FFmpeg libre |
| **Contrôle qualité** | sorties **conforme** / **non conforme**, rapport détaillé dans le job : fichier lisible, pistes vidéo et son, durée min./max., codec, résolution, cadence, sonie intégrée et crête vraie (EBU R 128), **niveaux vidéo (EBU R 103)** — même analyse que le contrôle PAD : pixels RGB hors 20–984 (10 bits) après filtrage, trame par trame, tolérance en % de pixels par trame (1 % par défaut), sur toutes les trames ou une image par seconde (rapide, seulement sans contrôle des noirs ni des images figées) —, noirs, images figées, silences (seuils en secondes). Un seul passage FFmpeg |
| **Créer un asset** | nouvel asset à partir du fichier produit (ou de l'original, du proxy), dans le dossier du média ou un dossier choisi (droit de dépôt), titre selon un gabarit ; indexé, vignette et proxy comme un dépôt |
| **Copie physique** | asset indépendant : original et dérivés recopiés. Destination : dossier du média ou dossier choisi (original dans le stockage de Theia, copie côté serveur ; un original SMB/NFS est lu sur le partage), ou **un stockage SMB/NFS en lecture et écriture** où le propriétaire a le droit de dépôt (sous-dossier avec variables, nom déjà pris : échec, renommer ou remplacer) : l'original y est déposé sans jamais de fichier partiel, le nouvel asset est indexé dans le dossier de ce stockage et désigne ce fichier (le scan suivant le reconnaît) ; prêt aussitôt |
| **Copie virtuelle** | second asset qui **partage** le fichier original (aucune copie), avec ses propres métadonnées et son dossier ; dérivés recopiés |
| **Déposer sur un stockage** | copie un fichier (produit, original ou proxy) sur un stockage SMB/NFS **en écriture**, dans un sous-dossier et sous un nom choisis (gabarits) ; fichier caché temporaire, taille vérifiée, puis renommage : jamais de fichier partiel sous le nom final. **Le fichier déposé n'est pas indexé** : il reste sur le stockage sans devenir un média (pour cela : **Créer un asset** ou **Copie physique**), et n'est pas supprimé avec le média d'origine. Si le fichier existe : échec, renommer (« nom (2) ») ou remplacer. Stockages proposés : droit de dépôt sur leur dossier, ou stockages de playout autorisés pour « Send to ». **Tous les fichiers de la transcription** : SRT, WebVTT et texte d'un coup. **Où : à côté de l'original** : voir [Fichiers à côté de l'original](#fichiers-à-côté-de-loriginal) |
| **Écrire un fichier compagnon** | métadonnées du média (identité, technique, champs) en XML, JSON ou les deux, à côté de l'original et sous le même nom |

#### Fichiers à côté de l'original

Rien n'est écrit automatiquement : les sous-titres d'une **Transcription** restent des fichiers de travail, supprimés avec
le job. Pour les garder à côté du média, ajouter **Déposer sur un stockage** avec **Où : à côté de l'original** (même
dossier, nom exact de l'original : `film.mxf` → `film.srt`), ou **Écrire un fichier compagnon** pour les métadonnées.

- Le stockage SMB/NFS de l'original doit être **en lecture et écriture** et le propriétaire du workflow y avoir le droit de
  dépôt ; sinon l'étape échoue avec la raison et rien n'est écrit.
- Original dans le stockage de Theia (dépôt web) : le fichier est joint à la fiche du média (**Pièces jointes**).
- Un média de Theia n'est jamais remplacé par un fichier annexe, même avec « Remplacer ». Plusieurs fichiers : un seul nom
  déjà pris (choix « échec ») et aucun n'est écrit.
- Ces fichiers **ne deviennent pas des médias**, même une vidéo (proxy, transcodage) écrite à côté de l'original : le scan
  les ignore, aucun workflow n'est relancé. Les sous-titres, XML, JSON et rapports ne sont de toute façon jamais indexés.
- Job sur un subclip : le titre du segment est ajouté au nom.
- **Send to** : option **Sous-titres à côté** (SRT, WebVTT ou tous les formats produits), au nom du fichier livré. Sans
  sous-titre produit avant, l'étape échoue et rien n'est envoyé.

**Fichier courant** : « le dernier fichier produit par le workflow » est celui de la dernière brique terminée du job
qui en produit un (Transcoder, Rewrap, Pistes audio, Correction de sonie, Incrustation…). Les briques de livraison et les briques
avancées ignorent alors les fichiers qui ne sont pas des médias (sous-titres, rapport). Les fichiers de travail de toutes les briques (Transcoder, rewrap, timecode, conversion, incrustation, slate,
transcription, sidecar ; stockage objet, `workflow/<job>/…`) suivent **la même rétention que les autres jobs de Theia**
(Paramètres → Suppression des jobs, 30 jours par défaut) : supprimés avec le job, sauf s'ils sont devenus l'original d'un asset. Le
nettoyage (service workflow, toutes les 10 min) traite les travaux par lots de 200 enchaînés jusqu'à épuisement : après
une suppression de jobs en masse, tous leurs fichiers partent au même passage. Les jobs de
workflow terminés, leurs étapes et leurs travaux média sont purgés au même moment ; un job en cours ne l'est jamais.

Créer un asset, Copie physique et Copie virtuelle proposent **Continuer le job sur le nouvel asset** : les briques
suivantes agissent alors sur la copie.

### Intégrations (appel d'API et script)

**Appel d'API** : uniquement vers une adresse **sous un hôte autorisé** de **Paramètres → Hôtes d'API** (droit
« Paramètres → Gérer ») ; aucune adresse libre, donc aucune requête vers le réseau interne ou ailleurs.

- Hôte : nom, adresse de base (`https://api.exemple.org/v1`), authentification (aucune, jeton `Bearer`, jeton dans un
  en-tête, identifiant et mot de passe), vérification du certificat TLS.
- **Secret** : en écriture seule. Chiffré en base (Fernet, clé dérivée de `MAM_SECRET_KEY`), jamais renvoyé par
  l'API ni affiché (seul « secret enregistré »), jamais écrit dans les sorties des étapes ni dans les journaux.
  Champ vide à l'enregistrement : inchangé, sauf si le schéma, l'hôte ou le port de l'adresse change (à ressaisir, comme
  pour les canaux de notification) ; « Retirer le secret » : supprimé.
- Brique : méthode, chemin et corps (JSON ou texte) avec variables — insérées **échappées** (JSON, URL), elles ne
  peuvent ni casser le corps ni changer d'hôte ; l'adresse finale est revérifiée (même schéma, hôte, port, sous le
  chemin de base, aucun `..`). Pas de redirection suivie, réponse lue jusqu'à 1 Mo, délai de 1 à 30 s.
- Sorties **succès** (HTTP 2xx) et **échec**. Si « échec » n'est reliée à rien : hôte injoignable ou HTTP 5xx →
  nouvel essai (3 au plus), puis échec du job ; HTTP 4xx → échec du job. La réponse (statut, extrait, JSON) est
  gardée dans l'étape ; une valeur (`data.id`…) peut être écrite dans un champ de métadonnées.

**Script** : Python 3.12, **réservé aux comptes administrateurs** (vérifié à l'enregistrement et à chaque exécution).
Exécuté sur le **nœud media** dans un **conteneur jetable** créé par le lanceur FFmpeg : **aucun réseau par défaut**, système de
fichiers en lecture seule, utilisateur sans privilège (`cap_drop ALL`, `no-new-privileges`), CPU, mémoire et nombre de
processus limités, durée maximale (1 à 600 s, conteneur arrêté au-delà), avec le seul dossier du job monté. Le
lanceur n'accepte que l'enveloppe écrite par Theia (`python3 -I -B <dossier du job>/wrapper.py`). Sans conteneurs
dédiés (`FFMPEG_RUNNER=local`), les scripts sont refusés.

```python
# context["asset"] : id, code, title, filename, kind, fields, duration_seconds, media…
# context["steps"] : sorties des briques précédentes (ex. réponse d'un « Appel d'API »)
# context["file"]  : chemin du fichier demandé (original, proxy ou fichier produit), si demandé
result["fields"] = {"programme": context["asset"]["title"].upper()}   # écrit comme « Écrire des métadonnées »
result["message"] = "ok"                                              # affiché dans le job
result["data"] = {...}                                                # gardé dans l'étape (16 Ko au plus)
```

`print()` va dans le journal de l'étape. Une exception, un dépassement de durée ou de mémoire fait échouer l'étape
avec la raison.

**Accès réseau** (option de la brique, administrateurs seulement) : par défaut aucun. « Hôtes d'API déclarés » ou
« Internet » : le conteneur rejoint le réseau interne `mam-script-egress`, dont la **seule sortie** est le service
`script-proxy` (proxy HTTP/HTTPS, `HTTP(S)_PROXY` posés dans le conteneur). Identifiant propre au travail (signature
dérivée de `MAM_SECRET_KEY`) ; « Hôtes d'API déclarés » n'ouvre que les hôtes et ports de **Paramètres → Hôtes
d'API** ; « Internet » refuse toute adresse interne (privée, locale, lien local, métadonnées cloud). **Chaque
connexion** (hôte, port, octets, refus et raison) est journalisée (`workflow_script_call`) et listée dans l'étape.

### Variables, sorties personnalisées, sortie « échec », nouvelles tentatives

Panneau **Sorties, variables et nouvelles tentatives** de chaque brique :

- **Nom pour les variables** (`alias`) : les sorties de la brique deviennent `{var.<nom>.<clé>}` (ex.
  `{var.analyse.loudness}`), utilisables dans tous les textes des briques suivantes. La brique **Variable** crée
  `{var.<nom>}` (texte, nombre, oui / non), la brique **Transformer un texte** aussi. Variables vérifiées à
  l'enregistrement (nom inconnu : refus).
- **Sorties personnalisées** (8 au plus) : après la brique, la première condition vraie (égal, différent, contient,
  vide, non vide, >, ≥, <, ≤) choisit la sortie ; sinon, la sortie prévue par la brique.
- **Sortie « échec »** (toutes les briques d'action) : reliée, un échec définitif continue le job par ici au lieu de
  l'arrêter ; `{error.message}`, `{error.brick}` y sont disponibles (ex. **Notification**).
- **Nouvelles tentatives personnalisées** : nombre d'essais (1 à 10), premier délai, multiplicateur ; seules les
  erreurs passagères (stockage non monté, réseau, service indisponible) sont retentées.

**Créer un asset puis Transcoder** : quand « Transcoder » traite un asset créé plus haut dans le même job par
« Créer un asset » (option « Mettre à jour l'asset créé par ce workflow », cochée par défaut), le fichier de cet asset
est remplacé par le transcodage, puis réindexé : informations techniques, proxy et vignette viennent du nouveau
fichier. Un média existant, ou un asset qui partage le fichier d'un autre (copie virtuelle), n'est jamais modifié.

### Briques avancées

| Brique | Rôle |
|---|---|
| **Analyse** | propriétés techniques (conteneur, codecs, résolution, cadence, HDR, pistes, timecode) et sonie EBU R 128 en variables |
| **Rewrap** | change de conteneur sans réencoder l'image (MOV, MXF, MP4, MKV, TS), timecode gardé ; MXF : son converti en PCM 24 bits 48 kHz (seul accepté par le format) |
| **Timecode** | impose, décale ou reprend le timecode de départ, sans réencoder |
| **Conversion cadence et couleur** | 25 ↔ 29,97…, HDR PQ/HLG → SDR BT.709 (zscale + tonemap), BT.601 ↔ BT.709 |
| **Agrandir (upscale)** | résolution augmentée vers 720p, 1080p, 1440p ou 4K, proportions gardées ; ne réduit jamais |
| **Réduire (downscale)** | résolution diminuée (1440p à 360p), proportions gardées ; n'agrandit jamais |
| **Incrustation** | logo (média image), texte avec variables, timecode incrusté (BITC) |
| **Slate et mire** | mire SMPTE + 1 000 Hz, carton (variables), noir ; seul, devant le média, ou image PNG |
| **Silences, noirs et figés** | silencedetect / blackdetect / freezedetect, sorties « sans défaut » / « défauts » |
| **PSE (flashs) — indicatif** | filtre FFmpeg `photosensitivity` : « probablement conforme » / « à vérifier ». **Indicatif** : ni Harding, ni ITU-R BT.1702 |
| **Transcription** | Whisper (faster-whisper, MIT ; modèles base et small intégrés à l'image media), conteneur sans réseau sur le **GPU NVIDIA (CUDA), obligatoire** : la brique échoue avec la raison si aucun GPU n'est détecté (transcription d'essai du lanceur) ; SRT, WebVTT, texte ; texte écrit dans un champ (cherchable). Son lu par tranches de 10 min coupées sur un silence : la mémoire ne dépend pas de la durée du média ; **texte minuté** gardé sur la fiche (onglet **Transcription** : cliquer une phrase va à ce moment, recherche dans le texte) et cherchable dans Médias, si la brique lit l'original ou le proxy |
| **Transformer un texte** | extraire / remplacer / tester (expression régulière, module `regex`, **0,5 s** au plus), nettoyer, casse, date |
| **Notification** | courriel SMTP ou salon Matrix (canaux : **Paramètres → Notifications**, secrets chiffrés), texte avec variables |
| **Attendre un événement** | un fichier qui apparaît (taille stable) sur un stockage, ou un appel externe sur l'adresse `{hook.<nom>}` (signée, propre à l'exécution) ; sortie « délai dépassé » |
| **Créneau et cadence** | plage horaire (nuit, semaine…, fuseau) et au plus N jobs par heure ; les autres attendent |
| **Diviser en branches** / **Rejoindre les branches** | branches parallèles, puis attente de toutes |
| **Sous-workflow** | lance un workflow « Appelé par un autre workflow » sur le même média, avec variables ; attend sa fin (ou non) |
| **Pour chaque** | un sous-workflow par média d'une recherche enregistrée ou d'un dossier, ou par ligne d'une liste (`{var.item}`), N à la fois |

### Briques de livraison

| Brique | Rôle |
|---|---|
| **Conformité de livraison** | MediaConch (MediaArea, libre) contre un profil (PAD HD, web H.264, ProRes HQ, DNxHD) et / ou des règles en clair sur les champs MediaInfo, une par ligne : `Video Format = AVC`, `Audio SamplingRate >= 48000`, `Text absent`. Sorties « conforme » / « non conforme », rapport règle par règle |
| **Correction de sonie** | 2 passes EBU R 128 : mesure, gain linéaire si la crête vraie le permet, sinon gain + limiteur (suréchantillonné à 192 kHz), puis nouvelle mesure. Cibles : EBU R 128 (−23 LUFS / −1 dBTP), CST-RT-017 PAD (−23 / −3), ATSC A/85 (−24 / −2), web (−16), musique (−14) ou personnalisée. Image recopiée, son réencodé dans la même famille (PCM reste PCM). Sorties « dans la tolérance » / « hors tolérance » |
| **Sous-titres** | incruster (libass, taille, position, fond), intégrer comme piste sans réencoder l'image (MP4 / MOV : mov_text, MKV : SRT ; langue), ou convertir (SRT, WebVTT, TTML, ASS). Source : la dernière transcription, ou un média sous-titre de Theia (ID court) |
| **Empreinte (fixité)** | MD5, SHA-1, SHA-256 ou xxHash64 de l'original, du proxy, du dernier fichier produit ou de la copie déposée par « Déposer » ; écrite dans un champ et / ou comparée à une valeur attendue (`{asset.fields.md5}`) : sorties « identique » / « différente » |
| **Métadonnées depuis un fichier compagnon** | XML, JSON ou CSV du même nom à côté de l'original (stockage SMB/NFS) ou média de Theia ; une ligne `champ = chemin` par information (XML : `Programme/Titre`, `//Client`, `Programme/@id` ; JSON : `programme.titre` ; CSV : nom de colonne et ligne choisie par une colonne). 5 Mo au plus, DOCTYPE / ENTITY refusés |
| **Condition** | une condition par ligne, `{var.analyse.loudness} > -23`, `{asset.filename} contient PROMO`, `{var.qc.passed} = oui`, `{asset.fields.client} est renseigné` ; toutes (ET) ou au moins une (OU) ; sorties « vrai » / « faux » |
| **Marqueurs** | pose les défauts (noirs, figés, silences, contrôle qualité), les alertes PSE des briques précédentes et, si demandé, les changements de plan (détectés sur le worker) à leur timecode : sur la timeline du lecteur (fiche du média, clic = aller à l'instant) et / ou dans un champ texte. 500 au plus ; option : remplacer ceux déjà posés par le workflow |
| **Rapport** | PDF et / ou HTML de l'exécution : propriétés techniques, sonie, contrôle qualité, défauts, PSE, conformité, empreintes, marqueurs, étapes, verdict. Joint au média (fiche, **Pièces jointes**, téléchargement seulement) ou fichier de travail |

#### Conformité de livraison : profil et règles personnalisées

Tout se règle dans la brique : **Workflows** → ouvrir le workflow → cliquer sur la brique → panneau de droite.

- **Profil** : PAD HD, web H.264, ProRes HQ, DNxHD, ou **« Règles personnalisées seulement »** (au moins une règle).
- **Règles en plus** : une règle par ligne, contrôlées **avec** celles du profil choisi. Une règle d'un profil ne se
  retire pas : prendre « Règles personnalisées seulement » et recopier celles à garder.

Une règle s'écrit **Piste Champ Opérateur Valeur** :

| Partie | Valeurs |
|---|---|
| Piste | `General`, `Video`, `Audio`, `Text` (aussi `Image`, `Menu`, `Other`) |
| Champ | nom de champ MediaInfo : `Format`, `Width`, `FrameRate`, `BitDepth`, `SamplingRate`… |
| Opérateur | `=` `!=` `<` `<=` `>` `>=` |

`Audio présent` et `Text absent` contrôlent la présence d'une piste ; une ligne qui commence par `#` est un commentaire.
Exemple (MP4 H.264 1080p25, son AAC) :

```
General Format = MPEG-4
Video Format = AVC
Video Width = 1920
Video Height = 1080
Video FrameRate = 25.000
Audio Format = AAC
Audio SamplingRate = 48000
Text absent
```

Une règle mal écrite empêche l'enregistrement du workflow, avec le numéro de la ligne. Les règles sont propres à la
brique : pour un autre workflow, les recopier. Le profil PAD de **Send to** (CST-RT-040) n'est pas modifiable.

**Send to** avec **PAD** coché : option **Rapport du workflow à côté** (PDF ou HTML, `<nom>_rapport.pdf`), celui
d'une brique « Rapport » précédente, sinon produit pour l'envoi ; déposé avec le fichier et les métadonnées.

### Réglages et syntaxe des briques

Tout se règle dans le panneau de droite, brique choisie, en modification. **Fichier** (ou Source) : l'original, le proxy ou
le dernier fichier produit par le workflow. Les briques qui produisent un fichier ont un **nom de fichier** (vide : nom du
média, variables permises).

| Brique | Réglages (défaut) |
|---|---|
| **Analyse** | propriétés seulement, ou avec la sonie (défaut) |
| **Rewrap** | conteneur (MOV), garder les sous-titres (non). Un codec refusé par le conteneur fait échouer la brique |
| **Timecode** | imposer (`10:00:00:00`), décaler (`HH:MM:SS:II`, vers l'avant ou l'arrière) ou reprendre celui de la source ; `HH:MM:SS;II` : drop frame |
| **Conversion cadence et couleur** | cadence ; méthode : images dupliquées / supprimées (net, défaut), fondu, interpolation de mouvement (lent) ; couleur ; courbe HDR → SDR (Hable, Möbius, Reinhard) et luminance SDR (100 nits) ; format de sortie (H.264 web) |
| **Agrandir (upscale)** | taille (1080p), méthode Lanczos (défaut), spline ou bicubique, netteté ajoutée (aucune), format de sortie (H.264 haute qualité ; H.265, H.265 10 bits, AV1 8 et 10 bits, ProRes, DNxHR, FFV1). Filtre du processeur, jamais celui de la carte. Agrandir ne crée pas de détails absents de la source. Source déjà aussi grande : taille gardée, fichier réencodé au format choisi |
| **Réduire (downscale)** | taille (720p), méthode et format de sortie comme ci-dessus. Source déjà aussi petite : taille gardée, fichier réencodé |
| | Pour les deux : cadre tourné pour une image verticale, images entrelacées désentrelacées, son gardé au même niveau, variables `width`, `height` et `resized` |
| **Incrustation** | logo (ID court d'une image, PNG transparent de préférence ; largeur 12 %, opacité 80 %), texte (taille 4 %), timecode ; position de chacun, marge, fond sombre ; format de sortie (H.264 web) |
| **Slate et mire** | seul (défaut), collé devant le média ou image PNG ; texte du carton, une ligne par information ; mire (30 s) avec 1 000 Hz à −18 dBFS, carton (10 s), noir (2 s) ; image et cadence (1080, 25) ; format (ProRes 422 HQ) |
| **Silences, noirs et figés** | durée tolérée de chaque défaut (2 s ; 0 : non contrôlé), seuil du silence (−60 dB) |
| **PSE** | sensibilité (normale, stricte, tolérante), fenêtre d'analyse (30 images) |
| **Transcription** | langue (détection automatique), modèle (base, ou small : plus précis, plus lent), fichier produit (SRT, WebVTT, texte), champ où écrire le texte, ignorer les passages sans parole (oui) |
| **Sous-titres** | opération, sous-titres (dernière transcription, ou ID court d'un média), langue de la piste ; incrustés : taille, position, marge, fond |
| **Correction de sonie** | norme (EBU R 128), tolérance (1 LU), conteneur ; « Cible personnalisée » : sonie et crête vraie au choix |
| **Empreinte** | algorithme (MD5), calculer ou vérifier ; valeur attendue : `{asset.fields.md5}` ou `{var.<nom>.hash}` |
| **Marqueurs** | défauts (oui), alertes PSE (oui), changements de plan (non ; sensibilité 40 %, plus bas : plus de plans) ; posés dans le lecteur, un champ ou les deux ; remplacer ceux déjà posés par ce workflow (oui) |
| **Rapport** | PDF, HTML ou les deux ; titre ; lister toutes les étapes ; joindre au média (oui) |
| **Notification** | canal ; destinataires séparés par des virgules et objet (courriel) ; message |
| **Attendre un événement** | fichier : stockage, chemin (`retours/{asset.code}.mxf`), taille stable depuis 30 s ; ou appel externe : nommer la brique pour obtenir `{hook.<nom>}` ; délai maximal (24 h ; 0 : sans limite) |
| **Créneau et cadence** | début et fin (20:00 à 06:00 ; peut passer minuit), jours (tous, semaine, week-end), fuseau (Europe/Paris), jobs par heure (0 : sans limite) |
| **Sous-workflow** | workflow appelé, variables transmises, attendre sa fin (oui) |
| **Pour chaque** | recherche enregistrée, dossier ou liste (une valeur par ligne) ; workflow lancé ; variables transmises ; en même temps (2, 10 au plus) ; nombre maximal (100). Sorties « tous réussis » / « au moins un échec » |

**Pistes audio**, une ligne par piste de sortie (32 au plus). Les canaux de la source sont numérotés à partir de 1, toutes
ses pistes à la suite : `1+2` piste stéréo, `3` piste mono, `1+2+3+4+5+6` piste 5.1, `stereo` mixage de tous les
canaux, `silence` piste muette. Pour passer la VO (canaux 3 et 4) devant la VF :

```
3+4
1+2
```

**Condition**, une par ligne, opérateur entouré d'espaces. Opérateurs : `=` `!=` `>` `>=` `<` `<=`, `contient`,
`ne contient pas`, `commence par`, `finit par`, `est vide`, `est renseigné`, `est vrai`, `est faux`. Nombres : `12,5`
ou `12.5` ; durées : `HH:MM:SS`.

```
{var.analyse.loudness} > -23
{asset.filename} commence par PROMO
{asset.fields.client} est renseigné
```

**Transformer un texte** : le résultat va dans la variable choisie (`code` donne `{var.code}`). Extraire garde le 1er
groupe entre parenthèses (`^\d{4}_([A-Z0-9]+)_` sur `2026_TF1_Emission_04.mxf` donne `TF1`) ; Remplacer accepte `\1` pour
ce groupe ; dates : `%d` jour, `%m` mois, `%Y` année, `%H` heure, `%M` minute.

**Métadonnées depuis un fichier compagnon**, une ligne `champ = chemin` (clé du champ à gauche) :

| Format | Exemples de chemin |
|---|---|
| XML | `Programme/Titre`, `//Titre` (n'importe où), `Programme/@id` (attribut), `Item[2]/Nom` |
| JSON | `programme.titre`, `items.0.nom` |
| CSV | nom de la colonne ; la ligne est la première, ou celle dont la colonne choisie vaut la valeur cherchée |

**Variables transmises** (Sous-workflow, Pour chaque), une ligne `nom = valeur` : `client = {asset.fields.client}` se lit
`{var.client}` dans le sous-workflow.

Un **projet de montage** (`.prproj`, `.aep`, `.aepx`, `.drp`) ne passe dans aucun workflow ([ingest.md](ingest.md#projets-de-montage)).

### Briques qui lisent le proxy

Marqueurs, OCR et toute brique réglée sur « Le proxy » : si le proxy du média n'est pas encore prêt (file chargée), l'étape reste
**en attente**, 12 h au plus. Proxy en échec ou retiré de la page Jobs : l'étape échoue avec la raison.

### Workflows sur un subclip

Bouton **Workflow** sur chaque subclip de la fiche (droit `workflows.run`), ou
`POST /workflows/{id}/runs {"subclip_id": "…"}` : le job porte sur le média parent mais les traitements (analyse,
transcodage, contrôle qualité, défauts, PSE, sonie, transcription, sous-titres, plans) ne lisent que le segment ;
les marqueurs sont recalés sur le timecode du média parent ; **Send to** livre le subclip (le PAD ou le format pivot,
jamais l'original entier ; nom du fichier d'après le titre du subclip). Les briques qui copient l'original (Copier,
Déposer, Empreinte, Conformité) portent sur le fichier entier. Les sous-workflows lancés sur le même média héritent
du subclip.

Boucles : un workflow ne peut pas se relancer lui-même, directement ou par un autre (refus à l'enregistrement), et
la profondeur d'appel est limitée à 5. Contrôle qualité, défauts et PSE : bouton **Rapport (.txt)** dans le job
(`GET /workflow-runs/{run}/steps/{step}/report?format=txt|json`). **Send to** : option **Métadonnées à côté**
(JSON ou XML du même nom que le fichier livré).

Adresse de rappel : `POST https://<theia>/workflow-hooks/<exécution>/<brique>?sig=…` (corps JSON de 64 Kio au plus,
devient `{var.<nom>.<clé>}`) ; l'adresse publique vient de `MAM_PUBLIC_URL` (en production : `https://MAM_HOST`).
Qui la connaît peut faire avancer le job : dans le détail d'une exécution, elle n'est montrée qu'avec `workflows.manage`.

### Validation par une personne

Les jobs en attente de décision apparaissent en tête de la page **Workflows** (**À valider**), avec la question,
le média et le délai. **Valider** ou **Refuser** (commentaire facultatif) : le job repart dans la seconde par la
sortie choisie. Une seule décision par étape. Droit `workflows.approve` (« Workflows : valider ») requis, avec la
lecture du média ; pour voir la page, `workflows.view` aussi.

Un workflow a **un seul déclencheur**, au moins une brique d'action reliée, **50 briques** au plus et **aucune
boucle** (un lien ne peut pas revenir vers une brique déjà passée). Les paramètres et les liens sont validés à
l'enregistrement : dossier inaccessible, champ inconnu, destination non autorisée, lien impossible ; la brique en
cause est entourée de rouge sur le canevas et le message s'affiche dans son panneau.

## Créer un workflow

**Liste de gauche** : recherche par nom ou description ; glisser un workflow (ou Alt + ↑ / ↓) change sa place. L'ordre est enregistré et
le même pour tous (droit `workflows.manage`) ; un nouveau workflow arrive à la fin. Il ne change pas l'ordre d'exécution des jobs, qui
dépend de leur priorité.

**Exporter / Importer** : « Exporter » (barre du workflow) télécharge le workflow en JSON (`*.theia-workflow.json` :
briques, liens, positions, noms, sorties personnalisées, nouvelles tentatives). « Importer » (en-tête de la page)
l'ouvre comme **brouillon désactivé** nommé « … (importé) » : rien n'est enregistré avant « Enregistrer », qui le
valide comme un nouveau workflow (dossiers, stockages, champs et hôtes de cette installation, droits du compte) ; les
briques à corriger sont entourées de rouge.

1. **Workflows → Nouveau workflow** (droit `workflows.manage`). Le canevas s'ouvre avec un déclencheur.
2. Choisir le déclencheur et ses paramètres dans le panneau de droite.
3. **Poser des briques** : chercher si besoin (champ **Rechercher une brique** : nom, section ou description ; les briques sont rangées en sections repliables, chacune avec sa couleur, reprise sur le canevas : Déclencheurs, Fichiers et médias, Métadonnées, Conversion, Habillage et sous-titres, Analyse et contrôle, Livraison et échanges, Logique et variables), puis glisser une brique de la palette (à gauche) sur le canevas, ou cliquer dessus pour
   l'ajouter et la relier après la brique choisie.
4. **Relier** : tirer la pastille de droite d'une brique (sa sortie) vers une autre brique, ou utiliser « Relier
   à… » dans le panneau. Un lien se choisit d'un clic et se retire avec Suppr ; une brique aussi.
5. **Enregistrer**. Décocher **Actif** pour préparer un workflow sans qu'il se déclenche.

Le canevas se déplace en tirant le fond, se zoome à la molette ou avec − / + ; **Ajuster** montre tout le workflow.
Clavier : Tab pour aller de brique en brique, flèches pour déplacer la brique choisie, Suppr pour la retirer.

**Modifier** les briques ou les liens crée une nouvelle version : les jobs en cours gardent la leur (copie du
graphe au lancement). Déplacer seulement des briques sur le canevas ne change pas la version.

**Jonctions** : une brique où arrivent plusieurs liens s'exécute **une seule fois**, quand toutes les branches qui
peuvent encore l'atteindre y sont arrivées (état « en attente des branches »). Une branche abandonnée n'est pas
attendue.


**Sélection et presse-papiers** : Maj ou Ctrl + clic ajoute ou retire une brique de la sélection, Maj + glisser sur
le fond trace un rectangle de sélection, Ctrl+A choisit tout. La sélection se déplace d'un bloc (souris ou flèches),
**Suppr** la supprime, **Ctrl+C** / **Ctrl+X** / **Ctrl+V** copient, coupent et collent les briques avec leurs
réglages et les liens entre elles (collage sous la souris, aussi d'un workflow à l'autre dans le même onglet ;
Ctrl+C marche aussi en consultation). Le déclencheur n'est ni copié ni supprimé. Échap désélectionne.

## Jobs (exécutions)

Chaque déclenchement crée un **job** qui avance de brique en brique. Le canevas du workflow choisi montre en
direct (rafraîchi toutes les 2,5 s) le nombre de jobs sur chaque brique (en attente, en action, en pause, en
échec) et anime chaque passage d'une brique à la suivante par un point qui suit le lien (désactivé si le système
demande moins d'animations). **Choisir une brique** affiche dans le panneau de droite les médias qui s'y trouvent
(état, depuis quand, avancement d'un transcodage…) : le titre ouvre le média, « voir le job » ouvre son détail. Les liens
de la brique choisie sont en **surbrillance** : sorties en trait plein, entrées en tirets.

Sous le canevas, le tableau **Jobs** (bouton **Masquer les jobs** / **Afficher les jobs**, choix mémorisé par le
navigateur ; masqué, le canevas prend toute la hauteur de l'écran) liste les plus récents : média, état, **étapes avant la fin** (la plus longue
branche restante), briques où se trouve le job, erreur. Le chevron ouvre le détail des étapes et colore le chemin
suivi par ce job sur le canevas.

Les panneaux de gauche (liste des workflows, ou briques en modification) et de droite (**À propos** / détails de la
brique) se **replient** par leur bouton chevron, ou au clavier avec **E** (gauche) et **D** (droite), hors saisie, pour
laisser toute la largeur au canevas ; le choix est mémorisé par le navigateur.

| État | Sens |
|---|---|
| En attente | le job attend son tour, un service (transcoder) ou une place FFmpeg (ou, sur une jonction, les autres branches) : aucune action n'est encore faite |
| En action | une brique travaille |
| En pause | attente d'un délai (brique Attendre) ou d'un nouvel essai |
| Terminé | toutes les branches terminées, ou brique Fin « terminé » |
| En échec | une brique a échoué (les autres branches sont abandonnées) : **Relancer** reprend la brique en échec et les branches abandonnées ; les étapes réussies ne sont pas refaites. **Supprimer** (après confirmation) efface le job et ses étapes, sans toucher au média ; **Supprimer les jobs en échec** les efface tous (ceux du workflow choisi) ; les fichiers de travail des briques partent au nettoyage suivant |
| Abandonné | **Annuler**, ou branche arrêtée par une brique Fin ou par l'échec d'une autre branche |

Les jobs terminés sont supprimés après la durée choisie dans **Paramètres → Suppression des jobs** (30 jours par défaut ; purge horaire de l'indexer) ; le workflow
reste. Supprimer un workflow supprime son historique (refusé tant qu'un job est en cours).

**Historique d'une brique** : sous les médias présents, la brique choisie liste les 50 derniers médias qui y sont
passés, avec le résultat, le **temps passé dans la brique** (attente comprise), la date de sortie et le temps passé dans
la **brique précédente** (« Avant : … »), aussi indiqué pour les médias présents. Sur le déclencheur : les jobs lancés. Dans
le détail d'un job, chaque étape affiche son temps ; après **Relancer**, il repart de la relance. L'historique suit la
suppression des jobs de workflow.

**Annuler** arrête aussi ce qui est déjà lancé : le conteneur FFmpeg, Whisper ou Script du job est arrêté en quelques
secondes et sa place sert au job suivant ; les travaux en attente et les sous-workflows que le job attend sont annulés. Un
sous-workflow lancé sans attendre, un envoi « Send to » déjà créé et une copie de fichier déjà commencée continuent.

**Supprimer des jobs** : dans la liste **En échec** ou **Annulés**, un par un, par les cases à cocher (**Supprimer la
sélection**), ou tous à la fois. Mêmes cases à cocher sur la page **Jobs**, liste **En échec** (vignettes, proxys, envois). La
liste **Tous** ne propose aucune suppression. Les médias ne sont pas touchés.

API : `GET /workflows/{id}/nodes/{brique}/history` (`limit`, 200 au plus), `GET /workflows/{id}/live` (jobs par brique et passages des 20 dernières secondes),
`GET /workflow-runs` (`state`, `steps_done`, `steps_left`, `current`), `DELETE /workflow-runs/{id}` (job en échec
ou annulé, 409 sinon) et `POST /workflow-runs/delete-failed` (`workflow_id` facultatif, `status` : `failed` par défaut ou
`cancelled` ; droit `workflows.manage`).

### Priorité

Colonne **Priorité** du tableau des jobs (droit `workflows.manage`) : **Urgent**, **Élevé**, **Moyen** ou **Aucun** (par
défaut), modifiable tant que le job n'est pas terminé. Les étapes et les traitements d'un job prioritaire passent avant ceux
qui attendent avec une priorité plus basse ; à priorité égale, le job le plus ancien d'abord. Un traitement déjà commencé
n'est jamais interrompu. Les sous-workflows suivent la priorité du job qui les a lancés.

La même colonne existe dans la page **Jobs** pour les vignettes, proxys, formats pivot et envois « Send to » (droit
`jobs.retry` et modification sur le dossier). Les traitements des médias, ceux des workflows et les envois ont chacun leur file. Quand
toutes les places FFmpeg sont prises, les traitements des médias et des workflows attendent ensemble : la place libérée va à la
priorité la plus haute, puis à la demande la plus ancienne (voir « Attente d'une place » dans
[media-processing.md](media-processing.md)).

## Droits

| Droit | Ouvre |
|---|---|
| `workflows.view` | page Workflows : workflows, exécutions et leurs étapes |
| `workflows.manage` | créer, modifier, activer, supprimer, lancer (bouton ou clic droit « Envoyer vers un workflow… »), relancer, annuler |
| `workflows.run` | seulement lancer un workflow actif sur un média lisible (bouton « Lancer », « Envoyer vers un workflow… », subclip) ; compris dans `workflows.manage`. Les briques agissent avec les droits du **propriétaire** du workflow : la personne peut donc déclencher une action qu'elle n'aurait pas le droit de faire elle-même |
| `workflows.approve` | valider ou refuser les jobs en attente de décision (brique « Validation par une personne ») |

Non attribués par défaut (administrateurs : toujours). Voir [Utilisateurs et droits](access-control.md#droits-sur-les-outils-et-les-actions).

**Avec quels droits les actions s'exécutent** : ceux du compte qui a **enregistré** les briques (le propriétaire,
affiché sur la carte). Ils sont vérifiés à l'enregistrement **et revérifiés à chaque étape** : un droit retiré
entre-temps (dossier, « Send to »), un compte désactivé ou supprimé font échouer l'étape avec la raison, sans
aucun effet. Un workflow ne permet donc jamais de faire plus que son propriétaire. Pour en changer, il suffit qu'un
autre compte réenregistre les briques.

Les exécutions affichées sont limitées aux médias que l'on peut lire. Chaque action est inscrite au journal
d'audit comme si elle venait de l'interface (`asset_moved`, `asset_fields_updated`, `asset_send_requested`), au nom
du propriétaire et avec l'identifiant du workflow et de l'exécution ; la gestion des workflows aussi
(`workflow_created`, `workflow_updated`, `workflow_deleted`, `workflow_run_started`, `workflow_run_retried`,
`workflow_run_cancelled`, `workflow_run_deleted`, `workflow_runs_deleted`).

## Fiabilité

- **Jamais perdue, jamais en double** : l'exécution est créée **dans la même transaction** que la fin de
  l'indexation, avec une clé unique par workflow et par version du fichier. Rejouer l'indexation ne crée rien.
- **Une étape, une fois** : le service prend une étape prête avec `SELECT … FOR UPDATE SKIP LOCKED`, exécute
  l'action dans la même transaction que « étape terminée » et « briques suivantes prêtes » (une étape par brique et
  par job : une jonction n'est jamais exécutée deux fois). Arrêt brutal au milieu :
  rien n'est validé, l'étape est reprise. Plusieurs fils ou réplicas ne prennent jamais la même étape (vérifié sur
  PostgreSQL 18 : 4 fils, 60 exécutions de 3 étapes, chaque étape exécutée une seule fois).
- **Échec sans trace** : en cas d'erreur, la transaction est annulée (l'action ne laisse rien), puis l'échec est
  noté. Erreur passagère (base, réseau) : nouvel essai après 30 s, 60 s… (`WORKFLOW_MAX_ATTEMPTS`, 3 par défaut) ;
  erreur définitive (droit, média supprimé, valeur refusée) : échec immédiat.
- **Boucle** : un média qui passe plus de 5 fois en 5 minutes dans le même workflow est arrêté. Le passage de trop apparaît en échec avec
  la raison « boucle détectée » (un seul job, même si les lancements continuent) ; « Relancer » reste possible. Nombre, durée et
  activation : Paramètres → **Boucles de workflows**.
  - Comptés : Média prêt, Recherche enregistrée, Webhook (réponse 429), Watch folder (fichier redéposé sans fin : il n'est plus
    importé tant qu'il ne change pas).
  - Pas comptés : lancements à la main, planifiés, sous-workflows.
  - Un workflow dont la copie ou le nouvel asset le relance est reconnu aussi, même s'il est lent : les médias créés à la suite les uns
    des autres sont comptés sans limite de durée. Plusieurs médias tirés d'un même original ne sont pas une boucle.
  - Pas reconnu : un workflow qui dépose dans son propre watch folder un fichier au **nom différent** à chaque fois.
- **Service arrêté** (Redis ou MinIO) : l'étape attend son retour sans user un essai, et le travail interrompu est refait. Détail
  par service : [déploiement, « Quand un service s'arrête »](deployment.md#quand-un-service-sarrête).
- **Ordre** : les exécutions les plus anciennes passent d'abord.

## Charge

Le moteur ne fait que des requêtes courtes en base ; le travail lourd (Send to, transcodage, contrôle qualité,
copies, dépôt) est confié au service transcoder du nœud media, dans des conteneurs FFmpeg dédiés. Il tourne sur un **nœud media** (Swarm), limité à 0,25 CPU et 384 Mo par défaut
(`WORKFLOW_CPUS`, `WORKFLOW_MEMORY`), et n'ajoute
à l'indexation qu'une requête sur les workflows actifs par média prêt. Sans workflow, rien ne change pour le reste de
Theia.

### Passages regroupés

Sur les longues vidéos, le décodage et l'encodage prennent presque tout le temps. Le moteur en évite, sans rien changer au
workflow :

- **Encodages qui se suivent** : « Transcoder », « Convertir », « Incruster », « Agrandir » ou « Réduire », suivie d'une de ces
  briques réglée sur « Le dernier fichier produit ». La première se termine aussitôt (« fait dans le même encodage que
  la brique suivante »), la dernière fait tout en un seul encodage. L'image est aussi plus fidèle : une compression de moins.
  Le fichier intermédiaire n'existe alors pas. Les briques restent séparées dès qu'il peut servir ailleurs : autre suite,
  sortie « Échec » reliée, sorties personnalisées, variables de la brique utilisées plus loin, branche parallèle qui prend le
  dernier fichier produit ; de même pour HDR → SDR, un intermédiaire XDCAM, des réglages de son contraires, un
  « Transcoder » qui coupe un extrait ou ne garde qu'une piste son.
- **Analyses du même fichier** (l'original ou le proxy) : PSE, « Contrôle qualité », « Silences, noirs et figés », « Analyser » avec la sonie, changements de
  plan des marqueurs. La première fait aussi celles que le job atteindra à coup sûr ; les suivantes trouvent leur résultat prêt.
  Elle dure donc plus longtemps, l'ensemble beaucoup moins. Mêmes mesures qu'une analyse seule. Jusqu'à la Full HD. Le contrôle des couleurs (gamut EBU R 103) du « Contrôle qualité » est calculé par le
  **GPU (OpenCL)** s'il est utilisable, sinon par le processeur, avec le même résultat ; un échec du GPU refait l'analyse sur processeur.

Un passage regroupé qui échoue est refait brique par brique. Mesures sur un Xeon W3550 et une GTX 1050 Ti (720p) : conversion
et incrustation 28,6 → 17,1 s, quatre analyses 20,3 → 12,2 s.

## Réglages

| Variable | Défaut | Rôle |
|---|---|---|
| `WORKFLOW_CONCURRENCY` | 4 | étapes exécutées en même temps par réplica |
| `WORKFLOW_POLL_SECONDS` | 1 | attente entre deux lectures de la file d'étapes quand elle est vide (délai de démarrage d'une étape) |
| `WORKFLOW_MAX_ATTEMPTS` | 3 | essais d'une étape en erreur passagère |
| `WORKFLOW_SEARCH_SECONDS` | 30 | intervalle d'évaluation des recherches enregistrées (déclencheur « Recherche enregistrée », 5 s au moins) |
| `WORKFLOW_MEDIA_CONCURRENCY` | 2 | travaux média en parallèle par réplica du **transcoder**, exécution la plus ancienne d'abord ; un fil de plus est réservé aux travaux sans FFmpeg (copie, empreinte, sidecar, suppression) |
| `WORKFLOW_GROUPING` | 1 | encodages qui se suivent et analyses d'un même fichier faits en un seul passage (voir « Passages regroupés ») ; 0 : une brique, un passage |
| `WORKFLOW_SOURCE_CACHE_GB` | 50 | sources gardées sur le nœud media entre deux briques (Gio, dans le volume de travail) : un gros fichier n'est copié qu'une fois depuis le stockage objet, puis partagé en lecture seule entre les briques, la vignette, le proxy et le format pivot. Un fichier produit par une brique est gardé de la même façon pour la suivante. Relu si le fichier change ; supprimé après 15 min sans usage ; jamais moins de 10 Gio libres. 0 : relu à chaque brique. La brique Script reçoit toujours sa propre copie |
| `WORKFLOW_FILES_DAYS` | `JOBS_RETENTION_DAYS` (30) | conservation des fichiers produits par les briques après la fin du job (à ne régler que pour une durée différente des jobs ; sans effet dès que Paramètres → Suppression des jobs est enregistré). Les fichiers **intermédiaires** (une vidéo reprise par une brique suivante, qui en a fait une autre) partent 24 h après la réussite du job, sauf si les fichiers sont gardés sans limite (0) |
| `WORKFLOW_REPLICAS`, `WORKFLOW_CPUS`, `WORKFLOW_MEMORY` | 1, 0.25, 384M | Swarm : réplicas et limites du service |
| `MAM_PUBLIC_URL` | `https://MAM_HOST` (prod) | adresse publique (adresses de rappel `{hook.<nom>}`) |
| `FFMPEG_CONTAINER_CPUS_LARGE`, `FFMPEG_CONTAINER_MEMORY_LARGE` | 2, 3g | grand conteneur (transcription) ; compte double dans la limite de conteneurs |
| `SCRIPT_EGRESS_NETWORK`, `SCRIPT_PROXY_URL` | `mam-script-egress`, `http://script-proxy:3128` | accès réseau des scripts |

Logs : `service="workflow"` dans Loki (événements `workflow_step_succeeded`, `workflow_run_failed`…), métriques
du processus sur le port 9100 (Prometheus, `app="workflow"`).

## Ajouter une brique

Une brique est déclarée dans `mam/workflows/bricks.py` : sa description (clé, libellé, icône, paramètres typés :
`folder`, `bool`, `choice`, `fields`, `field`, `storage`, `deposit_storage`, `api_endpoint`, `saved_search`, `naming`, `text`, `template`, `code`, `number` ;
`when` pour n'afficher un paramètre que selon la valeur d'un autre), sa place dans la palette (`PALETTE`, section et rang ; couleur `.wf-tone-N`) et
ses **sorties** (une par défaut ; plusieurs, par exemple « conforme » / « non conforme », la fonction renvoyant
`{"_port": "<sortie>"}`), une fonction de **validation** (appelée à
l'enregistrement avec les droits de l'auteur) et une fonction d'**exécution** (avec les droits du propriétaire,
dans la transaction de l'étape ; `BrickError` pour un échec, `Postpone` pour reprendre plus tard ; ce qui est
irréversible — file de tâches, fichiers — dans `ctx.after_commit`, exécuté après la validation). L'interface lit
le catalogue (`GET /workflows/bricks`) : la nouvelle brique apparaît dans la palette sans autre changement.
Travail lourd : `await_job` (mam.workflows.media_bricks) le confie au service transcoder (mam.workflows.media).
Tests : `tests/test_workflows.py`, `tests/test_workflow_media.py`, `tests/test_workflow_integrations.py`.
