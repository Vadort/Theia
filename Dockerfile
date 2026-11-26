# Images du MAM, construites en plusieurs étapes (mesures avant/après : scripts/bench/RESULTS.md).
#   deps     : dépendances Python épinglées (requirements.lock) dans /opt/venv — étape de construction seulement
#   runtime  : API, search-sync, ffmpeg-launcher (sans FFmpeg)
#   media    : runtime + FFmpeg (indexer/ffprobe, transcoder, ingest SRT, conteneurs des jobs FFmpeg)
#   mounter  : runtime + outils de montage SMB/NFS (service storage-mounter, seul exécuté en root)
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
COPY pyproject.toml ./
COPY mam ./mam
RUN pip install --no-deps . \
    # Exécution : pas d'installateur dans l'image finale (surface d'attaque réduite).
    && pip uninstall -y pip \
    && find /opt/venv -name '__pycache__' -prune -exec rm -rf {} + \
    # Bytecode précompilé : pas de compilation au démarrage (PYTHONDONTWRITEBYTECODE l'interdit à l'exécution).
    && python -m compileall -q -j 0 /opt/venv/lib

FROM ${PYTHON_IMAGE} AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH=/opt/venv/bin:$PATH
RUN groupadd --system --gid 10001 mam \
    && useradd --system --uid 10001 --gid mam --no-create-home --home-dir /app mam \
    # pip de l'image de base : inutile à l'exécution.
    && rm -rf /usr/local/lib/python3.12/site-packages/pip /usr/local/bin/pip* \
    # Dossier de travail des jobs FFmpeg (volume partagé worker ↔ conteneurs de jobs) et des enregistrements
    # d'ingest, propriété de l'utilisateur 10001.
    && mkdir -p /work /ingest && chown 10001:10001 /work /ingest
COPY --from=deps /opt/venv /opt/venv
WORKDIR /app
COPY alembic.ini ./
COPY migrations ./migrations
# Exécution sans privilèges : le code et les dépendances restent la propriété de root (lecture seule).
USER 10001:10001
EXPOSE 8000
# Commande par défaut : API. Les workers surchargent la commande.
CMD ["uvicorn", "mam.api.main:app", "--host", "0.0.0.0", "--port", "8000"]

# --- Service storage-mounter : outils de montage SMB (cifs-utils) et NFS (nfs-common). Seule image exécutée en
# root, avec CAP_SYS_ADMIN accordé par Compose ; elle ne fait que monter/démonter les stockages déclarés.
FROM runtime AS mounter
USER root
RUN apt-get update && apt-get install -y --no-install-recommends cifs-utils nfs-common \
    && rm -rf /var/lib/apt/lists/* && mkdir -p /storages /var/lib/mam-mounter/credentials \
    && chmod 700 /var/lib/mam-mounter /var/lib/mam-mounter/credentials
CMD ["uvicorn", "mam.storages.mounter:app", "--host", "0.0.0.0", "--port", "8091", "--no-access-log"]

# --- FFmpeg (paquet Debian : libx264, SRT, MXF, ProRes, DNxHR…). Les pilotes OpenGL/Mesa et LLVM tirés par le
# paquet (~200 Mo) ne sont liés ni par ffmpeg ni par ffprobe : chargés à la demande pour l'accélération
# matérielle, que le MAM n'utilise pas. Ils sont retirés (vérification : ldd ci-dessous, puis tests FFmpeg
# réels — proxy H.264, vignette, pivots MXF/ProRes, SRT, HLS — dans scripts/bench/ffmpeg_smoke.sh).
FROM runtime AS media
USER root
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && { dpkg --purge --force-depends libllvm19 libz3-4 mesa-libgallium libgl1-mesa-dri 2>/dev/null || true; } \
    && rm -rf /var/lib/apt/lists/* /usr/share/doc /usr/share/man /usr/share/info \
    && ! (ldd /usr/bin/ffmpeg /usr/bin/ffprobe | grep -q "not found") \
    && ffmpeg -hide_banner -encoders 2>/dev/null | grep -q libx264 \
    && ffmpeg -hide_banner -protocols 2>/dev/null | grep -q srt
USER 10001:10001

# Image par défaut (tous les services, Kubernetes compris) : dernière étape.
FROM media
