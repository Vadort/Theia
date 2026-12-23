# Traitement des médias

[← Retour au README](../README.md)

Jobs FFmpeg en conteneurs dédiés (12 au plus), vignettes, proxys H.264, NVENC, forme d'onde et format pivot.

## Jobs FFmpeg en conteneurs dédiés

Sous Docker Compose (`FFMPEG_RUNNER=docker`, défaut), **chaque job FFmpeg — vignette ou proxy — s'exécute dans son propre conteneur**, supprimé à la fin du job. Tests : `tests/test_ffmpeg_slots.py`, `tests/test_launcher.py`, `tests/test_ffmpeg_containers.py`.

```
transcoder (worker) ──HTTP + jeton──▶ ffmpeg-launcher ──socket Docker──▶ conteneur FFmpeg du job
      │  télécharge la source, envoie le résultat                         (aucun réseau, /work/<job> seul)
      └──────────── volume mam-ffmpeg-work : /work/<job>/ ─────────────────┘
```

| Point | Comportement |
|---|---|
| Isolation | Seul `ffmpeg-launcher` a le socket Docker. Il n'expose que « exécuter ce job FFmpeg » (jeton `LAUNCHER_TOKEN`, port non publié) et construit lui-même le conteneur : image fixe, point d'entrée `ffmpeg`, **aucun réseau**, système de fichiers en lecture seule (`/tmp` en mémoire), utilisateur 10001, toutes capacités retirées, `no-new-privileges`, et pour **seul montage le sous-dossier du job** dans le volume de travail. Tout chemin hors de `/work/<job>/` est refusé. Le conteneur ne voit ni le stockage S3 ni ses identifiants : le worker télécharge la source et envoie le résultat. |
| Limite | **12 conteneurs actifs au maximum**, tous workers et réplicas confondus : une place par job dans Redis (`mam:ffmpeg:slots`). `FFMPEG_MAX_CONTAINERS` la réduit (défaut 4) ; une valeur supérieure à 12 est ramenée à 12. Le lanceur refuse aussi au-delà (429), en seconde barrière : la tâche (proxy, vignette, forme d'onde, brique de workflow) attend alors une place, jusqu'à 1 h, sans consommer ses tentatives. |
| Plusieurs nœuds FFmpeg (Swarm) | Avec plusieurs workers (`scripts/install.sh --worker A --worker B`), la limite ci-dessus vaut pour **tout le cluster** ; chaque nœud a en plus sa propre limite (sa limite effective, calculée par son lanceur) : une place n'est accordée que si les deux le permettent (même script Redis, `mam:ffmpeg:slots:node:<nœud>`). Chaque transcoder joint le lanceur de son nœud par un socket Unix local (`LAUNCHER_URL=unix://…`), et seul le transcoder du nœud de l'ingest lit `derive-live` (`TRANSCODER_LIVE`). Voir [deployment.md](deployment.md#manager-et-workers). |
| Proxys en direct (ingest) | File dédiée `derive-live` : un proxy en direct garde sa place pendant toute la réception, il ne peut donc prendre que **limite − 1 places** (1 si la limite vaut 1 ; `FFMPEG_LIVE_MAX` peut réduire ce quota) — il reste toujours une place pour les vignettes, proxys et formats pivot. Servi en premier dans ce quota (le direct n'attend pas). Constat du test de charge (`scripts/loadtest/RESULTS.md`) : avec 2 places et 2 ingest, aucune vignette ni aucun proxy ne démarrait pendant toute la réception. |
| Priorités | Vignettes (< 1 s) et proxy d'un ingest réutilisant le proxy en direct (quelques secondes) en tête de la file `derive` ; proxys complets et formats pivot dans l'ordre d'arrivée. |
| API | `API_WORKERS` processus uvicorn (défaut 2) : un seul processus saturait un cœur au test de charge. Métriques Prometheus agrégées entre processus (`PROMETHEUS_MULTIPROC_DIR`, dossier en mémoire : le premier processus sert `/metrics` pour tous). Sessions, jetons et limiteur de connexion dans Redis/PostgreSQL : rien de propre à un processus. Limites mémoire : `API_MEMORY`, `POSTGRES_MEMORY`, `MINIO_MEMORY`, `REDIS_MEMORY`. |
| Protection contre la surcharge | Limite effective = min(configurée, 12, ⌊80 % de la mémoire du serveur / mémoire par conteneur⌋, ⌊CPU du serveur / CPU par conteneur⌋), journalisée au démarrage (`launcher_ready`). Exemple : serveur 4 vCPU / 7,6 Go, conteneurs 1 vCPU / 768 Mo, `FFMPEG_MAX_CONTAINERS=8` → 4. |
| Attente d'une place | places prises : le lanceur les donne par **priorité** (proxy en direct, puis urgente, élevée, moyenne, aucune), puis à la demande la plus ancienne ; places CPU et GPU ont chacune leur file. La page Jobs affiche alors « En attente d'une place FFmpeg ». Un traitement qui attend rend sa place Redis : il ne bloque pas ceux qui peuvent démarrer (places CPU libres). Les envois « Send to » ne passent pas par cette file |
| Filtres CUDA | le pilote NVIDIA les compile au premier usage (environ 8 s). Le lanceur le fait une fois à son démarrage, après son essai NVENC, sur une image fabriquée, garde le résultat en mémoire et en dépose une copie dans le dossier de chaque job GPU (`CUDA_CACHE_PATH`) : jobs toujours isolés, démarrage en 1 s environ. En échec : compilés par chaque job, comme avant (`cuda_warm_failed`) |
| Places GPU | `FFMPEG_MAX_GPU_CONTAINERS` (0 par défaut, 4 par le script d'installation avec un GPU NVIDIA) : places **en plus** pour les jobs NVENC (proxys, briques vidéo, proxy en direct), qui décodent, filtrent et encodent sur le GPU et prennent peu de CPU. Le lanceur les compte à part (`/capacity` : `gpu_limit`, `gpu_running`) ; bornées à 8 (sessions NVENC des pilotes ≥ 550), à 12 conteneurs au total et à 80 % de la mémoire du serveur. Le transcoder ajoute autant de places Redis et de fils, seulement si l'essai NVENC du lanceur réussit. OpenCL (R 103) et Whisper restent sur les places CPU. Un job NVENC qui échoue est refait sur CPU et attend alors une place CPU. Sans GPU ou avec `FFMPEG_NVENC=off` : 0, comportement inchangé. |
| Ressources par conteneur | `FFMPEG_CONTAINER_CPUS` (défaut 1 ; `scripts/install.sh` le calcule : CPU du serveur ÷ places, par pas de 0,5, entre 1 et 8 — 1,5 pour 6 vCPU et 4 places — ou `--ffmpeg-cpus N`), `FFMPEG_CONTAINER_CPUS_BURST` (2 : CPU qu'un job peut prendre quand le serveur en a de libres), `FFMPEG_CONTAINER_MEMORY` (768m, sans swap), `FFMPEG_CONTAINER_PIDS` (128). Durée : vignettes `FFMPEG_TIMEOUT_SECONDS` ; proxys et pivot **sans durée fixe**, conteneur arrêté seulement si FFmpeg ne progresse plus (`FFMPEG_IDLE_TIMEOUT_SECONDS`) ou au plafond `FFMPEG_MAX_JOB_SECONDS` ; conteneur toujours supprimé à la fin (succès, échec, inactivité, déconnexion) ; échec : statut, message de FFmpeg et relance (page Jobs, fiche). |
| File d'attente | Un fil du worker **prend une tâche seulement après avoir obtenu une place** : les jobs excédentaires restent `pending` dans la file (page Jobs) et démarrent dès qu'une place se libère. Le worker a autant de fils que de places. |
| Fin du job | Le conteneur est **toujours supprimé** : succès, échec FFmpeg (fin de stderr conservée dans l'erreur du job), délai dépassé (conteneur tué, job retenté puis en échec), appelant déconnecté. Le dossier du job est supprimé. Statut, avancement et erreur restent en base (page Jobs) ; le cycle de vie est journalisé (`ffmpeg_container_started`, `ffmpeg_container_removed` avec code de sortie et durée → logs dans Grafana). |
| Arrêt ou plantage d'un worker | Ses places reviennent seules à l'expiration du bail (60 s, renouvelé toutes les 20 s pendant le job). Le flux HTTP coupé, le lanceur supprime le conteneur ; la tâche est reprise par la file après `TASK_VISIBILITY_TIMEOUT`. |
| Redémarrage du lanceur | Au démarrage, il supprime tous les conteneurs de jobs restants (étiquette `mam.ffmpeg-job`), puis toutes les 30 s les orphelins et ceux qui dépassent la durée maximale. Les jobs interrompus sont repris par la file. |

Mise en place : `LAUNCHER_TOKEN` (secret) et `DOCKER_GID` (groupe du socket : `stat -c %g /var/run/docker.sock`) dans `.env`, écrits par `scripts/install.sh` ; l'image des jobs est celle du service transcoder (`FFMPEG_JOB_IMAGE`, défaut `mam-transcoder:latest`, à adapter si `COMPOSE_PROJECT_NAME` n'est pas `mam`). Docker ≥ 26 requis (montage d'un sous-dossier de volume). Pour plus de débit : `FFMPEG_MAX_CONTAINERS` (jusqu'à 12) et ressources par conteneur, dans la limite des ressources du serveur ; `--scale transcoder=N` n'augmente pas la limite globale.

#### Conteneur CPU ou conteneur GPU : la différence

C'est **la même image et la même isolation** ; un conteneur GPU reçoit en plus la carte NVIDIA. Theia choisit seul, job
par job : GPU s'il est réellement utilisable et utile pour ce fichier, sinon CPU.

| | Conteneur CPU | Conteneur GPU (NVENC / NVDEC) | Transcription (Whisper) |
|---|---|---|---|
| Qui calcule | le processeur, du décodage à l'encodage | la carte décode et encode, et filtre quand c'est possible ; le processeur garde l'audio, la lecture et l'écriture, et les filtres que la carte ne fait pas | la carte (CUDA) ; le processeur prépare le son |
| Jobs | vignettes, formes d'onde, sonie, scripts, encodage ProRes / DNxHR / XDCAM, sources 4:2:2 et 4:4:4, contrôle PAD | proxys, proxy en direct, Transcoder vers H.264 / H.265, incrustation et sous-titres incrustés, décodage pour les plans et le contrôle qualité | brique Transcription |
| Places | `FFMPEG_MAX_CONTAINERS` (4) | `FFMPEG_MAX_GPU_CONTAINERS` (4 avec un GPU), **en plus** des places CPU | prend des places **CPU** : mémoire du conteneur ÷ mémoire d'un conteneur normal, arrondi au-dessus (2 en général) |
| Processeur | `FFMPEG_CONTAINER_CPUS` | la même limite, bien moins utilisée quand la carte fait tout | la même limite |
| Mémoire vive | `FFMPEG_CONTAINER_MEMORY` | la même | `FFMPEG_CONTAINER_MEMORY_GPU` (1536m) |
| Ce qui limite | le nombre de cœurs | les sessions NVENC et la mémoire de la carte | la mémoire de la carte |
| Sans GPU, ou s'il échoue | — | refait entièrement sur CPU, dans une place CPU | la brique échoue avec la raison (GPU obligatoire) |

Exemple, worker à 4 cœurs avec une carte NVIDIA et les réglages ci-dessus : jusqu'à **8 conteneurs**, 4 CPU et 4 GPU. Une
transcription occupe 2 des 4 places CPU. Les jobs en trop attendent leur tour, ils n'échouent pas.

- **Ajouter des places CPU** au-delà du nombre de cœurs n'accélère rien : les jobs se partagent les mêmes cœurs. Theia
  plafonne d'ailleurs les places à « cœurs ÷ `FFMPEG_CONTAINER_CPUS` ». Il faut plus de cœurs, ou un autre worker.
- **Image gardée sur la carte** : Transcoder et changement de cadence (H.264 / H.265 4:2:0) quand la taille ne change pas.
  Tout changement de taille d'un fichier livré est fait par le processeur : le redimensionnement de la carte est moins
  fidèle, surtout en réduction (SSIM 0,67 contre 0,95 sur une mire très détaillée, 1080p vers 720p). Seuls les proxys, faits
  pour le visionnage, sont réduits par la carte.
- **Long média seul** : un job peut prendre jusqu'à `FFMPEG_CONTAINER_CPUS_BURST` cœurs (2) tant que le serveur en a de
  libres. Quand tout est pris, le noyau partage : les services du nœud et les proxys en direct passent avant les autres
  jobs. Ce réglage ne change pas le nombre de places ; les scripts gardent `FFMPEG_CONTAINER_CPUS`.
- **4K sur processeur** (H.264, H.265, AV1, VP9 au-delà de la Full HD) : grand conteneur de `FFMPEG_CONTAINER_MEMORY_LARGE`
  (3 Go), qui compte pour plusieurs places CPU ; 1 Go ne suffit pas. L'encodage NVENC n'est pas concerné.
- **Ajouter des places GPU** n'aide que si la carte n'est pas déjà pleine ; ces jobs prennent aussi un peu de processeur.
- L'analyse EBU R 103 et la conversion HDR → SDR utilisent la carte (OpenCL) mais comptent dans les places CPU : une
  bonne part du travail reste sur le processeur.

#### Accélération NVIDIA (NVENC)

Pour chaque job de **proxy**, le transcoder choisit l'encodeur selon la disponibilité **réelle** de NVENC, la simple présence d'une carte ne suffisant pas :

| Étape | Vérification |
|---|---|
| 1. Encodeur | FFmpeg de l'image des jobs compilé avec `h264_nvenc` (FFmpeg 7.1 de Debian 13 : oui). |
| 2. GPU attribué | Le lanceur crée un **conteneur d'essai** avec la même image et les mêmes restrictions, auquel il attribue le GPU (`device_requests` NVIDIA, capacités `video,compute,utility`). Sans runtime NVIDIA sur l'hôte, Docker refuse : mode actuel. |
| 3. Encodage d'essai | Le conteneur encode 10 images en `h264_nvenc`, ce qui vérifie le pilote, `libnvidia-encode` et l'ouverture d'une session NVENC. Le conteneur est supprimé ensuite et compte dans la limite des 12 (aucun essai si elle est atteinte). |

Le résultat est mis en cache `FFMPEG_NVENC_CHECK_SECONDS` (300 s). Ensuite :

- **NVENC disponible** : le job est lancé avec le GPU. Paramètres identiques : désentrelacement et mise à l'échelle sur le CPU, H.264 High 4:2:0, même hauteur maximale, même cadence, même audio AAC stéréo 48 kHz, même MP4 `faststart`. La qualité est traduite : CRF x264 → `-rc vbr -cq` (même valeur), preset x264 → `p1`…`p7` (veryfast → p3).
- **Échec de NVENC** (au démarrage, en cours, ou sortie illisible dans un navigateur ou plus courte que la source) : l'erreur est journalisée (`nvenc_fallback`), le fichier partiel est supprimé et le proxy est **refait entièrement en mode actuel**, puis vérifié comme d'habitude (lecture web, durée complète). NVENC n'est pas réessayé avant la prochaine vérification.
- **Durée attendue** d'un proxy : celle du fichier réellement encodé (ffprobe de la source téléchargée), pas celle de la
  fiche, qui peut être périmée (fichier remplacé par un workflow, extrait d'un subclip, avant la réindexation) ; repli
  sur la fiche si la source est illisible.
- **Média supprimé pendant un calcul** (proxy, vignette, forme d'onde) : le fichier tout juste écrit est retiré du
  stockage objet et la tâche s'arrête sans nouvel essai (aucun fichier orphelin).
- **Proxy en direct** (ingest SRT, `mam.live`) : NVENC aussi quand il est disponible. L'encodage continu de chaque flux reçu ne prend donc plus le CPU du nœud de l'ingest, qui reste disponible pour les vignettes, les proxys et les formes d'onde. Les segments restent identiques : HLS fMP4 de 2 s, avec une image IDR forcée en début de segment et sans coupure de scène. Si NVENC échoue **avant le premier segment**, le job est relancé aussitôt en mode actuel (`nvenc_fallback`). S'il échoue après, les segments publiés restent lisibles et le proxy définitif est calculé à la fin de l'enregistrement.
- **Format pivot** (MPEG-2 XDCAM, DNxHR, ProRes) : toujours en mode actuel, car NVENC n'encode que le H.264, le HEVC et l'AV1. Vignettes : inchangées.
- **Détails du job** (page Jobs, fiche de l'asset) : « Encodage : NVENC (NVIDIA) » ou « Encodage : mode actuel (sans NVIDIA) », avec la raison et la bascule éventuelle.

La limite de 12 conteneurs et les limites CPU/RAM par conteneur ne changent pas. Une carte grand public limite aussi le nombre de sessions NVENC simultanées ; au-delà, la session est refusée, et le job bascule en mode actuel.

#### Décodage et filtres sur GPU (NVDEC, CUDA, OpenCL)

Quand l'essai NVENC a réussi (GPU NVIDIA réellement attribuable aux conteneurs), les jobs vidéo décodent aussi la source
sur le GPU si NVDEC la prend en charge : H.264, HEVC (8, 10 et 12 bits), MPEG-2, VP9, VC-1 et MPEG-4 en **4:2:0**, d'une
durée connue d'au moins 2 s. Les sources 4:2:2 et 4:4:4 (XDCAM HD422, ProRes, DNxHR, H.264 4:2:2 10 bits) restent
décodées sur CPU, tout comme les vignettes (une seule image : le démarrage du GPU coûte plus qu'il ne rapporte).

| Job | Sur GPU | Mesure (30 s de vidéo, conteneur à 1 CPU, GTX 1050 Ti) |
|---|---|---|
| Proxy (source 8 bits 4:2:0) | décodage, `yadif_cuda`, `scale_cuda`, NVENC | 21,2 s → 8,6 s |
| Brique Transcoder vers H.264 / H.265 | décodage, `bwdif_cuda`, `scale_cuda`, NVENC (sinon décodage GPU et filtres CPU : cadence, recadrage, bandes noires) | 10,3 s → 2,4 s |
| Transcoder vers ProRes, DNxHR, XDCAM… | décodage GPU, encodage CPU | gain du décodage (11,5 s → 1,5 s en 1080i) |
| Incrustation, slate, sous-titres incrustés | décodage GPU, filtres CPU (logo, texte, libass), NVENC | 11,1 s → 2,9 s |
| Conversion HDR → SDR | `tonemap_opencl` (luminance nominale 100 cd/m² ; sinon CPU, même résultat) | 108 s → 27 s |
| Détection des plans, contrôle qualité, analyse PSE | décodage GPU, analyse CPU | 9,3 s → 2,8 s (plans) |

Restent sur CPU : l'audio (sonie, correction R 128, forme d'onde), l'empreinte, la conformité MediaConch (aucun
décodage), le rewrap et le timecode (flux copiés). Réglage « GPU » de la brique Transcoder (et des profils des briques)
sur « Processeur seulement » : aucun usage du GPU.

**Repli** : tout échec sur GPU (session NVDEC refusée, mémoire vidéo, flux que NVDEC refuse en cours de route, lanceur qui
refuse le GPU) est journalisé (`nvdec_fallback`, `workflow_media_gpu_fallback`), le fichier partiel supprimé et le job
refait entièrement : pour un proxy, d'abord avec NVENC et le décodage CPU (mode précédent), puis en mode actuel ; pour une
brique, sur CPU. **Sans GPU détecté, tout reste sur CPU**, comme avant. Seule exception : la transcription Whisper exige
un GPU détecté (voir docs/workflows.md).

Pour activer NVENC sur un serveur avec une carte NVIDIA : `scripts/install.sh` le fait automatiquement lorsque le pilote fonctionne (détection, installation du toolkit, encodage d'essai ; voir docs/installation.md §3). À la main :
1. installer le pilote NVIDIA et `nvidia-container-toolkit` ;
2. lancer `sudo nvidia-ctk runtime configure --runtime=docker && sudo systemctl restart docker` ;
3. vérifier avec `docker run --rm --gpus all,capabilities=video mam-transcoder:latest -hide_banner -f lavfi -i color=s=256x256:d=1 -c:v h264_nvenc -f null -` ;
4. redémarrer `ffmpeg-launcher`.

Aucune autre configuration n'est nécessaire. Sous Swarm, le lanceur crée les conteneurs de jobs sur son propre nœud : il faut y placer le lanceur, sur un nœud avec un GPU (contrainte de placement). En mode `FFMPEG_RUNNER=local`, le conteneur transcoder doit lui-même recevoir le GPU (`deploy.resources.reservations.devices`).

⚠ Le lanceur accède au socket Docker (équivalent root sur l'hôte) : il est seul à le faire, sans port publié, avec une API qui ne permet que des conteneurs FFmpeg restreints. **Docker Swarm** : même mécanisme, le lanceur et le transcoder étant épinglés sur le nœud média (docs/deployment.md, « Jobs FFmpeg dans Swarm »).

#### Contrôle PAD : analyse EBU R 103 sur GPU (OpenCL)

Le contrôle de conformité d'un envoi « Send to » au profil PAD (docs/ingest.md) mesure les niveaux vidéo selon
**EBU R 103** : chaque trame est filtrée (1/16·[1 2 3 4 3 2 1] puis 1/4·[1 2 1]), convertie en RGB, et la part de pixels
hors 20–984 (10 bits) est comptée. C'était l'étape la plus longue d'un envoi (mesuré sur le serveur : 5 min pour un
clip de 14 s, 78 % du temps de l'envoi). Elle a été accélérée sans changer le verdict :

| Changement | Effet |
|---|---|
| Comptage | Masque des pixels hors tolérance à **4096** (au lieu de 65535, que `lutrgb` ramenait en fait à **65280** : part sous-estimée de 0,4 % relatifs, ex. 1,004 % réel lu 1,000 %), réduit par blocs de 4×2 avant `signalstats` (moyenne **exacte**, 8 fois moins de pixels ; `signalstats` convertissait l'image entière en YUV 4:4:4 16 bits). Résultat identique au comptage pixel par pixel (tests). |
| Fils | Décodage et filtres sur autant de fils que de CPU attribués au conteneur (`FFMPEG_CONTAINER_CPUS`, arrondi au-dessus). |
| Échantillonnage | **Paramètres → Contrôle PAD** : images analysées par seconde (défaut `PAD_QC_FPS` = 1 ; 0 = toutes). Échantillonné, seules les **images clés** sont décodées (`-skip_frame nokey`) et une par seconde au plus est analysée (`select`, jamais d'image dupliquée). Case « Analyser toutes les images des programmes de 2 min ou moins » pour les messages courts. La sonie (EBU R 128) reste mesurée sur tout le programme. |
| GPU | **OpenCL** sur GPU NVIDIA (noyau `mam/pad_r103.cl`, filtre FFmpeg `program_opencl`) : même calcul, **même résultat au pixel près** que le CPU (vérifié par les tests sur des images aux bornes de tolérance, une vidéo 1080i et un vrai fichier AS-10). |

Le choix du GPU suit le modèle de NVENC : la présence d'une carte ne suffit pas.

| Étape | Vérification |
|---|---|
| 1. Filtre | FFmpeg de l'image des jobs compilé avec OpenCL (`program_opencl` ; FFmpeg 7.1 de Debian 13 : oui, vérifié à la construction de l'image). |
| 2. GPU attribué | Conteneur d'essai du lanceur muni du GPU (`device_requests` NVIDIA, capacité `compute`, qui fournit la bibliothèque OpenCL du pilote ; l'image déclare `libnvidia-opencl.so.1` dans `/etc/OpenCL/vendors`). |
| 3. Analyse d'essai | Le noyau est compilé et exécuté sur une image connue ; le résultat doit valoir exactement celui du CPU (25/56 des pixels hors tolérance). Un GPU qui calculerait faux n'est jamais utilisé. |

Résultat mis en cache `FFMPEG_OPENCL_CHECK_SECONDS` (300 s), vérifié aussi au démarrage du transcoder et publié pour
l'interface (Paramètres → Contrôle PAD, Activité). Ensuite, pour chaque envoi :

- **Automatique** (défaut) : GPU si l'essai a réussi, sinon CPU. **CPU uniquement** : réglage des Paramètres.
- **Échec du GPU en cours d'analyse** (noyau refusé, mémoire, GPU retiré, lanceur qui refuse le job) : erreur journalisée
  (`opencl_fallback`), mesures partielles jetées, **analyse refaite entièrement sur CPU** ; le GPU n'est pas réessayé avant
  la prochaine vérification. Sans risque : l'analyse n'écrit que des mesures, jamais le fichier livré.
- **Rapport de l'envoi** : « Analyse EBU R 103 : GPU OpenCL (NVIDIA) » ou « CPU » avec la raison, et la bascule éventuelle.

Limites : seul le calcul des niveaux passe sur le GPU. Le décodage du MPEG-2 4:2:2 et l'encodage XDCAM HD422 restent sur
le CPU (NVDEC/NVENC ne traitent pas le MPEG-2 4:2:2), comme la sonie (calcul léger). GPU NVIDIA seulement (même
mécanisme d'attribution que NVENC). La limite de 12 conteneurs et les limites CPU/RAM par conteneur ne changent pas : un
envoi analysé sur GPU occupe une place comme sur CPU. `scripts/install.sh` vérifie l'analyse d'essai après le démarrage
(« Contrôle PAD : EBU R 103 sur GPU NVIDIA (OpenCL) vérifié » ou la raison du CPU) ; `--no-gpu` impose le CPU
(`FFMPEG_OPENCL=off`).

## Forme d'onde (crêtes audio du lecteur)

Dérivé `waveform` (JSON) de chaque vidéo, affiché au-dessus de la barre de lecture de la fiche média.

- **Source** : le proxy prêt (le son entendu dans le lecteur : 1re piste, stéréo 48 kHz), jamais l'original ; calcul
  demandé automatiquement à la fin de chaque proxy (première création ou relance) et remplacé au même emplacement
  (`derivatives/{asset}/waveform.json` : pas de doublon). Avant que le proxy soit prêt, la tâche ne fait rien et ne crée
  pas de job. La réconciliation demande la forme d'onde des vidéos dont le proxy est prêt mais qui n'en ont pas
  (médias antérieurs à cette fonction : rattrapage progressif, 500 par passe).
- **Calcul** : un job FFmpeg (conteneur dédié, compté dans la limite de 12) — filtres `astats` (crête par canal) et
  `ametadata` écrits dans le dossier du job, arguments séparés, aucune valeur fournie par l'utilisateur. Une mesure
  par 0,1 s, au plus 30 000 par canal (tranches allongées pour un média de plus de 50 min) : quelques centaines de Ko
  au plus.
- **Format** : `{v, bucket, duration, channels, floor_db, peaks}` — `peaks` : un tableau par canal de crêtes en dBFS
  entières (plancher -90, silence compris). Vidéo sans piste son : `channels: 0`, prête, affichée « Pas de piste son ».
- **Affichage** : échelle en dB de -60 dBFS (axe) à 0 dBFS (bord), gauche au-dessus de l'axe, droite dessous ; chaque
  colonne garde la crête la plus forte de sa durée (aucun pic perdu) ; partie lue en couleur. Clic ou glisser :
  déplacement de la lecture. États : en préparation, indisponible (échec, relance sur la ligne « Forme d'onde » de
  « Traitements » ou depuis la page Jobs).
- **Accès** : `GET /assets/{id}/waveform`, mêmes droits que la vignette et le proxy (lecture du dossier).

## Format pivot

Version normalisée (mezzanine) de chaque vidéo, produite **à côté de l'original, toujours conservé tel quel**. Choix dans **Paramètres** (administrateurs, audité) ; **aucun format pivot par défaut** (MXF XDCAM HD422 recommandé quand on en active un : une installation neuve ne produit que la vignette et le proxy tant qu'un administrateur n'a pas choisi de profil ; un choix déjà enregistré est conservé). Ce réglage ne concerne pas les proxys de lecture, qui restent **toujours en H.264 dans un MP4** (voir « Traitement vidéo »). Tests : `tests/test_pivot.py` (dont un vrai transcodage MXF XDCAM HD422), parcours e2e « Format pivot ».

| Profil | Conteneur / codec | Taille indicative |
|---|---|---|
| `mxf_xdcam_hd422` (recommandé) | MXF OP1a, MPEG-2 4:2:2 50 Mbit/s (XDCAM HD422) | ~375 Mo/min |
| `mxf_dnxhr_hq` | MXF OP1a, Avid DNxHR HQ 8 bits 4:2:2 | ~1,4 Go/min |
| `mov_prores_422` | QuickTime MOV, Apple ProRes 422 10 bits | ~1,1 Go/min |
| `none` | pas de format pivot | — |

| Point | Comportement |
|---|---|
| Normalisation | 1920×1080 (image entière, bandes si besoin), cadence de diffusion conservée (25, 50, 24, 23,976, 29,97, 59,94 i/s ; sinon 25), audio PCM 24 bits 48 kHz, toutes les pistes (mono, stéréo, 5.1). Arguments FFmpeg construits à partir de valeurs fixes (`mam/pivot.py`). |
| Déclenchement | Automatique après l'indexation d'une vidéo si l'option est active (défaut), sinon depuis la fiche (« Générer le pivot », droit `edit`, `POST /assets/{id}/pivot`). Un changement de profil **ne retraite pas** les médias existants (charge, espace) : la fiche signale l'ancien format et propose « Régénérer au format actuel ». La fiche suit toujours les Paramètres **actuels** : un pivot prêt dans un ancien format reste téléchargeable, marqué « ancien format » (même si aucun format pivot n'est plus configuré) ; un pivot **en échec devenu sans objet** (job retiré de la page Jobs, pivot désactivé ou format changé depuis) n'est plus affiché ni relancé dans l'ancien format : la fiche montre l'état actuel (« Aucun format pivot configuré » ou « Générer le pivot » au format actuel). Sans format configuré, la relance d'un pivot est refusée (409, bouton masqué dans Jobs) : le job resterait en attente sans fin. |
| Exécution | Dérivé `pivot` traité par le worker transcoder dans les **conteneurs FFmpeg dédiés (12 au plus, limite globale)**, avec avancement (page Jobs, type « Format pivot »), relance et erreurs comme les autres jobs. Pas de durée fixe (inactivité `FFMPEG_IDLE_TIMEOUT_SECONDS`, plafond `FFMPEG_MAX_JOB_SECONDS`), taille maximale `PIVOT_MAX_BYTES`. |
| Espace disque | Avant chaque transcodage : taille estimée (débit × durée) + source + `PIVOT_MIN_FREE_BYTES` doivent tenir dans l'espace libre, sinon le job échoue tout de suite avec un message clair (rien n'est lancé). |
| Décision avant transcodage | Les caractéristiques **réelles** de l'original (ffprobe, lu sur place sans copie ; jamais l'extension) sont comparées au profil, critère par critère : conteneur (MXF **OP1a** / QuickTime « qt »), codec et **profil** du codec (MPEG-2 4:2:2, DNxHR HQ, ProRes 422 Standard), format de pixels, résolution 1920×1080, **cadence** de diffusion, **balayage** (une source entrelacée est désentrelacée), **débit** (XDCAM : 50 Mbit/s ± 5 %), **audio** (PCM 24 bits 48 kHz sur toutes les pistes), durée lisible. **Conforme** : pas de transcodage ni de copie, l'original (conservé tel quel, métadonnées comprises) est enregistré comme pivot. **Un critère hors exigence** : transcodage (conversion ou normalisation). La décision est enregistrée dans le job (`decision` : « conforme — transcodage ignoré » ou « conversion nécessaire », critères attendu / constaté, migration 0016) et affichée sur la page Jobs et la fiche. Seule copie : l'original vers le dossier de travail du conteneur FFmpeg (sans réseau) quand une conversion est nécessaire — signalée comme telle, ce n'est pas un transcodage. Tests : `tests/test_pivot_decision_and_timeouts.py` |
| Accès | Téléchargement `GET /assets/{id}/pivot` (droit `read`, jeton média), nommé `<nom>_pivot.<ext>`. Supprimer le média supprime le fichier pivot (jamais l'original sur un stockage réseau). |
