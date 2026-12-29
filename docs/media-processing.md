# Traitement des médias

[← Retour au README](../README.md)

Ce que Theia fabrique à partir de chaque média, et comment il partage le travail entre processeur et carte graphique.

| Fichier produit | À quoi il sert | Quand |
|---|---|---|
| Vignette | reconnaître le média dans les listes | toujours |
| [Proxy](#proxys) H.264 | lire le média dans le navigateur | chaque vidéo |
| [Forme d'onde](#forme-donde-crêtes-audio-du-lecteur) | voir le son au-dessus de la barre de lecture | avec le proxy |
| [Format pivot](#format-pivot) | version normalisée pour la diffusion | si un profil est choisi dans Paramètres |

L'original n'est jamais modifié. Les traitements des workflows suivent les mêmes règles.

## Jobs FFmpeg en conteneurs dédiés

**Chaque job FFmpeg s'exécute dans son propre conteneur**, supprimé à la fin, qu'il réussisse ou non.

```
transcoder (worker) ──HTTP + jeton──▶ ffmpeg-launcher ──socket Docker──▶ conteneur FFmpeg du job
      │  télécharge la source, envoie le résultat                         (aucun réseau, /work/<job> seul)
      └──────────── volume mam-ffmpeg-work : /work/<job>/ ─────────────────┘
```

**Isolation.** Le conteneur n'a pas de réseau, pas de droits particuliers, un disque en lecture seule et accès au seul dossier du job. Il ne
voit ni le stockage ni ses identifiants. ⚠ Le lanceur est le seul service à accéder au socket Docker, ce qui équivaut à un accès root :
il n'a pas de port publié et ne sait lancer que ces conteneurs.

### Combien de jobs à la fois

`FFMPEG_MAX_CONTAINERS` fixe le nombre de places sur le processeur, pour tout le cluster ; un serveur a 24 places au plus, carte comprise. Le lanceur le réduit seul si le serveur est trop petit :

> places = la plus petite valeur entre le réglage, « cœurs ÷ processeur par conteneur » et « 80 % de la mémoire ÷ mémoire par conteneur ».

Exemple : un serveur de 4 cœurs, avec 1 cœur par conteneur et un réglage de 8, a 4 places. Les jobs en trop **attendent leur tour, ils
n'échouent pas** (page Jobs : « En attente d'une place FFmpeg »).

- **Ordre** : proxy d'un direct, puis priorité (Urgent, Élevé, Moyen, Aucun), puis le plus ancien. À priorité égale, proxys,
  vignettes et formes d'onde des médias déposés passent avant les briques de workflow, avec 30 min d'avance au plus ; ceux des
  subclips attendent leur tour.
- **Directs** : ils laissent toujours au moins une place aux autres jobs. Avec une seule place, un direct peut la prendre.
- **Plusieurs workers** : `FFMPEG_MAX_CONTAINERS` est le total des workers, `FFMPEG_MAX_GPU_CONTAINERS` vaut pour chacun
  ([deployment.md](deployment.md#manager-et-workers)).

### Conteneur CPU ou conteneur GPU : la différence

C'est la même image et la même isolation ; un conteneur GPU reçoit en plus la carte NVIDIA. Theia choisit seul, job par job : la carte si
elle est utilisable et utile pour ce fichier, sinon le processeur.

| | Conteneur CPU | Conteneur GPU | Transcription (Whisper) |
|---|---|---|---|
| Travaux | vignettes, son, ProRes / DNxHR / XDCAM, sources 4:2:2 et 4:4:4, contrôle PAD | proxys, directs, H.264 / H.265, incrustations | brique Transcription |
| Places | `FFMPEG_MAX_CONTAINERS` | `FFMPEG_MAX_GPU_CONTAINERS`, **en plus** des places CPU | plusieurs places CPU (2 en général) |
| Mémoire | `FFMPEG_CONTAINER_MEMORY` (768m) | la même | `FFMPEG_CONTAINER_MEMORY_GPU` (1536m) |
| Ce qui limite | le nombre de cœurs | les sessions et la mémoire de la carte | la mémoire de la carte |
| Si la carte échoue | — | refait entièrement sur le processeur | la brique échoue : la carte est obligatoire |

**Combien de places**

Par défaut, avec une carte NVIDIA : 4 places CPU et 6 places GPU, soit jusqu'à **10 conteneurs** (24 au plus par serveur, dont 10 sur la carte).

La mémoire peut réduire ce nombre : Theia ne réserve jamais plus de 80 % de celle du serveur. Il faut donc
`(places CPU + places GPU) × FFMPEG_CONTAINER_MEMORY` ≤ 80 % de la mémoire. Avec 1 Go par conteneur, 10 places demandent un serveur de
13 Go ; un serveur de 12 Go y arrive avec `950m` par conteneur. Sinon le lanceur retire des places GPU et l'écrit dans ses logs (« places GPU ramenées à… »).

**Pour aller plus vite**

- Ajouter des places CPU au-delà du nombre de cœurs n'accélère rien : il faut plus de cœurs, ou un autre worker.
- Une carte grand public limite le nombre d'encodages simultanés ; une carte professionnelle (Quadro) non. Un job refusé est refait
  sur le processeur.
- Ajouter des places GPU n'aide que si la carte n'est pas déjà pleine.
- Un job seul peut prendre jusqu'à `FFMPEG_CONTAINER_CPUS_BURST` cœurs (2) tant que le serveur en a de libres.

**Cas particuliers**

- **4K sur processeur** : un grand conteneur (`FFMPEG_CONTAINER_MEMORY_LARGE`, 3 Go) qui compte pour plusieurs places.
- **Qualité** : la taille d'un fichier **livré** est toujours changée par le processeur, plus fidèle que la carte. Seuls les proxys sont
  réduits par la carte.

### Durée, arrêts et pannes

- Un proxy ou un pivot n'a **pas de durée fixe** : il n'est arrêté que si FFmpeg n'avance plus (`FFMPEG_IDLE_TIMEOUT_SECONDS`) ou au plafond
  `FFMPEG_MAX_JOB_SECONDS`. Une vignette a `FFMPEG_TIMEOUT_SECONDS`.
- Si un worker ou le lanceur s'arrête, ses places sont rendues, ses conteneurs supprimés et ses tâches reprises.
- Après une coupure brutale (panne de courant), les fichiers temporaires des jobs interrompus sont supprimés au bout de 6 h sans activité.
- Si un média est supprimé pendant un calcul, le résultat est effacé.

### Mise en place

`scripts/install.sh` règle tout. À la main : `LAUNCHER_TOKEN` et `DOCKER_GID` (`stat -c %g /var/run/docker.sock`) dans `.env`, et Docker 26 ou plus
récent. `FFMPEG_JOB_IMAGE` est à adapter si `COMPOSE_PROJECT_NAME` n'est pas `mam`. Toutes les variables sont dans
[configuration.md](configuration.md).

## Proxys

H.264 et AAC stéréo 48 kHz dans un MP4 lisible par tous les navigateurs, à la cadence de la source. Chaque proxy est contrôlé : lisible
et de la bonne durée. Réglages : `PROXY_MAX_HEIGHT`, `PROXY_CRF`, `PROXY_PRESET`.

- **Subclip** : son proxy et sa vignette sont découpés dans le proxy du média d'origine, sans relire l'original
  ([ingest.md](ingest.md#subclips)).
- **Ingest** : le proxy du direct devient le proxy définitif, sans second encodage.

## Carte graphique NVIDIA

La carte est **facultative**, sauf pour la transcription. La présence d'une carte ne suffit pas : Theia fait un encodage et une analyse
d'essai avant de s'en servir, et vérifie de nouveau toutes les 5 min. Le détail de chaque job indique qui a travaillé, et pourquoi.

### Ce que fait la carte

La source est décodée par la carte si elle est en **4:2:0** : H.264, HEVC, MPEG-2, VP9, VC-1, MPEG-4. Le 4:2:2 et le 4:4:4 (XDCAM HD422, ProRes,
DNxHR) restent décodés par le processeur.

| Job | Sur la carte | Mesure¹ |
|---|---|---|
| Proxy | décodage, désentrelacement, taille, encodage | 21,2 → 8,6 s |
| Transcoder vers H.264 / H.265 | décodage, encodage, et image gardée sur la carte si la taille ne change pas | 10,3 → 2,4 s |
| Transcoder vers ProRes, DNxHR, XDCAM | décodage | 11,5 → 1,5 s (décodage seul, 1080i) |
| Proxy d'un direct | décodage, désentrelacement, taille, encodage | 19,0 → 10,2 s de processeur ² |
| Incrustation, slate, sous-titres incrustés | décodage, encodage | 11,1 → 2,9 s |
| Conversion HDR → SDR | conversion (OpenCL) | 108 → 27 s |
| Plans | décodage, réduction de l'image avant l'analyse | 6,9 → 2,9 s ³ |
| Contrôle qualité, PSE | décodage | 9,3 → 2,8 s |

¹ 30 s de vidéo, conteneur à 1 cœur, GTX 1050 Ti. ² 40 s d'un direct 1080p, conteneur à 2 cœurs. ³ 1 min de vidéo 1080p, conteneur à 2 cœurs.

Restent toujours sur le processeur : le son, les empreintes, MediaConch, les copies de flux, les vignettes et les formats pivot. La brique
Transcoder peut aussi l'imposer (**Processeur seulement**).

### Si la carte échoue

Le fichier partiel est supprimé et le job est **refait entièrement** : un proxy essaie d'abord sans le décodage de la carte, puis tout sur le
processeur. Rien à faire de votre côté ; les logs portent `nvenc_fallback`, `nvdec_fallback`, `opencl_fallback` ou `workflow_media_gpu_fallback`.

### Activer la carte

`scripts/install.sh` le fait seul quand le pilote fonctionne. À la main :

1. Installer le pilote NVIDIA et `nvidia-container-toolkit`.
2. `sudo nvidia-ctk runtime configure --runtime=docker && sudo systemctl restart docker`
3. Vérifier :

   ```bash
   docker run --rm --gpus all,capabilities=video mam-transcoder:latest -hide_banner \
     -f lavfi -i color=s=256x256:d=1 -c:v h264_nvenc -f null -
   ```

4. Redémarrer `ffmpeg-launcher`.

En Swarm, le lanceur doit tourner sur le nœud qui a la carte. `--no-gpu` à l'installation impose le processeur partout.

### Contrôle PAD : analyse EBU R 103

Un envoi [Send to](ingest.md#send-to-envoi-vers-le-playout) mesure la part de pixels hors tolérance de l'image. Le calcul sur la carte donne **le même résultat, au pixel près**, que sur le processeur ; une carte
qui calculerait faux n'est jamais utilisée.

**Paramètres → Contrôle PAD** :

| Réglage | Choix |
|---|---|
| Moteur | automatique (carte si possible) ou CPU uniquement |
| Images analysées par seconde | 1 par défaut, sur les images clés ; 0 : toutes les images |
| Programmes courts | option « toutes les images » jusqu'à 2 min |

Avec plusieurs workers, chacun a son bloc : ses cartes, ses essais, ses processeurs, et « Hors ligne » s'il ne répond plus. **Revérifier** les
interroge tous.

**GPU détecté** donne le modèle et le pilote de la carte. **Revérifier** refait tout de suite un vrai essai d'OpenCL et de NVENC, sans
attendre `FFMPEG_*_CHECK_SECONDS`. **Non**, avec le nom de la carte : elle est installée mais ne répond plus ; éteignez complètement le
serveur, puis rallumez-le. Un lanceur qui redémarre n'est pas affiché comme une carte absente : l'essai est refait 15 s plus tard.

La sonie est toujours mesurée sur tout le programme. Le moteur utilisé est écrit dans le rapport de l'envoi. Cette analyse occupe une place CPU,
même sur la carte.

## Forme d'onde (crêtes audio du lecteur)

Elle est relevée pendant l'encodage du proxy, sans second conteneur, et refaite avec lui. À défaut (proxy repris d'un direct,
relance de la forme d'onde seule), elle est calculée depuis le proxy terminé. L'échelle va de −60 à 0 dBFS, voie gauche en haut
et droite en bas. Chaque colonne garde la crête la plus forte : aucun pic n'est perdu. Une vidéo sans son affiche « Pas de piste son ».

`GET /assets/{id}/waveform` renvoie une mesure par dixième de seconde (plus espacées au-delà de 50 min), en JSON :
`{v, bucket, duration, channels, floor_db, peaks}`.

## Mesure de sonie partagée

La sonie (EBU R 128) d'un son stéréo à 48 kHz est relevée pendant l'encodage du proxy, puis reprise par les briques **Analyse** et
**Correction de sonie** : le son n'est plus relu à chaque brique. Le chiffre est le même que celui d'une mesure séparée.

La mesure est liée à la version exacte du fichier et gardée en mémoire sur le worker. Elle est refaite si le fichier change, après un
redémarrage et pour un subclip. Un autre format de son est mesuré par la première brique qui en a besoin. Le résultat d'une
**Correction de sonie** est toujours mesuré à neuf.

Un **profil d'encodage avec normalisation** (web −16 LUFS, EBU R 128…) s'en sert aussi. Si un gain constant suffit, il est appliqué tel quel :
le son garde toute sa dynamique et le calcul est plus court. Sinon (crêtes trop hautes après le gain, plage de sonie au-dessus de 11 LU,
plusieurs pistes, autre format que stéréo 48 kHz), la normalisation variable de FFmpeg (`loudnorm`) est utilisée.

## Format pivot

Version normalisée de chaque vidéo, produite **à côté de l'original**. Le profil se choisit dans **Paramètres** ; aucun n'est actif par défaut.

| Profil | Contenu | Taille |
|---|---|---|
| `mxf_xdcam_hd422` (recommandé) | MXF OP1a, MPEG-2 4:2:2 50 Mbit/s | ~375 Mo/min |
| `mxf_dnxhr_hq` | MXF OP1a, Avid DNxHR HQ 8 bits 4:2:2 | ~1,4 Go/min |
| `mov_prores_422` | QuickTime, Apple ProRes 422 10 bits | ~1,1 Go/min |

- **Image et son** : 1920×1080 avec des bandes si besoin, cadence de diffusion conservée (sinon 25 i/s), son PCM 24 bits 48 kHz sur toutes les
  pistes.
- **Original déjà conforme** : ni transcodage ni copie. Theia compare les caractéristiques réelles du fichier au profil et affiche la
  décision, critère par critère.
- **Quand** : après l'indexation si l'option est active, ou avec **Générer le pivot** sur la fiche (droit `edit`).
- **Changer de profil** ne retraite pas les médias existants : leur fiche propose **Régénérer au format actuel**.
- **Espace** : le job est refusé tout de suite si la place manque (`PIVOT_MIN_FREE_BYTES`, `PIVOT_MAX_BYTES`).
- **Télécharger** : bouton de la fiche, ou `GET /assets/{id}/pivot` (droit `read`).

## Journal de diffusion

Le playout écrit un journal (« as-run ») de ce qui est vraiment passé à l'antenne. Theia le lit et note chaque passage sur la fiche du média.

1. Le playout dépose ses journaux dans un dossier d'un stockage SMB/NFS connu de Theia.
2. **Paramètres → Échanges → Journal de diffusion** : choisir ce stockage et ce dossier, puis activer la lecture. Theia relit le dossier
   chaque minute et n'y écrit rien. « Lire un fichier » charge un journal à la main.

Formats lus : CSV, texte à colonnes (tabulation, `;`, `,`, `|`) et XML. Les noms de colonnes courants sont reconnus ; sinon, écrivez-les
dans « Noms des colonnes ». Il faut au moins une date (colonne, ou nom du fichier comme `asrun_2026-12-25.csv`), une heure, et un identifiant
ou un titre.

Un média est reconnu par son ID court, puis par le nom du fichier envoyé (Send to), puis par son propre nom de fichier. Si plusieurs médias
portent ce nom, le passage reste sans média : mieux vaut rien qu'une fausse déclaration. Relire un journal n'ajoute rien en double, et rattache
les passages dont le média est arrivé entre-temps.

**Sans playout, pour essayer** : `python3 scripts/simulators/playout.py --media DOSSIER_DES_VIDÉOS --log DOSSIER_DES_JOURNAUX` joue les fichiers
d'un dossier et écrit un journal. `--day 2026-12-24` écrit d'un coup une journée entière.

## Pour les développeurs

Code : `mam/transcoder/`, `mam/launcher/`, `mam/pivot.py`, `mam/pad_r103.cl`. Tests : `test_ffmpeg_slots.py`, `test_launcher.py`,
`test_ffmpeg_containers.py`, `test_transcoder.py`, `test_nvenc.py`, `test_pivot.py`, `test_pivot_decision_and_timeouts.py`.
