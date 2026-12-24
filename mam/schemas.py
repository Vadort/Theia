"""Schémas de réponse de l'API."""
import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from mam.models import AssetStatus, DerivativeKind, DerivativeStatus


class ClipOut(BaseModel):
    """Média enfant d'un subclip : l'original reste celui du parent, seul le segment [tc_in, tc_out[ est lu."""
    id: uuid.UUID = Field(description="subclip")
    parent_id: uuid.UUID = Field(description="média d'origine")
    tc_in: float
    tc_out: float


class AssetOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str = Field(description="ID court de l'asset : 6 caractères A-Z et 0-9, unique, recherchable par `q`")
    title: str
    filename: str
    mime_type: str
    size_bytes: int
    status: AssetStatus
    duration_seconds: float | None
    folder_id: uuid.UUID | None
    created_at: datetime
    clip: ClipOut | None = Field(None, description="subclip : média d'origine et points du segment ; null : média ordinaire")
    archive: dict | None = Field(None, description="original archivé (brique « Archiver ») : kind remote (retiré de Theia, "
                                                  "proxy gardé, à restaurer) ou storage (sur un stockage SMB/NFS), target, path, at")
    restored_at: datetime | None = Field(None, description="original revenu de son archive à cette date (null après un nouvel "
                                                           "archivage ou une nouvelle version)")


class DerivativeOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: DerivativeKind
    status: DerivativeStatus
    progress: int | None = None
    attempts: int = 0
    profile: str | None = Field(None, description="format pivot : profil utilisé")
    uses_original: bool = Field(False, description="format pivot : l'original était déjà au format pivot")
    encoder: dict | None = Field(None, description="mode d'encodage : mode nvenc|cpu|none, label (« NVENC (NVIDIA) » ou "
                                                      "« mode actuel (sans NVIDIA) »), reason, fallback")
    decision: dict | None = Field(None, description="format pivot : décision avant traitement (outcome conform|convert, "
                                                       "summary, criteria [{key, label, expected, actual, ok}], copy)")
    format: str
    width: int | None
    height: int | None
    size_bytes: int | None
    error: str | None
    updated_at: datetime
    removed_at: datetime | None = Field(None, description="job retiré de la page Jobs (« Supprimer le job ») : un échec "
                                                           "retiré n'est plus proposé à la relance sur la fiche")


class SearchItemOut(AssetOut):
    thumbnail_ready: bool = Field(False, description="vignette disponible (GET /assets/{id}/thumbnail)")
    missing_since: datetime | None = Field(None, description="fichier source absent de son stockage au dernier scan "
                                                              "(haute résolution manquante)")


class MetadataItem(BaseModel):
    key: str
    value: str


class LocationOut(BaseModel):
    storage_id: uuid.UUID
    storage_name: str | None
    protocol: str | None
    path: str
    missing_since: datetime | None = Field(None, description="fichier absent du stockage au dernier scan")


class LiveProxyOut(BaseModel):
    recording_id: uuid.UUID
    status: str = Field(description="live (en cours de création) | complete | failed (segments publiés lisibles)")
    segments: int
    duration_seconds: float
    playlist: str = Field(description="liste HLS fMP4 (H.264/AAC)")


class AssetDetailOut(AssetOut):
    error: str | None
    file_version: int = Field(1, description="numéro de la version courante du fichier original (historique : /versions)")
    media_metadata: dict | None
    location: LocationOut | None = Field(None, description="emplacement physique (média indexé en place sur un stockage réseau)")
    custom_metadata: list[MetadataItem] = Field(default_factory=list, description="paires clé/valeur saisies par les utilisateurs")
    fields: dict = Field(default_factory=dict, description="métadonnées descriptives {clé: valeur} (schéma : GET /metadata-fields)")

    @field_validator("fields", mode="before")
    @classmethod
    def _no_fields(cls, v):
        return v or {}

    @field_validator("custom_metadata", mode="before")
    @classmethod
    def _none_is_empty(cls, v):
        return v or []
    updated_at: datetime
    derivatives: list[DerivativeOut]
    live_proxy: LiveProxyOut | None = Field(None, description="proxy provisoire de l'ingest en direct, tant que le proxy définitif n'est pas prêt")


class RetryOut(BaseModel):
    queued: list[str]


class SearchOut(BaseModel):
    items: list[SearchItemOut]
    total: int = Field(description="nombre total de résultats (plafonné à 10 000)")
    limit: int
    offset: int
    backend: str = Field(description="elasticsearch, ou postgres (repli)")
    degraded: bool = Field(description="true : Elasticsearch indisponible, résultats issus du repli SQL")
