"""Index Elasticsearch des assets.

- PostgreSQL est la source de vérité ; l'index est reconstructible (étape 19).
- Accès par alias (`ES_INDEX_ALIAS`) pointant vers `<alias>-v<MAPPING_VERSION>` : un changement de
  structure crée un nouvel index puis bascule l'alias, sans interruption.
- Version externe = `assets.version` (`external_gte`) : un document plus ancien ne peut jamais
  écraser un plus récent ; réindexer la même version est sans effet.
- Le contenu binaire des fichiers n'est jamais indexé.
"""
import logging
import time
from functools import lru_cache

from elasticsearch import Elasticsearch

from mam.config import get_settings
from mam.metadata_fields import BUILTIN, ES_KEYWORD_FIELDS, FieldDef, es_fields
from mam.models import Asset, Folder, MetadataField

log = logging.getLogger("mam.search.index")

# 2 : recherche par début de mot (sous-champs *.prefix, *.sort) ; découpage Unicode des noms de fichiers.
# 3 : métadonnées descriptives (champs TV standards, champs ajoutés dans meta_text / meta_kv).
# 4 : ID court de l'asset (code), recherché en égalité exacte casse indifférente.
# 5 : texte des transcriptions (transcript).
MAPPING_VERSION = 5

# Analyse adaptée au français : élisions (l', d'…), minuscules, accents, mots vides, racinisation légère.
SETTINGS = {
    "analysis": {
        "filter": {
            "fr_elision": {"type": "elision", "articles_case": True,
                           "articles": ["l", "m", "t", "qu", "n", "s", "j", "d", "c", "jusqu", "quoiqu",
                                        "lorsqu", "puisqu"]},
            "fr_stop": {"type": "stop", "stopwords": "_french_"},
            "fr_stemmer": {"type": "stemmer", "language": "light_french"},
            # Début de chaque mot (1 à 30 caractères) : « reu » trouve « réunion ».
            "prefix_edge": {"type": "edge_ngram", "min_gram": 1, "max_gram": 30},
        },
        "analyzer": {
            "fr_text": {"tokenizer": "standard",
                        "filter": ["fr_elision", "lowercase", "asciifolding", "fr_stop", "fr_stemmer"]},
            # Noms de fichiers : découpe sur . _ - et la ponctuation, sans racinisation.
            "filename": {"tokenizer": "filename_tokenizer", "filter": ["lowercase", "asciifolding"]},
            # Recherche par début de mot (titre et nom de fichier). Même découpage et mêmes filtres à
            # l'indexation et à la recherche, sauf les n-grammes (indexation seulement) : chaque mot saisi
            # doit être le début d'un mot du nom ; casse et accents indifférents ; espaces et ponctuation
            # (' . _ - — …) = séparateurs.
            "name_prefix": {"tokenizer": "filename_tokenizer", "filter": ["lowercase", "asciifolding", "prefix_edge"]},
            "name_prefix_search": {"tokenizer": "filename_tokenizer", "filter": ["lowercase", "asciifolding"]},
        },
        # UNICODE_CHARACTER_CLASS : sans ce drapeau, \W de Java traite les lettres accentuées comme des
        # séparateurs (« réunion » donnait « r » + « union »).
        "tokenizer": {"filename_tokenizer": {"type": "pattern", "pattern": "[\\W_]+", "flags": "UNICODE_CHARACTER_CLASS"}},
        "normalizer": {"lower_ascii": {"type": "custom", "filter": ["lowercase", "asciifolding"]}},
    }
}

MAPPINGS = {
    "dynamic": "strict",  # tout champ non déclaré est refusé
    "properties": {
        "id": {"type": "keyword"},
        "code": {"type": "keyword", "normalizer": "lower_ascii"},   # ID court : « ab12cd » trouve « AB12CD »
        "title": {"type": "text", "analyzer": "fr_text",
                  "fields": {"sort": {"type": "keyword", "normalizer": "lower_ascii", "ignore_above": 256},
                             "prefix": {"type": "text", "analyzer": "name_prefix", "search_analyzer": "name_prefix_search"}}},
        "filename": {"type": "text", "analyzer": "filename",
                     "fields": {"keyword": {"type": "keyword", "ignore_above": 256},
                                "sort": {"type": "keyword", "normalizer": "lower_ascii", "ignore_above": 256},
                                "prefix": {"type": "text", "analyzer": "name_prefix", "search_analyzer": "name_prefix_search"}}},
        "mime_type": {"type": "keyword"},
        "media_type": {"type": "keyword"},     # famille déclarée : video, audio, image… ; « subclip » en plus pour un subclip
        "detected_kind": {"type": "keyword"},  # type détecté par ffprobe
        "status": {"type": "keyword"},
        "size_bytes": {"type": "long"},
        "duration_seconds": {"type": "float"},
        "width": {"type": "integer"},
        "height": {"type": "integer"},
        "folder_id": {"type": "keyword"},
        "folder_path": {"type": "keyword"},    # dossier et ancêtres : filtrage par droits
        "derivatives_ready": {"type": "keyword"},
        "created_at": {"type": "date"},
        "updated_at": {"type": "date"},
        "version": {"type": "long"},
        # Métadonnées descriptives (mam.metadata_fields) : champs TV standards…
        "description": {"type": "text", "analyzer": "fr_text"},
        "tags": {"type": "keyword", "normalizer": "lower_ascii", "ignore_above": 256,
                 "fields": {"text": {"type": "text", "analyzer": "fr_text"}}},
        **{k: {"type": "text", "analyzer": "fr_text",
               "fields": {"keyword": {"type": "keyword", "normalizer": "lower_ascii", "ignore_above": 256}}}
           for k in ES_KEYWORD_FIELDS},
        "rights": {"type": "text", "analyzer": "fr_text"},
        "transcript": {"type": "text", "analyzer": "fr_text"},
        "shot_date": {"type": "date", "format": "strict_date"},
        # … et champs ajoutés par les administrateurs, sans champ Elasticsearch dédié (mapping strict).
        "meta_text": {"type": "text", "analyzer": "fr_text"},
        "meta_kv": {"type": "keyword", "normalizer": "lower_ascii", "ignore_above": 256},
    },
}


def field_definitions(db) -> list[FieldDef]:
    from sqlalchemy import select
    return [FieldDef(f.key, f.label, f.type, tuple(f.choices or ()), f.required, f.active)
            for f in db.scalars(select(MetadataField))]


def transcript_text(asset: Asset) -> str | None:
    """Texte de la transcription minutée (fiche du média), ou None."""
    from sqlalchemy import select
    from sqlalchemy.orm import object_session

    from mam.models import AssetTranscript
    db = object_session(asset)
    return db.scalar(select(AssetTranscript.text).where(AssetTranscript.asset_id == asset.id)) if db is not None else None


def media_types(asset: Asset) -> str | list[str]:
    """Valeurs du filtre `type` : la famille du fichier, et « subclip » pour un subclip (qui reste aussi une vidéo)."""
    family = asset.mime_type.split("/", 1)[0]
    return [family, "subclip"] if asset.subclip_id else family


def build_document(asset: Asset, folder: Folder | None, defs: list[FieldDef] | None = None) -> dict:
    """Document indexé pour un asset (métadonnées seulement). `defs` : schéma des champs descriptifs, relu dans la
    session de l'asset si absent (champs standards par défaut sans session)."""
    if defs is None:
        from sqlalchemy.orm import object_session
        db = object_session(asset)
        defs = field_definitions(db) if db is not None else [FieldDef(k, label, t) for k, label, t, _ in BUILTIN]
    meta = asset.media_metadata or {}
    video = next((s for s in meta.get("streams", []) if s.get("codec_type") == "video"), {})
    return {
        "id": str(asset.id),
        "code": asset.code,
        "title": asset.title,
        "filename": asset.filename,
        "mime_type": asset.mime_type,
        "media_type": media_types(asset),
        "detected_kind": meta.get("detected_kind"),
        "status": asset.status.value,
        "size_bytes": asset.size_bytes,
        "duration_seconds": asset.duration_seconds,
        "width": video.get("width"),
        "height": video.get("height"),
        "folder_id": str(asset.folder_id) if asset.folder_id else None,
        "folder_path": [str(f) for f in folder.chain()] if folder else [],
        "derivatives_ready": sorted(d.kind.value for d in asset.derivatives if d.status.value == "ready"),
        "created_at": asset.created_at.isoformat() if asset.created_at else None,
        "updated_at": asset.updated_at.isoformat() if asset.updated_at else None,
        "version": asset.version,
        "transcript": transcript_text(asset),
        **es_fields(asset.fields, defs),
    }


class SearchIndex:
    def __init__(self, client: Elasticsearch, alias: str, shards: int = 1, replicas: int = 0):
        self.client = client
        self.alias = alias
        self.shards, self.replicas = shards, replicas
        self._down_until = 0.0  # coupe-circuit de la recherche (par processus)

    # --- Coupe-circuit : après une panne, on ne réessaie qu'après un délai -------------------------
    def available(self) -> bool:
        return time.monotonic() >= self._down_until

    def mark_down(self, seconds: float) -> None:
        self._down_until = time.monotonic() + seconds

    def search(self, body: dict, timeout_ms: int) -> tuple[list[str], int]:
        """Identifiants (dans l'ordre) et total, sans les sources : l'API relit PostgreSQL."""
        response = self.client.options(request_timeout=timeout_ms / 1000 + 1).search(
            index=self.alias, timeout=f"{timeout_ms}ms", source=False, **body)
        if response.get("timed_out"):
            raise TimeoutError("recherche Elasticsearch hors délai")
        hits = response["hits"]
        return [h["_id"] for h in hits["hits"]], hits["total"]["value"]

    @property
    def index_name(self) -> str:
        return f"{self.alias}-v{MAPPING_VERSION}"

    def ensure(self) -> None:
        """Crée l'index et l'alias s'ils n'existent pas (idempotent)."""
        if self.client.indices.exists_alias(name=self.alias):
            outdated = [n for n in self.client.indices.get_alias(name=self.alias)
                        if not n.startswith(f"{self.alias}-v{MAPPING_VERSION}")]
            if outdated:
                # Champs ajoutés depuis (ex. « code » en v4) : déclarés sur l'ancien index pour que les mises à jour
                # ne soient pas refusées par le mapping strict avant la reconstruction. Refusé (400) si un champ
                # existant a changé : seule la reconstruction corrige alors.
                self.client.options(ignore_status=400).indices.put_mapping(
                    index=self.alias, properties=MAPPINGS["properties"])
                log.warning("index de recherche d'une version antérieure : la recherche fonctionne avec l'ancien comportement",
                            extra={"action": "lancer « python -m mam.cli reindex »", "event": "search_index_outdated", "indices": outdated, "mapping_version": MAPPING_VERSION})
            return
        settings = {**SETTINGS, "number_of_shards": self.shards, "number_of_replicas": self.replicas}
        # 400 « resource_already_exists » ignoré : un autre réplica l'a créé en même temps.
        self.client.options(ignore_status=400).indices.create(
            index=self.index_name, settings=settings, mappings=MAPPINGS, aliases={self.alias: {}})

    def upsert(self, document: dict) -> None:
        # 409 : une version plus récente est déjà indexée ; rien à faire.
        self.client.options(ignore_status=409).index(
            index=self.alias, id=document["id"], document=document,
            version=document["version"], version_type="external_gte")

    def delete(self, asset_id: str) -> None:
        self.client.options(ignore_status=404).delete(index=self.alias, id=asset_id)

    def ping(self) -> bool:
        return bool(self.client.ping())

    # --- Reconstruction (mam/search/reindex.py) ---------------------------------------------------
    def create_physical(self, name: str) -> None:
        """Index réel sans alias (reconstruction) : rendu visible seulement par swap_alias()."""
        settings = {**SETTINGS, "number_of_shards": self.shards, "number_of_replicas": self.replicas}
        self.client.indices.create(index=name, settings=settings, mappings=MAPPINGS)

    def alias_targets(self) -> list[str]:
        if not self.client.indices.exists_alias(name=self.alias):
            return []
        return sorted(self.client.indices.get_alias(name=self.alias).keys())

    def swap_alias(self, old: list[str], new: str) -> None:
        """Bascule atomique : les recherches passent d'un index à l'autre sans interruption."""
        actions = [{"remove": {"index": o, "alias": self.alias}} for o in old]
        self.client.indices.update_aliases(actions=actions + [{"add": {"index": new, "alias": self.alias}}])

    def delete_index(self, name: str) -> None:
        self.client.options(ignore_status=404).indices.delete(index=name)

    def refresh(self, target: str | None = None) -> None:
        self.client.indices.refresh(index=target or self.alias)

    def bulk(self, target: str, upserts: list[dict], deletes: list[str] = ()) -> list[str]:
        """Écritures groupées (versions externes). Renvoie les erreurs autres que « version plus
        récente déjà présente » (409) et « document absent » (404 sur suppression)."""
        ops: list[dict] = []
        for doc in upserts:
            ops += [{"index": {"_index": target, "_id": doc["id"], "version": doc["version"],
                               "version_type": "external_gte"}}, doc]
        for asset_id in deletes:
            ops.append({"delete": {"_index": target, "_id": asset_id}})
        if not ops:
            return []
        response = self.client.bulk(operations=ops)
        errors = []
        for item in response.get("items", []) if response.get("errors") else []:
            (action, result), = item.items()
            status = result.get("status", 0)
            if status >= 300 and not (status == 409 or (action == "delete" and status == 404)):
                errors.append(f"{action} {result.get('_id')} : {status} {str(result.get('error'))[:200]}")
        return errors

    def scan_versions(self, target: str | None = None, page: int = 1000) -> dict[str, int]:
        """Identifiant → version de chaque document (pagination search_after, sans les sources)."""
        versions: dict[str, int] = {}
        after = None
        while True:
            body = {"query": {"match_all": {}}, "sort": [{"id": "asc"}], "size": page,
                    "source": ["version"], "track_total_hits": False}
            if after is not None:
                body["search_after"] = after
            hits = self.client.search(index=target or self.alias, **body)["hits"]["hits"]
            for h in hits:
                versions[h["_id"]] = int(h["_source"]["version"])
            if len(hits) < page:
                return versions
            after = hits[-1]["sort"]


@lru_cache
def get_search_index() -> SearchIndex:
    s = get_settings()
    client = Elasticsearch(
        s.es_url,
        basic_auth=(s.es_username, s.es_password) if s.es_username else None,
        request_timeout=s.es_timeout_seconds,
        max_retries=1,
        retry_on_timeout=False,
    )
    return SearchIndex(client, s.es_index_alias, s.es_shards, s.es_replicas)
