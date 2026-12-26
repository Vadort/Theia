"""Configuration lue depuis les variables d'environnement (voir .env.example)."""
import os
from dataclasses import dataclass, field

from mam.object_quota import parse_size


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)



API_TOKEN_ABSOLUTE_MAX_DAYS = 365   # un token d'API n'est jamais valable plus d'un an, quel que soit API_TOKEN_MAX_DAYS

@dataclass(frozen=True)
class Settings:
    # Seconde base (réplique) : vide sans réplique (mam.db.failover_args).
    db_replica_host: str = field(default_factory=lambda: _env("DB_REPLICA_HOST", "").strip())
    database_url: str = field(default_factory=lambda: _env("DATABASE_URL", "postgresql+psycopg://mam:mam@localhost:5432/mam"))
    # Connexions PostgreSQL par processus (pool SQLAlchemy) : DB_POOL_SIZE gardées ouvertes + DB_MAX_OVERFLOW en pointe.
    # Total possible = processus × (taille + débordement) ≤ POSTGRES_MAX_CONNECTIONS (docs/configuration.md).
    db_pool_size: int = field(default_factory=lambda: int(_env("DB_POOL_SIZE", "5")))
    db_max_overflow: int = field(default_factory=lambda: int(_env("DB_MAX_OVERFLOW", "10")))
    # Attente maximale d'une connexion libre du pool (s) ; au-delà : 503 « service saturé » avec Retry-After.
    db_pool_timeout: float = field(default_factory=lambda: float(_env("DB_POOL_TIMEOUT", "10")))
    # Requêtes traitées en même temps par processus de l'API (contrôle d'admission, mam.api.admission) : 0 = taille
    # du pool (DB_POOL_SIZE + DB_MAX_OVERFLOW). Les suivantes attendent au plus API_QUEUE_TIMEOUT s, puis 503.
    api_max_concurrency: int = field(default_factory=lambda: int(_env("API_MAX_CONCURRENCY", "0")))
    api_queue_timeout: float = field(default_factory=lambda: float(_env("API_QUEUE_TIMEOUT", "10")))

    @property
    def api_concurrency(self) -> int:
        return self.api_max_concurrency or (self.db_pool_size + self.db_max_overflow)
    redis_url: str = field(default_factory=lambda: _env("REDIS_URL", "redis://localhost:6379/0"))
    s3_endpoint_url: str = field(default_factory=lambda: _env("S3_ENDPOINT_URL", "http://localhost:9000"))
    s3_access_key: str = field(default_factory=lambda: _env("S3_ACCESS_KEY"))
    s3_secret_key: str = field(default_factory=lambda: _env("S3_SECRET_KEY"))
    s3_bucket: str = field(default_factory=lambda: _env("S3_BUCKET", "media"))
    s3_region: str = field(default_factory=lambda: _env("S3_REGION", "us-east-1"))
    max_upload_bytes: int = field(default_factory=lambda: int(_env("MAX_UPLOAD_BYTES", str(500 * 1024 * 1024))))
    # Espace maximal des médias dans le stockage objet (MinIO), ex. 500g ou 2t ; 0 : sans limite (mam.object_quota).
    minio_max_bytes: int = field(default_factory=lambda: parse_size(_env("MINIO_MAX_SIZE", "0")))
    task_max_retries: int = field(default_factory=lambda: int(_env("TASK_MAX_RETRIES", "3")))
    task_visibility_timeout: int = field(default_factory=lambda: min(180, int(_env("TASK_VISIBILITY_TIMEOUT", "180"))))   # signe de vie toutes les 20 s : attendre plus ne sert à rien
    task_dedup_ttl: int = field(default_factory=lambda: int(_env("TASK_DEDUP_TTL", "86400")))
    ffprobe_timeout_seconds: int = field(default_factory=lambda: int(_env("FFPROBE_TIMEOUT_SECONDS", "60")))
    # Worker FFmpeg (dérivés)
    ffmpeg_concurrency: int = field(default_factory=lambda: int(_env("FFMPEG_CONCURRENCY", "1")))
    # Limite GLOBALE des traitements FFmpeg simultanés (tous workers et réplicas, Redis) : 24 au plus par serveur.
    ffmpeg_max_jobs: int = field(default_factory=lambda: int(_env("FFMPEG_MAX_CONTAINERS", "8")))
    ffmpeg_nodes: int = field(default_factory=lambda: max(1, int(_env("FFMPEG_NODES", "1") or 1)))   # serveurs FFmpeg du cluster (scripts/swarm.sh)
    # Places FFmpeg au plus pour les proxys en direct (0 : limite − 1, jamais toutes les places)
    ffmpeg_live_max: int = field(default_factory=lambda: int(_env("FFMPEG_LIVE_MAX", "0") or 0))
    # Swarm à plusieurs nœuds FFmpeg : nom du nœud (« {{.Node.Hostname}} », limite de conteneurs par nœud ; vide : un
    # seul nœud FFmpeg) et service des proxys en direct (seulement sur le nœud de l'ingest, où l'enregistrement existe).
    mam_node: str = field(default_factory=lambda: _env("MAM_NODE").strip())
    # Sauvegardes locales de la base (DB_PGSQL/BACKUP) faites par le transcoder (Compose) ; Swarm : 0, par le service db-backup (nœud data).
    db_backup_local: bool = field(default_factory=lambda: _env("DB_BACKUP_LOCAL", "1").strip() not in ("0", "false", "no"))
    transcoder_live: bool = field(default_factory=lambda: _env("TRANSCODER_LIVE", "1").strip() not in ("0", "false", "no"))
    ffmpeg_threads: int = field(default_factory=lambda: int(_env("FFMPEG_THREADS", "2")))
    ffmpeg_timeout_seconds: int = field(default_factory=lambda: int(_env("FFMPEG_TIMEOUT_SECONDS", "600")))
    # local : FFmpeg dans le processus du worker ; docker : un conteneur dédié par job (service ffmpeg-launcher)
    ffmpeg_runner: str = field(default_factory=lambda: _env("FFMPEG_RUNNER", "local"))
    launcher_url: str = field(default_factory=lambda: _env("LAUNCHER_URL", "http://ffmpeg-launcher:8090"))
    launcher_token: str = field(default_factory=lambda: _env("LAUNCHER_TOKEN"))
    ffmpeg_work_root: str = field(default_factory=lambda: _env("FFMPEG_WORK_ROOT", "/work"))
    # Format pivot (dérivé lourd) : durée, taille maximale, espace disque à préserver
    # Jobs longs (proxy, format pivot) : jamais de durée fixe courte. Arrêt si FFmpeg ne progresse plus pendant
    # FFMPEG_IDLE_TIMEOUT_SECONDS, plafond de sécurité FFMPEG_MAX_JOB_SECONDS (24 h par défaut).
    # FFMPEG_TIMEOUT_SECONDS ne concerne plus que les jobs courts (vignettes).
    ffmpeg_idle_timeout_seconds: int = field(default_factory=lambda: int(_env("FFMPEG_IDLE_TIMEOUT_SECONDS", "300")))
    ffmpeg_max_job_seconds: int = field(default_factory=lambda: int(_env("FFMPEG_MAX_JOB_SECONDS", "86400")))
    # Encodage NVIDIA des proxys : auto (si NVENC fonctionne réellement) ou off ; vérification mise en cache (s).
    # Documentation de l'API : /docs (Swagger UI) et /openapi.json ; false pour les retirer (404).
    api_docs_enabled: bool = field(default_factory=lambda: _env("API_DOCS_ENABLED", "true").lower() in ("1", "true", "yes"))
    # Outils tiers listés dans Paramètres → Outils. Grafana : adresse publique (GRAFANA_PUBLIC_URL, ex. https://grafana.
    # exemple.fr ; ignorée si localhost) ou port publié sur l'hôte de l'interface (GRAFANA_PORT). Posées par les fichiers
    # de supervision (Compose docker-compose.monitoring.yml, Swarm stack.<env>.observability.yml) : absentes sans Grafana.
    grafana_public_url: str = field(default_factory=lambda: _env("GRAFANA_PUBLIC_URL").strip())
    grafana_port: str = field(default_factory=lambda: _env("GRAFANA_PORT").strip())
    # Production (Traefik) : tableau de bord de Traefik (TRAEFIK_PUBLIC_URL) ; accès par adresse IP : ports de Grafana et
    # du tableau de bord sur l'adresse de l'interface (GRAFANA_IP_PORT, TRAEFIK_IP_PORT ; deploy/swarm/stack.prod*.yml).
    traefik_public_url: str = field(default_factory=lambda: _env("TRAEFIK_PUBLIC_URL").strip())
    # Règle de routage de Theia dans Traefik (production ; vide : HTTP direct) : Paramètres → Connexions → HTTPS.
    https_router_rule: str = field(default_factory=lambda: _env("HTTPS_ROUTER_RULE").strip())
    # Adresse publique de Theia (https://theia.exemple.org) : adresses de rappel des workflows ({hook.<nom>}).
    public_url: str = field(default_factory=lambda: (_env("MAM_PUBLIC_URL").strip() or "http://localhost:8000").rstrip("/"))
    grafana_ip_port: str = field(default_factory=lambda: _env("GRAFANA_IP_PORT").strip())
    traefik_ip_port: str = field(default_factory=lambda: _env("TRAEFIK_IP_PORT").strip())
    ffmpeg_nvenc: str = field(default_factory=lambda: _env("FFMPEG_NVENC", "auto").strip().lower())
    ffmpeg_nvenc_check_seconds: int = field(default_factory=lambda: int(_env("FFMPEG_NVENC_CHECK_SECONDS", "300")))
    # Analyse EBU R 103 du contrôle PAD sur GPU NVIDIA (OpenCL) : auto (si l'essai réel réussit) ou off ; vérification
    # mise en cache (s). Le réglage « Analyse EBU R 103 » des Paramètres peut aussi imposer le CPU.
    ffmpeg_opencl: str = field(default_factory=lambda: _env("FFMPEG_OPENCL", "auto").strip().lower())
    ffmpeg_opencl_check_seconds: int = field(default_factory=lambda: int(_env("FFMPEG_OPENCL_CHECK_SECONDS", "300")))
    # Transcription Whisper sur GPU NVIDIA (CUDA, conteneurs dédiés) : auto (si l'essai réel réussit) ou off.
    ffmpeg_whisper_gpu: str = field(default_factory=lambda: _env("FFMPEG_WHISPER_GPU", "auto").strip().lower())
    ffmpeg_whisper_gpu_check_seconds: int = field(default_factory=lambda: int(_env("FFMPEG_WHISPER_GPU_CHECK_SECONDS", "300")))
    pivot_max_bytes: int = field(default_factory=lambda: int(_env("PIVOT_MAX_BYTES", str(20 * 1024 ** 3))))
    pivot_min_free_bytes: int = field(default_factory=lambda: int(_env("PIVOT_MIN_FREE_BYTES", str(5 * 1024 ** 3))))
    # Taille maximale d'une vignette (garde-fou). Les proxys n'ont pas de taille fixe : leur seule limite est l'espace
    # disque du dossier de travail, moins PROXY_MIN_FREE_BYTES gardés libres (le disque n'est jamais rempli).
    max_derivative_bytes: int = field(default_factory=lambda: int(_env("MAX_DERIVATIVE_BYTES", str(200 * 1024 * 1024))))
    proxy_min_free_bytes: int = field(default_factory=lambda: int(_env("PROXY_MIN_FREE_BYTES", str(1024 ** 3))))
    # Envois « Send to » simultanés par réplica du transcoder (copies vers les stockages de playout, sans FFmpeg).
    send_concurrency: int = field(default_factory=lambda: int(_env("SEND_CONCURRENCY", "2")))
    # Contrôle PAD des niveaux vidéo (EBU R 103) : images analysées par seconde, valeur par défaut du réglage des
    # Paramètres (0 = toutes ; sinon seules les images clés sont décodées). Sonie toujours mesurée sur tout le programme.
    pad_qc_fps: float = field(default_factory=lambda: float(_env("PAD_QC_FPS", "1")))
    # Dossier des outils bmx (raw2bmx, mxf2raw) en exécution locale ; vide : cherchés dans le PATH.
    bmx_bin_dir: str = field(default_factory=lambda: _env("BMX_BIN_DIR"))
    thumbnail_width: int = field(default_factory=lambda: int(_env("THUMBNAIL_WIDTH", "320")))
    # Proxys en définition standard (SD, 576 lignes comme la SD européenne ; largeur selon les proportions, pixels
    # carrés : 1024×576 pour du 16:9) ; jamais agrandis. Le proxy en direct utilise la même hauteur (réutilisable).
    proxy_max_height: int = field(default_factory=lambda: int(_env("PROXY_MAX_HEIGHT", "576")))
    proxy_video_codec: str = field(default_factory=lambda: _env("PROXY_VIDEO_CODEC", "libx264"))
    proxy_crf: int = field(default_factory=lambda: int(_env("PROXY_CRF", "28")))
    proxy_preset: str = field(default_factory=lambda: _env("PROXY_PRESET", "ultrafast"))
    proxy_audio_bitrate: str = field(default_factory=lambda: _env("PROXY_AUDIO_BITRATE", "128k"))
    # Rattrapage depuis PostgreSQL (tâches perdues dans Redis)
    reconcile_interval_seconds: int = field(default_factory=lambda: min(60, int(_env("RECONCILE_INTERVAL_SECONDS", "60"))))
    # Envois Send to et scans de stockage terminés supprimés au-delà de ce délai (0 : jamais) ; voir mam.retention.
    jobs_retention_days: int = field(default_factory=lambda: max(0, int(_env("JOBS_RETENTION_DAYS", "30"))))
    # Moteur de workflows (service workflow) : étapes exécutées en parallèle au plus, attente entre deux lectures de
    # la file d'étapes quand elle est vide, tentatives d'une étape en échec transitoire.
    workflow_concurrency: int = field(default_factory=lambda: max(1, int(_env("WORKFLOW_CONCURRENCY", "4"))))
    workflow_poll_seconds: float = field(default_factory=lambda: float(_env("WORKFLOW_POLL_SECONDS", "1")))
    workflow_max_attempts: int = field(default_factory=lambda: max(1, int(_env("WORKFLOW_MAX_ATTEMPTS", "3"))))
    # Déclencheur « Recherche enregistrée » : intervalle entre deux évaluations des recherches (secondes).
    workflow_search_seconds: float = field(default_factory=lambda: max(5.0, float(_env("WORKFLOW_SEARCH_SECONDS", "30"))))
    # Travaux média des workflows (transcodage, QC, copies, dépôt), exécutés par le service transcoder : fils dédiés
    # par réplica (chaque job FFmpeg prend une place de la limite globale) ; fichiers de travail gardés N jours.
    # Sources des travaux média gardées sur le nœud entre deux briques (Gio) ; 0 : relues à chaque brique.
    workflow_source_cache_gb: int = field(default_factory=lambda: max(0, int(_env("WORKFLOW_SOURCE_CACHE_GB", "50"))))
    # Encodages qui se suivent et analyses d'un même fichier faits en un seul passage (mam.workflows.grouping).
    workflow_grouping: bool = field(default_factory=lambda: _env("WORKFLOW_GROUPING", "1").strip() not in ("0", "false", "no"))
    # Vide ou « auto » : autant que de places FFmpeg sur le processeur.
    workflow_media_concurrency: int | None = field(default_factory=lambda: None if _env("WORKFLOW_MEDIA_CONCURRENCY").strip().lower() in ("", "auto") else max(0, int(_env("WORKFLOW_MEDIA_CONCURRENCY"))))
    # Fichiers produits par les workflows : même rétention que les jobs (JOBS_RETENTION_DAYS), sauf WORKFLOW_FILES_DAYS.
    workflow_files_days: int = field(default_factory=lambda: max(0, int(_env("WORKFLOW_FILES_DAYS").strip()
                                                                        or _env("JOBS_RETENTION_DAYS", "30"))))
    # Journal d'audit (page Activité) : lignes supprimées au-delà de ce délai (0 : jamais) ; même durée dans Loki.
    audit_retention_days: int = field(default_factory=lambda: max(0, int(_env("AUDIT_RETENTION_DAYS", "90"))))
    reconcile_stale_seconds: int = field(default_factory=lambda: min(180, int(_env("RECONCILE_STALE_SECONDS", "180"))))   # sans doublon possible (file) : inutile d'attendre plus
    # Elasticsearch (index de recherche) et synchronisation
    es_url: str = field(default_factory=lambda: _env("ES_URL", "http://localhost:9200"))
    es_username: str = field(default_factory=lambda: _env("ES_USERNAME"))
    es_password: str = field(default_factory=lambda: _env("ES_PASSWORD"))
    es_index_alias: str = field(default_factory=lambda: _env("ES_INDEX_ALIAS", "mam-assets"))
    es_timeout_seconds: float = field(default_factory=lambda: float(_env("ES_TIMEOUT_SECONDS", "5")))
    es_shards: int = field(default_factory=lambda: int(_env("ES_SHARDS", "1")))
    es_replicas: int = field(default_factory=lambda: int(_env("ES_REPLICAS", "0")))
    search_backend: str = field(default_factory=lambda: _env("SEARCH_BACKEND", "elasticsearch"))
    es_search_timeout_ms: int = field(default_factory=lambda: int(_env("ES_SEARCH_TIMEOUT_MS", "2000")))
    search_es_retry_after_seconds: float = field(
        default_factory=lambda: float(_env("SEARCH_ES_RETRY_AFTER_SECONDS", "30")))
    sync_batch_size: int = field(default_factory=lambda: int(_env("SYNC_BATCH_SIZE", "200")))
    sync_poll_interval_seconds: float = field(default_factory=lambda: float(_env("SYNC_POLL_INTERVAL_SECONDS", "2")))
    # Authentification
    session_ttl_seconds: int = field(default_factory=lambda: int(_env("SESSION_TTL_SECONDS", "43200")))
    session_idle_seconds: int = field(default_factory=lambda: int(_env("SESSION_IDLE_SECONDS", "3600")))
    password_min_length: int = field(default_factory=lambda: int(_env("PASSWORD_MIN_LENGTH", "12")))
    login_max_failures_account: int = field(default_factory=lambda: int(_env("LOGIN_MAX_FAILURES_ACCOUNT", "5")))
    login_max_failures_ip: int = field(default_factory=lambda: int(_env("LOGIN_MAX_FAILURES_IP", "20")))
    # Validité maximale d'un token d'API : 365 jours (1 an) par défaut et au plus, réglable à la baisse.
    api_token_max_days: int = field(default_factory=lambda: max(1, min(API_TOKEN_ABSOLUTE_MAX_DAYS,
                                                                      int(_env("API_TOKEN_MAX_DAYS", "365")))))
    api_token_max_per_user: int = field(default_factory=lambda: int(_env("API_TOKEN_MAX_PER_USER", "20")))
    login_window_seconds: int = field(default_factory=lambda: int(_env("LOGIN_WINDOW_SECONDS", "900")))
    # Accès aux médias depuis le navigateur (<video>, <img>) : jeton court lié à la session
    media_token_ttl_seconds: int = field(default_factory=lambda: int(_env("MEDIA_TOKEN_TTL_SECONDS", "3600")))
    # Stockages réseau SMB/NFS : dossier des montages (partagé avec storage-mounter), service de montage
    storage_mount_root: str = field(default_factory=lambda: _env("STORAGE_MOUNT_ROOT", "/storages"))
    mounter_url: str = field(default_factory=lambda: _env("MOUNTER_URL", "http://storage-mounter:8091"))
    mounter_token: str = field(default_factory=lambda: _env("MOUNTER_TOKEN"))
    mounter_credentials_dir: str = field(default_factory=lambda: _env("MOUNTER_CREDENTIALS_DIR", "/var/lib/mam-mounter/credentials"))
    # Swarm à plusieurs nœuds : un service de montage par nœud. Le principal (MOUNTER_PRIMARY=1, défaut ; nœud de l'API)
    # reçoit les identifiants SMB de l'API ; les autres (MOUNTER_PRIMARY=0) les obtiennent de lui (MOUNTER_PEER_URL),
    # chiffrés avec MOUNTER_PEER_TOKEN (secret propre aux services de montage, inconnu de l'API).
    mounter_node: str = field(default_factory=lambda: _env("MOUNTER_NODE"))
    mounter_role: str = field(default_factory=lambda: _env("MOUNTER_ROLE", "all"))
    mounter_primary: bool = field(default_factory=lambda: _env("MOUNTER_PRIMARY", "1").lower() not in ("0", "false", "no"))
    mounter_peer_url: str = field(default_factory=lambda: _env("MOUNTER_PEER_URL", "http://storage-mounter:8091"))
    mounter_peer_token: str = field(default_factory=lambda: _env("MOUNTER_PEER_TOKEN"))
    storage_poll_seconds: float = field(default_factory=lambda: float(_env("STORAGE_POLL_SECONDS", "10")))
    storage_max_storages: int = field(default_factory=lambda: int(_env("STORAGE_MAX_STORAGES", "20")))
    # Indexation : extensions retenues, fichier « stable » (non modifié depuis N s), limite par scan
    storage_media_extensions: str = field(default_factory=lambda: _env(
        "STORAGE_MEDIA_EXTENSIONS", "mxf,mov,mp4,m4v,mkv,avi,ts,m2ts,mts,mpg,mpeg,webm,wmv,dv,mp3,wav,aac,m4a,flac,jpg,jpeg,png,tif,tiff"))
    storage_stable_seconds: int = field(default_factory=lambda: int(_env("STORAGE_STABLE_SECONDS", "60")))
    storage_scan_max_files: int = field(default_factory=lambda: int(_env("STORAGE_SCAN_MAX_FILES", "100000")))
    # Dossiers lus en parallèle pendant un scan (masque la latence SMB/NFS d'un dossier à l'autre)
    storage_scan_workers: int = field(default_factory=lambda: int(_env("STORAGE_SCAN_WORKERS", "8")))
    # Ingest (service d'enregistrement) : plage de ports ouverte (UDP pour SRT), limites et espace disque
    ingest_port_min: int = field(default_factory=lambda: int(_env("INGEST_PORT_MIN", "9000")))
    ingest_port_max: int = field(default_factory=lambda: int(_env("INGEST_PORT_MAX", "9003")))
    ingest_rtmp_port_min: int = field(default_factory=lambda: int(_env("INGEST_RTMP_PORT_MIN", "1935")))
    ingest_rtmp_port_max: int = field(default_factory=lambda: int(_env("INGEST_RTMP_PORT_MAX", "1938")))
    # RTMPS : certificat (chaîne complète) et clé, PEM. Swarm en HTTPS : ceux de Traefik, donnés en secrets.
    ingest_tls_cert: str = field(default_factory=lambda: _env("INGEST_TLS_CERT") or "/run/secrets/tls_cert")
    ingest_tls_key: str = field(default_factory=lambda: _env("INGEST_TLS_KEY") or "/run/secrets/tls_key")
    ingest_work_root: str = field(default_factory=lambda: _env("INGEST_WORK_ROOT", "/ingest"))
    ingest_max_duration_seconds: int = field(default_factory=lambda: int(_env("INGEST_MAX_DURATION_SECONDS", str(12 * 3600))))
    # Proxy en cours de création pour les ingests en direct (HLS fMP4 H.264) ; fin du job après
    # LIVE_PROXY_IDLE_SECONDS sans nouvelle donnée dans l'enregistrement.
    live_proxy_enabled: bool = field(default_factory=lambda: _env("LIVE_PROXY_ENABLED", "true").lower() in ("1", "true", "yes"))
    live_proxy_idle_seconds: int = field(default_factory=lambda: int(_env("LIVE_PROXY_IDLE_SECONDS", "20")))
    # Taille maximale d'un enregistrement : 0 = aucune limite (défaut). Le disque reste protégé par
    # INGEST_MIN_FREE_BYTES : l'enregistrement s'arrête proprement, la partie reçue est conservée.
    ingest_max_bytes: int = field(default_factory=lambda: int(_env("INGEST_MAX_BYTES", "0")))
    ingest_min_free_bytes: int = field(default_factory=lambda: int(_env("INGEST_MIN_FREE_BYTES", str(2 * 1024 ** 3))))
    ingest_poll_seconds: float = field(default_factory=lambda: float(_env("INGEST_POLL_SECONDS", "3")))
    # Adresse donnée aux émetteurs dans l'interface (IP ou nom du serveur) ; vide : détection automatique
    # (IP de INGEST_BIND si précise, sinon hôte de la page) — voir mam/ingest/announce.py
    ingest_public_host: str = field(default_factory=lambda: _env("INGEST_PUBLIC_HOST"))
    ingest_bind: str = field(default_factory=lambda: _env("INGEST_BIND"))
    # MXL (Media eXchange Layer, mémoire partagée sur le même hôte) : domaines autorisés (chemins absolus séparés par
    # des virgules, montés dans l'api en lecture et dans l'ingest) ; vide = MXL désactivé. Voir mam/ingest/mxl.py.
    mxl_domains: list = field(default_factory=lambda: [d.strip().rstrip("/") or "/" for d in _env("MXL_DOMAINS").split(",") if d.strip()])
    # Domaines lus dans le catalogue publié par le service d'ingest (Redis) au lieu du disque : api sur un autre nœud
    # que l'ingest MXL (Swarm, deploy/swarm/stack.mxl.yml). MXL_DOMAINS garde alors le chemin vu par l'ingest (/mxl).
    mxl_catalog: bool = field(default_factory=lambda: _env("MXL_CATALOG").lower() in ("1", "true", "yes"))
    mxl_gst_launch: str = field(default_factory=lambda: _env("MXL_GST_LAUNCH", "gst-launch-1.0"))
    mxl_gst_inspect: str = field(default_factory=lambda: _env("MXL_GST_INSPECT", "gst-inspect-1.0"))
    # Encodage à la réception (le flux MXL est non compressé) : H.264 x264 à qualité constante, AAC.
    mxl_x264_preset: str = field(default_factory=lambda: _env("MXL_X264_PRESET", "veryfast"))
    mxl_x264_quantizer: int = field(default_factory=lambda: int(_env("MXL_X264_QUANTIZER", "20")))
    # Flux qui ne produit plus rien pendant ce délai (écrivain arrêté) : fin de l'enregistrement.
    mxl_stall_seconds: int = field(default_factory=lambda: int(_env("MXL_STALL_SECONDS", "15")))
    # Clé de chiffrement des secrets saisis dans l'interface (mot de passe du compte de service AD/LDAP) :
    # mam.secretbox. Jamais en base ; générée par scripts/install.sh, secret Swarm mam_secret_key.
    secret_key: str = field(default_factory=lambda: _env("MAM_SECRET_KEY"))
    # Synchronisation AD/LDAP (worker indexer) : vérification des demandes et de l'échéance, délais réseau.
    ldap_poll_seconds: int = field(default_factory=lambda: int(_env("LDAP_POLL_SECONDS", "30")))
    ldap_timeout_seconds: int = field(default_factory=lambda: int(_env("LDAP_TIMEOUT_SECONDS", "10")))


def get_settings() -> Settings:
    return Settings()
