FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 mam \
    && useradd --system --uid 10001 --gid mam --no-create-home --home-dir /app mam
WORKDIR /app
COPY pyproject.toml requirements.lock ./
COPY mam ./mam
COPY alembic.ini ./
COPY migrations ./migrations
# Versions épinglées (requirements.lock) : une nouvelle version majeure d'une dépendance ne doit pas
# entrer sans test (cas de redis-py 8, qui a changé le timeout de lecture des workers).
RUN pip install --no-cache-dir -c requirements.lock .
# Dossier de travail des jobs FFmpeg (volume partagé worker ↔ conteneurs de jobs), propriété de l'utilisateur 10001.
# Dossier des enregistrements d'ingest (service ingest), même principe.
RUN mkdir -p /work /ingest && chown 10001:10001 /work /ingest
# Exécution sans privilèges : le code et les dépendances restent la propriété de root (lecture seule).
USER 10001:10001
EXPOSE 8000
# Commande par défaut : API. Les workers surchargent la commande.
CMD ["uvicorn", "mam.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
