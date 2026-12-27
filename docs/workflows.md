# Workflows

[← Retour au README](../README.md)

Un **workflow** automatise un traitement répétitif. On pose des **briques** sur un canevas et on les relie : un
**déclencheur** dit quand il démarre, les autres briques disent quoi faire. Une brique peut avoir plusieurs suites, qui
s'exécutent en parallèle.

> Exemple : quand une vidéo est prête dans *Rushes*, renseigner le programme *Journal*, la classer dans *Prêts*, puis
> l'envoyer au playout.

| Je veux… | Section |
|---|---|
| faire mon premier workflow | [Créer un workflow](#créer-un-workflow) |
| suivre, relancer ou annuler un job | [Jobs](#jobs-exécutions) |
| savoir ce que fait une brique | [Les briques](#briques) |
| utiliser une valeur d'une brique dans une autre | [Variables et sorties](#variables-sorties-et-nouvelles-tentatives) |
| appeler Theia depuis un autre logiciel | [Webhook](#déclencher-par-un-webhook) |
| savoir qui a le droit de quoi | [Droits](#droits) |
| régler le moteur | [Réglages](#réglages) |

## Créer un workflow

1. **Workflows → Nouveau workflow** (droit `workflows.manage`).
2. Choisir le **déclencheur** et ses réglages dans le panneau de droite.
3. **Ajouter des briques** : les glisser depuis la palette de gauche, ou cliquer dessus. Le champ de recherche cherche dans
   leur nom, leur section et leur description. Les briques pointues (Fichier maître, TAMS, Script…) sont en bas, dans **Avancé**. Les sections sont
   repliées à l'ouverture ; une recherche montre directement les briques trouvées, et **Entrée** ajoute celle
   dont le nom correspond le mieux.
4. **Relier** : tirer la pastille de droite d'une brique vers la suivante, ou utiliser **Relier à…**.
5. **Enregistrer**. Décocher **Actif** pour préparer un workflow sans qu'il se déclenche.

Tout est vérifié à l'enregistrement : une brique à corriger est entourée de rouge, et le message est dans son panneau.

**Règles** : un seul déclencheur, au moins une action, 50 briques au plus, et aucun lien vers une brique déjà passée. Une brique
où arrivent plusieurs liens s'exécute **une seule fois**, quand toutes les branches encore actives y sont arrivées.

**Mes changements ne sont pas pris en compte ?**

- Un job garde le workflow **tel qu'il était enregistré à son lancement**. Modifier ne change pas les jobs déjà lancés : en lancer un nouveau.
- **Relancer** un ancien job reprend aussi son ancienne version.
- Une brique posée sans lien est enregistrée, mais **jamais exécutée** : la relier à la précédente et à la suivante.

### Gestes utiles

| Geste | Effet |
|---|---|
| Tirer le fond, molette, **Ajuster** | se déplacer, zoomer, tout voir |
| Maj ou Ctrl + clic, Maj + glisser, Ctrl + A | sélectionner plusieurs briques |
| Ctrl + C, X, V | copier, couper, coller, même d'un workflow à l'autre |
| Suppr, flèches, Tab | supprimer, déplacer, passer à la brique suivante |
| **E** / **D** | replier le panneau de gauche / de droite |

### Ranger et partager

- **Ordre de la liste** : glisser un workflow, ou Alt + ↑ / ↓. L'ordre est commun à tous et ne change pas l'exécution des jobs.
- **Exporter** télécharge le workflow en JSON, sans aucun secret. **Importer** l'ouvre comme brouillon désactivé, à vérifier puis à
  enregistrer.

## Jobs (exécutions)

Chaque déclenchement crée un **job** qui avance de brique en brique. Le canevas montre en direct où sont les jobs ; choisir une
brique affiche les médias qui s'y trouvent et ses 50 derniers passages, avec leur issue et le temps passé.

| État | Sens |
|---|---|
| En attente | attend son tour, un service ou une place FFmpeg |
| En action | une brique travaille |
| En pause | attend un délai, une décision, un événement ou un nouvel essai |
| Réussi | toutes les branches sont finies |
| En échec | une brique a échoué ; les autres branches sont abandonnées |
| Abandonné | annulé, ou arrêté par une brique Fin |

- **Relancer** reprend à la brique en échec, avec la version du workflow au lancement ; ce qui a réussi n'est pas refait.
- **Annuler** arrête en quelques secondes les traitements en cours et les sous-workflows attendus. Un envoi « Send to » déjà créé ou
  une copie déjà commencée continuent.
- **Supprimer** : dans les listes **En échec** et **Annulés**, un par un, par sélection ou tous à la fois. Les médias ne sont pas touchés.
- **Réussi** veut dire que la brique a fait son travail : un contrôle qualité réussi peut avoir trouvé un défaut, à lire dans son rapport.
- **Conservation** : les jobs finis partent après la durée de **Paramètres → Suppression des jobs** (30 jours par défaut).

### Priorité

**Urgent**, **Élevé**, **Moyen** ou **Aucun** (par défaut), modifiable tant que le job n'est pas terminé. Un job prioritaire passe avant ceux
qui attendent, sans interrompre un traitement commencé ; à priorité égale, le plus ancien d'abord (les proxys et vignettes des médias déposés ont 30 min d'avance sur les briques). Les sous-workflows suivent la priorité du
job qui les a lancés. La page **Jobs** a la même colonne pour les proxys, vignettes, pivots et envois.

### Validation par une personne

La brique **Validation par une personne** met le job en pause. Il apparaît en tête de la page Workflows, dans **À valider**, avec la question et
le délai. **Valider** ou **Refuser**, avec un commentaire facultatif, le fait repartir par la sortie choisie. Il faut le droit
`workflows.approve` et la lecture du média.

### Workflows sur un subclip

Le bouton **Workflow** d'un subclip ne traite que **le segment** : conversions, analyses, transcription, livraison par Send to. Les marqueurs
sont posés au bon timecode sur le média d'origine. Les briques qui copient l'original (Déposer, Empreinte, Conformité) portent sur le fichier
entier.

Un **projet de montage** ne passe dans aucun workflow ([ingest.md](ingest.md#projets-de-montage)).

## Briques

Elles sont rangées ici par famille ; dans la palette, les plus pointues sont réunies dans **Avancé**. Les valeurs entre parenthèses sont celles par défaut.

**Quel fichier ?** Beaucoup de briques demandent un fichier : **l'original**, **le proxy** ou **le dernier fichier produit** par le workflow. Si le
proxy n'est pas encore prêt, l'étape **attend**, 12 h au plus ; s'il a échoué, elle échoue avec la raison.

**Le dernier fichier produit** est l'original tant qu'aucune brique du workflow n'a de fichier à donner. Si un traitement était prévu avant mais a été
sauté ou a échoué, la brique échoue : un fichier non traité n'est jamais livré sans le dire.

Une brique reliée après un traitement prend d'elle-même **le dernier fichier produit**. Si elle est réglée sur l'original, l'éditeur affiche
« Repart de l'original » : le résultat des briques d'avant n'est alors pas utilisé.

### Déclencheurs

| Brique | Démarre… |
|---|---|
| **Média prêt** | quand un média d'un dossier est indexé. Une fois par version du fichier |
| [**Watch folder**](#watch-folder) | quand un fichier arrive dans un dossier d'un stockage SMB/NFS, ou d'un serveur SFTP, FTP ou S3 |
| [**Recherche enregistrée**](#déclencher-par-une-recherche-enregistrée) | pour chaque média qui correspond à une recherche |
| **Planifié** | toutes les N minutes, heures ou jours (de 10 min à 30 jours, à l'heure UTC), sans média ou sur chaque média prêt d'un dossier (500 au plus) |
| [**Webhook**](#déclencher-par-un-webhook) | quand un autre logiciel appelle son adresse |
| **Appelé par un autre workflow** | depuis les briques Sous-workflow et Pour chaque |
| **Lancement manuel** | à la demande |

N'importe quel workflow actif peut aussi se lancer à la main : bouton **Lancer**, ou **Envoyer vers un workflow…** sur un ou plusieurs médias.

#### Déclencher par une recherche enregistrée

1. Dans **Médias**, filtrer puis **Enregistrer la recherche**.
2. Dans le workflow, choisir cette recherche.

Elle est relue toutes les 30 s, avec les droits du propriétaire du workflow. Chaque média trouvé reçoit un **mot-clé** qui l'empêche de repartir en
boucle ; le retirer rend le média de nouveau candidat. Le mot-clé est choisi seul (`wf-xxxxxx`) si on le laisse vide. Une recherche employée par un
workflow ne peut pas être supprimée.

#### Déclencher par un webhook

L'adresse s'affiche dans le panneau de droite, avec un bouton **Copier**, pour les personnes qui gèrent les workflows.

```bash
curl -X POST -H 'Content-Type: application/json' \
     -H 'Idempotency-Key: commande-42' \
     -d '{"asset_code": "AB12CD", "client": "ACME"}' \
     'https://<theia>/workflow-triggers/<workflow>/webhook?sig=…'
```

| Élément | Rôle |
|---|---|
| Corps JSON, 64 Kio au plus | chaque champ devient une variable `{var.webhook.<clé>}` |
| `asset_id` ou `asset_code` | le média à traiter ; obligatoire si une brique agit sur un média |
| `Idempotency-Key` | facultatif : le même appel rejoué ne relance rien |
| `X-Theia-Signature: sha256=…` | HMAC-SHA256 du corps, si un secret de signature est réglé |

| Réponse | Sens |
|---|---|
| 202 | lancé (`run_id`) |
| 200 | appel déjà reçu |
| 403 | adresse ou signature invalide |
| 404, 422 | média introuvable ou manquant, corps refusé |
| 409 | workflow désactivé |
| 429 | trop d'appels par minute (60 par défaut) |

Pour changer d'adresse : **Modifier**, cocher **Nouvelle adresse à l'enregistrement**, **Enregistrer**. L'ancienne cesse aussitôt de fonctionner.

#### Watch folder

Surveille un sous-dossier d'un stockage SMB ou NFS, ou d'un serveur SFTP, FTP ou S3 réglé dans **Paramètres → Destinations**, importe chaque fichier, puis lance le workflow sur le nouveau média.

| Réglage | À savoir |
|---|---|
| Fichier stable | pris quand il n'a pas changé depuis 30 s ; fichiers cachés et temporaires ignorés |
| Destination | le stockage de Theia, ou un stockage SMB/NFS en écriture |
| Original | laissé en place (par défaut), ou supprimé après l'import |
| Fichier XML ou JSON du même nom | remplit les métadonnées dès l'import |

- Le dossier surveillé est retiré de l'indexation du stockage : un fichier n'est jamais pris deux fois. La racine du stockage et le dossier des
  sauvegardes de la base sont refusés.
- Serveur distant : le fichier est téléchargé sur le worker, sa taille vérifiée, puis importé. Serveur coupé : rien n'est perdu, la surveillance
  reprend. Les originaux archivés par Theia sur ce serveur,
  la copie gardée après une restauration et les objets S3 en stockage froid sont ignorés.
- Un fichier n'est repris que s'il change. Un import en échec est retenté 3 fois.
- Variables : `{var.watch.path}`, `{var.watch.name}`, `{var.watch.size}`, `{var.watch.storage}`.

**Fichier d'accompagnement.** `sujet.xml` ou `sujet.mxf.xml` (ou `.json`) à côté de `sujet.mxf`. Trois choix : *s'il est là* (attendu 60 s), *attendre
qu'il arrive*, ou *non*. Sans correspondance saisie, Theia reprend les balises qui portent le nom d'un champ. Sinon, une ligne par champ :

```
programme = Programme/Titre
author = //Journaliste
title = Sujet/@nom
```

Une valeur refusée n'empêche pas l'import : la raison est dans `{var.watch.sidecar_note}`.

### Fichiers et médias

| Brique | Ce qu'elle fait |
|---|---|
| **Créer un asset** | nouveau média à partir du fichier produit, de l'original ou du proxy |
| **Copie physique** | média indépendant, fichiers recopiés, dans Theia ou sur un stockage SMB/NFS |
| **Copie virtuelle** | second média qui **partage** le même original, avec ses propres métadonnées |
| **Déplacer le média** | change de dossier |
| **Déplacer un dossier** | déplace un dossier et tout son contenu |
| [**Archiver** / **Restaurer**](#livrer-archiver-restaurer) | envoie l'original dans une archive ; le fait revenir |
| **Relancer proxy / forme d'onde / vignette** | refait les fichiers choisis |
| [**Supprimer**](#supprimer) | supprime la fiche, avec ou sans l'original d'un partage |

Les trois briques de création proposent **Continuer le job sur le nouvel asset**. Si **Transcoder** suit **Créer un asset**, le fichier de ce nouveau
média est remplacé par le résultat ; un média existant n'est jamais modifié.

#### Supprimer

| Choix | Ce qui est supprimé |
|---|---|
| **L'asset seulement** | la fiche et les fichiers de Theia. L'original reste sur le partage. Refusé si l'original est dans Theia : il deviendrait introuvable |
| **L'asset et ses fichiers** | tout, **y compris l'original sur le partage SMB/NFS** |

- Le stockage doit être en écriture. Le fichier est supprimé d'abord, puis la fiche : en cas de refus du partage, le média reste intact.
- Un fichier encore utilisé par une copie virtuelle est conservé.
- Les fichiers livrés ailleurs (Send to, Livrer, Déposer, archive) ne sont jamais supprimés.
- Le bouton **Supprimer** de l'interface, lui, ne touche jamais à l'original d'un partage. Il supprime les fichiers que Theia avait écrits à côté, sauf s'ils ont été
  modifiés depuis.

### Métadonnées

| Brique | Ce qu'elle fait |
|---|---|
| **Écrire des métadonnées** | remplit les champs choisis, sans toucher aux autres |
| **Lire une métadonnée** | sorties **oui** / **non** selon la valeur d'un champ |
| **Attendre une métadonnée** | met en pause jusqu'à ce qu'un champ ait la valeur voulue, 30 jours au plus |
| **Retirer des mots-clés** | retire des mots-clés, dont celui de la recherche enregistrée, et peut décocher un champ Oui / non |
| **Renommer (convention)** | donne au média le titre d'une [convention](#conventions-de-nommage) |
| **Métadonnées depuis un fichier compagnon** | lit un XML, JSON ou CSV à côté de l'original |
| **Écrire un fichier compagnon** | écrit les métadonnées en XML ou JSON à côté de l'original |
| **Marqueurs** | pose les défauts, alertes PSE et plans sur la timeline du lecteur ou dans un champ (500 au plus) |

**Lire un fichier compagnon** : une ligne `champ = chemin`.

| Format | Exemples de chemin |
|---|---|
| XML | `Programme/Titre`, `//Titre` (n'importe où), `Programme/@id`, `Item[2]/Nom` |
| JSON | `programme.titre`, `items.0.nom` |
| CSV | nom de la colonne ; première ligne, ou celle dont une colonne vaut la valeur cherchée |

#### Conventions de nommage

**Paramètres → Conventions de nommage** : des modèles de titre avec aperçu, comme `{asset.fields.programme}_{date}_{asset.code}` →
`JT20_2026-12-20_K5L5WP`. Renommer une convention ne casse pas les workflows qui l'emploient.

### Conversion

| Brique | Ce qu'elle fait |
|---|---|
| **Transcoder** | tout format courant : ProRes, DNxHR, XDCAM HD422, H.264, H.265, AV1, VP9, FFV1, WAV, MP3… |
| **Rewrap** | change de conteneur (MOV) sans réencoder l'image |
| **Conversion cadence et couleur** | cadence, HDR → SDR, BT.601 ↔ BT.709 |
| **Agrandir (upscale)** | jusqu'à la 4K (1080p), sans inventer de détails |
| **Réduire (downscale)** | jusqu'à 360p (720p) |
| **Pistes audio** | réorganise, extrait ou mixe les canaux |
| **Correction de sonie** | EBU R 128 (−23 LUFS), PAD, ATSC A/85, web ou cible libre ; sorties « dans la tolérance » / « hors tolérance » |
| **Timecode** | impose, décale ou reprend le timecode, sans réencoder ; `HH:MM:SS;II` : drop frame |
| [**Assembler**](#assembler) | plusieurs médias bout à bout, ou une EDL, dans un seul fichier |
| [**Fichier maître**](#fichier-maître) | AVC-Intra, JPEG 2000, AS-11, IMF, DCP, médias Avid |

**Transcoder.** Choisir un **profil** remplit tous les réglages ; en modifier un le passe en « Personnalisé ». Vos propres profils se créent dans **Paramètres → Workflows → Profils d'encodage** : ils
s'ajoutent à cette liste et au « Format de sortie » des briques Incrustation, Conversion, Slate et Sous-titres. En modifier un s'applique aux jobs lancés ensuite, sans toucher aux workflows. L'éditeur ne propose que ce qui va ensemble. H.264
et H.265 utilisent la carte NVIDIA si elle est disponible ; AV1 est toujours fait par le processeur, donc plus lent.

**Débit et GOP** (H.264, H.265, VP9, AV1, MPEG-2) :

| Réglage | Effet |
|---|---|
| Qualité constante | qualité fixe, débit libre |
| VBR | débit moyen visé, avec un débit maximal (0 : égal au débit vidéo) |
| CBR | débit constant, souvent demandé pour la diffusion ; pas en AV1 |
| GOP | images entre deux images clés ; 25 = une par seconde à 25 i/s, 1 = images clés seulement, 0 = choix de l'encodeur |
| Images B | H.264 et MPEG-2 ; le GOP doit compter au moins 2 images de plus |

**Cadence** : images dupliquées ou supprimées (par défaut), fondu, ou interpolation de mouvement, plus lente.

**Agrandir et réduire** gardent les proportions et ne font jamais l'inverse : une source déjà à la bonne taille est seulement réencodée.

**Correction de sonie** : la mesure de départ est reprise du proxy si elle existe ([détail](media-processing.md#mesure-de-sonie-partagée)). Gain linéaire si les crêtes le permettent, sinon gain et limiteur, puis nouvelle mesure. L'image est recopiée.

**Pistes audio** : une ligne par piste de sortie, 32 au plus. Les canaux sont numérotés à partir de 1, toutes les pistes à la suite.

| Ligne | Résultat |
|---|---|
| `1+2` | piste stéréo |
| `3` | piste mono |
| `1+2+3+4+5+6` | piste 5.1 |
| `stereo` | mixage de tous les canaux |
| `silence` | piste muette |

Pour passer la VO (canaux 3 et 4) devant la VF : `3+4` sur la première ligne, `1+2` sur la seconde.

#### Fichier maître

| Format | Fichiers | Remarque |
|---|---|---|
| AVC-Intra 100 et 50 | un MXF OP1a | 1080i ou 1080p, comme la source ou au choix |
| JPEG 2000 | un MXF OP1a | 4:2:2 10 bits, progressif, 200 Mb/s au plus |
| AS-11 UK DPP HD | un MXF | 1080i25 ; producteur, distributeur, année et contact obligatoires |
| IMF application 2E | un dossier | HD, progressif, son stéréo ou 5.1 |
| DCP cinéma 2K | un dossier | Flat, Scope ou conteneur entier, son 5.1, couleurs converties en X'Y'Z' ; non chiffré |
| Avid | un dossier de MXF OP-Atom | DNxHD ou AVC-Intra 100, une piste par fichier |

- L'image n'est jamais étirée : bandes noires s'il le faut. Une source à 50 ou 60 images/s donne 25 ou 30 images/s, ou de l'entrelacé.
- Source HDR ou BT.2020 : placer d'abord **Conversion cadence et couleur**. La sonie n'est pas corrigée : placer d'abord **Correction de sonie**.
- JPEG 2000, IMF et DCP passent par le processeur : environ une image par seconde et par cœur, soit plusieurs heures pour un programme long.
- IMF, DCP et Avid sont faits de plusieurs fichiers. **Déposer sur un stockage** et **Livrer** les copient dans un dossier au nom du média ; le fichier
  d'index arrive en dernier. Les médias Avid vont directement dans le dossier choisi : indiquer par exemple `Avid MediaFiles/MXF/3`.
- Avant la première livraison d'un format, faire valider un fichier par le destinataire : chaque diffuseur ajoute ses propres règles.

#### Assembler

| Réglage | Effet |
|---|---|
| Le média puis d'autres médias | liste d'ID courts, dans l'ordre, avec un noir entre les plans si besoin |
| Une EDL (CMX 3600) | le média du workflow, ou une EDL donnée par son ID court |

Chaque plan est encodé une seule fois, à la taille et à la cadence du premier plan ou à celles choisies.

Dans une EDL, chaque plan est retrouvé par son nom (`FROM CLIP NAME`, puis `SOURCE FILE`, puis la bobine) : ID court, nom de fichier ou titre. Si plusieurs médias
portent ce nom, celui du dossier de l'EDL est pris ; sinon le job échoue et donne les ID possibles.

- Les timecodes source sont ceux du fichier. Un trou dans le montage devient du noir.
- Une seule piste image ; le son suit l'image. Les événements de son seul sont ignorés, et signalés.
- Fondus et volets : refusés, ou remplacés par une coupe, au choix. Un changement de vitesse est refusé.

### Habillage et sous-titres

| Brique | Ce qu'elle fait |
|---|---|
| **Incrustation** | logo choisi dans **Paramètres → Logos** (PNG ou JPEG), texte avec variables, timecode |
| **Slate et mire** | mire (30 s) et son 1 000 Hz, carton (10 s), noir (2 s) ; seuls ou collés devant le média |
| **Transcription** | parole en texte, SRT et WebVTT ; **carte NVIDIA obligatoire** |
| **Sous-titres** | incruster, intégrer comme piste, ou convertir (SRT, WebVTT, TTML, ASS, **EBU-STL**, **SCC**) ; lit aussi les sous-titres contenus dans la vidéo |

**Transcription** : modèle *base*, ou *small*, plus précis et plus lent. Le texte minuté est gardé sur la fiche et cherchable dans Médias, si la brique lit
l'original ou le proxy. Les longs médias sont traités par tranches.

**EBU-STL et SCC.** Lus et écrits, accents compris (alphabet latin seulement). *Timecode de la première image* : à remplir quand le programme ne commence pas
à zéro (ex. `10:00:00:00`). SCC : sous-titres CEA-608 à 29,97 images/s, affichage en bloc.

**Sous-titres contenus dans la vidéo.** Teletext d'un MPEG-TS (s'il y a plusieurs pages de sous-titres, indiquer la bonne : le message d'erreur les cite, ex. « fre 888, fre 889 »), CEA-608 d'une vidéo H.264, H.265 ou
MPEG-2, ou piste texte. Les sous-titres DVB en image ne sont pas convertis : passer par l'OCR.

#### Fichiers à côté de l'original

Les sous-titres d'une transcription sont des fichiers de travail, supprimés avec le job. Pour les garder, ajouter **Déposer sur un stockage** avec **Où : à
côté de l'original** : `film.mxf` → `film.srt`.

- Le stockage de l'original doit être en écriture. Si l'original est dans Theia, le fichier est joint à la fiche.
- Ces fichiers ne deviennent jamais des médias et ne relancent aucun workflow.
- Un média n'est jamais remplacé par un fichier annexe.
- **Send to** a une option **Sous-titres à côté**.

### Analyse et contrôle

| Brique | Ce qu'elle fait |
|---|---|
| **Contrôle qualité** | pistes, durée, codec, taille, cadence, sonie, niveaux EBU R 103, noirs, images figées, silences ; sorties **conforme** / **non conforme** |
| [**Conformité de livraison**](#conformité-de-livraison--profil-et-règles-personnalisées) | compare le fichier à un profil ou à vos règles (MediaConch) |
| [**Comparer deux fichiers**](#comparer-deux-fichiers) | mesure l'écart entre le fichier produit et l'original, ou un autre média ; sorties **fidèle** / **différent** |
| **Analyse** | propriétés techniques et sonie, en variables |
| **Silences, noirs et figés** | défauts plus longs que la durée tolérée (2 s) |
| **PSE (flashs)** | **indicatif** : ni Harding, ni ITU-R BT.1702 ; image réduite par moyenne, puis image entière si le résultat est proche du seuil |
| **Texte à l'image (OCR)** | lit synthés et titres (Tesseract, français et anglais) ; 10 à 25 min de processeur |
| **Empreinte (fixité)** | MD5, SHA-1, SHA-256 ou xxHash64 ; calcule ou compare à une valeur ; pour un paquet IMF, DCP ou Avid : empreinte de son archive ZIP |
| **Rapport** | PDF ou HTML de tout le job, joint au média |

Le détail de chaque contrôle se télécharge dans le job (**Rapport (.txt)**).

#### Comparer deux fichiers

| Comparaison | Ce qui est mesuré |
|---|---|
| Ressemblance de l'image | SSIM et PSNR de chaque image, et position de la plus différente |
| Strictement identiques | empreinte de l'image et du son **décodés** : prouve qu'un changement de conteneur n'a rien modifié |
| Structure seulement | durée, cadence, taille et canaux son, sans décoder |

SSIM : 1 = identique ; au-dessus de 0,98 la différence ne se voit pas, sous 0,95 elle se remarque. Deux cadences différentes ne sont pas comparables image par image.

#### Conformité de livraison : profil et règles personnalisées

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

### Livraison et échanges

| Brique | Ce qu'elle fait |
|---|---|
| **Send to** | livre au playout le **dernier fichier produit** (l'original s'il n'y en a pas) ou l'original, au choix, au profil PAD ou sans contrôle ([ingest.md](ingest.md#send-to-envoi-vers-le-playout)) ; options : métadonnées, sous-titres et rapport à côté |
| **Déposer sur un stockage** | copie un fichier sur un stockage SMB/NFS en écriture. **Il n'est pas indexé** : pour cela, Créer un asset ou Copie physique |
| [**Livrer (SFTP / FTP / S3)**](#livrer-archiver-restaurer) | envoie un fichier vers une destination distante, [Aspera](#aspera) compris |
| [**Envoyer vers TAMS** / **Importer depuis TAMS**](#tams) | échange avec un autre serveur TAMS |
| [**Appel d'API**](#appel-dapi) | appelle un hôte autorisé |
| **Notification** | courriel ou salon Matrix (**Paramètres → Notifications**) |

Si le nom existe déjà à destination : échouer, renommer ou remplacer, au choix. Un fichier partiel n'apparaît jamais sous le nom final.

#### Livrer, archiver, restaurer

Les serveurs **SFTP**, **FTPS**, **FTP** (en clair, à éviter) et **S3** se règlent dans **Paramètres → Destinations**.

- **Tester** essaie la connexion. En SFTP, vérifier l'empreinte affichée, puis **Faire confiance** et **Enregistrer** : rien n'est envoyé avant, et une clé qui
  change est refusée.
- Un dossier de base sans `/` au début part du dossier du compte.
- Les secrets sont chiffrés et jamais réaffichés ; changer d'adresse demande de les ressaisir.
- Une destination employée, ou qui contient des archives, ne peut pas être retirée.

**Archiver** envoie l'original, le vérifie, puis le retire de Theia. Le proxy, la vignette et les métadonnées restent ; le média porte une bille orange (**archivé**).

| Archive | Original |
|---|---|
| distante (SFTP, FTP, S3) | indisponible jusqu'à la restauration : téléchargement, envoi et nouvelle version refusés |
| stockage SMB/NFS | reste lisible à son nouvel emplacement |

L'étape attend la fin des traitements en cours. Elle est refusée si une copie virtuelle ou une version emploie le même original.

**Restaurer** fait revenir l'original ; la bille orange disparaît. La copie archivée est gardée ou supprimée, au choix. Ces deux actions existent aussi
en bouton sur la fiche du média (droit `assets.archive`). Avec S3 Glacier, l'étape reste en
pause pendant les quelques heures de préparation.

**Restaurer un extrait** ne rapatrie que le passage demandé, sans réencodage ; l'original entier reste archivé.

- Début et fin en timecode ou en secondes, avec une marge au choix. Sur un subclip, laisser vide : ce sont ses points.
- Lus en partie : MOV et MP4, MXF, MPEG-TS. Les autres formats, et les archives sans lecture partielle, sont lus en entier : le résultat
  est le même, en plus long. Le détail du job donne les octets lus.
- Coupe à l'image près quand chaque image est indépendante (ProRes, DNxHD, XAVC-I…). Sinon, l'extrait commence à l'image clé précédente.
- Faire suivre par **Créer un asset**, sans quoi le fichier disparaît avec le job.

##### Aspera

Aspera (IBM) sert à **livrer** seulement : ni archive, ni sauvegarde, ni watch folder. Son programme `ascp` est propriétaire et sous licence ; Theia ne le fournit pas.

1. Installer le client IBM Aspera, avec sa licence, sur chaque nœud media.
2. Indiquer son dossier (celui qui contient `bin/ascp`) dans `ASPERA_DIR` : `deploy/swarm/<env>.override.env` sous Swarm ; avec Compose, `.env`, et ajouter
   `docker-compose.aspera.yml` à `COMPOSE_FILE`. Redéployer.
3. Dans **Paramètres → Destinations**, choisir **Aspera (FASP)** : port SSH, port UDP (33001), débit maximal (100 Mbit/s par défaut).

**Tester** vérifie le serveur et les identifiants ; le port UDP n'est essayé qu'au premier envoi. Un envoi coupé reprend où il en était. Avec « Échouer », un fichier déjà
présent n'est pas remplacé, mais Aspera ne le signale pas ; « Renommer » n'est pas possible.

#### TAMS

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

#### Appel d'API

Seulement vers un hôte déclaré dans **Paramètres → Hôtes d'API** : aucune adresse libre. L'hôte a une adresse de base et une authentification (jeton, en-tête,
identifiant et mot de passe), dont le secret est chiffré et jamais réaffiché.

- Méthode, chemin et corps acceptent des variables, insérées sans risque de casser le JSON ou de changer d'hôte.
- Sorties **succès** (HTTP 2xx) et **échec**. Sans suite sur « échec », une erreur réseau ou 5xx est retentée 3 fois ; une erreur 4xx fait échouer le job.
- Une valeur de la réponse (`data.id`) peut être écrite dans un champ.
- Réponse lue jusqu'à 1 Mo, délai de 1 à 30 s, pas de redirection.

### Logique et variables

| Brique | Ce qu'elle fait |
|---|---|
| [**Condition**](#condition) | sorties « vrai » / « faux » |
| **Diviser en branches** / **Rejoindre les branches** | travail en parallèle, puis attente de toutes |
| **Pour chaque** | un sous-workflow par média d'une recherche ou d'un dossier, ou par ligne d'une liste (`{var.item}`) ; 2 à la fois, 10 au plus |
| **Sous-workflow** | lance un autre workflow sur le même média ; 5 niveaux au plus |
| **Validation par une personne** | attend une [décision](#validation-par-une-personne) |
| **Attendre** | pause de 1 s à 24 h |
| **Attendre un événement** | un fichier qui apparaît sur un stockage, ou un appel sur `{hook.<nom>}` (24 h au plus par défaut) |
| **Créneau et cadence** | plage horaire (20:00 à 06:00) et nombre de jobs par heure |
| **Variable** | crée `{var.<nom>}` |
| **Transformer un texte** | extraire, remplacer, tester, nettoyer, casse, date |
| [**Script**](#script) | Python, réservé aux administrateurs |
| **Logs** | écrit un message dans les logs et l'historique |
| **Fin** | termine le job, réussi ou en échec, et abandonne les autres branches |

**Variables transmises** à un sous-workflow : une ligne `nom = valeur`, lue ensuite avec `{var.nom}`.

**Adresse `{hook.<nom>}`** : signée et propre à l'exécution. Qui la connaît peut faire avancer le job. Elle a besoin de `MAM_PUBLIC_URL`.

#### Condition

Une condition par ligne, avec des espaces autour de l'opérateur ; toutes vraies (ET), ou au moins une (OU).

```
{var.analyse.loudness} > -23
{asset.filename} commence par PROMO
{asset.fields.client} est renseigné
```

Opérateurs : `=` `!=` `>` `>=` `<` `<=`, `contient`, `ne contient pas`, `commence par`, `finit par`, `est vide`, `est renseigné`, `est vrai`, `est faux`. Nombres :
`12,5` ou `12.5` ; durées : `HH:MM:SS`.

#### Transformer un texte

Le résultat va dans la variable choisie. **Extraire** garde le premier groupe entre parenthèses : `^\d{4}_([A-Z0-9]+)_` sur `2026_TF1_Emission_04.mxf` donne `TF1`.
**Remplacer** accepte `\1` pour ce groupe. Dates : `%d` jour, `%m` mois, `%Y` année, `%H` heure, `%M` minute.

#### Script

Python 3.12, **réservé aux administrateurs**, dans un conteneur jetable : sans réseau par défaut, sans privilège, avec une durée limitée (1 à 600 s).

```python
# context["asset"] : id, code, title, filename, kind, fields, duration_seconds, media…
# context["steps"] : sorties des briques précédentes (ex. réponse d'un « Appel d'API »)
# context["file"]  : chemin du fichier demandé (original, proxy ou fichier produit), si demandé
result["fields"] = {"programme": context["asset"]["title"].upper()}   # écrit comme « Écrire des métadonnées »
result["message"] = "ok"                                              # affiché dans le job
result["data"] = {...}                                                # gardé dans l'étape (16 Ko au plus)
```

`print()` écrit dans le journal de l'étape. Une exception ou un dépassement fait échouer l'étape avec la raison.

Sous le code, deux boutons :

- **Agrandir** : l'éditeur en grand, avec numéros de ligne. Tab décale les lignes choisies, Maj + Tab les ramène.
- **Tester** : exécute le script sur un média, avant d'enregistrer le workflow. Même conteneur, même accès réseau et même durée qu'en production ; un essai à la
  fois par personne. Le résultat, le journal et les connexions s'affichent, **aucune métadonnée n'est écrite**. ⚠ Les appels réseau sont réels : un ticket créé pendant un
  essai existe vraiment. `context["steps"]` reprend le dernier job du workflow (vide s'il n'a jamais tourné) ; « fichier produit » est remplacé par l'original.

**Accès réseau** (option) : les hôtes d'API déclarés, ou Internet. Les adresses internes sont toujours refusées en mode Internet, et chaque connexion est journalisée.

## Variables, sorties et nouvelles tentatives

### Variables

| Variable | Contenu |
|---|---|
| `{asset.title}`, `.code`, `.filename`, `.ext`, `.id`, `.kind` | le média |
| `{asset.fields.<clé>}` | un champ de métadonnées |
| `{subclip.title}`, `.in`, `.out`, `.duration` | le subclip, si le job en traite un |
| `{workflow.name}`, `{run.id}`, `{date}`, `{time}` | le job |
| `{var.<nom>.<clé>}` | une sortie d'une brique, après lui avoir donné un nom |
| `{const.<nom>}` | une valeur commune à tous les workflows (**Paramètres → Variables**) |
| `{error.message}`, `{error.brick}` | l'erreur, après une sortie « échec » |

Une variable inconnue est refusée à l'enregistrement. Changer une valeur de **Paramètres → Variables** s'applique aux étapes suivantes de tous les workflows. ⚠ Ne pas y mettre de secret :
les valeurs apparaissent dans l'historique.

**Quelle sortie a été prise ?** L'historique d'une brique et le détail d'un job l'affichent à côté du statut, ex. « Réussi → non conforme », pour toute
brique à plusieurs sorties.

### Sorties et nouvelles tentatives

Dans le panneau **Sorties, variables et nouvelles tentatives** de chaque brique :

- **Nom pour les variables** : `analyse` donne `{var.analyse.loudness}`.
- **Sorties personnalisées** : la première condition vraie choisit la suite, 8 au plus.
- **Sortie « échec »** : reliée, elle continue le job au lieu de l'arrêter, par exemple vers une Notification.
- **Nouvelles tentatives** : 1 à 10 essais, premier délai, multiplicateur. Seules les erreurs passagères sont retentées.

## Droits

| Droit | Permet |
|---|---|
| `workflows.view` | voir les workflows et leurs jobs |
| `workflows.run` | lancer un workflow actif sur un média lisible |
| `workflows.manage` | créer, modifier, supprimer, lancer, relancer, annuler |
| `workflows.approve` | valider ou refuser un job en attente |

Aucun n'est donné par défaut ([access-control.md](access-control.md#droits-sur-les-outils-et-les-actions)).

⚠ **Les briques agissent avec les droits du propriétaire du workflow**, c'est-à-dire du dernier compte qui a enregistré ses briques. Une personne qui le lance peut donc déclencher une action
qu'elle ne pourrait pas faire elle-même. Ces droits sont revérifiés à chaque étape : si le propriétaire les perd, l'étape échoue avec la raison. Chaque action est
inscrite au journal d'audit.

## Fiabilité

- **Rien ne se perd, rien ne se fait deux fois.** Une étape et son résultat sont enregistrés ensemble. Après un arrêt brutal, l'étape est reprise.
- **Erreur passagère** (réseau, stockage) : nouvel essai après 30 s, puis 60 s… **Erreur définitive** (droit, média supprimé) : échec immédiat, avec la raison.
- **Service arrêté** : l'étape attend son retour, sans perdre d'essai ([deployment.md](deployment.md#quand-un-service-sarrête)).

### Protection contre les boucles

Un média qui passe plus de **5 fois en 5 minutes** dans le même workflow est arrêté, avec un seul job en échec « boucle détectée ». Réglages : **Paramètres → Boucles de workflows**.

- **Comptés** : Média prêt, Recherche enregistrée, Webhook, Watch folder ; aussi les médias créés à la suite les uns des autres.
- **Pas comptés** : lancements à la main, planifiés, sous-workflows.
- **Pas reconnu** : un workflow qui dépose dans son propre watch folder un fichier au nom différent à chaque fois.

Un workflow ne peut pas s'appeler lui-même, directement ou par un autre.

## Charge et fichiers

Le moteur est léger ; le travail lourd est fait par le **transcoder**, sur le worker, dans des [conteneurs FFmpeg](media-processing.md#jobs-ffmpeg-en-conteneurs-dédiés).

### Passages regroupés

Theia évite de décoder et d'encoder plusieurs fois la même vidéo, sans rien changer au workflow :

- **Conversions qui se suivent** : faites en un seul encodage. La première affiche « fait dans le même encodage que la brique suivante ». L'image est aussi plus fidèle.
- **Analyses d'un même fichier** : faites en une lecture. La première dure plus longtemps, l'ensemble beaucoup moins.

Les briques restent séparées dès que le fichier intermédiaire peut servir ailleurs. Un passage regroupé qui échoue est refait brique par brique.

### Fichiers de travail

Chaque brique de traitement écrit son propre fichier dans le stockage de Theia (`workflow/`).

| Fichier | Supprimé |
|---|---|
| **intermédiaire** : une vidéo reprise par une brique suivante | 24 h après la réussite du job |
| **final**, sous-titres, rapports | avec le job (30 jours par défaut) |
| d'un job **en échec** | avec le job : il sert à **Relancer** |
| devenu l'original d'un média | jamais |

Si les jobs sont gardés sans limite (0), leurs fichiers le sont aussi.

## Ordre de passage

Priorité du job d'abord, puis le plus ancien. Deux voies évitent d'attendre derrière les encodages : une pour les petits
travaux (copie, somme de contrôle, suppression), une pour les transferts (archiver, restaurer, déposer, livrer).

## Réglages

| Variable | Défaut | Rôle |
|---|---|---|
| `WORKFLOW_CONCURRENCY` | 4 | étapes en même temps |
| `WORKFLOW_MEDIA_CONCURRENCY` | `auto` | briques en même temps sur chaque transcoder ; `auto` : autant que de places FFmpeg sur le processeur |
| `WORKFLOW_MAX_ATTEMPTS` | 3 | essais après une erreur passagère |
| `WORKFLOW_SEARCH_SECONDS` | 30 | relecture des recherches enregistrées et des planifications |
| `WORKFLOW_POLL_SECONDS` | 1 | délai de démarrage d'une étape |
| `WORKFLOW_GROUPING` | 1 | passages regroupés ; 0 : une brique, un passage |
| `WORKFLOW_SOURCE_CACHE_GB` | 50 | place des sources gardées entre deux briques ; 10 Gio restent toujours libres ; 0 : désactivé |
| `WORKFLOW_FILES_DAYS` | `JOBS_RETENTION_DAYS` | conservation des fichiers de travail ; sans effet si Paramètres → Suppression des jobs est enregistré |
| `WORKFLOW_REPLICAS`, `WORKFLOW_CPUS`, `WORKFLOW_MEMORY` | 1, 0.25, 384M | Swarm : copies et limites du moteur |
| `FFMPEG_CONTAINER_CPUS_LARGE`, `FFMPEG_CONTAINER_MEMORY_LARGE` | 2, 3g | grand conteneur |
| `MAM_PUBLIC_URL` | `https://MAM_HOST` | adresse publique des `{hook.<nom>}` |
| `SCRIPT_EGRESS_NETWORK`, `SCRIPT_PROXY_URL` | `mam-script-egress`, `http://script-proxy:3128` | accès réseau des scripts |

## Ajouter une brique

Pour les développeurs. Une brique se déclare dans `mam/workflows/bricks.py` :

1. une **description** : clé, libellé, icône, paramètres typés, sorties ;
2. sa place dans la palette (`PALETTE`) ;
3. une fonction de **validation**, appelée à l'enregistrement avec les droits de l'auteur ;
4. une fonction d'**exécution**, dans la transaction de l'étape : `BrickError` pour un échec, `Postpone` pour reprendre plus tard, `ctx.after_commit` pour ce qui est irréversible.

L'interface lit le catalogue (`GET /workflows/bricks`) : la brique apparaît sans autre changement. Un travail lourd se confie au transcoder avec `await_job`
(`mam/workflows/media_bricks.py`). Tests : `test_workflows.py`, `test_workflow_media.py`, `test_workflow_integrations.py`. Logs : `service="workflow"` dans Loki.
