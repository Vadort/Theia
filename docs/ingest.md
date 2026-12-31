# Ingest, stockages et envois

[← Retour au README](../README.md)

Comment les médias entrent dans Theia et en sortent.

| Je veux… | Section |
|---|---|
| décharger une carte caméra (SD, CFexpress, P2…) | [Agent d'ingest](#cartes-caméra--lagent-dingest) |
| recevoir un direct en SRT ou RTMP | [Ingest de flux SRT et RTMP](#ingest-de-flux-srt-et-rtmp) |
| enregistrer un flux MXL du même serveur | [Ingest MXL](#ingest-mxl-media-exchange-layer--bêta) |
| indexer les fichiers d'un NAS | [Stockages SMB/NFS](#stockages-smbnfs) et [Surveillance](#surveillance-watch-folder) |
| livrer un média au playout (PAD) | [Send to](#send-to-envoi-vers-le-playout) |
| envoyer un extrait | [Subclips](#subclips) |
| ranger des projets Premiere Pro, After Effects ou Resolve | [Projets de montage](#projets-de-montage) |

Une **place FFmpeg**, dans cette page, est l'une des places de la limite globale de conteneurs de traitement
(`FFMPEG_MAX_CONTAINERS`).

## Cartes caméra : l'agent d'ingest

L'[agent d'ingest](../ingest-agent/README.md) s'installe sur le poste où l'on branche les cartes (Windows, macOS, Linux). On s'y connecte avec son compte
Theia. Il copie la carte sur des disques en vérifiant chaque fichier, laisse visionner les clips, et envoie seulement ceux qui sont cochés.

Ils arrivent dans **INGEST**, créé dans « Médias » au premier envoi avec les mêmes droits. Un dossier INGEST déjà présent, à la racine ou dans « Médias »,
est utilisé.

**Installer l'agent** : **Mon compte → Agent d'ingest**, ou Paramètres → Échanges → Postes d'ingest pour les administrateurs. Les installeurs Windows, Linux
et macOS (bêta) sont livrés avec Theia : rien à chercher ailleurs, même sans Internet.

**Suivre les postes** (administrateurs) : **Paramètres → Échanges → Postes d'ingest** montre chaque ordinateur, son compte, son adresse, la version de
l'agent, s'il est connecté, et la carte en cours. **Kill** coupe sa connexion : son accès est révoqué tout de suite et l'envoi en cours s'arrête, les
copies sur ses disques restent. La personne peut se reconnecter avec son mot de passe ; pour l'en empêcher, désactivez aussi son compte.

La fiche de chaque clip reçu porte « Origine : Agent d'ingest » et « Poste d'ingest », et son historique dit de quel poste il vient. Le journal d'audit et
les logs gardent les connexions, les coupures et les étapes de chaque carte ([observability.md](observability.md#logs)). Un poste éteint s'affiche « Hors
ligne » après 90 secondes, sans ligne dans les logs.

**Éviter les boucles.** Un workflow déclenché par INGEST doit ranger ses fichiers dans un autre dossier. S'il les redépose dans INGEST (ou dans un
sous-dossier, avec « sous-dossiers compris »), chaque fichier créé le relance ; Theia l'arrête alors avec « boucle détectée » (**Paramètres → Boucles de
workflows**). Ne faites pas non plus surveiller par un watch folder un disque où l'agent copie : les clips seraient importés deux fois.

## Ingest de flux SRT et RTMP

Le menu **Ingest** reçoit des directs en **SRT** ou en **RTMP** et les enregistre dans la médiathèque. Pendant la réception, un proxy en
cours de création se regarde dans le navigateur.

```
émetteur (OBS, encodeur, ffmpeg) ──SRT/UDP chiffré──▶ service ingest (FFmpeg en écoute, copie sans réencodage)
                                                        │ /ingest/<enregistrement>/stream.ts ──▶ proxy en direct (HLS H.264)
                                                        ▼ fin du flux
                                   stockage objet ◀── finalisation ──▶ asset (dossier cible) ──▶ file « index » ──▶ vignette, proxy
```

### Enregistrer : REC et STOP

L'écoute reste active en permanence, mais **rien n'est écrit sans REC**. Un émetteur connecté affiche seulement **Signal
présent**.

| Situation | Ce qui se passe |
|---|---|
| **● REC** | le flux est écrit tel quel, à partir d'un point qui rend le fichier lisible dès son début (moins d'une seconde) |
| REC sans émetteur | REC est armé ; l'enregistrement commence dès la connexion |
| **■ STOP** (confirmation) | le fichier est fermé, envoyé dans la médiathèque et indexé ; l'émetteur reste connecté |
| Émetteur déconnecté | l'enregistrement se termine ; REC reste armé, et une reconnexion ouvre un nouvel enregistrement |
| Limite de durée ou de taille | le fichier se termine et un nouveau commence aussitôt, sans perte |
| Espace disque trop faible | REC est refusé ; un enregistrement en cours s'arrête proprement |
| Source arrêtée, modifiée ou supprimée | ce qui a été reçu est enregistré |
| Redémarrage du service | l'enregistrement reprend dans un nouveau fichier |

Chaque média enregistré, par un REC manuel ou planifié, en Ingest comme en MXL, porte d'office **Origine : REC** dans ses
métadonnées. La ligne reste modifiable.

Un flux vide ne crée pas de média. Si le stockage est indisponible à la fin, l'envoi est retenté 5 fois, puis passe « En échec »
avec **Relancer l'envoi** : jamais de doublon.

### Timeline des sources

Une ligne par source, sur un axe du temps en heure locale.

- **Se déplacer** : barre de défilement, molette horizontale ou Maj + molette, flèches et Page préc. / suiv. ; **Suivre le
  direct** revient à « maintenant ».
- **Zoomer** (de 10 min à 7 jours) : boutons − / +, préréglages de 30 min à 3 jours, Ctrl + molette.
- **Survoler un bloc** : aperçu du proxy, ou du direct si l'enregistrement est en cours.
- **Cliquer un bloc** : début, fin, durée, volume, raison de fin, erreur, et les actions lire, regarder en direct, ouvrir le
  média ou relancer l'envoi.

L'**engrenage**, à côté de **＋ Planifier un enregistrement**, ouvre la configuration d'une source.
Chaque source a aussi un menu **⋯** à côté de son nom : copier son adresse, tester, modifier, arrêter ou redémarrer l'écoute, supprimer.

### Planification

**Créer** : glisser sur une ligne vide, ou **＋ Planifier un enregistrement**.

- Titre, source, date, début et fin (une fin avant le début est le lendemain ; 24 h au plus).
- Marges avant et après, de 0 à 10 min.
- Répétition : une fois, chaque jour, du lundi au vendredi ou jours choisis, avec ou sans date de fin. L'heure locale est
  gardée, changement d'heure compris.
- Dossier et métadonnées du média.

**Modifier** : glisser un bord change le début ou la fin ; glisser le créneau le déplace dans le temps ou vers une autre
source. Pour une série, toutes les répétitions suivent. Le clic droit permet de modifier la planification, d'annuler ce
créneau ou de la supprimer ; les médias déjà enregistrés sont conservés.

**Règles**

- Deux créneaux d'une même source ne se chevauchent pas, marges comprises. Bout à bout est permis.
- Un créneau enregistre **sans REC**. Un REC manuel en cours se termine au début du créneau et reprend à sa fin.
- STOP pendant un créneau n'annule que cette occurrence.
- Sans flux pendant tout le créneau, l'occurrence est **Manquée**.

### Droits et sécurité

| Action | Droit |
|---|---|
| Configurer une source | `ingest.manage`, en session (un token d'API ne peut pas) |
| Voir sources et enregistrements | `ingest.view`, et lecture du dossier de destination |
| Voir l'adresse de connexion | dépôt sur le dossier de destination |
| REC, STOP, planifier | `ingest.record`, et dépôt sur le dossier de destination |

**Chiffrement obligatoire** : phrase secrète de 10 à 79 caractères ASCII, AES-128, 192 ou 256. Elle n'est ni réaffichée ni
journalisée, mais elle est stockée en clair dans PostgreSQL, car le service doit la donner à SRT : **protéger la base et ses
sauvegardes**.

### SRT en mode rendez-vous

D'habitude Theia attend, et l'émetteur l'appelle (« caller »). En **rendez-vous**, les deux côtés s'appellent en même temps : utile quand chacun
est derrière un pare-feu qui laisse sortir, mais pas entrer.

- Sur la source : « Rendez-vous », puis l'adresse IPv4 ou le nom de l'autre équipement.
- Sur l'autre équipement : mode `rendezvous`, l'adresse affichée par Theia, **le même port**, la même phrase secrète.
- L'autre côté peut arriver plus tard : Theia réessaie sans fin. Une phrase secrète différente est signalée sur la source.
- Un routeur qui change le numéro de port en sortie (NAT symétrique, réseau 4G/5G) empêche le rendez-vous : utiliser le mode habituel.

### RTMP

Pour les émetteurs qui ne parlent pas SRT : OBS, vMix, drones, applications de téléphone. REC, STOP, planification, direct et
enregistrement sans réencodage sont les mêmes qu'en SRT.

| À saisir dans l'émetteur | Valeur |
|---|---|
| Serveur | l'adresse affichée sur la source, par exemple `rtmp://IP_DU_SERVEUR/live` |
| Clé de stream | la clé de la source (bouton « Générer ») ; elle n'est plus affichée ensuite |

- ⚠ **RTMP n'est pas chiffré** : la clé et les images circulent en clair. Réseau interne ou VPN seulement ; sinon, SRT ou RTMPS.
- La clé est vérifiée **avant toute image**. Une mauvaise clé est refusée, et la source l'indique.
- Un seul émetteur par source ; un second est refusé sans gêner le premier. Sans données pendant 15 s, le flux est terminé.
- Vidéo H.264 et son AAC.

**RTMPS (chiffré)** : cocher « Chiffrer le flux » sur la source. Le port ne change pas ; l'adresse devient `rtmps://…:1935/live`.

- Il faut une installation en Swarm avec HTTPS : le certificat de Theia sert aussi ici. En Compose, monter un certificat et renseigner
  `INGEST_TLS_CERT` et `INGEST_TLS_KEY`.
- L'émetteur doit reconnaître ce certificat. Autorité locale de Theia : installer `secrets/tls/ca.pem` sur le poste d'OBS ou de vMix.
  Un drone ou un téléphone demande souvent un certificat reconnu, et un nom (pas une IP) dans `INGEST_PUBLIC_HOST`.
- Certificat refusé, ou émetteur resté en `rtmp://` : la source l'indique.

### NDI

Theia ne reçoit pas le NDI directement : la licence de son SDK impose des conditions incompatibles avec un projet Apache 2.0. Passer par **OBS**
(greffon DistroAV) ou **vMix** : ils reçoivent la source NDI et l'envoient à Theia en SRT ou en RTMP.

### Réseau et adresse de l'émetteur

L'adresse affichée est, dans l'ordre : `INGEST_PUBLIC_HOST`, l'IP de `INGEST_BIND` si elle est précise, sinon l'hôte par lequel
l'interface est ouverte. En Swarm, renseigner `INGEST_PUBLIC_HOST` avec l'IP du nœud média.

| Installation | SRT (UDP) | RTMP (TCP) |
|---|---|---|
| Compose | `INGEST_PORT_MIN` à `INGEST_PORT_MAX`, publiés sur `INGEST_BIND` (`127.0.0.1` par défaut : local uniquement) | `INGEST_RTMP_PORT_MIN` à `INGEST_RTMP_PORT_MAX` (1935 à 1938), même adresse |
| Docker Swarm | 9000 à 9003, sur le nœud média | 1935 à 1938, sur le nœud média |

Recevoir depuis le réseau demande `INGEST_BIND=0.0.0.0` **et** l'ouverture de ces ports au pare-feu. Ne pas les exposer sur
Internet sans filtrer les adresses sources.

**Limites d'une source** : latence de 20 à 8 000 ms (SRT) ; durée maximale `INGEST_MAX_DURATION_SECONDS` (12 h) ; taille facultative
(`INGEST_MAX_BYTES`) ; arrêt sous `INGEST_MIN_FREE_BYTES` d'espace libre. **Tester la configuration** vérifie tout cela sans rien enregistrer.

### Émettre un flux de test

```bash
ffmpeg -re -f lavfi -i testsrc=duration=30:size=1280x720:rate=25 -f lavfi -i sine=duration=30 \
  -c:v libx264 -preset veryfast -g 50 -c:a aac -f mpegts -passphrase 'LA_PHRASE_SECRÈTE' -pbkeylen 16 \
  'srt://IP_DU_SERVEUR:9000?mode=caller&latency=120000&linger=3'
```

- `linger=3` laisse partir les derniers paquets ; sans lui, l'émetteur perd 1 à 2 s à la fin.
- Ne pas ajouter `-shortest` : l'émetteur retiendrait jusqu'à 10 s de flux avant de l'envoyer.

### Proxy en cours de création (*growing proxy*)

La liste **En direct** montre chaque flux en cours. **Regarder** ouvre une petite fenêtre en bas à droite, qui reste visible quand
la page défile ; elle s'agrandit d'un clic et se ferme avec **Échap**. L'image de chaque flux, rafraîchie toutes les 20 s environ, est
tirée du proxy en direct par le navigateur : le serveur n'encode rien de plus.

Le direct est un proxy H.264 produit au fil de la réception, avec **6 à 10 s de retard**. À la fin, ce proxy
**devient le proxy définitif sans second encodage**.

```
enregistreur : /ingest/<enr>/stream.ts (écrit à chaque trame)
      ▼ tâche prioritaire dès le début de la réception
conteneur FFmpeg dédié (une place) : H.264 + AAC, segments fMP4 de 2 s
      ▼ chaque segment terminé est envoyé au stockage objet, sa durée en base
API : /ingest/recordings/<enr>/live/index.m3u8 ──▶ lecteur du navigateur
```

- **À la fin**, les segments sont réassemblés, puis contrôlés (lisible, bonne durée). S'ils ne conviennent pas, le proxy est
  calculé depuis le fichier reçu. Les segments sont supprimés une fois le proxy prêt, sauf s'ils sont gardés pour
  [TAMS](api.md#tams).
- **Serveur chargé** : l'enregistrement n'attend jamais le proxy. Sans place FFmpeg libre, il n'y a pas d'image en direct et le
  proxy définitif suit.
- **Silence de l'émetteur** : le job s'arrête après `LIVE_PROXY_IDLE_SECONDS` (20 s) sans données ; ce qui est publié reste
  lisible.
- **Navigateurs** : Chrome, Edge, Firefox, Safari macOS, Safari iOS à partir de 17.1.
- **Limites** : SRT et RTMP. Un MXF en cours d'écriture n'est pas pris en charge. `LIVE_PROXY_ENABLED=false` désactive la
  fonction.

### API et code

| Route | Rôle |
|---|---|
| `GET /ingest/sources` | sources, état, REC, créneau en cours |
| `POST /ingest/sources/test` | vérifie une configuration sans l'enregistrer |
| `POST /ingest/sources/{id}/restart`, `/rec`, `/stop` | écoute et enregistrement (409 si l'état ne le permet pas) |
| `GET /ingest/recordings?since=&until=` | enregistrements d'une période |
| `GET /ingest/schedules`, `POST`, `PUT /{id}`, `DELETE /{id}`, `POST /{id}/skip` | planifications (62 jours au plus par lecture ; dates avec fuseau) |

Un seul service `ingest`, indépendant des workers de transcodage. Un protocole est un connecteur de `mam/ingest/connectors.py` ;
`srt.py` et `rtmp.py` en sont deux (`rtmp_server.py` reçoit le flux RTMP). Autres fichiers : `gate.py` (REC), `schedule.py`, `mam/live.py`. Tests : `test_ingest_api.py`,
`test_ingest_rtmp.py`, `test_ingest_recorder.py`, `test_live_proxy.py`.

## Ingest MXL (Media eXchange Layer) — bêta

[MXL](https://github.com/dmf-mxl/mxl) (EBU / DMF, Apache-2.0) échange des flux **non compressés en mémoire partagée** entre
applications **du même serveur**. Un *domaine* est un dossier en mémoire (`/dev/shm/mxl`) qui contient un dossier par flux.
Theia lit ces flux et en fait des médias ; il ne crée ni ne modifie aucun flux.

### Activer

MXL est **activé par défaut** par `scripts/install.sh`. `--mxl-domain CHEMIN` choisit une autre racine, `--no-mxl` le retire.
La première construction de l'image prend 20 à 40 min et demande 10 Go libres. Au repos, aucun processus ne tourne en plus.

- **Compose** : Docker crée la racine et la recrée après un redémarrage.
- **Docker Swarm** : la racine est celle du nœud de l'ingest (le premier worker), créée par `scripts/swarm.sh` et recréée à
  chaque démarrage.
- **À éviter** : un dossier de `/dev/shm` qui appartient à un utilisateur ordinaire. systemd l'efface à la fin de sa session ;
  Theia signale alors « supprimé sur l'hôte ».

### Page MXL

À gauche, la liste des flux du domaine choisi, avec recherche et filtres. À droite, la fiche du flux : débit, cadence mesurée
comparée à la nominale, latence, signal, identité et informations du SDK. Une valeur inconnue est marquée comme telle, jamais
devinée.

| État d'un flux | Sens |
|---|---|
| **Actif** | une application l'alimente |
| **Interruption** | l'application est là, mais n'écrit plus depuis 3 s |
| **Arrêté** | aucune application ne l'alimente |

**Regarder en direct** affiche un aperçu léger (288 lignes, 12,5 i/s, sans son), sans rien enregistrer. Il s'arrête à la
fermeture, après 30 s sans spectateur ou après 10 min ; deux lectures au plus en même temps.

### Enregistrer un flux

1. **Démarrer l'enregistrement** : flux vidéo, flux audio facultatif, dossier, durée maximale et destination du fichier.
2. Theia encode en H.264 et AAC, puis enregistre comme pour un flux SRT.
3. **Arrêter**, ou fin automatique : durée atteinte, ou flux muet pendant `MXL_STALL_SECONDS`.
4. Le média est créé une fois le fichier complet et vérifié.

Un seul enregistrement par flux ; plusieurs flux et domaines peuvent être enregistrés en même temps. La destination est le
stockage de Theia, ou un stockage SMB/NFS dont la lecture et l'écriture sont confirmées. Si le partage ne répond pas, l'écriture est retentée 5 fois
et le fichier reçu est conservé.

### Changer de domaine par défaut

Choisir un domaine trouvé, ou saisir un chemin sous la racine, puis **Vérifier** et confirmer. Le service d'ingest l'applique
sans redémarrage ; « Appliqué » ne s'affiche qu'à ce moment. Le domaine par défaut est seulement celui qui s'affiche à
l'ouverture : tous les domaines restent visibles et enregistrables.

### Essayer

```bash
scripts/mxl-test-source.sh start --domain test --size 1280x720 --fps 25 --duration 3600
scripts/mxl-test-source.sh status
scripts/mxl-test-source.sh stop
```

Le script écrit une vidéo et un son de test dans le domaine réel : pour les essais seulement. Une démonstration plus complète
est décrite dans [installation.md](installation.md#ingest-mxl).

| Source essayée | Résultat |
|---|---|
| `mxlsink` du SDK de Theia (1.2) | enregistrée |
| Générateur de test CBCRC (SDK 1.1) | découverte et enregistrée |
| Passerelle HLS CBCRC (`hls2mxl`) | **non compatible** : horodatage décalé de plusieurs heures |
| Passerelles SRT et RTSP CBCRC | non vérifiées |

### Limites et API

- Même serveur uniquement (RDMA entre serveurs non intégré) ; en Swarm, les applications MXL tournent sur le nœud de l'ingest.
- Un flux vidéo et un flux audio par enregistrement ; vidéo 8 bits 4:2:0, son mixé en stéréo.
- Encodage en temps réel : plusieurs cœurs en Full HD (`INGEST_CPUS`, 4 par défaut avec MXL).
- Les fichiers du domaine doivent être lisibles par l'utilisateur 10001.
- Sans SDK, le protocole est « indisponible », avec la raison ; SRT n'est pas touché.

| Route | Droit |
|---|---|
| `GET /mxl`, `GET /mxl/flows`, `GET /mxl/recordings` | `mxl.view` |
| `POST /mxl/recordings`, `POST /mxl/recordings/{id}/stop` | `mxl.manage` |
| `POST /mxl/flows/{id}/live`, `GET` et `DELETE /mxl/live/{session}` | `mxl.view` |
| `PUT /mxl/domain`, `POST /mxl/domain/revert` | `mxl.manage` |

## Stockages SMB/NFS

Le menu **Stockage** connecte des partages **SMB** et des exports **NFS**. Leurs médias sont **indexés sur place** : l'original
reste sur le stockage, seuls la vignette et le proxy vont dans Theia.

```
NAS (SMB/NFS) ◀── mount ── storage-mounter (seul service privilégié)
                                │ STORAGE_HOST_ROOT/<id>
          ┌─────────────────────┼──────────────────────┬────────────────────┐
         api (aperçu,            indexer (scan,         transcoder            ingest (fichiers
         téléchargement)         ffprobe)               (proxy, Send to)      reçus)
```

### Mise en place

- `MOUNTER_TOKEN` dans `.env` (posé par le script d'installation) ; modules `cifs` et `nfs` du noyau, présents sur Ubuntu.
- **NFS** : l'export autorise l'adresse du serveur Theia, et de chaque worker en Swarm ; les fichiers sont lisibles par
  l'utilisateur 10001, et inscriptibles par lui si le stockage est en écriture.
- **Docker Swarm** : le service de montage tourne avec Compose sur chaque nœud (`scripts/swarm.sh mounter`).

Puis **Stockage → Ajouter un stockage**. **Tester la connexion** monte le partage dans un dossier temporaire, vérifie la lecture
et l'écriture, puis démonte : rien n'est enregistré.

### Fichiers et indexation

| Fichier du partage | Dans Theia |
|---|---|
| nouveau et stable | un média, indexé une seule fois |
| modifié | réindexé |
| disparu | marqué **absent du stockage**, jamais supprimé automatiquement |
| revenu | la marque est retirée |
| en cours de copie | attendu (voir [Surveillance](#surveillance-watch-folder)) |
| caché, lien symbolique, chemin de plus de 400 caractères | ignoré |

Un stockage non monté n'est jamais scanné : une coupure ne passe pas pour une suppression. **Supprimer un média de Theia avec le
bouton Supprimer ne supprime jamais l'original du partage** ; seule la brique de workflow
[« L'asset et ses fichiers »](workflows.md#supprimer) le peut.

**Mettre en pause l'indexation** arrête le scan en cours et garde les médias déjà trouvés.

### Reprendre une archive existante

Case **Médias déjà archivés** d'un stockage, en lecture seule ou en écriture (pas pour un playout). Utile pour une migration :

- les médias trouvés ensuite arrivent avec la bille orange **archivé** ; proxy, vignette et recherche fonctionnent normalement ;
- l'original ne bouge pas et reste téléchargeable. **Restaurer** le copie dans le stockage de Theia, et le scan n'en refait pas un second média ;
- sur un stockage en lecture seule, la copie archivée est toujours gardée ;
- les médias indexés avant de cocher la case ne changent pas. Un direct enregistré sur ce stockage n'est pas marqué archivé.

L'indexation lit chaque fichier en entier pour en faire le proxy : sur une archive sur bande, prévoir le rappel des fichiers.

### Droits, mots de passe et montage

- **Droits constatés** : Theia essaie réellement la lecture et l'écriture à chaque montage, puis toutes les heures. Le résultat
  est affiché dans le détail du stockage.
- **Lecture seule par défaut.** Le montage utilise `nosuid,nodev,noexec`.
- **Mot de passe SMB** : transmis directement au service de montage, qui le garde dans son volume privé. Il n'est ni en base, ni
  dans les sauvegardes, ni dans les journaux. Changer de serveur demande de le ressaisir.
- **Service de montage** : seul service privilégié de Theia, sans port publié. Un NAS en panne ne bloque pas les autres
  services, et les montages restent actifs si le service s'arrête.
- Les médias suivent les droits du dossier choisi pour le stockage.

### Écrire un ingest sur un stockage

Un stockage n'est proposé comme destination que s'il est monté, que sa lecture et son écriture sont confirmées, et qu'il n'est
pas un stockage de playout. Le fichier est écrit sous un nom caché, puis renommé et indexé sur place.

### Plusieurs nœuds (Swarm)

Avec `scripts/install.sh --swarm --worker USER@HÔTE` (4 workers au plus), un service de montage tourne sur chaque nœud. Ajouter,
modifier ou supprimer un stockage dans l'interface l'applique partout ; un nœud éteint se remet à jour seul.

Le détail du stockage affiche une ligne **Par nœud**. L'état global est celui du manager. Un échec sur un seul worker empêche ce
qui en dépend là-bas : l'ingest sur le nœud d'ingest, les proxys et envois sur ce worker. La cause habituelle est un export
NFS ou un pare-feu limité à l'adresse du manager.

### Supprimer un stockage

Le stockage doit être **déconnecté**, puis il faut saisir « Supprimer ». Ses médias sont retirés de Theia (fiches, vignettes,
proxys, métadonnées) ; **aucun fichier n'est supprimé sur le partage**. C'est refusé tant qu'un ingest ou un envoi y écrit.

### Surveillance (watch folder)

Un stockage surveillé est relu régulièrement, et ses nouveaux fichiers sont indexés seuls : **Activer la surveillance** sur sa
carte.

> À ne pas confondre avec le déclencheur de workflow **Watch folder** ([workflows.md](workflows.md#watch-folder)), qui importe
> les fichiers d'un sous-dossier précis et lance un workflow. Ce sous-dossier est exclu de la surveillance décrite ici.

- **Premier scan** immédiat, puis toutes les 120 s par défaut (60 s au minimum). Pour un très gros partage, choisir 5 à 30 min.
- **Tous les sous-dossiers** sont lus, sauf ceux que Theia crée (destinations d'ingest) et ceux qui commencent par `.`, `#`
  ou `@`.
- **Copie en cours** : un fichier n'est indexé que si sa taille et sa date n'ont pas changé pendant `STORAGE_STABLE_SECONDS`
  (60 s) et s'il peut être lu. Cela vaut aussi pour les scans manuels.
- **Coupure** : rien n'est marqué absent. Un scan de rattrapage part dès le retour du stockage.
- **Dossier illisible** : signalé, et rien de ce qu'il contient n'est marqué absent.
- **Lecture seule** : Theia ne modifie, ne déplace et ne renomme jamais un fichier surveillé.
- **Délai** : un changement fait directement sur le NAS peut mettre 30 s de plus à apparaître (cache du client SMB).
  Un fichier déposé autrement que par SMB (NFS, ou sur le NAS lui-même) est vu aussi : Theia ne garde pas la liste des dossiers
  (`nohandlecache`).

Réglages : `STORAGE_SCAN_MAX_FILES` (fichiers par scan) et `STORAGE_SCAN_WORKERS` (dossiers lus en parallèle, 8). Theia
n'utilise pas inotify, qui ne voit pas les changements faits par les autres clients d'un partage.

### Essai avec des serveurs de test

```bash
SMB_TEST_PASSWORD=… docker compose -f docker-compose.yml -f docker-compose.storage-test.yml up -d samba-test nfs-test
```

Déclarer ensuite `//samba-test/videos` (compte `mamtest`) et `nfs-test:/export`. **Jamais en production.** Tests :
`tests/test_storages.py`, `tests/test_storage_watch.py`.

## Send to (envoi vers le playout)

Depuis la fiche d'un média, **Send to** livre le média à un **stockage de playout** : un stockage SMB ou NFS
ajouté dans **Stockage** avec l'utilisation « **Playout (étiquette `ply`)** ». Le fichier livré respecte le profil
**PAD HD** de la recommandation **CST-RT-040-TV v1.2** (13/12/2016, CST/FICAM/HD Forum, version en vigueur
citée par les diffuseurs), les niveaux vidéo **EBU R 103 v3.0** (2020) et la sonie **EBU R 128**.

### Profil appliqué (mam/pad.py)

| Domaine | Exigence | Référence |
|---|---|---|
| Conteneur | MXF OP1a, **AMWA AS-10 shim HIGH_HD_2014** (métadonnées AS-10 écrites par **bmx**, EBU), frame wrapping, aucune piste SMPTE 436 | CST §3.1, §3.2.1 |
| Vidéo | MPEG-2 4:2:2P@HL Long GOP 50 Mbit/s CBR (XDCAM HD422), 1920×1080, **1080i25 trame haute en premier**, 16:9, BT.709, GOP fermé et constant | CST §1.4.2, §2.1.1 ; AS-10 |
| Niveaux | R, G, B (donc Y) entre **20 et 984** (10 bits ; 5–246 en 8 bits) après filtrage 1/16·[1 2 3 4 3 2 1] horizontal et 1/4·[1 2 1] vertical par trame ; hors tolérance si **plus de 1 %** des pixels de l'image active | CST §2.1.3 ; EBU R 103 |
| Audio | **8 pistes mono PCM 24 bits 48 kHz**. 1-2 : mixage principal (impaire = gauche ; mono dupliqué ; 5.1 réduit en Lo/Ro, centre et arrières à −3 dB) ; 3-8 : autres canaux de la source dans l'ordre, sinon silence | CST §2.2.5, §3.2.3 |
| Sonie (pistes 1-2) | > 2 min : **−23,0 LUFS ± 1 LU**, LRA ≤ 20 LU ; ≤ 2 min : −23,0 LUFS, court terme max ≤ −20 LUFS ; **crêtes vraies ≤ −3 dBTP** | CST §2.2.2 |
| Timecode | **10:00:00:00**, identique dans Material Package, File Source Package et System Item | CST §3.1, §3.2.1 |

### Déroulement d'un envoi

1. **Vérifications** : stockage `ply` actif, en écriture, monté ; nom libre (ou remplacement confirmé) ; dossier
   temporaire caché `.theia-send-<id>` créé sur le stockage et **écriture vérifiée** (connectivité SMB/NFS, droits) ;
   **espace libre** suffisant (source + flux intermédiaires + fichier final).
2. **Copie de l'original** dans ce dossier temporaire (rien n'est écrit sur le stockage de Theia : **aucun pivot
   intermédiaire**).
3. **Analyse** : structure (ffprobe), sonie EBU R 128 du mixage principal. Média **déjà au profil** → contrôle complet
   de la source elle-même ; conforme → publié **tel quel, sans transcodage**.
4. Sinon, **transcodage direct dans le dossier temporaire du stockage `ply`** (conteneur FFmpeg dédié : vidéo
   recopiée si elle est déjà conforme, sinon encodée ; 50p → 1080i25 par entrelacement de deux images ; 25p transporté
   en 1080i25 ; autre cadence convertie et signalée), puis encapsulation AS-10 par bmx (qui vérifie aussi les
   paramètres exigés par le shim).
5. **Contrôle complet du fichier final** : structure et métadonnées AS-10, intégrité (`mxf2raw --check-complete`),
   timecodes image par image, vidéo, 8 pistes audio, durée, niveaux EBU R 103, sonie EBU R 128.
6. **Conforme seulement** : renommage **atomique** vers le nom final (même dossier). Le dossier temporaire est
   toujours supprimé ; un fichier partiel ou non conforme n'apparaît jamais sous le nom final.

### Si le média n'est pas conforme

| Écart | Ce que fait Theia |
|---|---|
| Format, cadence ou conteneur | transcodage au profil PAD |
| Sonie | gain linéaire vers −23 LUFS, si les crêtes restent ≤ −3 dBTP ; sinon refus (« à reprendre au mixage »), sans compression ni limiteur |
| Dynamique (LRA) > 20 LU | refus |
| Niveaux vidéo hors tolérance | refus : Theia ne corrige pas l'image |

**Envoyer quand même**, sur un envoi en échec, crée un nouvel envoi au **format pivot** des Paramètres, sans le blocage du
profil PAD. Sans format pivot, ou pour un média non vidéo, l'original est livré tel quel.

### Suivre un envoi

- **Page Jobs, type « Send to »** : destination exacte, étape, avancement, conformité, dernière erreur et relance.
- **Fiche du média, onglet Envois** : mode (copie ou transcodage), corrections, notes et rapport.
- **Rapport** : chaque contrôle avec la valeur attendue, la valeur mesurée et la référence.
- **« Terminé »** ne s'affiche qu'après relecture du fichier à destination.

### Règles d'un envoi

- **Droits** : lecture du média et dépôt sur le dossier rattaché au stockage de playout.
- **Jamais d'écrasement silencieux** : si le nom existe, un nom libre est proposé ; remplacer demande une confirmation.
- **Reprise** : un stockage non monté fait attendre l'envoi ; une coupure est retentée 3 fois. Droits refusés, espace
  insuffisant et non-conformité passent en échec, avec l'action à mener. Un arrêt du service reprend l'envoi depuis le début.
- **Ressources** : chaque conteneur prend une place FFmpeg. L'analyse des niveaux se règle dans **Paramètres → Contrôle PAD**
  ([media-processing.md](media-processing.md)).

**Non contrôlé automatiquement** : dialogues en court terme, qualité subjective, downmix et phase, fiche XML et sous-titres STL
propres à chaque chaîne. Chaque rapport le rappelle.

### Stockage de playout (`ply`)

Il doit être en écriture. Il n'est **jamais indexé ni surveillé**, et ne reçoit pas d'ingest. Donner l'étiquette `ply` à un
stockage existant coupe sa surveillance ; ses médias déjà indexés restent dans Theia. Le supprimer efface l'historique de ses
envois, pas les fichiers livrés.

**API** : `POST /assets/{id}/sends`, `GET /assets/{id}/send-options`, `GET /sends`, `GET /sends/{id}/report?format=txt|json`,
`POST /sends/{id}/force-pivot`. **Outils** : FFmpeg et bmx 1.7 (EBU), compilé dans l'image.

## Subclips

Un **subclip** est un extrait d'une vidéo, défini par un point **IN** (inclus) et un point **OUT** (exclu). Il ne copie ni ne
modifie l'original.

**Créer**, sur la fiche du média : poser IN et OUT avec les touches **I** et **O**, les boutons ou les drapeaux de la timeline,
puis donner un titre. **Lire IN → OUT** vérifie l'extrait.

**Chaque subclip est aussi un média**, avec sa fiche, son ID, ses métadonnées, son proxy et sa vignette ; il porte la mention
**Subclip**.

| Point | Comportement |
|---|---|
| Proxy et vignette | découpés dans le proxy du média d'origine, sans relire l'original. Ils attendent ce proxy s'il n'est pas prêt ; s'il a échoué, l'original est lu |
| Métadonnées | recopiées du média d'origine à la création, puis indépendantes |
| Télécharger l'original | donne le fichier entier |
| Supprimer | supprimer le média enfant supprime le subclip, jamais l'original ; supprimer le média d'origine supprime ses subclips |
| À faire sur le média d'origine | nouvelle version, archivage, autre subclip |
| Workflows | bouton **Workflow** : seul le segment est traité ([workflows.md](workflows.md#workflows-sur-un-subclip)). Un subclip ne déclenche pas « Média prêt » |

### Subclips : envoi d'un segment

**Send to** livre seulement le segment, extrait **à l'image près et sans perte**, puis contrôlé comme un média entier. Les
points sont copiés dans l'envoi : modifier le subclip ensuite ne change pas un envoi demandé. **Envoyer quand même** est
refusé si aucun format pivot n'est configuré : l'original entier n'est jamais livré à la place du segment. Prévoir environ
25 Mo d'espace temporaire par seconde.

### Règles des subclips

- Vidéos indexées seulement, une image au minimum, 500 subclips au plus par média, jamais deux fois le même segment.
- Lire demande le droit de lecture sur le dossier du média ; créer, modifier et supprimer, le droit de modification.
- API : `GET` et `POST /assets/{id}/subclips`, `PATCH` et `DELETE /subclips/{id}`.

## Projets de montage

Les projets **Premiere Pro** (`.prproj`), **After Effects** (`.aep`, `.aepx`) et **DaVinci Resolve** (`.drp`) se déposent depuis
la page **Déposer**, comme un média. Un projet est un asset ordinaire : dossier, droits, versions, historique. Le repère de son logiciel
remplace l'aperçu et la vignette. Il n'est relié à aucun média. Sa fiche s'ouvre sur l'onglet **Projet** :

| Action | Effet |
|---|---|
| **Télécharger**, puis **Déposer une nouvelle version** | sur la ligne du projet, sans ouvrir sa fiche. Le fichier redéposé (même extension) devient la version suivante ; les précédentes restent téléchargeables |
| **Déposer un dossier de projet** | tout le dossier autour du projet, sous-dossiers compris. Chaque fichier garde sa **place** (`Audio/voix.wav`). Caches de montage et fichiers cachés écartés. Redéposé, le dossier met à jour les fichiers connus (nouvelle version) ; un fichier de même taille est laissé tel quel, sauf le projet |
| **Ajouter une LUT** (fiche d'un projet Resolve) | `.cube`, `.3dl`, `.cdl`, ou `.ale` (liste de plans Avid, avec ses valeurs d'étalonnage), 64 Mo au plus. Une LUT n'a **pas de fiche** : elle appartient au projet et est supprimée avec lui. Redéposée à la même place, elle remplace la précédente. Refusée ailleurs que dans un projet Resolve |
| **Tout le dossier (.zip)** | le projet, ses fichiers et ses LUT, avec la même arborescence. Sans place connue : `Médias/` et `LUT/` |
| **Retirer** | enlève la ligne de la liste ; le fichier est conservé dans Theia |

Un projet n'a **ni « Send to » ni workflow** : boutons absents de sa fiche et des menus, refus par l'API (422), et déclencheurs
automatiques (« Média prêt », recherche, planifié, dossier d'une boucle) qui l'ignorent. Déposé dans un watch folder, il est
importé sans lancer le workflow.

La fiche du projet liste, pour information, les noms des médias qu'il utilise. Le projet n'est ni ouvert ni modifié ; ses chemins
de médias restent ceux du poste de montage : le logiciel peut demander de relier les médias.

### Panneaux Premiere Pro et After Effects

Un panneau dans le logiciel de montage pour chercher dans Theia, importer et renvoyer le montage. Le même pour les deux logiciels :

| | Premiere Pro | After Effects |
|---|---|---|
| Version | 25.6 ou plus récent | 27.1 ou plus récent, **version bêta d'Adobe** pour l'instant |
| Ce qui est renvoyé | la séquence ouverte | la composition ouverte, compositions imbriquées comprises |
| Réglage de l'export | un préréglage `.epr` | un modèle de sortie enregistré dans After Effects (vidéo ou son, pas une suite d'images) |

**Installer**

1. **Mon compte → Panneaux Premiere Pro et After Effects** : télécharger celui du logiciel, puis double-cliquer le fichier. Il est préparé
   pour l'adresse de ce Theia.
2. **Mon compte → Tokens d'API** : créer un token avec les permissions « Lire » et « Déposer ».
3. Ouvrir le panneau **Theia** dans le logiciel (Premiere : **Fenêtre → UXP Plugins → Theia**), coller le token, choisir un dossier de travail.

Le poste doit reconnaître le certificat HTTPS de Theia. Sur macOS, une adresse en `http://` est refusée.

**Monter et renvoyer**

- **Importer le proxy** suffit pour monter. **Importer le master** prend l'original.
- **Renvoyer** télécharge les masters utilisés, les met à la place des proxys, exporte et dépose le montage dans le dossier choisi.
- Chaque plan est comparé avant et après (position, durée, cadence ; timecode dans Premiere, taille d'image dans After Effects). Au moindre
  écart, les proxys sont remis et rien n'est envoyé : le panneau dit quel plan pose problème.

**À savoir**

- Premiere : le proxy n'a que la première piste son, en stéréo. Quand l'original en a davantage, Premiere peut refuser le remplacement : le
  panneau prévient dès l'import, et il vaut mieux importer le master.
- After Effects : l'élément a la taille du master dès l'import (proxy natif du logiciel), positions et échelles ne bougent donc pas. Le son
  peut n'être entendu qu'une fois les masters en place. Pour un subclip, les points d'entrée et de sortie sont notés en commentaire de l'élément.
- Un master archivé est à restaurer d'abord dans Theia.
- DaVinci Resolve : pas de panneau. Ses scripts sont réservés à la version payante (Studio) depuis la 21.1.
