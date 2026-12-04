# Ingest, stockages et envois

[← Retour au README](../README.md)

Ingest SRT et MXL, stockages SMB/NFS et watch folders, envoi vers le playout (Send to).

## Ingest de flux SRT

Le menu **Ingest** reçoit des vidéos en direct via **SRT** et les enregistre dans la médiathèque ; pendant la réception, un **proxy en cours de création** est lisible dans le navigateur (voir plus bas). Tests : `tests/test_ingest_api.py`, `tests/test_ingest_recorder.py` (dont un vrai flux SRT émis par FFmpeg), `tests/test_live_proxy.py`, parcours e2e « Ingest SRT » (lecture du direct dans Firefox).

```
émetteur (OBS, encodeur, ffmpeg) ──SRT/UDP chiffré──▶ service ingest (FFmpeg en écoute, copie sans réencodage)
                                                        │ /ingest/<enregistrement>/stream.ts ──▶ proxy en direct (HLS H.264)
                                                        ▼ fin du flux
                                   stockage objet ◀── finalisation ──▶ asset (dossier cible) ──▶ file « index » ──▶ vignette, proxy
```

| Point | Comportement |
|---|---|
| Test et redémarrage | `POST /ingest/sources/test` (`ingest.manage`) : vérifie une configuration sans l'enregistrer — paramètres SRT (erreurs par champ), port libre dans la plage, service d'enregistrement joignable, dossier et stockage de destination — et renvoie l'adresse pour l'émetteur. `POST /ingest/sources/{id}/restart` : redémarre l'écoute (réception en cours arrêtée, reçu enregistré ; 409 si la source est arrêtée). Audit `ingest_source_restarted` |
| Architecture | Couche séparée de l'API : `mam/ingest/connectors.py` définit l'interface commune (validation des paramètres, commande d'enregistrement, diagnostic, adresse) et un registre ; `srt.py` est le premier connecteur. Un nouveau protocole (MXL, RTMP…) = un connecteur enregistré, sans toucher à l'API, au modèle ni au service. Les paramètres propres au protocole sont rangés dans `ingest_sources.config` (migration 0010). |
| Service `ingest` | Un fil par source active : FFmpeg en mode *listener*, flux MPEG-TS **enregistré tel quel** (`-c copy`). Indépendant des workers de transcodage : une file FFmpeg saturée n'interrompt pas la réception ; l'enregistrement n'occupe pas de place parmi les 8 conteneurs de transcodage. **Une seule instance** (les ports d'écoute ne se partagent pas). |
| Sécurité | Configuration réservée aux **administrateurs connectés par session** (un token d'API ne peut pas). **Chiffrement obligatoire** : phrase secrète de 10 à 79 caractères ASCII, AES-128/192/256 ; un émetteur sans la bonne phrase est refusé par SRT (affiché sur la source). La phrase n'est **jamais renvoyée par l'API ni journalisée** ; elle est stockée en clair dans PostgreSQL (le service doit la transmettre à SRT) : protéger les accès à la base et à ses sauvegardes. Options SRT passées à FFmpeg comme arguments séparés, jamais dans l'URL. |
| Validation | Nom (1–100 caractères), dossier cible existant, port entier dans la plage ouverte (`INGEST_PORT_MIN`–`INGEST_PORT_MAX`, unique), latence 20–8 000 ms, longueur de clé 16/24/32, durée maximale bornée par `INGEST_MAX_DURATION_SECONDS` (12 h par défaut) ; taille facultative (vide : aucune limite, sauf plafond `INGEST_MAX_BYTES` s'il est défini), l'enregistrement s'arrêtant de toute façon en conservant la partie reçue si l'espace disque descend sous `INGEST_MIN_FREE_BYTES` ; erreurs 422 rattachées au champ. |
| Droits | Suivi : sources et enregistrements des dossiers cibles lisibles (`read`) ; adresse de connexion : droit `upload` sur le dossier cible ; un dossier cible d'une source ne peut pas être supprimé (409). |
| Fin d'un enregistrement | Émetteur déconnecté, durée ou taille maximale atteinte, espace disque sous `INGEST_MIN_FREE_BYTES` (arrêt propre, fichier conservé), source désactivée/modifiée/supprimée (ce qui a été reçu est enregistré), redémarrage du service (reprise au démarrage). Un flux vide ne crée pas de média. |
| Reprise sans doublon | L'identifiant de l'asset est réservé dès le début de la réception : une finalisation relancée (stockage indisponible : 5 tentatives à délai croissant, puis « En échec » avec bouton **Relancer l'envoi**) réutilise le même identifiant et la même clé de stockage. |
| Suivi du service | Battement de cœur dans Redis (`mam:ingest:heartbeat`) : l'interface affiche « Service d'enregistrement injoignable » s'il cesse. Journaux `mam.ingest` (Grafana, logs) : réception commencée/terminée, média enregistré. FFmpeg s'arrête avec le service (aucun écouteur orphelin). |

Adresse affichée aux émetteurs (`mam/ingest/announce.py`, recalculée à chaque affichage, jamais mémorisée) : `INGEST_PUBLIC_HOST` s'il est renseigné ; sinon l'IP de `INGEST_BIND` si elle est précise (seule IP où les ports sont publiés) ; sinon l'hôte par lequel on ouvre l'interface. L'API tourne en conteneur et ne lit jamais ses propres interfaces (172.x). Un avertissement accompagne l'adresse si les ports ne sont publiés que sur 127.0.0.1. En Swarm, renseigner `INGEST_PUBLIC_HOST` avec l'IP du nœud média.

Émettre un flux de test (adresse affichée sur la source) :

```bash
ffmpeg -re -f lavfi -i testsrc=duration=30:size=1280x720:rate=25 -f lavfi -i sine=duration=30 \
  -c:v libx264 -preset veryfast -g 50 -c:a aac -f mpegts -passphrase 'LA_PHRASE_SECRÈTE' -pbkeylen 16 \
  'srt://IP_DU_SERVEUR:9000?mode=caller&latency=120000&linger=3'
```

Ne pas ajouter `-shortest` à un émetteur FFmpeg : cette option retient jusqu'à 10 s de paquets avant l'envoi (flux reçu par à-coups, proxy en direct retardé).

`linger=3` : à la fin, l'émetteur FFmpeg attend que ses derniers paquets soient partis avant de raccrocher. Sans cela (valeur par défaut de SRT en direct), environ 1 à 2 s de fin de flux sont perdues **côté émetteur** ; Theia enregistre tout ce qu'il reçoit (mesuré : 250/250 images avec `linger=3`, 210/250 sans).

Ports : Compose publie `INGEST_PORT_MIN`–`INGEST_PORT_MAX`/**UDP** sur `INGEST_BIND` (défaut `127.0.0.1`, local uniquement). Recevoir depuis le réseau demande `INGEST_BIND=0.0.0.0` **et** l'ouverture de ces ports UDP au pare-feu : décision d'exploitation à prendre explicitement ; ne pas les exposer sur Internet sans filtrage des adresses sources. **Docker Swarm** : ports 9000-9003/udp publiés en mode host sur le nœud média (`deploy/swarm/stack.yml`).

### Proxy en cours de création (*growing proxy*)

Pendant qu'un flux SRT est reçu, un proxy **H.264 lisible dans le navigateur** est produit au fil du direct : bouton **Regarder en direct** sur la page Ingest (source en réception et historique), puis sur la fiche du média tant que le proxy définitif n'est pas prêt. Le fichier reçu reste enregistré tel quel. À la fin, **le proxy en direct devient le proxy définitif sans second encodage** : ses segments sont réassemblés en MP4 « faststart » (copie des flux, job FFmpeg court dans un conteneur dédié) puis validés comme un proxy calculé (lisible dans un navigateur, durée de la source à 2 % près) ; le job affiche « proxy en direct réutilisé (sans réencodage) » et les logs `proxy_reused_from_live`. Proxy en direct absent, interrompu, incomplet ou invalide (ou segments illisibles) : calcul habituel depuis le fichier reçu, log `proxy_recomputed` avec la raison. Le proxy définitif attend au plus `2 × LIVE_PROXY_IDLE_SECONDS + 30 s` la fin du job du direct. Les segments ne sont supprimés qu'une fois le proxy définitif prêt. Code : `mam/live.py`, `Transcoder.process_live`, `mam/ui/static/js/liveplayer.js`.

```
enregistreur : /ingest/<enr>/stream.ts (MPEG-TS, écrit à chaque trame)
      │ tâche « live » prioritaire dès le début de la réception
      ▼
conteneur FFmpeg dédié (1 des 8 places) : -follow 1 (suit le fichier), H.264 High + AAC, image clé toutes les 2 s,
      │ HLS à segments fMP4 de 2 s ; /input = dossier de l'enregistrement monté en LECTURE SEULE
      ▼
transcoder : chaque segment terminé → stockage objet live/<enr>/seg_NNNNN.m4s, durée en base
      ▼
API (droit read du dossier) : /ingest/recordings/<enr>/live/index.m3u8, init.mp4, seg_NNNNN.m4s ──▶ lecteur MSE
```

| Point | Comportement |
|---|---|
| Format | HLS à segments **fMP4** (`init.mp4` + segments de 2 s, `#EXT-X-PLAYLIST-TYPE:EVENT`, `#EXT-X-ENDLIST` à la fin), vidéo **H.264 High 4:2:0**, audio AAC stéréo 48 kHz : mêmes réglages que le proxy définitif (`PROXY_MAX_HEIGHT`, `PROXY_CRF`, `PROXY_PRESET`), indépendants du format pivot. |
| Ce qui est présenté comme lisible | Uniquement des segments **complets** et déjà envoyés au stockage : la liste servie est construite depuis la base, jamais depuis la liste en cours d'écriture de FFmpeg. Bouton « Regarder » affiché seulement à partir du premier segment publié. |
| Lecture | Lecteur intégré sans dépendance (Media Source Extensions) : Chrome, Edge, Firefox, Safari macOS ; Safari iOS ≥ 17.1 (ManagedMediaSource). Navigateur sans MSE H.264 : message explicite, pas de lecture. Démarrage près du direct, **retard d'environ 6 à 10 s** (segment de 2 s + envoi + relecture de la liste toutes les 2 s) ; « Revenir au direct » si l'on a pris du retard. Mémoire bornée (~30 s chargées en avance, ce qui est à plus de 60 s derrière est retiré). CSP : seul ajout `media-src blob:`. |
| Ressources | Le job occupe **une des 8 places FFmpeg** pendant toute la réception ; tâche **prioritaire** (prise avant les vignettes, proxys et pivots en attente), jamais au-delà de la limite. Aucune place libre pendant toute la réception : pas de proxy en direct (« Pas de proxy en direct »), le proxy définitif suit. L'enregistrement n'attend jamais le job : une saturation FFmpeg n'interrompt pas la réception. Durée maximale du job : `INGEST_MAX_DURATION_SECONDS` + 10 min (lanceur). |
| Fin | FFmpeg s'arrête `LIVE_PROXY_IDLE_SECONDS` (20 s) après les dernières données reçues. Arrêt alors que la réception continue (silence prolongé) : « Proxy en direct interrompu », ce qui est publié reste lisible. Le job ne démarre qu'après les premiers octets reçus. |
| Tâches longues | La tâche repousse son échéance de visibilité tant qu'elle tourne (`TaskQueue.touch`, un tiers de `TASK_VISIBILITY_TIMEOUT`) : jamais reprise en double ; si le worker meurt, reprise après le délai et état « interrompu ». S'applique aussi au format pivot. |
| Proxy définitif | **Réutilisation du proxy en direct** (réassemblage sans réencodage, puis validation : lisible, durée de la source) ; repli sur le calcul habituel s'il est inutilisable. Un seul encodage par ingest SRT au lieu de deux. |
| Nettoyage | Segments supprimés quand le proxy définitif est prêt, ou quand le média est supprimé. |
| Base | `ingest_recordings.live_status`, `live_error`, `live_segments` (durées des segments publiés), migration 0013 (ajouts seulement). |
| Limites | **SRT seulement** (MPEG-TS : se lit pendant l'écriture). **MXF en cours d'écriture (« growing MXF ») non pris en charge** : index et partitions écrits au fil de l'eau ou à la fin, FFmpeg ne sait pas suivre ces fichiers de façon fiable ; les fichiers des stockages SMB/NFS sont indexés une fois stables. Désactivation : `LIVE_PROXY_ENABLED=false`. |

## Ingest MXL (Media eXchange Layer) — bêta

[MXL](https://github.com/dmf-mxl/mxl) (SDK alpha de l'EBU / DMF, Apache-2.0) échange des flux **non compressés en mémoire partagée** entre applications **du même serveur** : un « domaine » (dossier sur un tmpfs, ex. `/dev/shm/mxl`) contient un dossier par flux (`<uuid>.mxl-flow/` : `flow_def.json` NMOS IS-04, `data`, `grains/`). Ce n'est ni un protocole réseau ni un format de fichier. Theia lit ces flux et en fait des médias.

| Étape | Fonctionnement |
|---|---|
| Activation | **Activé par défaut** par `scripts/install.sh`, racine des domaines `/dev/shm/mxl` (`--mxl-domain CHEMIN` pour une autre racine, `--no-mxl` pour le retirer, choix mémorisés). La racine est montée **en lecture seule** sur `/mxl` dans l'api et l'ingest. Elle n'est **jamais créée par le script** : Docker la crée au démarrage, au nom de root, et la recrée après un redémarrage (tmpfs vidé). Un dossier sous `/dev/shm` appartenant à un utilisateur ordinaire est effacé par systemd à la fin de sa dernière session (`RemoveIPC=yes`, constaté en production) : le script l'avertit, et le service d'ingest signale un montage dont la source a disparu (« supprimé sur l'hôte », au lieu d'un faux « disponible »). Image d'ingest **media-mxl** (SDK MXL figé + greffon GStreamer `mxlsrc`, 20 à 40 min la première fois ; garde d'espace `MXL_MIN_FREE_GB`, 10 Go). Au repos : aucun processus en plus. |
| Domaines | La racine est un domaine, ou contient des domaines : sous-dossiers (2 niveaux au plus) avec un `domain_def.json` (identifiant, libellé, description) ou des flux, comme les applications de l'exercice 4 de [cbcrc/mxl-hands-on](https://github.com/cbcrc/mxl-hands-on). Theia ne crée ni ne modifie de domaine ou de flux. |
| **Page MXL** (administrateurs, `#/mxl`) — **seul parcours MXL** | Inspirée de MXL Info GUI : domaine **réellement utilisé** par le service d'ingest et domaine demandé (statut **Appliqué / En attente / Échec / Non confirmé**), services concernés (repliés s'ils sont tous OK), puis le **navigateur des flux** : à gauche, la liste des flux du domaine choisi (sélecteur « Domaine » dans la barre), **groupés par fonction média** (*group hint* NMOS du `flow_def.json`, ex. « Media Function 7 pipeline0 »), avec état (pastille **Actif** / **Interruption** : écrivain présent mais plus d'écriture depuis 3 s / **Arrêté** : aucun écrivain), type (VID, AUD, ANC), signal en une ligne (`1920×1080p25 · 10 bits · 4:2:2`, `2 voies · 48 kHz · 32 bits`), débit et mini-courbe, badge REC pendant un enregistrement ; recherche (nom, identifiant, groupe, description ; casse et accents ignorés), filtres par état et par type ; compteurs et **débit total** des flux actifs ; flèches ↑ ↓ / Début / Fin pour passer d'un flux à l'autre. À droite, la **fiche du flux** : indicateurs en direct (**débit** et courbe sur 2 min, **cadence mesurée comparée à la nominale** avec alerte au-delà de 2 % d'écart, **latence** en ms et en grains, **âge de la dernière écriture** au moment du relevé, **profondeur du tampon** en ms), **Signal** (résolution, cadence, balayage, format, échantillonnage chroma et profondeur, colorimétrie, transfert, plage ; voies et fréquence pour l'audio), **Identité** (identifiant copiable, description, fonction média et rôle, domaine, type MIME, écrivain), **toutes les informations du SDK** (`mxl-info`, traduites, horodatages convertis, nom brut du champ), diagnostics, « Regarder en direct » et **enregistrement**. Aucune valeur n'est devinée : un champ absent du `flow_def.json` ou de `mxl-info` n'est pas affiché ou est marqué « inconnu ». La page Ingest ne montre plus MXL (sources et enregistrements SRT seulement). |
| Débit | **Mesuré**, jamais estimé : le service d'ingest relève l'index de tête de chaque flux de **tous les domaines** de la racine (8 au plus ; outil `mxl-info` du SDK) toutes les 5 s ; débit = Δindex / Δtemps × taille d'un grain non compressé (v210 : 128 octets par groupe de 48 pixels × lignes ; float32 : 4 octets × voies). « inconnu » (flux arrêté, premier relevé, SDK absent, domaine non actif, format non reconnu) est distinct de « 0 bit/s » (mesuré). |
| États | « **Actif** » qualifie un **flux** : un écrivain l'alimente (verrou du SDK) ; « **Interruption** » : écrivain présent mais plus d'écriture depuis 3 s ; « **Arrêté** » : aucun écrivain. Tous les domaines sont visibles, mesurés (débit, dernière écriture), regardables en direct **et enregistrables** : chaque enregistrement lit le **domaine de son flux** (vidéo et audio d'un même domaine), indiqué dans la liste des enregistrements ; plusieurs domaines peuvent être enregistrés en même temps (dans les limites d'enregistrements simultanés). Le domaine « **par défaut** » est seulement celui affiché à l'ouverture de la page et pris quand l'API ne reçoit pas de domaine (`POST /mxl/recordings`, champ `domain`, « / » pour la racine ; 422 s'il est invalide, hors de la racine ou absent). Compatible avec le modèle NMOS : un flux est désigné par son UUID et son domaine, sans basculement global. |
| **Regarder en direct** | **Vraie vidéo** du flux choisi (tout domaine), pas une suite d'images : à la demande, le service d'ingest lit le flux avec le SDK (GStreamer `mxlsrc`), l'encode en **aperçu H.264 léger : 288 lignes, 12,5 i/s, sans son** (x264 ultrafast, ~400 kbit/s, images en retard abandonnées, image clé chaque seconde) et FFmpeg le découpe en HLS fMP4 (segments de 1 s) ; **aucun enregistrement nécessaire** : le lecteur relit la liste toutes les 2 s jusqu'aux premiers segments (quelques secondes ; abandon expliqué après 60 s) ; segments dans le stockage objet (`live/mxl-<session>/`), servis par l'API (administrateurs, jeton média) au lecteur du proxy en direct. Quelques secondes de retard. Arrêt : fermeture du lecteur, **30 s sans spectateur**, ou **10 min** (relance possible) ; **2 lectures au plus** en même temps ; plusieurs écrans sur un même flux partagent la même lecture. Pas proposé sur un flux arrêté. Pendant un enregistrement : proxy en direct de l'enregistrement (H.264, avec le son, sans second encodage). Sans SDK : raison affichée, rien n'est simulé. API : `POST /mxl/flows/{id}/live`, `GET`/`DELETE /mxl/live/{session}`, `GET /mxl/live/{session}/index.m3u8`. Vérifié en réel : flux 1080p25 → vidéo H.264 640×360 à 25 i/s. |
| Enregistrement | « Démarrer l'enregistrement » (flux vidéo, flux audio facultatif, dossier, durée maximale, **destination du fichier**) puis « Arrêter » : réutilise l'ingest existant (une source MXL par flux, activée puis désactivée ; enregistreur, finalisation vérifiée, création du média, vignette et proxy). États : **Démarrage** (en attente des premières images), **En cours** (durée, taille), **Finalisation**, **Terminé** (lien vers le média), **Erreur** (raison). Un seul enregistrement par flux : 409 si déjà en cours ou demandé (doubles clics, deux écrans ; verrou Redis + contrôle en base). Le média n'existe qu'une fois le fichier finalisé et vérifié. API : `GET /mxl/recordings`, `POST /mxl/recordings`, `POST /mxl/recordings/{id}/stop` (`mxl.manage` ; liste : `mxl.view`). Audit : `mxl_recording_started`, `mxl_recording_stop_requested`. |
| Destination | **Stockage objet de Theia** (défaut, inchangé) ou **stockage réseau SMB/NFS** connecté dans le menu Stockage, avec un sous-dossier facultatif — mêmes règles et même mécanisme que l'ingest SRT : seuls les stockages en lecture et écriture confirmées sont proposés (jamais en lecture seule ni de playout ; refus 422 sinon), identifiants du partage jamais renvoyés (chiffrés, gérés par le service de montage). Le fichier est écrit sous un nom caché puis renommé : le média est créé et indexé en place **seulement une fois le fichier complet**. Partage non monté ou écriture refusée : enregistrement « en finalisation » avec la raison (« Écriture reportée… »), nouvel essai automatique (5 au plus, délai croissant), fichier reçu conservé ; tentatives épuisées : « en erreur » avec la raison. `POST /mxl/recordings` : `storage_id`, `storage_subdir` ; état : `storage_id`, `storage_name`, `storage_subdir` ; `asset_id` seulement une fois le média créé |
| Changement de domaine | Choix parmi les domaines trouvés ou saisie d'un chemin sous la racine ; « Vérifier » (lisible, nombre de flux) ; confirmation listant les conséquences ; étapes affichées (enregistré → appliqué par le service d'ingest), **sans redémarrage** : l'ingest applique le domaine demandé à sa boucle suivante (`INGEST_POLL_SECONDS`) et publie ce qu'il utilise ; l'interface n'affiche « Appliqué » qu'à ce moment. Les enregistrements gardent le domaine de leur flux (seuls ceux créés avant les domaines par enregistrement suivent le domaine par défaut). « Revenir à … » (domaine précédent). API : `GET /mxl`, `GET /mxl/flows`, `PUT /mxl/domain`, `POST /mxl/domain/revert` (administrateurs ; 422 si le domaine est invalide, hors de la racine ou absent). Audit : `mxl_domain_change_requested`, `mxl_domain_reverted`, `mxl_domain_applied`, `mxl_domain_apply_failed`. |
| Découverte | `GET /mxl/flows` (page MXL ; `GET /ingest/mxl/flows` conservé pour l'API) : identifiant, libellé, type (vidéo, audio, données), format, dimensions, cadence, canaux, description, fonction média (`group`, `group_role`), balayage, colorimétrie, transfert, plage, profondeur, échantillonnage chroma (déduit des composantes), **actif** (même test que `mxlIsFlowActive` du SDK : verrou de l'écrivain sur `data`). Lecture des descriptions seulement : aucun SDK requis côté API. |
| Source (interne) | Créée par la page MXL au démarrage d'un enregistrement : flux vidéo (obligatoire) et audio (facultatif) choisis parmi les flux découverts (ou UUID saisi pour un flux pas encore créé), dossier de destination, durée maximale ; « Vérifier » contrôle domaine, flux (présents, actifs, bon type) et SDK. |
| Enregistrement | GStreamer lit les flux (`mxlsrc`), encode en **H.264** (x264, qualité constante `MXL_X264_QUANTIZER`) et **AAC** stéréo 48 kHz, multiplexe en MPEG-TS vers FFmpeg, qui l'enregistre comme un flux SRT (limites de durée et de taille, avancement, proxy en direct, dépôt et indexation dans la médiathèque). Fin : durée maximale, arrêt de la source, ou **flux qui ne produit plus rien pendant `MXL_STALL_SECONDS`** (`mxlsrc` ne signale pas la fin quand l'écrivain s'arrête : constaté à l'essai). |
| SDK absent | Le service d'ingest publie ses capacités : protocole « indisponible » avec la raison (`MXL non configuré`, `GStreamer absent`, `greffon mxlsrc absent`), source en erreur explicite, nouvel essai chaque minute. Rien n'est simulé ; SRT et le reste de Theia ne sont pas affectés. |

**Vérifié** (`tests/test_ingest_mxl.py`) : découverte, validation, commande sans shell, capacités, API, et un **essai réel** — écrivain `mxlsink` (1080p25 v210 + audio float32), service d'enregistrement réel avec GStreamer `mxlsrc` dans l'image MXL (domaine en lecture seule), arrêt de l'écrivain détecté, fichier H.264 1080p + AAC, média créé (`MAM_MXL_IMAGE=mam-ingest-mxl pytest tests/test_ingest_mxl.py`).

**Sources vérifiées** (essais réels) :

| Source | Résultat |
|---|---|
| Écrivain GStreamer `mxlsink` du SDK de Theia (1.2) | enregistré : H.264 1080p25 + AAC (`tests/test_ingest_mxl.py`) |
| Générateur de test CBCRC (`ghcr.io/cbcrc/test-generator`, SDK release/v1.1) | découvert et enregistré par Theia (1.1 → 1.2) ; flux de Theia lus par MXL Info GUI 1.1 (1.2 → 1.1, en-têtes) |
| Gateway HLS CBCRC (`hls2mxl`) | **non compatible** : flux découverts, mais ses grains sont horodatés depuis le flux HLS (décalage de plusieurs heures avec l'heure courante, flux de référence de l'exercice) et le lecteur GStreamer `mxlsrc` — celui de Theia comme celui de CBCRC 1.1 — ne les lit pas ; elle télécharge aussi des paquets à chaque démarrage. Non intégrée. |
| SRT, RTSP vers MXL (gateway CBCRC) | non vérifiés (même gateway) |

**Générer un flux MXL de test** (le plus rapide) : `scripts/mxl-test-source.sh start [--domain test] [--size
1280x720] [--fps 25] [--pattern smpte|ball] [--duration 3600] [--name Test]`, puis `status` / `stop`. Il écrit une
vidéo v210 et un audio stéréo à l'heure courante avec l'écrivain `mxlsink` de l'image d'ingest MXL (aucune image ni
aucun service en plus, aucun port), dans la racine ou dans un domaine créé avec son `domain_def.json` ; il indique
ensuite le domaine par défaut de Theia (les flux sont enregistrables depuis leur domaine, quel qu'il soit) et l'heure de fin prévue (`status` aussi) ; identifiants
stables (même nom, mêmes flux : une source d'ingest reste valable d'un essai à l'autre) ; arrêt automatique après
`--duration`. Vérifié : flux découverts et actifs, enregistrés par Theia (H.264 1280×720 25 i/s + AAC), inactifs
après `stop` (`tests/test_mxl_test_source.py` pour les options). Il écrit dans le domaine réel : pour les essais.

**Démonstration (environnement de test uniquement)** : `docker-compose.mxl-demo.yml` ajoute le générateur CBCRC
(étiquette figée, `127.0.0.1:${MXL_DEMO_PORT:-9600}`, port TCP distinct des ports SRT UDP, sans authentification,
écrit dans la racine) ; jamais ajouté par `scripts/install.sh`. Procédure : docs/installation.md, § 10 bis.

**Limites** (fonction **bêta**, expérimentale) : même serveur uniquement (l'API « Fabrics » du SDK, RDMA entre serveurs, n'est pas intégrée) ; un flux vidéo et un flux audio par source (pas de flux de données / ANC, audio mixé en stéréo) ; encodage temps réel exigeant (plusieurs cœurs en Full HD : `INGEST_CPUS`, 4 par défaut avec MXL ; 8 bits 4:2:0, pas de 10 bits) ; SDK en version alpha ; les fichiers du domaine doivent être lisibles par l'utilisateur 10001 ; Docker Swarm non couvert (le domaine est local à un nœud).

## Stockages SMB/NFS

Le menu **Stockage** connecte des partages **SMB** et des exports **NFS** ; leurs médias sont **indexés en place** (l'original reste sur le stockage ; vignette et proxy vont dans le stockage objet de Theia). Tests : `tests/test_storages.py`, parcours e2e « Stockage SMB » (montage simulé), vérification réelle sur le serveur avec `docker-compose.storage-test.yml`.

```
NAS (SMB/NFS) ◀── mount ── storage-mounter (seul service privilégié)
                                │ STORAGE_HOST_ROOT/<id>  (propagation rshared → rslave)
          ┌─────────────────────┼──────────────────────┬────────────────────┐
         api (lecture : aperçu,  indexer + scanner     transcoder            ingest (écriture :
         téléchargement)         (scan, ffprobe)       (vignette, proxy ;    fichiers reçus)
                                                       écriture : Send to
                                                       vers les ply)
```

| Point | Comportement |
|---|---|
| Montage | Service `storage-mounter` : root dans son conteneur avec **CAP_SYS_ADMIN** et profil AppArmor par défaut levé (il interdit `mount`) — **seul service privilégié**, sans port publié. Il lit la configuration voulue en base toutes les 10 s, monte/remonte/démonte sous `STORAGE_HOST_ROOT/<id>`, vérifie que le stockage répond (délai borné : un NAS tombé ne bloque rien) et écrit l'état, l'espace libre et une **erreur compréhensible** (identifiants refusés, serveur injoignable, partage introuvable, version refusée…). Options construites à partir de champs validés : `nosuid,nodev,noexec`, **lecture seule par défaut**, `soft` ; aucune option libre. |
| Identifiants | Le mot de passe SMB va **de l'API directement au service de montage** (réseau interne, `MOUNTER_TOKEN`), qui l'écrit dans son volume privé (`mountercreds`, fichier 0600, `credentials=` de mount.cifs). Il n'est **ni en base ni dans ses sauvegardes, ni dans les journaux, ni sur une ligne de commande**, et n'est jamais réaffiché. NFS : accès selon l'adresse du serveur Theia (pas de mot de passe ; `sec=sys`). |
| Droits | Configuration, parcours et scans : **administrateurs** connectés par session. Les médias indexés sont rangés dans le dossier choisi et suivent ses droits (Interdit / Lecture seule / Modification) ; l'état d'un stockage est visible de qui peut lire ce dossier. |
| Test de connexion | `POST /storages/test` (`storages.manage`) : paramètres saisis, **avant d'enregistrer** ; le service de montage monte le partage dans un dossier temporaire privé (invisible des autres services), vérifie la lecture (et l'écriture, par un fichier temporaire effacé, si le stockage est en écriture), puis démonte. Réponse : `ok`, message explicite, champ en cause, espace, éléments à la racine. Rien n'est enregistré ; le mot de passe n'est conservé nulle part (`storage_id` : réutiliser les identifiants déjà déposés) |
| Pause de l'indexation | `PATCH /storages/{id}` `{"scan_paused": true}` : scan en attente annulé, scan en cours arrêté au prochain point de contrôle (statut `cancelled`, médias trouvés conservés et indexés, rien marqué absent), plus de scan automatique ; `POST /storages/{id}/scan` relance et sort de pause. Progression publiée pendant le scan (tous les 100 fichiers ou 2 s). Migration 0015 |
| Indexation en place | « Indexer maintenant » ou périodiquement (`scan_interval_minutes`, 0 = manuel) : nouveau fichier média stable → asset (clé unique stockage + chemin : **aucun doublon**) puis indexation, vignette et proxy dans la limite des **8 conteneurs FFmpeg** ; fichier modifié → réindexé ; fichier disparu → marqué **« absent du stockage »** (jamais supprimé automatiquement) ; réapparu → marque retirée. Fichier **en cours de copie ou d'écriture jamais indexé** : voir « Surveillance » ci-dessous (taille et date stables entre deux observations). Ignorés : fichiers cachés, liens symboliques, chemins > 400 caractères. **Un stockage non monté n'est jamais scanné** : une coupure ne passe pas pour une suppression. |
| Lien asset ↔ fichier | `assets.storage_id` + `location_path` (migration 0011) ; la fiche média affiche l'emplacement. Lecture (aperçu, téléchargement avec plages, ffprobe, FFmpeg) directement sur le montage, sans sortir du dossier (`..` et liens refusés). **Supprimer un média de Theia ne supprime jamais le fichier du stockage.** Un stockage ne peut pas être supprimé tant que des médias y sont indexés (le démonter). |
| Ingest vers un stockage | Une source d'ingest peut écrire sur un stockage SMB/NFS seulement s'il n'est **pas un stockage de playout (`ply`)**, qu'il est monté **en écriture** et que ses **droits de lecture et d'écriture sont confirmés** (`access` = `rw`, voir « Droits constatés »). Les autres (lecture seule, écriture seule, aucun accès, droits non confirmés) ne sont pas proposés dans le formulaire **et** sont refusés par l'API (422), y compris par requête directe et par le test de configuration. Le stockage déjà affecté à une source reste conservable lors d'une coupure passagère (affiché « droits non confirmés, à changer ») ; en choisir un autre exige la règle. Le stockage objet de Theia reste proposé, sans mention « recommandé ». Fichier écrit sous un nom caché puis renommé, puis indexé sur place. « Send to » n'est pas concerné : les stockages `ply` restent ses destinations. |
| Droits constatés | Le service de montage mesure les droits **réels** de l'utilisateur des services (10001) : liste du dossier, écriture, relecture et suppression d'un fichier témoin caché `.theia-access-…` (jamais indexé). Mesure à chaque montage puis toutes les heures ; résultat `rw`, `ro`, `wo`, `none`, ou non confirmé (non monté, désactivé, serveur muet). Affiché sur la carte du stockage (« Droits constatés ») ; champs `access`, `access_checked_at` et `ingest_target` de `GET /storages` (migration 0024). |
| Suppression | Bouton **Supprimer** proposé seulement quand le stockage est **déconnecté**, puis mot « **Supprimer** » à saisir (le bouton ne s'active qu'avec le mot exact). L'API revérifie les deux : `DELETE /storages/{id}?confirm=Supprimer` (sans le mot : 422 ; stockage connecté : 409). Les médias indexés depuis ce stockage sont **retirés de Theia** (fiches, vignettes, proxys, pivots, métadonnées ; index de recherche mis à jour) ; **aucun fichier n'est supprimé sur le partage**. Refusée tant qu'une source d'ingest y écrit ou qu'un envoi « Send to » y copie un fichier. Identifiants du service de montage effacés ; action journalisée (nombre de médias retirés). |

### Surveillance (watch folder)

Chaque stockage peut servir de **watch folder** : bouton « Activer la surveillance » de sa carte dans le menu Stockage, ou case « Surveiller ce stockage » du formulaire (`PATCH /storages/{id}` `{"watch_enabled": true, "watch_interval_seconds": 120}`, administrateurs). La carte affiche l'état de la surveillance : Désactivée, Active (avec le prochain scan), Scan en cours (scan initial ou réconciliation), En pause, Interrompue (stockage non monté). Elle indique aussi les fichiers en attente de fin de copie et ceux que le partage refuse de lire.

| Point | Comportement |
|---|---|
| Activation | **Scan initial** immédiat (`trigger` `watch_start`), qui indexe les médias déjà présents. Si le stockage n'est pas monté, le scan initial a lieu dès le montage. |
| Détection | **Scans périodiques** toutes les `watch_interval_seconds` (défaut 120 s, **60 s au minimum**), dans le service indexer. Pas de dépendance aux notifications de fichiers : inotify ne voit pas les changements faits par les autres clients d'un partage SMB/NFS. Un scan ne fait que lister les dossiers et lire les attributs (`stat`) ; entre deux scans, seuls les fichiers en attente sont revérifiés, par un simple `stat`. |
| Copie en cours | Un fichier nouveau ou modifié est d'abord noté **en attente** (`storage_pending_files`, en base). Il n'est indexé que si sa **taille et sa date sont identiques entre deux observations espacées d'au moins `STORAGE_STABLE_SECONDS`** (60 s) et s'il **se lit** (verrou d'écriture ou droits du partage : il reste en attente, signalé). La date seule ne suffit pas : `cp -p`, robocopy ou rsync conservent la date d'origine pendant la copie. Fichier supprimé avant la fin de sa copie : oublié. Fichiers temporaires cachés (ex. `.nom.partial` de l'ingest) : ignorés. Ce contrôle s'applique aussi aux scans manuels et périodiques. |
| Doublons | Clé unique stockage + chemin, relue en base juste avant la création, contrainte unique rattrapée par un savepoint, anti-doublon de la file d'indexation. Scans répétés, revérifications et ingest ne créent jamais deux assets ni deux tâches pour un même fichier. |
| Coupure et reconnexion | Stockage non monté (SMB/NFS coupé, service de montage arrêté) : aucun scan ni revérification, **rien de marqué absent**, état « Interrompue ». Dès que le service de montage le remonte (état `mounted` plus récent que le dernier scan), un **scan de réconciliation** (`reconnect`) est lancé sans attendre l'intervalle : ajouts, modifications et suppressions faits pendant la coupure sont pris en compte. Redémarrage de l'indexer : le scan interrompu est repris, et les fichiers en attente sont conservés en base. |
| Fichiers source | **Lecture seule** : Theia ne modifie, ne déplace, ne renomme ni ne supprime jamais un fichier du partage. Theia ne marque pas non plus les fichiers traités (le suivi est en base). Le stockage peut rester monté en lecture seule. Les permissions du partage s'appliquent : les dossiers ou fichiers illisibles sont signalés, jamais forcés. |
| Charge | Un scan par stockage à la fois ; limite `STORAGE_SCAN_MAX_FILES` par scan. Pour un très gros partage, choisir un intervalle de 5 à 30 min (formulaire). Les vignettes et proxys des fichiers détectés respectent la limite des 8 conteneurs FFmpeg. |
| Pause | « Mettre en pause l'indexation » suspend aussi la surveillance (état « En pause »), jusqu'à la reprise. |

Données : migration 0018 (`storages.watch_enabled`, `watch_interval_seconds`, `watch_since`, `storage_scans.pending`, table `storage_pending_files`). Tests : `tests/test_storage_watch.py`.

Délai de détection : un changement fait **directement sur le NAS** (hors SMB) peut n'apparaître qu'après environ 30 s, durée du cache de dossiers du client SMB Linux ; il est alors pris en compte au scan suivant (vérifié sur le serveur : ajout, absence et retour d'un fichier détectés). Rien n'est perdu ni marqué absent à tort.

Mise en place : `MOUNTER_TOKEN` (secret) dans `.env` ; noyau avec les modules `cifs` et `nfs` (Ubuntu : présents) ; rien à installer sur l'hôte. NFS : l'export doit autoriser l'adresse du serveur Theia et les fichiers être lisibles par l'utilisateur 10001 (ou par tous) ; en écriture, inscriptibles par 10001. Les montages restent actifs sur l'hôte si le service s'arrête (les autres services gardent l'accès) ; `umount STORAGE_HOST_ROOT/*` les retire. **Docker Swarm** : storage-mounter tourne avec Compose sur le nœud média, rattaché au réseau de la pile (Swarm refuse `CAP_SYS_ADMIN` et la levée d'AppArmor) : `deploy/swarm/node/storage-mounter.yml`, `scripts/swarm.sh mounter`.

Serveurs de **test** (jamais en production, non publiés) : `SMB_TEST_PASSWORD=… docker compose -f docker-compose.yml -f docker-compose.storage-test.yml up -d samba-test nfs-test`, puis déclarer `//samba-test/videos` (compte `mamtest`) et `nfs-test:/export` dans le menu Stockage.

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

| Point | Comportement |
|---|---|
| Non-conformité | Niveaux vidéo hors tolérance : **refus** (Theia ne corrige pas l'image ; EBU R 103 déconseille les correcteurs automatiques). Sonie : **gain linéaire** pour atteindre −23 LUFS si les crêtes vraies restent ≤ −3 dBTP (et, programme court, court terme ≤ −20 LUFS) ; sinon refus (« à reprendre au mixage », aucune compression ni limiteur). LRA > 20 LU : refus. |
| Page Jobs | Type de job distinct **« Send to »** (filtre Type) : tableau « Envois vers le playout » — média, destination exacte (stockage › chemin), état, étape et avancement, conformité, dernière erreur, relance. Échecs et envois actifs d'abord ; actualisation automatique. API : `GET /sends` (médias lisibles seulement). |
| Envoyer quand même (format pivot) | Sur un envoi PAD **en échec**, bouton distinct de « Relancer » dans la page Jobs, sans avertissement : crée un **nouvel envoi** (type « Send to · format pivot ») qui livre le média au **format pivot des Paramètres** vers la même destination, sans le blocage du profil PAD. Pivot du format courant déjà prêt : simple copie. Sinon le pivot est **produit pendant l'envoi**, dans le dossier temporaire du stockage (conteneur FFmpeg dédié, une place des 8) ; original déjà conforme : livré tel quel ; aucun format pivot configuré ou média non vidéo : original tel quel. Même protection contre l'écrasement, fichier vérifié à destination ; erreurs visibles dans Jobs. L'envoi en échec est conservé ; « Relancer » refait la livraison au profil PAD. API `POST /sends/{id}/force-pivot`. |
| Rapport de conformité | Bouton **« Rapport »** dans la colonne « Conformité » de chaque envoi contrôlé (conforme ou non) : téléchargement d'un rapport texte lisible (média, destination exacte, profil, chaque contrôle avec attendu/mesuré/référence, corrections, notes, limites). API `GET /sends/{id}/report?format=txt|json` (droit de lecture sur le média ; téléchargé avec la session, jamais par lien public ; action journalisée). |
| Fin d'envoi | « Terminé » seulement après relecture du fichier **à destination** (présent, à la taille attendue) ; le message indique le chemin exact et la taille vérifiée. Chaque étape est journalisée (`send_step`), les échecs aussi (`send_failed`, avec l'action à mener). |
| Rapport | Section **Envois (Send to)** de la fiche : étape et avancement global, mode (**copie sans transcodage** ou **transcodage direct**), rapport de conformité (contrôle, attendu, mesuré, résultat, référence), corrections appliquées, notes (conversion, affectation des 8 pistes) et limites. Ouvert d'office en cas de non-conformité. |
| Destinations, droits | Stockages `ply` seulement (jamais un stockage indexé). Lecture du média **et** dépôt dans le **dossier rattaché au stockage de playout** ; token d'API : `upload`. |
| Anti-écrasement | Nom déjà présent : refus (409, code `exists`) avec un **nom libre proposé** ; remplacement uniquement sur **confirmation explicite** ; revérifié juste avant la publication. |
| Erreurs, reprise | Stockage non monté : l'envoi attend. Stockage injoignable, lecture interrompue, lanceur saturé : 3 tentatives automatiques (tout est recommencé proprement). Droits d'écriture refusés, espace insuffisant, non-conformité : échec expliqué, **Relancer** (au besoin sous un autre nom). Arrêt du service : envoi repris depuis le début, reste temporaire supprimé. Relance unique (double clic sans effet) ; envoi identique actif non dupliqué. |
| Ressources | Chaque conteneur FFmpeg/bmx d'un envoi prend **une place de la limite globale (8 au plus)** avant de démarrer (étape « en attente d'une place FFmpeg ») ; la copie n'en prend pas. Niveaux vidéo (EBU R 103) : **Paramètres → Contrôle PAD** — images analysées par seconde (défaut `PAD_QC_FPS` = 1, images clés seulement ; 0 = toutes ; option « toutes les images » pour les programmes de 2 min ou moins), moteur **automatique** (GPU NVIDIA par OpenCL si une analyse d'essai réussit, sinon CPU, avec retour au CPU en cas d'échec) ou **CPU uniquement** ; moteur indiqué dans le rapport. Sonie : tout le programme. Détails : docs/media-processing.md. |
| Conteneurs | Le lanceur monte dans le conteneur d'un envoi le **seul** dossier `.theia-send-<id>` du stockage, sur `/output` (outils `ffmpeg`, `raw2bmx`, `mxf2raw` seulement ; chemin hôte lu sur son propre montage `/storages`, jamais fourni par le worker). |
| Non vérifié automatiquement | Plage des dialogues en court terme (−30 à −16 LUFS), qualité subjective, downmix et phase, suppression verticale propre au cadrage, **fiche XML** de l'éditeur et sous-titres STL (formats propres à chaque chaîne, non produits). Ces limites figurent dans chaque rapport. |
| Outils | FFmpeg (paquet Debian) et **bmx v1.7** (EBU, BSD-3, compilé dans l'image depuis l'archive publiée, empreinte vérifiée). Hors image (développement) : `BMX_BIN_DIR`. |

### Subclips : envoi d'un segment

Un **subclip** est un extrait virtuel d'une vidéo : un titre et deux points, **IN** (inclus) et **OUT** (exclu), en
secondes depuis le début du média. Il n'a **pas de fichier** et n'est pas réencodé à sa création ; il est enregistré
dans la table `subclips`, rattaché à son média, et supprimé avec lui.

| Point | Comportement |
|---|---|
| Fiche média | Le lecteur a une **timeline à marqueurs**, comme un moniteur source : tête de lecture (clic ou glissé, calé sur l'image), **drapeaux IN et OUT** déplaçables, plage IN→OUT surlignée, subclips existants tracés sous la barre. Touches **I** / **O** : poser le point à l'image affichée, **en lecture comme à l'arrêt**, et même quand le focus est dans un champ timecode IN/OUT ; **Maj + I** / **Maj + O** : aller au point. Section **Subclips** : IN, OUT et durée en grand (timecode `HH:MM:SS:II` modifiable), Marquer / Aller, **Lire IN → OUT** (arrêt sur la dernière image du segment), Effacer, titre et création ; liste numérotée (plage, durée, position dans le média) avec **Lire**, **Send to**, **Modifier** (points rechargés sur la timeline), **Supprimer** (confirmation). |
| Send to | **La même fonction** que pour le média entier : même dialogue, même route `POST /assets/{id}/sends`, avec `subclip_id` en plus (nom proposé : titre du subclip, `GET /assets/{id}/send-options?subclip_id=`). Le segment est **copié dans l'envoi** à sa création (`clip_in`, `clip_out`, `clip_title`) : modifier ou supprimer le subclip ensuite ne change pas un envoi demandé ; Relancer et « Envoyer quand même » gardent le segment. |
| Fichier physique | Seul l'envoi produit un fichier. Après la copie de l'original dans le dossier temporaire du stockage `ply`, un **conteneur FFmpeg dédié** (une place des 8) extrait le segment **à l'image près et sans perte** (vidéo FFV1 intra, toutes les pistes audio en PCM 24 bits, Matroska) ; l'original entier est alors supprimé du dossier temporaire et les étapes 3 à 6 s'appliquent au segment (transcodage PAD, contrôle complet, publication atomique). « Envoyer quand même » produit le format pivot **du segment** (jamais la copie du pivot entier) ; sans format pivot configuré, il est refusé pour un subclip (409 `no_pivot` : l'original entier n'est jamais livré à sa place). |
| Validation | Vidéos indexées seulement ; IN ≥ 0 ; OUT − IN ≥ 0,04 s (une image à 25 i/s) ; OUT ≤ durée du média ; points arrondis à la milliseconde ; 500 subclips au plus par média. Un même segment n'existe qu'une fois par média (409 `duplicate`). |
| Droits | Ceux du **dossier du média** : lecture pour voir et lire les subclips, **modification** pour les créer, modifier ou supprimer (403 audité) ; média non lisible : 404. Send to : mêmes droits que pour le média entier. Actions journalisées (`subclip_created`, `subclip_updated`, `subclip_deleted` ; `asset_send_requested` avec `subclip_id`). |
| API | `GET/POST /assets/{id}/subclips`, `PATCH/DELETE /subclips/{id}`. |
| Limites | Un subclip n'apparaît pas dans la recherche ni dans la médiathèque : on le retrouve sur la fiche de son média. Un segment ne peut pas être livré « copié sans transcodage » : même extrait d'un média déjà au profil PAD, il est réencapsulé et contrôlé. Espace temporaire supplémentaire réservé : environ 25 Mo par seconde de segment. |

**Stockage de playout (`ply`)** : jamais indexé ni surveillé, ni par l'interface, ni par l'API (scan refusé : 409 ;
surveillance ou indexation automatique refusées : 422), ni par le planificateur, les scans ou la revérification des
fichiers en attente du service indexer. Il doit être en écriture et ne peut pas recevoir un ingest (les fichiers reçus
doivent être indexés). Étiqueter `ply` un stockage existant coupe sa surveillance, annule ses scans en attente et oublie
ses fichiers en attente ; les médias déjà indexés depuis ce stockage restent dans la médiathèque. Supprimer un stockage
de playout supprime l'historique de ses envois (refusé tant qu'un envoi est actif) ; aucun fichier n'est supprimé.
