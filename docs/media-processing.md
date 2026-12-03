# Traitement des médias

[← Retour au README](../README.md)

Jobs FFmpeg en conteneurs dédiés (8 au plus), vignettes, proxys H.264, NVENC et format pivot.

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
| Limite | **8 conteneurs actifs au maximum**, tous workers et réplicas confondus : une place par job dans Redis (`mam:ffmpeg:slots`). `FFMPEG_MAX_CONTAINERS` la réduit (défaut 4) ; une valeur supérieure à 8 est ramenée à 8. Le lanceur refuse aussi au-delà (429), en seconde barrière. |
| Proxys en direct (ingest) | File dédiée `derive-live` : un proxy en direct garde sa place pendant toute la réception, il ne peut donc prendre que **limite − 1 places** (1 si la limite vaut 1 ; `FFMPEG_LIVE_MAX` peut réduire ce quota) — il reste toujours une place pour les vignettes, proxys et formats pivot. Servi en premier dans ce quota (le direct n'attend pas). Constat du test de charge (`scripts/loadtest/RESULTS.md`) : avec 2 places et 2 ingest, aucune vignette ni aucun proxy ne démarrait pendant toute la réception. |
| Priorités | Vignettes (< 1 s) et proxy d'un ingest réutilisant le proxy en direct (quelques secondes) en tête de la file `derive` ; proxys complets et formats pivot dans l'ordre d'arrivée. |
| API | `API_WORKERS` processus uvicorn (défaut 2) : un seul processus saturait un cœur au test de charge. Métriques Prometheus agrégées entre processus (`PROMETHEUS_MULTIPROC_DIR`, dossier en mémoire : le premier processus sert `/metrics` pour tous). Sessions, jetons et limiteur de connexion dans Redis/PostgreSQL : rien de propre à un processus. Limites mémoire : `API_MEMORY`, `POSTGRES_MEMORY`, `MINIO_MEMORY`, `REDIS_MEMORY`. |
| Protection contre la surcharge | Limite effective = min(configurée, 8, ⌊80 % de la mémoire du serveur / mémoire par conteneur⌋, ⌊CPU du serveur / CPU par conteneur⌋), journalisée au démarrage (`launcher_ready`). Exemple : serveur 4 vCPU / 7,6 Go, conteneurs 1 vCPU / 768 Mo, `FFMPEG_MAX_CONTAINERS=8` → 4. |
| Ressources par conteneur | `FFMPEG_CONTAINER_CPUS` (défaut 1), `FFMPEG_CONTAINER_MEMORY` (768m, sans swap), `FFMPEG_CONTAINER_PIDS` (128). Durée : vignettes `FFMPEG_TIMEOUT_SECONDS` ; proxys et pivot **sans durée fixe**, conteneur arrêté seulement si FFmpeg ne progresse plus (`FFMPEG_IDLE_TIMEOUT_SECONDS`) ou au plafond `FFMPEG_MAX_JOB_SECONDS` ; conteneur toujours supprimé à la fin (succès, échec, inactivité, déconnexion) ; échec : statut, message de FFmpeg et relance (page Jobs, fiche). |
| File d'attente | Un fil du worker **prend une tâche seulement après avoir obtenu une place** : les jobs excédentaires restent `pending` dans la file (page Jobs) et démarrent dès qu'une place se libère. Le worker a autant de fils que de places. |
| Fin du job | Le conteneur est **toujours supprimé** : succès, échec FFmpeg (fin de stderr conservée dans l'erreur du job), délai dépassé (conteneur tué, job retenté puis en échec), appelant déconnecté. Le dossier du job est supprimé. Statut, avancement et erreur restent en base (page Jobs) ; le cycle de vie est journalisé (`ffmpeg_container_started`, `ffmpeg_container_removed` avec code de sortie et durée → logs dans Grafana). |
| Arrêt ou plantage d'un worker | Ses places reviennent seules à l'expiration du bail (60 s, renouvelé toutes les 20 s pendant le job). Le flux HTTP coupé, le lanceur supprime le conteneur ; la tâche est reprise par la file après `TASK_VISIBILITY_TIMEOUT`. |
| Redémarrage du lanceur | Au démarrage, il supprime tous les conteneurs de jobs restants (étiquette `mam.ffmpeg-job`), puis toutes les 30 s les orphelins et ceux qui dépassent la durée maximale. Les jobs interrompus sont repris par la file. |

Mise en place : `LAUNCHER_TOKEN` (secret) et `DOCKER_GID` (groupe du socket : `stat -c %g /var/run/docker.sock`) dans `.env` ; l'image des jobs est celle du service transcoder (`FFMPEG_JOB_IMAGE`, défaut `mam-transcoder:latest`, à adapter si `COMPOSE_PROJECT_NAME` n'est pas `mam`). Docker ≥ 26 requis (montage d'un sous-dossier de volume). Pour plus de débit : `FFMPEG_MAX_CONTAINERS` (jusqu'à 8) et ressources par conteneur, dans la limite des ressources du serveur ; `--scale transcoder=N` n'augmente pas la limite globale.

#### Accélération NVIDIA (NVENC)

Pour chaque job de **proxy**, le transcoder choisit l'encodeur selon la disponibilité **réelle** de NVENC, la simple présence d'une carte ne suffisant pas :

| Étape | Vérification |
|---|---|
| 1. Encodeur | FFmpeg de l'image des jobs compilé avec `h264_nvenc` (FFmpeg 7.1 de Debian 13 : oui). |
| 2. GPU attribué | Le lanceur crée un **conteneur d'essai** avec la même image et les mêmes restrictions, auquel il attribue le GPU (`device_requests` NVIDIA, capacités `video,compute,utility`). Sans runtime NVIDIA sur l'hôte, Docker refuse : mode actuel. |
| 3. Encodage d'essai | Le conteneur encode 10 images en `h264_nvenc`, ce qui vérifie le pilote, `libnvidia-encode` et l'ouverture d'une session NVENC. Le conteneur est supprimé ensuite et compte dans la limite des 8 (aucun essai si elle est atteinte). |

Le résultat est mis en cache `FFMPEG_NVENC_CHECK_SECONDS` (300 s). Ensuite :

- **NVENC disponible** : le job est lancé avec le GPU. Paramètres identiques : désentrelacement et mise à l'échelle sur le CPU, H.264 High 4:2:0, même hauteur maximale, même cadence, même audio AAC stéréo 48 kHz, même MP4 `faststart`. La qualité est traduite : CRF x264 → `-rc vbr -cq` (même valeur), preset x264 → `p1`…`p7` (veryfast → p3).
- **Échec de NVENC** (au démarrage, en cours, ou sortie illisible dans un navigateur ou plus courte que la source) : l'erreur est journalisée (`nvenc_fallback`), le fichier partiel est supprimé et le proxy est **refait entièrement en mode actuel**, puis vérifié comme d'habitude (lecture web, durée complète). NVENC n'est pas réessayé avant la prochaine vérification.
- **Format pivot** (MPEG-2 XDCAM, DNxHR, ProRes) : toujours en mode actuel, car NVENC n'encode que le H.264, le HEVC et l'AV1. Vignettes : inchangées.
- **Détails du job** (page Jobs, fiche de l'asset) : « Encodage : NVENC (NVIDIA) » ou « Encodage : mode actuel (sans NVIDIA) », avec la raison et la bascule éventuelle.

La limite de 8 conteneurs et les limites CPU/RAM par conteneur ne changent pas. Une carte grand public limite aussi le nombre de sessions NVENC simultanées ; au-delà, la session est refusée, et le job bascule en mode actuel.

Pour activer NVENC sur un serveur avec une carte NVIDIA : `scripts/install.sh` le fait automatiquement lorsque le pilote fonctionne (détection, installation du toolkit, encodage d'essai ; voir docs/installation.md §3). À la main :
1. installer le pilote NVIDIA et `nvidia-container-toolkit` ;
2. lancer `sudo nvidia-ctk runtime configure --runtime=docker && sudo systemctl restart docker` ;
3. vérifier avec `docker run --rm --gpus all,capabilities=video mam-transcoder:latest -hide_banner -f lavfi -i color=s=256x256:d=1 -c:v h264_nvenc -f null -` ;
4. redémarrer `ffmpeg-launcher`.

Aucune autre configuration n'est nécessaire. Sous Swarm, le lanceur crée les conteneurs de jobs sur son propre nœud : il faut y placer le lanceur, sur un nœud avec un GPU (contrainte de placement). En mode `FFMPEG_RUNNER=local`, le conteneur transcoder doit lui-même recevoir le GPU (`deploy.resources.reservations.devices`).

⚠ Le lanceur accède au socket Docker (équivalent root sur l'hôte) : il est seul à le faire, sans port publié, avec une API qui ne permet que des conteneurs FFmpeg restreints. **Docker Swarm** : même mécanisme, le lanceur et le transcoder étant épinglés sur le nœud média (docs/deployment.md, « Jobs FFmpeg dans Swarm »).

## Format pivot

Version normalisée (mezzanine) de chaque vidéo, produite **à côté de l'original, toujours conservé tel quel**. Choix dans **Paramètres** (administrateurs, audité) ; **MXF par défaut**. Ce réglage ne concerne pas les proxys de lecture, qui restent **toujours en H.264 dans un MP4** (voir « Traitement vidéo »). Tests : `tests/test_pivot.py` (dont un vrai transcodage MXF XDCAM HD422), parcours e2e « Format pivot ».

| Profil | Conteneur / codec | Taille indicative |
|---|---|---|
| `mxf_xdcam_hd422` (**défaut**) | MXF OP1a, MPEG-2 4:2:2 50 Mbit/s (XDCAM HD422) | ~375 Mo/min |
| `mxf_dnxhr_hq` | MXF OP1a, Avid DNxHR HQ 8 bits 4:2:2 | ~1,4 Go/min |
| `mov_prores_422` | QuickTime MOV, Apple ProRes 422 10 bits | ~1,1 Go/min |
| `none` | pas de format pivot | — |

| Point | Comportement |
|---|---|
| Normalisation | 1920×1080 (image entière, bandes si besoin), cadence de diffusion conservée (25, 50, 24, 23,976, 29,97, 59,94 i/s ; sinon 25), audio PCM 24 bits 48 kHz, toutes les pistes (mono, stéréo, 5.1). Arguments FFmpeg construits à partir de valeurs fixes (`mam/pivot.py`). |
| Déclenchement | Automatique après l'indexation d'une vidéo si l'option est active (défaut), sinon depuis la fiche (« Générer le pivot », droit `edit`, `POST /assets/{id}/pivot`). Un changement de profil **ne retraite pas** les médias existants (charge, espace) : la fiche signale l'ancien format et propose « Régénérer au format actuel ». |
| Exécution | Dérivé `pivot` traité par le worker transcoder dans les **conteneurs FFmpeg dédiés (8 au plus, limite globale)**, avec avancement (page Jobs, type « Format pivot »), relance et erreurs comme les autres jobs. Pas de durée fixe (inactivité `FFMPEG_IDLE_TIMEOUT_SECONDS`, plafond `FFMPEG_MAX_JOB_SECONDS`), taille maximale `PIVOT_MAX_BYTES`. |
| Espace disque | Avant chaque transcodage : taille estimée (débit × durée) + source + `PIVOT_MIN_FREE_BYTES` doivent tenir dans l'espace libre, sinon le job échoue tout de suite avec un message clair (rien n'est lancé). |
| Décision avant transcodage | Les caractéristiques **réelles** de l'original (ffprobe, lu sur place sans copie ; jamais l'extension) sont comparées au profil, critère par critère : conteneur (MXF **OP1a** / QuickTime « qt »), codec et **profil** du codec (MPEG-2 4:2:2, DNxHR HQ, ProRes 422 Standard), format de pixels, résolution 1920×1080, **cadence** de diffusion, **balayage** (une source entrelacée est désentrelacée), **débit** (XDCAM : 50 Mbit/s ± 5 %), **audio** (PCM 24 bits 48 kHz sur toutes les pistes), durée lisible. **Conforme** : pas de transcodage ni de copie, l'original (conservé tel quel, métadonnées comprises) est enregistré comme pivot. **Un critère hors exigence** : transcodage (conversion ou normalisation). La décision est enregistrée dans le job (`decision` : « conforme — transcodage ignoré » ou « conversion nécessaire », critères attendu / constaté, migration 0016) et affichée sur la page Jobs et la fiche. Seule copie : l'original vers le dossier de travail du conteneur FFmpeg (sans réseau) quand une conversion est nécessaire — signalée comme telle, ce n'est pas un transcodage. Tests : `tests/test_pivot_decision_and_timeouts.py` |
| Accès | Téléchargement `GET /assets/{id}/pivot` (droit `read`, jeton média), nommé `<nom>_pivot.<ext>`. Supprimer le média supprime le fichier pivot (jamais l'original sur un stockage réseau). |
