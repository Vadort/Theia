# Images de Theia, construites en plusieurs étapes (mesures avant/après : scripts/bench/RESULTS.md).
#   deps     : dépendances Python épinglées (requirements.lock) dans /opt/venv — étape de construction seulement
#   runtime  : API, search-sync, ffmpeg-launcher (sans FFmpeg)
#   media    : runtime + FFmpeg (indexer/ffprobe, transcoder, ingest SRT, conteneurs des jobs FFmpeg)
#   mounter  : runtime + outils de montage SMB/NFS (service storage-mounter, seul exécuté en root)
#   bmx      : compilation des outils MXF de l'EBU (raw2bmx, mxf2raw) — étape de construction seulement
#   asdcp    : compilation de l'outil DCP asdcp-wrap — étape de construction seulement
# Dernière étape (image par défaut, `docker build .`) : media, utilisable par tous les services.
ARG PYTHON_IMAGE=python:3.12-slim

FROM ${PYTHON_IMAGE} AS deps
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONDONTWRITEBYTECODE=1
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
WORKDIR /src
# Couche des dépendances : reconstruite seulement si requirements.lock change (pas à chaque modification du code).
# Versions épinglées : une nouvelle version majeure d'une dépendance ne doit pas entrer sans test.
COPY requirements.lock ./
RUN pip install -r requirements.lock
COPY pyproject.toml LICENSE NOTICE ./
COPY mam ./mam
RUN pip install --no-deps . \
    # Exécution : pas d'installateur dans l'image finale (surface d'attaque réduite).
    && pip uninstall -y pip \
    && find /opt/venv -name '__pycache__' -prune -exec rm -rf {} + \
    # Bytecode précompilé : pas de compilation au démarrage (PYTHONDONTWRITEBYTECODE l'interdit à l'exécution).
    && python -m compileall -q -j 0 /opt/venv/lib

FROM ${PYTHON_IMAGE} AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH=/opt/venv/bin:$PATH
# Mémoire rendue au système : sans ces réglages, glibc garde une réserve par fil d'exécution (après 3 h de charge,
# le transcoder gardait 740 Mo au repos et l'ingest 550 Mo).
ENV MALLOC_ARENA_MAX=2 MALLOC_TRIM_THRESHOLD_=131072 MALLOC_MMAP_THRESHOLD_=131072
RUN groupadd --system --gid 10001 mam \
    && useradd --system --uid 10001 --gid mam --no-create-home --home-dir /app mam \
    # pip de l'image de base : inutile à l'exécution.
    && rm -rf /usr/local/lib/python3.12/site-packages/pip /usr/local/bin/pip* \
    # Dossier de travail des jobs FFmpeg (volume partagé worker ↔ conteneurs de jobs) et des enregistrements
    # d'ingest, état du guetteur (/data), propriété de l'utilisateur 10001.
    && mkdir -p /work /ingest /run/mam-launcher /data && chown 10001:10001 /work /ingest /run/mam-launcher /data
COPY --from=deps /opt/venv /opt/venv
WORKDIR /app
COPY alembic.ini ./
COPY migrations ./migrations
# Exécution sans privilèges : le code et les dépendances restent la propriété de root (lecture seule).
USER 10001:10001
EXPOSE 8000
# Commande par défaut : API. Les workers surchargent la commande.
CMD ["uvicorn", "mam.api.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-keep-alive", "120"]

# --- Service storage-mounter : outils de montage SMB (cifs-utils) et NFS (nfs-common). Seule image exécutée en
# root, avec CAP_SYS_ADMIN accordé par Compose ; elle ne fait que monter/démonter les stockages déclarés.
FROM runtime AS mounter
USER root
RUN apt-get update && apt-get install -y --no-install-recommends cifs-utils nfs-common \
    && rm -rf /var/lib/apt/lists/* && mkdir -p /storages /var/lib/mam-mounter/credentials \
    && chmod 700 /var/lib/mam-mounter /var/lib/mam-mounter/credentials
CMD ["uvicorn", "mam.storages.mounter:app", "--host", "0.0.0.0", "--port", "8091", "--no-access-log"]

# --- bmx (EBU, licence BSD-3) : encapsulation MXF AMWA AS-10 (shim HIGH_HD_2014 exigé par la CST pour les fichiers
# PAD) et contrôle des fichiers produits. Aucun paquet Debian : compilé ici depuis l'archive de la version publiée,
# vérifiée par empreinte. Seuls les deux outils utilisés et leurs bibliothèques passent dans l'image « media ».
FROM ${PYTHON_IMAGE} AS bmx
ARG BMX_VERSION=v1.7
ARG BMX_SHA256=fbdbba241e8d0e8f30a5f8419e0f0a9059d072e58e37c761f6cd4c1c62c0edb5
# git : bmx récupère à la compilation un module CMake épinglé (cmake-git-version-tracking, commit 904dbda, patch
# fourni par bmx) ; uriparser et expat viennent des paquets Debian.
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl git g++ make cmake pkg-config \
        uuid-dev liburiparser-dev libexpat1-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /build
RUN curl -fsSL "https://github.com/ebu/bmx/archive/refs/tags/${BMX_VERSION}.tar.gz" -o bmx.tgz \
    && echo "${BMX_SHA256}  bmx.tgz" | sha256sum -c - \
    && tar xzf bmx.tgz && mkdir out && cd out \
    && cmake -DCMAKE_BUILD_TYPE=Release -DBMX_BUILD_TESTING=OFF -DCMAKE_INSTALL_PREFIX=/opt/bmx ../bmx-* \
    && make -j"$(nproc)" && make install \
    && mkdir -p /opt/bmx-run/bin /opt/bmx-run/lib \
    && cp /opt/bmx/bin/raw2bmx /opt/bmx/bin/mxf2raw /opt/bmx-run/bin/ \
    && cp -a /opt/bmx/lib*/libbmx.so* /opt/bmx/lib*/libMXF.so* /opt/bmx/lib*/libMXF++.so* /opt/bmx-run/lib/

# --- asdcplib (CineCert, licence BSD) : pistes MXF des DCP (brique « Fichier maître »). Aucun paquet Debian : compilé depuis
# l'archive de la version publiée, vérifiée par empreinte.
FROM ${PYTHON_IMAGE} AS asdcp
ARG ASDCP_VERSION=2_13_2
ARG ASDCP_SHA256=ee40998f737d5751cf9157c4c416f2ef4f63fc5bdae579afefbb91a3265e6039
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl g++ make cmake libssl-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /build
RUN curl -fsSL "https://github.com/cinecert/asdcplib/archive/refs/tags/rel_${ASDCP_VERSION}.tar.gz" -o asdcp.tgz \
    && echo "${ASDCP_SHA256}  asdcp.tgz" | sha256sum -c - \
    && tar xzf asdcp.tgz && mkdir out && cd out \
    && cmake -DCMAKE_BUILD_TYPE=Release -DCMAKE_POLICY_VERSION_MINIMUM=3.5 -DCMAKE_SKIP_RPATH=ON ../asdcplib-* \
    && make -j"$(nproc)" asdcp-wrap && mkdir -p /opt/asdcp-run/bin /opt/asdcp-run/lib \
    && cp "$(find . -name asdcp-wrap -type f)" /opt/asdcp-run/bin/ \
    && find . \( -name 'libasdcp.so*' -o -name 'libkumu.so*' \) -exec cp -a {} /opt/asdcp-run/lib/ \;

# --- FFmpeg (paquet Debian : libx264, SRT, MXF, ProRes, DNxHR…). Les pilotes OpenGL/Mesa et LLVM tirés par le
# paquet (~200 Mo) ne sont liés ni par ffmpeg ni par ffprobe : chargés à la demande pour l'accélération
# matérielle Mesa, que Theia n'utilise pas (NVENC et OpenCL passent par les bibliothèques du pilote NVIDIA, fournies
# par le runtime NVIDIA). Ils sont retirés (vérification : ldd ci-dessous, puis tests FFmpeg
# réels — proxy H.264, vignette, pivots MXF/ProRes, SRT, HLS — dans scripts/bench/ffmpeg_smoke.sh).
# --- Whisper (brique « Transcription ») : faster-whisper (MIT) et modèles Whisper base et small (MIT), dans un
# environnement à part (/opt/whisper) chargé seulement par le conteneur jetable de la transcription (sans réseau :
# modèles intégrés à l'image, aucun téléchargement à l'exécution).
# Sur GPU NVIDIA (CUDA, essai réel du lanceur) : cuBLAS (paquet pip de NVIDIA, licence propriétaire redistribuable,
# comme le pilote fourni par le runtime NVIDIA), seule bibliothèque CUDA chargée par CTranslate2 (compilé sans cuDNN,
# architectures 5.3 à 12.0 dont Pascal 6.1) ; ~+600 Mo.
FROM ${PYTHON_IMAGE} AS whisper
ARG FASTER_WHISPER_VERSION=1.2.1
ARG CTRANSLATE2_VERSION=4.9.4
ARG CUBLAS_VERSION=12.8.4.1
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONDONTWRITEBYTECODE=1
RUN python -m venv /opt/whisper \
    && /opt/whisper/bin/pip install "faster-whisper==${FASTER_WHISPER_VERSION}" \
       "ctranslate2==${CTRANSLATE2_VERSION}" "nvidia-cublas-cu12==${CUBLAS_VERSION}" \
    && ls /opt/whisper/lib/python3.12/site-packages/nvidia/cublas/lib/libcublas.so.12 \
          /opt/whisper/lib/python3.12/site-packages/nvidia/cublas/lib/libcublasLt.so.12 \
    && /opt/whisper/bin/python -c "from huggingface_hub import snapshot_download as d; \
[d(f'Systran/faster-whisper-{m}', local_dir=f'/opt/whisper/models/{m}') for m in ('base', 'small')]" \
    && /opt/whisper/bin/python -c "from faster_whisper import WhisperModel; WhisperModel('/opt/whisper/models/base', device='cpu', compute_type='int8')" \
    && rm -rf /opt/whisper/models/*/.cache /root/.cache \
    && /opt/whisper/bin/pip uninstall -y pip \
    && find /opt/whisper -name '__pycache__' -prune -exec rm -rf {} +

# --- Client PostgreSQL (sauvegardes de la base, mam/dbbackup.py) : pg_dump doit être au moins de la version du serveur ;
# Debian trixie ne fournit que la 17. Seuls deux outils et libpq sont repris de l'image officielle (même Debian).
FROM postgres:18-trixie AS pgclient
RUN mkdir -p /opt/pgclient/bin /opt/pgclient/lib \
    && cp /usr/lib/postgresql/18/bin/pg_dump /usr/lib/postgresql/18/bin/pg_restore /opt/pgclient/bin/ \
    && cp -L /usr/lib/x86_64-linux-gnu/libpq.so.5 /opt/pgclient/lib/

FROM runtime AS media
USER root
COPY --from=pgclient /opt/pgclient /opt/pgclient
# Bibliothèque CUDA de Whisper (cuBLAS) : chargée par CTranslate2 seulement ; FFmpeg n'en dépend pas.
ENV LD_LIBRARY_PATH=/opt/whisper/lib/python3.12/site-packages/nvidia/cublas/lib
COPY --from=whisper /opt/whisper/lib /opt/whisper/lib
COPY --from=whisper /opt/whisper/models /opt/whisper/models
COPY --from=bmx /opt/bmx-run/bin/ /usr/local/bin/
COPY --from=bmx /opt/bmx-run/lib/ /usr/local/lib/
COPY --from=asdcp /opt/asdcp-run/bin/ /usr/local/bin/
COPY --from=asdcp /opt/asdcp-run/lib/ /usr/local/lib/
# OpenCL (analyse EBU R 103 du contrôle PAD sur GPU, mam/pad_r103.cl) : chargeur ocl-icd, déjà tiré par FFmpeg ;
# déclaration de la bibliothèque OpenCL du pilote NVIDIA, fournie au conteneur par le runtime NVIDIA (capacité
# « compute ») seulement quand un GPU lui est attribué. Sans GPU : aucune plateforme, analyse sur CPU.
# MediaConch (MediaArea, GPL-3.0+ / MPL-2.0) : brique « Conformité de livraison » (politiques sur les champs MediaInfo).
# OpenJPEG (BSD) : images JPEG 2000 aux profils IMF et cinéma, que FFmpeg ne sait pas produire.
# Tesseract (Apache-2.0), français et anglais : brique « Texte à l'image (OCR) », sur le CPU (~64 Mo installés).
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg liburiparser1 mediaconch libopenjp2-tools \
    libldap2 libgssapi-krb5-2 libxxhash0 liblz4-1 libzstd1 \
    tesseract-ocr tesseract-ocr-fra tesseract-ocr-eng \
    && mkdir -p /etc/OpenCL/vendors && echo "libnvidia-opencl.so.1" > /etc/OpenCL/vendors/nvidia.icd \
    && ldconfig \
    && { dpkg --purge --force-depends libllvm19 libz3-4 mesa-libgallium libgl1-mesa-dri 2>/dev/null || true; } \
    && rm -rf /var/lib/apt/lists/* /usr/share/doc /usr/share/man /usr/share/info \
    && ! (ldd /usr/bin/ffmpeg /usr/bin/ffprobe | grep -q "not found") \
    && ffmpeg -hide_banner -encoders 2>/dev/null | grep -q libx264 \
    && ffmpeg -hide_banner -protocols 2>/dev/null | grep -q srt \
    && tesseract --list-langs 2>/dev/null | grep -qx fra \
    && ffmpeg -hide_banner -filters 2>/dev/null | grep -q program_opencl \
    && ffmpeg -hide_banner -filters 2>/dev/null | grep -q " subtitles " \
    && mediaconch --version >/dev/null \
    && LD_LIBRARY_PATH=/opt/pgclient/lib /opt/pgclient/bin/pg_dump --version | grep -q " 18\." \
    && LD_LIBRARY_PATH=/opt/pgclient/lib /opt/pgclient/bin/pg_restore --version >/dev/null \
    && ! (ldd /usr/local/bin/raw2bmx /usr/local/bin/mxf2raw | grep -q "not found") \
    && raw2bmx -v >/dev/null 2>&1 && mxf2raw -v >/dev/null 2>&1 \
    && ! (ldd /usr/local/bin/asdcp-wrap /usr/bin/opj_compress | grep -q "not found") \
    && asdcp-wrap -V >/dev/null 2>&1 && opj_compress -h 2>&1 | grep -q -- "-IMF"
USER 10001:10001

# --- MXL (Media eXchange Layer) : FACULTATIF, construit seulement par docker-compose.mxl.yml -------------------
# SDK C++ (libmxl, outils mxl-info…) et greffon GStreamer Rust (mxlsrc), à une révision figée. Construction longue
# (vcpkg, Rust : 20 à 40 min, ~6 Go de cache de construction), image d'ingest finale ~+300 Mo.
FROM debian:trixie-slim AS mxl-builder
ARG MXL_REPO=https://github.com/dmf-mxl/mxl.git
ARG MXL_REF=ce5ac2bffa5d4cc14e1202d5a1ccca3b68f67ca3
ARG RUST_VERSION=1.90.0
# Jeu d'instructions de libmxl : MXL vise x86-64-v3 par défaut (AVX2, FMA, BMI2 : processeurs de 2013 et plus), ce
# qui fait planter mxlsink/mxlsrc (« Illegal instruction ») sur un CPU plus ancien (ex. Xeon W3550 d'un HP Z400).
# x86-64-v2 (SSE4.2, POPCNT : processeurs de 2009 et plus) fonctionne partout ; x86-64-v3 si tous les nœuds l'ont.
ARG MXL_TARGET_ARCH=x86-64-v2
ENV DEBIAN_FRONTEND=noninteractive HOME=/root
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates build-essential bison flex cmake \
      ninja-build curl zip unzip tar pkg-config git clang-19 libclang-19-dev autoconf automake libtool python3 \
      libgstreamer1.0-dev libgstreamer-plugins-base1.0-dev \
    && rm -rf /var/lib/apt/lists/*
RUN git clone https://github.com/microsoft/vcpkg.git /root/vcpkg && /root/vcpkg/bootstrap-vcpkg.sh -disableMetrics
# Sources dans /opt/mxl-src : le greffon Rust (option mxl-not-built) charge libmxl.so au chemin de construction
# figé à la compilation (<sources>/build/Linux-Clang-Release/lib) ; ce chemin doit être lisible à l'exécution.
RUN git clone "$MXL_REPO" /opt/mxl-src && git -C /opt/mxl-src checkout --quiet "$MXL_REF"
ENV VCPKG_ROOT=/root/vcpkg
RUN cmake -S /opt/mxl-src --preset Linux-GCC-Release -DCMAKE_INSTALL_PREFIX=/opt/mxl -DMXL_TARGET_ARCH="$MXL_TARGET_ARCH" \
    && ninja -C /opt/mxl-src/build/Linux-GCC-Release && ninja -C /opt/mxl-src/build/Linux-GCC-Release install
RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain "$RUST_VERSION"
ENV PATH=/root/.cargo/bin:$PATH LIBCLANG_PATH=/usr/lib/llvm-19/lib
RUN cd /opt/mxl-src/rust && cargo build --release --features mxl-sys/mxl-not-built,mxl/mxl-not-built \
    && mkdir -p /opt/mxl/gst && cp target/release/libgstmxl.so /opt/mxl/gst/

# Image d'ingest MXL : image « runtime » + FFmpeg + GStreamer (lecture MXL, x264, AAC, MPEG-TS) + SDK MXL.
# Base « runtime » et non « media » : « media » retire des bibliothèques graphiques (dpkg --force-depends) dont
# GStreamer dépend, ce qui rend apt inutilisable ; l'ingest n'a pas besoin des outils bmx de « media ».
FROM runtime AS media-mxl
USER root
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg gstreamer1.0-tools gstreamer1.0-plugins-base \
      gstreamer1.0-plugins-good gstreamer1.0-plugins-bad gstreamer1.0-plugins-ugly gstreamer1.0-libav \
    && rm -rf /var/lib/apt/lists/* /usr/share/doc /usr/share/man \
    && ffmpeg -hide_banner -encoders 2>/dev/null | grep -q libx264
COPY --from=mxl-builder /opt/mxl /opt/mxl
RUN mkdir -p /opt/mxl-src/build/Linux-Clang-Release/lib \
    && for f in /opt/mxl/lib/libmxl.so* /opt/mxl/lib/*/libmxl.so*; do [ -e "$f" ] && ln -sf "$f" /opt/mxl-src/build/Linux-Clang-Release/lib/; done; \
    ls /opt/mxl-src/build/Linux-Clang-Release/lib/libmxl.so
ENV LD_LIBRARY_PATH=/opt/mxl/lib:/opt/mxl/lib/x86_64-linux-gnu GST_PLUGIN_PATH=/opt/mxl/gst PATH=/opt/mxl/bin:$PATH
RUN gst-inspect-1.0 --exists mxlsrc && gst-inspect-1.0 --exists x264enc && gst-inspect-1.0 --exists avenc_aac \
    && gst-inspect-1.0 --exists mpegtsmux
USER 10001:10001

# Image par défaut (dernière étape) : image « media », avec FFmpeg.
FROM media
