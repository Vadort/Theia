"""Modèle de données Asset."""
import enum
import re
import secrets
import string
import uuid
from datetime import date, datetime

from sqlalchemy import (JSON, BigInteger, Boolean, Date, DateTime, Enum, Float, ForeignKey, Integer, SmallInteger, String, Text,
                        Index, UniqueConstraint, event, func)
from sqlalchemy import select, text
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship

from mam.db import Base


ASSET_CODE_ALPHABET = string.ascii_uppercase + string.digits   # 36 caractères : 36⁶ ≈ 2,2 milliards d'ID
ASSET_CODE_LENGTH = 6
ASSET_CODE_RE = re.compile(rf"[A-Z0-9]{{{ASSET_CODE_LENGTH}}}")


def new_asset_code() -> str:
    """ID court aléatoire (secrets : imprévisible, ne révèle ni l'ordre ni le nombre d'assets)."""
    return "".join(secrets.choice(ASSET_CODE_ALPHABET) for _ in range(ASSET_CODE_LENGTH))


class AssetStatus(str, enum.Enum):
    PENDING = "pending"
    PROCESSING = "processing"
    INDEXED = "indexed"
    FAILED = "failed"


class Asset(Base):
    __tablename__ = "assets"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    # Identifiant court lisible (« ID » dans l'interface) : 6 caractères A-Z et 0-9, unique, attribué à la création
    # (voir _assign_asset_code) et jamais modifié. Recherchable par `q` (casse indifférente).
    code: Mapped[str] = mapped_column(String(ASSET_CODE_LENGTH), unique=True)
    title: Mapped[str] = mapped_column(String(255), index=True)
    filename: Mapped[str] = mapped_column(String(255), index=True)
    mime_type: Mapped[str] = mapped_column(String(127), index=True)
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    # Pas unique : une copie virtuelle (workflow « Copie virtuelle ») partage le fichier original de sa source. Un
    # fichier n'est supprimé que si plus aucun asset, version ni dérivé ne le désigne (mam.storage_refs).
    storage_key: Mapped[str] = mapped_column(String(512), index=True)
    # Dossier de rattachement. Toujours renseigné par l'API ; NULL = visible des seuls administrateurs.
    folder_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("folders.id", ondelete="RESTRICT"), index=True)
    status: Mapped[AssetStatus] = mapped_column(
        Enum(AssetStatus, name="asset_status", values_callable=lambda e: [m.value for m in e]),
        default=AssetStatus.PENDING,
        server_default=AssetStatus.PENDING.value,
        index=True,
    )
    duration_seconds: Mapped[float | None] = mapped_column(Float)
    media_metadata: Mapped[dict | None] = mapped_column(JSON)
    # Métadonnées saisies par les utilisateurs : liste ordonnée de {"key", "value"} (voir PUT /assets/{id}/metadata).
    custom_metadata: Mapped[list | None] = mapped_column(JSON)
    # Métadonnées descriptives selon le schéma configurable ({clé: valeur}), voir mam.metadata_fields.
    fields: Mapped[dict | None] = mapped_column(JSON)
    # Emplacement physique d'un asset indexé en place sur un stockage SMB/NFS (sinon NULL : original dans S3).
    # storage_key vaut alors « storages/<storage_id>/<location_path> » (lu par mam.storages.files, jamais supprimé).
    storage_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("storages.id", ondelete="RESTRICT"), index=True)
    location_path: Mapped[str | None] = mapped_column(String(400))
    location_mtime: Mapped[float | None] = mapped_column(Float)
    missing_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # fichier absent au dernier scan
    # Original archivé (briques « Archiver » / « Restaurer ») : {kind: remote|storage, target, target_id | storage_id,
    # path, size, at, storage_class}. remote : original retiré du stockage objet (proxy gardé) jusqu'à la restauration.
    archive: Mapped[dict | None] = mapped_column(JSON)
    # Retour de l'original depuis son archive ; NULL après un nouvel archivage ou une nouvelle version du fichier.
    restored_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Média dont un workflow l'a tiré (« Créer un asset », copies) : sert à reconnaître une boucle. Pas de clé étrangère.
    origin_id: Mapped[uuid.UUID | None] = mapped_column()
    # Média enfant d'un subclip (mam.subclips) : storage_key est l'original du parent, seul le segment est lu. NULL : média ordinaire.
    subclip_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("subclips.id", ondelete="CASCADE", use_alter=True, name="fk_assets_subclip_id"), unique=True)
    error: Mapped[str | None] = mapped_column(Text)
    # Version du fichier original (1 au dépôt, +1 à chaque nouvelle version déposée) ; les originaux remplacés
    # sont conservés dans asset_versions. Distincte de `version` (synchronisation de l'index de recherche).
    file_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    file_version_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))   # NULL : date de dépôt
    file_version_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    file_version_comment: Mapped[str | None] = mapped_column(String(500))
    # Incrémentée en SQL (version = version + 1) à chaque modification de l'asset ou d'un de ses
    # dérivés ; sert de version externe pour l'index de recherche (jamais de retour en arrière).
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    derivatives: Mapped[list["Derivative"]] = relationship(
        back_populates="asset", cascade="all, delete-orphan", passive_deletes=True
    )
    versions: Mapped[list["AssetVersion"]] = relationship(
        back_populates="asset", cascade="all, delete-orphan", passive_deletes=True, order_by="AssetVersion.number.desc()"
    )
    attachments: Mapped[list["AssetAttachment"]] = relationship(
        back_populates="asset", cascade="all, delete-orphan", passive_deletes=True, order_by="AssetAttachment.created_at"
    )
    # Déclarée pour que l'ORM insère le dossier avant l'asset dans un même flush (clé étrangère).
    folder: Mapped["Folder | None"] = relationship()
    storage: Mapped["Storage | None"] = relationship()
    # Relue en une requête groupée, seulement pour les médias enfants d'une liste.
    subclip: Mapped["Subclip | None"] = relationship(foreign_keys=[subclip_id], lazy="selectin")

    @property
    def clip(self) -> dict | None:
        """Média enfant : média d'origine et points du segment ; None pour un média ordinaire."""
        c = self.subclip
        return {"id": c.id, "parent_id": c.asset_id, "tc_in": c.tc_in, "tc_out": c.tc_out} if c else None

    @property
    def location(self) -> dict | None:
        """Emplacement physique (stockage SMB/NFS et chemin) d'un asset indexé en place."""
        if self.storage_id is None:
            return None
        return {"storage_id": self.storage_id, "storage_name": self.storage.name if self.storage else None,
                "protocol": self.storage.protocol if self.storage else None,
                "path": self.location_path, "missing_since": self.missing_since}

    __table_args__ = (UniqueConstraint("storage_id", "location_path", name="uq_assets_storage_location"),
                      Index("ix_assets_created_at", "created_at", "id"))      # liste des médias, plus récents d'abord


class DerivativeKind(str, enum.Enum):
    THUMBNAIL = "thumbnail"
    PROXY = "proxy"
    PIVOT = "pivot"           # format pivot (mezzanine) choisi dans les paramètres
    WAVEFORM = "waveform"     # crêtes audio (forme d'onde du lecteur), calculées depuis le proxy


@event.listens_for(Asset, "before_insert")
def _assign_asset_code(mapper, connection, asset: Asset) -> None:  # noqa: ARG001
    """Attribue un ID court libre à tout nouvel asset, quel que soit le chemin de création (dépôt, watchfolder,
    stockage, ingest). Tirage vérifié dans la base (collision très improbable : 36⁶ possibilités) ; la contrainte
    d'unicité reste la garantie finale entre deux créations simultanées."""
    if asset.code:
        return
    table = mapper.local_table
    for _ in range(20):
        candidate = new_asset_code()
        if connection.execute(select(table.c.id).where(table.c.code == candidate).limit(1)).first() is None:
            asset.code = candidate
            return
    raise RuntimeError("aucun ID d'asset libre après 20 tirages")


class DerivativeStatus(str, enum.Enum):
    PENDING = "pending"
    PROCESSING = "processing"
    READY = "ready"
    FAILED = "failed"


def _values(e: type[enum.Enum]) -> list[str]:
    return [m.value for m in e]


class Derivative(Base):
    """Fichier dérivé d'un asset (vignette, proxy). Un seul dérivé par (asset, type) : idempotence."""

    __tablename__ = "derivatives"
    __table_args__ = (UniqueConstraint("asset_id", "kind", name="uq_derivatives_asset_kind"),
                      Index("ix_derivatives_ready_updated", "updated_at",      # « terminés aujourd'hui » de l'accueil
                            postgresql_where=text("status = 'ready'"), sqlite_where=text("status = 'ready'")))

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), index=True)
    kind: Mapped[DerivativeKind] = mapped_column(Enum(DerivativeKind, name="derivative_kind", values_callable=_values))
    status: Mapped[DerivativeStatus] = mapped_column(
        Enum(DerivativeStatus, name="derivative_status", values_callable=_values),
        default=DerivativeStatus.PENDING,
        server_default=DerivativeStatus.PENDING.value,
        index=True,
    )
    format: Mapped[str] = mapped_column(String(32))
    storage_key: Mapped[str] = mapped_column(String(512), unique=True)
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    priority: Mapped[int] = mapped_column(SmallInteger, default=0, server_default="0")   # 0 aucune … 3 urgent (mam.priority)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    waiting: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")   # « processing » sans place FFmpeg
    # Avancement 0-100 pendant le traitement (proxy : lu sur la sortie -progress de FFmpeg). Écrit par un
    # UPDATE direct, volontairement hors outbox : l'avancement n'est pas indexé dans Elasticsearch.
    progress: Mapped[int | None] = mapped_column(SmallInteger)
    # Format pivot : profil utilisé (mam.pivot.PROFILES) ; uses_original : la source était déjà au format
    # pivot, l'original sert de pivot (aucun fichier dérivé, rien à supprimer).
    profile: Mapped[str | None] = mapped_column(String(32))
    uses_original: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Décision prise avant le traitement, visible dans le job (format pivot) : {"outcome": "conform" | "convert",
    # "summary", "criteria": [{key, label, expected, actual, ok}], "copy"} ; voir mam.pivot.PivotProfile.conformance.
    decision: Mapped[dict | None] = mapped_column(JSON)
    # Mode d'encodage du job (proxy, pivot) : {"mode": "nvenc" | "cpu" | "none", "label", "reason", "fallback"} ;
    # « NVENC (NVIDIA) » ou « mode actuel (sans NVIDIA) », voir mam.transcoder.nvenc.
    encoder: Mapped[dict | None] = mapped_column(JSON)
    node: Mapped[str | None] = mapped_column(String(128))          # worker du dernier essai (MAM_NODE ; « local » en Compose)
    error: Mapped[str | None] = mapped_column(Text)
    # Retiré de la page Jobs (« Supprimer le job ») : rien n'est détruit ; une tâche encore en file est ignorée par le
    # worker. Remis à NULL par toute nouvelle demande (relance, régénération, réindexation, pivot).
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    asset: Mapped[Asset] = relationship(back_populates="derivatives")


class AssetVersion(Base):
    """Original remplacé par une version plus récente, conservé tel quel dans le stockage objet."""

    __tablename__ = "asset_versions"
    __table_args__ = (UniqueConstraint("asset_id", "number", name="uq_asset_versions_number"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), index=True)
    number: Mapped[int] = mapped_column(Integer)
    storage_key: Mapped[str] = mapped_column(String(512), unique=True)
    filename: Mapped[str] = mapped_column(String(255))
    mime_type: Mapped[str] = mapped_column(String(127))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))      # dépôt de cette version
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    comment: Mapped[str | None] = mapped_column(String(500))
    replaced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    asset: Mapped[Asset] = relationship(back_populates="versions")


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    # Identifiant de connexion (minuscules, unique) ; les comptes antérieurs ont gardé leur e-mail comme identifiant.
    username: Mapped[str] = mapped_column(String(254), unique=True)
    # Adresse e-mail facultative (contact), unique si renseignée, toujours en minuscules ; jamais exigée pour se connecter.
    email: Mapped[str | None] = mapped_column(String(254), unique=True, nullable=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Mot de passe fixé par un administrateur (création, réinitialisation) : à changer avant tout autre usage.
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Origine du compte : « local » (mot de passe Theia) ou « ldap » (synchronisé depuis l'annuaire AD/LDAP,
    # mot de passe vérifié par l'annuaire, jamais stocké). La synchronisation ne touche jamais un compte local.
    auth_source: Mapped[str] = mapped_column(String(16), default="local", server_default="local")
    # Identifiant stable dans l'annuaire (objectGUID d'AD, entryUUID d'OpenLDAP), en minuscules : clé de
    # correspondance de la synchronisation (un renommage ou un déplacement dans l'annuaire ne crée pas de doublon).
    external_id: Mapped[str | None] = mapped_column(String(128), unique=True, nullable=True)
    ldap_dn: Mapped[str | None] = mapped_column(Text)              # DN utilisé pour vérifier le mot de passe
    ldap_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Absent de l'annuaire depuis (règle « signaler » ou « désactiver ») ; None : présent.
    ldap_missing_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Désactivé par la synchronisation (et non par un administrateur) : réactivé s'il réapparaît dans l'annuaire.
    ldap_disabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    # Double authentification (mam.mfa) : clé chiffrée, active depuis (None : non confirmée), dernier code servi, empreintes des
    # codes de secours restants.
    totp_secret: Mapped[str | None] = mapped_column(Text)
    totp_enabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    totp_last_step: Mapped[int | None] = mapped_column(BigInteger)
    totp_recovery: Mapped[list | None] = mapped_column(JSON(none_as_null=True))
    # Identité chez le fournisseur OpenID Connect (mam.oidc) : SHA-256 de iss + sub.
    oidc_subject: Mapped[str | None] = mapped_column(String(64), unique=True)
    # Groupes du compte (lecture seule : l'appartenance se gère par group_members).
    groups: Mapped[list["Group"]] = relationship(secondary="group_members", viewonly=True, order_by="Group.name")

    @property
    def totp_enabled(self) -> bool:
        return self.totp_enabled_at is not None


@event.listens_for(User, "before_insert")
def _default_username(mapper, connection, user: User) -> None:  # noqa: ARG001
    """Compte créé sans identifiant (anciens appels, outils) : son e-mail en minuscules, comme lors de la migration."""
    if not user.username and user.email:
        user.username = user.email.strip().lower()
    if user.email:
        user.email = user.email.strip().lower()


@event.listens_for(User, "after_insert")
def _default_capabilities(mapper, connection, user: User) -> None:  # noqa: ARG001
    """Tout compte créé (interface, API, CLI, synchronisation AD) reçoit les droits d'un compte ordinaire
    (mam.capabilities.DEFAULT_CAPABILITIES), modifiables ensuite. Un administrateur a déjà tous les droits."""
    if user.is_admin:
        return
    from mam.capabilities import DEFAULT_CAPABILITIES
    connection.execute(UserCapability.__table__.insert(),
                       [{"user_id": user.id, "capability": c} for c in sorted(DEFAULT_CAPABILITIES)])


class UserSession(Base):
    """Session de connexion. Seul le SHA-256 du jeton est stocké."""

    __tablename__ = "sessions"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ip: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(255))
    # Double authentification imposée mais pas encore activée : seule cette activation est permise (mam.api.deps).
    mfa_pending: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    user: Mapped[User] = relationship()


class ApiToken(Base):
    """Token d'API personnel : affiché une seule fois, seul son SHA-256 est stocké."""

    __tablename__ = "api_tokens"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    token_prefix: Mapped[str] = mapped_column(String(16))  # pour reconnaître le token, pas pour l'utiliser
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    scopes: Mapped[list] = mapped_column(JSON)  # sous-ensemble trié de mam.auth.SCOPES
    # Dossier racine optionnel : le token n'agit que dans ce sous-arbre. Supprimer le dossier supprime le token.
    root_folder_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("folders.id", ondelete="CASCADE"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    user: Mapped[User] = relationship()


class Folder(Base):
    """Dossier. `path` = identifiants des ancêtres puis de lui-même : « /<racine>/…/<id>/ »."""

    __tablename__ = "folders"
    __table_args__ = (
        UniqueConstraint("parent_id", "name", name="uq_folders_parent_name"),
        # Les NULL ne sont pas comparés par la contrainte ci-dessus : unicité des racines à part.
        Index("uq_folders_root_name", "name", unique=True,
              postgresql_where=text("parent_id IS NULL"), sqlite_where=text("parent_id IS NULL")),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("folders.id", ondelete="RESTRICT"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    path: Mapped[str] = mapped_column(String(2048), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # Insère le parent avant l'enfant dans un même flush.
    parent: Mapped["Folder | None"] = relationship(remote_side=[id])

    def chain(self) -> list[uuid.UUID]:
        """Identifiants de la racine jusqu'à ce dossier inclus."""
        return [uuid.UUID(p) for p in self.path.strip("/").split("/")]


class FolderRole(str, enum.Enum):
    READER = "reader"
    CONTRIBUTOR = "contributor"
    EDITOR = "editor"
    MANAGER = "manager"
    NONE = "none"  # exception : retire les droits hérités pour ce sous-arbre


class FolderGrant(Base):
    __tablename__ = "folder_grants"
    __table_args__ = (UniqueConstraint("folder_id", "user_id", name="uq_folder_grants_folder_user"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    folder_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("folders.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    role: Mapped[FolderRole] = mapped_column(Enum(FolderRole, name="folder_role", values_callable=_values))
    created_by: Mapped[uuid.UUID | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Group(Base):
    """Groupe d'utilisateurs : ses droits par dossier (group_folder_grants) s'ajoutent à ceux de ses membres, selon
    les règles de mam.permissions. Ne donne jamais le rôle d'administrateur global."""

    __tablename__ = "groups"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    description: Mapped[str | None] = mapped_column(String(500))
    created_by: Mapped[uuid.UUID | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class GroupMember(Base):
    __tablename__ = "group_members"
    __table_args__ = (UniqueConstraint("group_id", "user_id", name="uq_group_members_group_user"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    group_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("groups.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    # « manual » (ajout par un administrateur) ou « ldap » (correspondance d'un groupe de l'annuaire) : la
    # synchronisation ne retire que les appartenances qu'elle a créées.
    source: Mapped[str] = mapped_column(String(16), default="manual", server_default="manual")
    created_by: Mapped[uuid.UUID | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class UserCapability(Base):
    """Droit sur un outil ou une action (mam.capabilities) donné directement à un compte."""

    __tablename__ = "user_capabilities"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    capability: Mapped[str] = mapped_column(String(64), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class GroupCapability(Base):
    """Droit sur un outil ou une action donné à un groupe : ses membres l'ont aussi."""

    __tablename__ = "group_capabilities"

    group_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True)
    capability: Mapped[str] = mapped_column(String(64), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class UserSendTarget(Base):
    """Stockage de playout vers lequel un compte peut faire « Send to » (avec le droit assets.send), sans droit sur
    le dossier du stockage."""

    __tablename__ = "user_send_targets"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    storage_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("storages.id", ondelete="CASCADE"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class GroupSendTarget(Base):
    """Stockage de playout autorisé pour « Send to » aux membres d'un groupe."""

    __tablename__ = "group_send_targets"

    group_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True)
    storage_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("storages.id", ondelete="CASCADE"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RightsVersion(Base):
    """Version des droits par dossier (une ligne, id = 1) : incrémentée dans la transaction de tout changement de
    dossier, de droit, de groupe ou de compte ; le cache des droits (mam.rights_cache) n'est valide que pour elle."""
    __tablename__ = "rights_version"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    version: Mapped[int] = mapped_column(BigInteger, default=0)


class GroupFolderGrant(Base):
    """Accès d'un groupe à un dossier et, par héritage, à ses sous-dossiers (mêmes rôles que folder_grants)."""

    __tablename__ = "group_folder_grants"
    __table_args__ = (UniqueConstraint("folder_id", "group_id", name="uq_group_folder_grants_folder_group"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    folder_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("folders.id", ondelete="CASCADE"), index=True)
    group_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("groups.id", ondelete="CASCADE"), index=True)
    role: Mapped[FolderRole] = mapped_column(Enum(FolderRole, name="folder_role", values_callable=_values))
    created_by: Mapped[uuid.UUID | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class AuditEvent(Base):
    """Journal d'audit persistant. Pas de clé étrangère : l'historique survit aux suppressions.
    Ne jamais y stocker de secret (mot de passe, jeton, token)."""

    __tablename__ = "audit_events"
    # Historique d'un média (GET /assets/{id}/history).
    __table_args__ = (Index("ix_audit_events_target", "target_id", "created_at", postgresql_where=text("target_type = 'asset'"),
                            sqlite_where=text("target_type = 'asset'")),)

    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    action: Mapped[str] = mapped_column(String(64), index=True)
    outcome: Mapped[str] = mapped_column(String(16))  # success | denied
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(index=True)
    actor_token_id: Mapped[uuid.UUID | None] = mapped_column()
    ip: Mapped[str | None] = mapped_column(String(64))
    target_type: Mapped[str | None] = mapped_column(String(32))
    target_id: Mapped[str | None] = mapped_column(String(64))
    details: Mapped[dict | None] = mapped_column(JSON)


class SearchOutbox(Base):
    """Asset à (re)synchroniser vers l'index de recherche.

    Écrite dans la même transaction que la modification : aucun changement ne peut être perdu.
    Ne contient que l'identifiant : le worker de synchronisation relit l'état courant dans
    PostgreSQL (asset absent = suppression dans l'index).
    """

    __tablename__ = "search_outbox"

    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    asset_id: Mapped[uuid.UUID] = mapped_column(index=True)  # pas de clé étrangère : survit à la suppression
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_error: Mapped[str | None] = mapped_column(Text)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


@event.listens_for(Session, "before_flush")
def _record_search_changes(session: Session, _flush_context, _instances) -> None:
    """Pour chaque asset touché (directement ou via un dérivé) : version + 1 et ligne d'outbox.

    S'applique à toute écriture passant par une Session ORM. Les UPDATE/DELETE SQL directs
    contournent ce mécanisme : les éviter, ou ajouter la ligne d'outbox à la main.
    """
    touched: set[uuid.UUID] = set()
    deleted: set[uuid.UUID] = set()
    bump: dict[uuid.UUID, Asset] = {}

    # Assets d'abord : leurs identifiants servent aux dérivés ajoutés dans le même flush.
    for obj in sorted(session.new, key=lambda o: not isinstance(o, Asset)):
        if isinstance(obj, Asset):
            if obj.id is None:
                obj.id = uuid.uuid4()  # le défaut de colonne n'est appliqué qu'à l'INSERT
            touched.add(obj.id)  # version initiale 1
        elif isinstance(obj, Derivative):
            touched.add(obj.asset_id or obj.asset.id)
        elif isinstance(obj, AssetTranscript):
            touched.add(obj.asset_id)
    for obj in session.dirty:
        if isinstance(obj, Asset) and session.is_modified(obj, include_collections=False):
            touched.add(obj.id)
            bump[obj.id] = obj
        elif isinstance(obj, (Derivative, AssetTranscript)) and session.is_modified(obj, include_collections=False):
            touched.add(obj.asset_id)
    for obj in session.deleted:
        if isinstance(obj, Asset):
            deleted.add(obj.id)
        elif isinstance(obj, Derivative):
            touched.add(obj.asset_id)

    if deleted:
        # Fiche verrouillée avant ses lignes liées, comme le font les traitements (fiche puis dérivé) : l'ordre inverse
        # provoquait un interblocage PostgreSQL quand un média était supprimé pendant le calcul d'une vignette.
        session.execute(select(Asset.id).where(Asset.id.in_(deleted)).order_by(Asset.id).with_for_update())
    new_ids = {o.id for o in session.new if isinstance(o, Asset)}
    for asset_id in touched - deleted - new_ids:
        asset = bump.get(asset_id) or session.get(Asset, asset_id)
        if asset is not None:
            asset.version = Asset.version + 1  # incrément atomique côté SQL
    for asset_id in touched | deleted:
        session.add(SearchOutbox(asset_id=asset_id))


class IngestSource(Base):
    """Source d'ingest (connecteur) : configuration saisie par un administrateur et état courant écrit par
    le service d'enregistrement. `protocol` désigne le connecteur (mam.ingest.connectors) : « srt » pour
    l'instant ; d'autres protocoles s'ajoutent sans modifier ce modèle (paramètres dans `config`).

    `secret` (phrase secrète SRT…) n'est jamais renvoyé par l'API ni journalisé ; il reste lisible en base
    (et dans ses sauvegardes) car le service d'enregistrement doit le transmettre au protocole."""

    __tablename__ = "ingest_sources"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    protocol: Mapped[str] = mapped_column(String(32), index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    folder_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("folders.id", ondelete="RESTRICT"), index=True)
    # Stockage SMB/NFS où écrire les fichiers reçus (sinon stockage objet de Theia), et sous-dossier.
    storage_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("storages.id", ondelete="RESTRICT"))
    storage_subdir: Mapped[str | None] = mapped_column(String(200))
    listen_port: Mapped[int | None] = mapped_column(Integer, unique=True)  # port d'écoute (UDP pour SRT)
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    secret: Mapped[str | None] = mapped_column(Text)
    max_duration_seconds: Mapped[int] = mapped_column(Integer)
    max_bytes: Mapped[int | None] = mapped_column(BigInteger)  # None : pas de limite de taille
    # +1 à chaque modification : le service relance l'écoute avec la nouvelle configuration.
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    # État écrit par le service d'enregistrement : stopped | listening | receiving | error
    state: Mapped[str] = mapped_column(String(16), default="stopped", server_default="stopped")
    # REC / STOP (SRT) : l'écoute reste active ; le flux reçu n'est écrit sur disque que lorsque REC est armé
    # (migration 0034). Armé sans émetteur : l'enregistrement commence dès la connexion.
    rec_requested: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    rec_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rec_requested_by: Mapped[uuid.UUID | None] = mapped_column()
    state_message: Mapped[str | None] = mapped_column(Text)
    state_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[uuid.UUID | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    folder: Mapped["Folder"] = relationship()


class IngestSchedule(Base):
    """Enregistrement planifié d'une source (mam.ingest.schedule) : premier créneau, fuseau de saisie, répétition,
    marges, titre, dossier et métadonnées du média créé. Le service d'enregistrement enregistre pendant chaque
    créneau (marges comprises) ; `skipped` : occurrences annulées une à une (ISO UTC de leur début)."""

    __tablename__ = "ingest_schedules"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ingest_sources.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    timezone: Mapped[str] = mapped_column(String(64), default="UTC", server_default="UTC")
    repeat: Mapped[str] = mapped_column(String(16), default="none", server_default="none")
    repeat_days: Mapped[list | None] = mapped_column(JSON, default=list)
    repeat_until: Mapped[date | None] = mapped_column(Date)
    pre_roll_seconds: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    post_roll_seconds: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    folder_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("folders.id", ondelete="SET NULL"))  # None : celui de la source
    custom_metadata: Mapped[list | None] = mapped_column(JSON)
    skipped: Mapped[list | None] = mapped_column(JSON, default=list)
    created_by: Mapped[uuid.UUID | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class IngestRecording(Base):
    """Un flux reçu par une source : réception → finalisation (envoi au stockage, création de l'asset) →
    terminé ou en échec. `asset_id` est réservé avant l'envoi : une reprise après panne réutilise le même
    identifiant et ne crée jamais de doublon. Conservé si la source est supprimée (nom recopié)."""

    __tablename__ = "ingest_recordings"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    source_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("ingest_sources.id", ondelete="SET NULL"), index=True)
    source_name: Mapped[str] = mapped_column(String(100))
    protocol: Mapped[str] = mapped_column(String(32))
    folder_id: Mapped[uuid.UUID | None] = mapped_column(index=True)  # dossier cible au moment de la réception
    # receiving | finalizing | completed | failed
    status: Mapped[str] = mapped_column(String(16), index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    bytes_received: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    duration_seconds: Mapped[float | None] = mapped_column(Float)
    # sender_closed | max_duration | max_bytes | disk_low | stopped | service_restart | error
    end_reason: Mapped[str | None] = mapped_column(String(32))
    error: Mapped[str | None] = mapped_column(Text)
    local_path: Mapped[str | None] = mapped_column(String(512))  # interne au service, jamais exposé
    # Destination : stockage SMB/NFS (fichier écrit puis indexé en place) ; sinon stockage objet de Theia.
    storage_id: Mapped[uuid.UUID | None] = mapped_column()
    storage_subdir: Mapped[str | None] = mapped_column(String(200))
    asset_id: Mapped[uuid.UUID | None] = mapped_column(index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")  # finalisations tentées
    # Enregistrement planifié (migration 0035) : planification et début de l'occurrence, titre et métadonnées du média.
    schedule_id: Mapped[uuid.UUID | None] = mapped_column(index=True)
    occurrence_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    title: Mapped[str | None] = mapped_column(String(200))
    custom_metadata: Mapped[list | None] = mapped_column(JSON)
    # Proxy en cours de création (HLS fMP4 H.264, voir mam.live) : null (aucun) | pending | live | complete |
    # failed | skipped | replaced. `live_segments` : durées (s) des segments publiés, dans l'ordre.
    live_status: Mapped[str | None] = mapped_column(String(16))
    live_error: Mapped[str | None] = mapped_column(Text)
    live_segments: Mapped[list] = mapped_column(JSON, default=list, server_default="[]")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Storage(Base):
    """Stockage réseau SMB ou NFS monté par le service `storage-mounter` sous STORAGE_MOUNT_ROOT/<id>.

    Paramètres non secrets seulement : l'identifiant et le mot de passe SMB sont transmis directement au
    service de montage, qui les garde dans son volume privé (jamais en base, ni dans ses sauvegardes).
    Les médias trouvés sont indexés en place dans `folder_id` (droits du dossier)."""

    __tablename__ = "storages"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    protocol: Mapped[str] = mapped_column(String(8))          # smb | nfs
    host: Mapped[str] = mapped_column(String(253))
    share: Mapped[str] = mapped_column(String(255))           # partage SMB ou chemin d'export NFS
    options: Mapped[dict] = mapped_column(JSON, default=dict)  # version, utilisateur SMB (sans mot de passe)…
    read_only: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    folder_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("folders.id", ondelete="RESTRICT"), index=True)
    credentials_set: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    scan_interval_minutes: Mapped[int] = mapped_column(Integer, default=60, server_default="60")  # 0 : manuel
    # Indexation en pause : plus de scan automatique, le scan en cours s'arrête au prochain point de contrôle.
    scan_paused: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Surveillance (watch folder) : scans rapprochés (watch_interval_seconds, 60 s au moins) au lieu de
    # scan_interval_minutes, scan initial à l'activation, réconciliation dès que le stockage est remonté.
    watch_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    watch_interval_seconds: Mapped[int] = mapped_column(Integer, default=120, server_default="120")
    watch_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    # Étiquettes. « ply » (playout) : stockage de destination pour « Send to », jamais indexé ni surveillé.
    tags: Mapped[list] = mapped_column(JSON, default=list, server_default="[]")
    # Archive existante (migration) : les médias trouvés ici arrivent archivés, l'original reste où il est.
    archived: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Écrits par le service de montage : unmounted | mounted | error
    state: Mapped[str] = mapped_column(String(16), default="unmounted", server_default="unmounted")
    state_message: Mapped[str | None] = mapped_column(Text)
    state_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    mounted_revision: Mapped[int | None] = mapped_column(Integer)
    total_bytes: Mapped[int | None] = mapped_column(BigInteger)
    free_bytes: Mapped[int | None] = mapped_column(BigInteger)
    # Droits réellement constatés par le service de montage, pour l'utilisateur des services (10001) : rw (lecture et
    # écriture), ro (lecture seule), wo (écriture sans lecture), none, ou None (non confirmés). Mesurés au montage, puis
    # toutes les heures (liste du dossier, écriture, relecture et suppression d'un fichier témoin caché).
    access: Mapped[str | None] = mapped_column(String(8))
    access_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_scan_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[uuid.UUID | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    folder: Mapped["Folder"] = relationship()

    @property
    def is_playout(self) -> bool:
        return PLAYOUT_TAG in (self.tags or [])

    @property
    def ingest_target(self) -> bool:
        """Cible possible d'un ingest : pas un stockage de playout, monté en écriture, lecture ET écriture confirmées."""
        return not self.is_playout and not self.read_only and self.access == "rw"


class StorageNodeState(Base):
    """État d'un stockage SMB/NFS vu par le service de montage d'UN nœud (Swarm à plusieurs nœuds : le stockage est
    monté sur chaque nœud qui en a besoin — API et indexer sur le manager, FFmpeg et ingest sur le worker). Le service
    principal (`primary`) écrit aussi l'état global de `storages`, inchangé pour une installation à un seul nœud.
    `role` : rôle des services du nœud (« app », « media », « app,media »…), affiché et utilisé pour les règles
    (un ingest exige des droits rw sur les nœuds « media »)."""
    __tablename__ = "storage_node_states"

    storage_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("storages.id", ondelete="CASCADE"), primary_key=True)
    node: Mapped[str] = mapped_column(String(128), primary_key=True)
    role: Mapped[str] = mapped_column(String(32), default="all", server_default="all")
    primary: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    state: Mapped[str] = mapped_column(String(16), default="unmounted", server_default="unmounted")
    state_message: Mapped[str | None] = mapped_column(Text)
    state_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    mounted_revision: Mapped[int | None] = mapped_column(Integer)
    total_bytes: Mapped[int | None] = mapped_column(BigInteger)
    free_bytes: Mapped[int | None] = mapped_column(BigInteger)
    access: Mapped[str | None] = mapped_column(String(8))
    access_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


PLAYOUT_TAG = "ply"


class SendJob(Base):
    """Envoi d'un média vers un stockage de playout (« Send to ») au profil PAD CST-RT-040 (mam.pad) : copie si le
    média est déjà conforme, sinon transcodage direct vers le stockage ; publié sous `storage_subdir/filename` après
    contrôle complet (rapport dans `qc`). File en base : réclamée par le service transcoder (mise à jour
    conditionnelle, sans doublon entre réplicas), reprise si le service s'arrête.

    status : pending (en attente, éventuellement du format pivot) | processing | done | failed."""

    __tablename__ = "send_jobs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), index=True)
    # Historique supprimé avec la configuration du stockage (refusé tant qu'un envoi est actif).
    storage_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("storages.id", ondelete="CASCADE"), index=True)
    storage_subdir: Mapped[str | None] = mapped_column(String(200))
    filename: Mapped[str] = mapped_column(String(200))
    overwrite: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    priority: Mapped[int] = mapped_column(SmallInteger, default=0, server_default="0")   # 0 aucune … 3 urgent (mam.priority)
    status: Mapped[str] = mapped_column(String(16), index=True, default="pending", server_default="pending")
    detail: Mapped[str | None] = mapped_column(Text)              # étape lisible (« en attente du format pivot »…)
    source: Mapped[str | None] = mapped_column(String(16))         # pivot | original (fixé à l'envoi)
    source_label: Mapped[str | None] = mapped_column(String(200))
    bytes_total: Mapped[int | None] = mapped_column(BigInteger)
    bytes_done: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    progress: Mapped[int | None] = mapped_column(Integer)          # 0-100 sur l'ensemble des étapes
    # pad : livraison au profil PAD (contrôle complet) ; pivot : « Envoyer quand même », copie du format pivot déjà
    # produit par Theia (ou de l'original qui en tient lieu), sans transcodage ni contrôle PAD.
    kind: Mapped[str] = mapped_column(String(8), default="pad", server_default="pad")
    # Envoi d'un subclip : segment [clip_in, clip_out[ (secondes) de l'original, copié à la création de l'envoi
    # (un subclip modifié ou supprimé ensuite ne change pas l'envoi). Seul l'envoi produit un fichier physique.
    subclip_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("subclips.id", ondelete="SET NULL"), index=True)
    clip_in: Mapped[float | None] = mapped_column(Float)
    clip_out: Mapped[float | None] = mapped_column(Float)
    clip_title: Mapped[str | None] = mapped_column(String(255))
    # Fichier produit par un workflow, livré à la place de l'original : {key, size, name, ext, duration, label}.
    source_file: Mapped[dict | None] = mapped_column(JSON)
    forced_from: Mapped[uuid.UUID | None] = mapped_column()        # envoi en échec à l'origine d'un envoi « pivot »
    mode: Mapped[str | None] = mapped_column(String(16))           # copy (déjà conforme) | transcode | pivot
    qc: Mapped[dict | None] = mapped_column(JSON)                  # rapport de conformité (mam.pad.report)
    node: Mapped[str | None] = mapped_column(String(128))          # worker du dernier essai (MAM_NODE ; « local » en Compose)
    error: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))      # pas avant (panne d'un service)
    created_by: Mapped[uuid.UUID | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class Subclip(Base):
    """Subclip virtuel : extrait [tc_in, tc_out[ (secondes) d'un asset vidéo, sans fichier. Aucun réencodage à la
    création ; l'aperçu lit le proxy du parent entre les deux points. Seul un « Send to » du subclip produit un fichier
    physique du segment (mam.send). Droits : ceux du dossier de l'asset parent. Supprimé avec le parent."""

    __tablename__ = "subclips"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(255))
    tc_in: Mapped[float] = mapped_column(Float)
    tc_out: Mapped[float] = mapped_column(Float)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    parent: Mapped["Asset"] = relationship(foreign_keys=[asset_id], viewonly=True)

    __table_args__ = (UniqueConstraint("asset_id", "tc_in", "tc_out", name="uq_subclips_asset_range"),)


class AssetTranscript(Base):
    """Transcription minutée d'un média (brique « Transcription ») : texte cliquable sur la fiche, et cherchable.
    `segments` : [[début, fin, texte]…] en secondes depuis le début du média. La dernière remplace la précédente."""

    __tablename__ = "asset_transcripts"

    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), primary_key=True)
    language: Mapped[str | None] = mapped_column(String(16))
    segments: Mapped[list] = mapped_column(JSON)
    text: Mapped[str] = mapped_column(Text)
    file_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")   # version du fichier transcrite
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AssetLink(Base):
    """Lien entre un projet (Premiere, After Effects, Resolve) et la fiche d'où il a été déposé ou un fichier de son dossier (mam.projects). Aucun fichier : supprimer
    l'un des deux assets retire seulement le lien."""

    __tablename__ = "asset_links"

    document_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), primary_key=True)
    media_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), primary_key=True, index=True)
    auto: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")   # trouvé dans le projet
    path: Mapped[str | None] = mapped_column(String(1024))               # place du média dans le dossier du projet
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AssetView(Base):
    """Média ouvert par une personne et position de sa lecture : section « Reprendre » de l'accueil (mam.api.home_routes)."""

    __tablename__ = "asset_views"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), primary_key=True, index=True)
    position_seconds: Mapped[float | None] = mapped_column(Float)
    viewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AssetMarker(Base):
    """Marqueur du lecteur : instant (et durée facultative) d'un média, posé par un workflow (brique « Marqueurs » :
    défauts, plans, alertes PSE) ; affiché sur la timeline de la fiche. Supprimé avec le média."""

    __tablename__ = "asset_markers"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), index=True)
    tc: Mapped[float] = mapped_column(Float)                              # secondes depuis le début
    duration: Mapped[float | None] = mapped_column(Float)
    kind: Mapped[str] = mapped_column(String(16))                         # black | freeze | silence | pse | scene | qc
    label: Mapped[str] = mapped_column(String(255))
    source: Mapped[str | None] = mapped_column(String(255))               # workflow qui l'a posé
    workflow_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("workflows.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AssetAttachment(Base):
    """Pièce jointe d'un média (rapport PDF / HTML d'un workflow…) : fichier du stockage objet sous
    « attachments/<asset>/ », hors fichiers de travail (jamais purgé par la rétention). Supprimée avec le média."""

    __tablename__ = "asset_attachments"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    storage_key: Mapped[str] = mapped_column(String(512))
    mime_type: Mapped[str] = mapped_column(String(100))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    source: Mapped[str | None] = mapped_column(String(255))               # workflow qui l'a produite
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("workflow_runs.id", ondelete="SET NULL"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    asset: Mapped["Asset"] = relationship(back_populates="attachments")


class StorageScan(Base):
    """Indexation (ou réconciliation) d'un stockage : fichiers trouvés, ajoutés, modifiés, absents, erreurs."""

    __tablename__ = "storage_scans"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    storage_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("storages.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(String(16), index=True)  # pending | running | completed | failed | cancelled
    trigger: Mapped[str] = mapped_column(String(16))             # manual | schedule
    requested_by: Mapped[uuid.UUID | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    files_seen: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    added: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    updated: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    missing: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    restored: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    skipped: Mapped[int] = mapped_column(Integer, default=0, server_default="0")   # chemin trop long, illisible…
    pending: Mapped[int] = mapped_column(Integer, default=0, server_default="0")   # en attente de stabilité (copie)
    errors: Mapped[list | None] = mapped_column(JSON)                               # 20 premières erreurs
    error: Mapped[str | None] = mapped_column(Text)


class StoragePendingFile(Base):
    """Fichier vu sur un stockage mais pas encore indexé : il doit garder la même taille et la même date entre deux
    observations espacées de STORAGE_STABLE_SECONDS, et être lisible (copie ou écriture terminée). Vérifié à chaque
    scan et, entre deux scans, par un simple `stat` du fichier (mam.storages.scanner.Scanner.confirm_pending)."""

    __tablename__ = "storage_pending_files"
    __table_args__ = (UniqueConstraint("storage_id", "path", name="uq_storage_pending_path"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    storage_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("storages.id", ondelete="CASCADE"), index=True)
    path: Mapped[str] = mapped_column(String(400))
    size: Mapped[int] = mapped_column(BigInteger)
    mtime: Mapped[float] = mapped_column(Float)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))   # 1re observation de cette taille/date
    note: Mapped[str | None] = mapped_column(Text)                           # ex. lecture refusée par le partage


class StorageCompanionFile(Base):
    """Fichier annexe écrit par un workflow à côté de l'original d'un média (sous-titres, métadonnées, proxy…) : le scan l'ignore, il ne devient jamais un média et ne relance aucun workflow. Ligne écrite avant le
    fichier, retirée par le scan quand le fichier n'existe plus."""

    __tablename__ = "storage_companion_files"
    __table_args__ = (UniqueConstraint("storage_id", "path", name="uq_storage_companion_path"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    storage_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("storages.id", ondelete="CASCADE"))
    path: Mapped[str] = mapped_column(String(1024))
    job_id: Mapped[uuid.UUID | None] = mapped_column()                       # travail média qui l'a écrit (reprise)
    asset_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("assets.id", ondelete="SET NULL"), index=True)
    # Tel que Theia l'a écrit : modifié depuis à la main, il n'est pas supprimé avec le média.
    size: Mapped[int | None] = mapped_column(BigInteger)
    mtime: Mapped[float | None] = mapped_column(Float)
    written_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class MetadataField(Base):
    """Champ de métadonnées descriptives (Paramètres) ; les champs TV standards ont `builtin` vrai."""

    __tablename__ = "metadata_fields"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    key: Mapped[str] = mapped_column(String(40), unique=True)
    label: Mapped[str] = mapped_column(String(80))
    type: Mapped[str] = mapped_column(String(16))          # text | textarea | number | date | choice | tags
    choices: Mapped[list | None] = mapped_column(JSON)
    required: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    builtin: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    position: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    help: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


@event.listens_for(MetadataField.__table__, "after_create")
def _seed_builtin_fields(target, connection, **kw):
    """Champs TV standards à la création de la table (tests, create_all) ; la migration 0019 fait de même."""
    from mam.metadata_fields import BUILTIN
    connection.execute(target.insert(), [{"id": uuid.uuid4(), "key": k, "label": label, "type": t, "help": hlp,
                                          "required": False, "builtin": True, "active": True, "position": i}
                                         for i, (k, label, t, hlp) in enumerate(BUILTIN)])


class AppSetting(Base):
    """Paramètres de l'application modifiables depuis l'interface (clé → valeur JSON), ex. « pivot »."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON)
    updated_by: Mapped[uuid.UUID | None] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class DbBackup(Base):
    """Sauvegarde de la base (mam.dbbackup) : planifiée (`slot` : créneau, unique par destination) ou lancée à la main.
    status : pending | running | done | failed | deleting (fichier à supprimer) | deleted (créneau déjà fait)."""

    __tablename__ = "db_backups"
    __table_args__ = (UniqueConstraint("slot", "destination", name="uq_db_backups_slot"), Index("ix_db_backups_status", "status", "created_at"))

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    origin: Mapped[str] = mapped_column(String(16))                    # scheduled | manual
    slot: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    requested_by: Mapped[uuid.UUID | None] = mapped_column()
    destination: Mapped[str] = mapped_column(String(16))               # storage | target | local
    destination_id: Mapped[str] = mapped_column(String(64))
    destination_name: Mapped[str] = mapped_column(String(255))
    folder: Mapped[str] = mapped_column(String(500), default="", server_default="")
    path: Mapped[str | None] = mapped_column(Text)
    size: Mapped[int | None] = mapped_column(BigInteger)
    tables: Mapped[int | None] = mapped_column(Integer)
    sha256: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16))
    error: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    next_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LdapSyncRun(Base):
    """Exécution de la synchronisation AD/LDAP : déclencheur, résultat, compteurs et erreurs (sans secret)."""

    __tablename__ = "ldap_sync_runs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    trigger: Mapped[str] = mapped_column(String(16))                 # auto | manual
    requested_by: Mapped[uuid.UUID | None] = mapped_column()
    # running | success | partial (terminée avec des erreurs) | failed | interrupted (service arrêté en cours)
    status: Mapped[str] = mapped_column(String(16), default="running")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    found: Mapped[int] = mapped_column(Integer, default=0, server_default="0")        # entrées lues dans l'annuaire
    created: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    updated: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    unchanged: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    missing: Mapped[int] = mapped_column(Integer, default=0, server_default="0")      # absents signalés
    disabled: Mapped[int] = mapped_column(Integer, default=0, server_default="0")     # désactivés par la règle
    reactivated: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    memberships: Mapped[int] = mapped_column(Integer, default=0, server_default="0")  # ajouts + retraits de groupes
    message: Mapped[str | None] = mapped_column(Text)
    errors: Mapped[list | None] = mapped_column(JSON, default=list)


# --- Recherches enregistrées (bibliothèque ; déclencheur de workflows) ---------------------------------------------

class SavedSearch(Base):
    """Recherche enregistrée : critères de la bibliothèque (texte, type, statut, dossier, métadonnées). Personnelle,
    ou partagée avec tous les comptes (chacun n'y voit que les médias qu'il peut lire). Sert aussi de déclencheur
    de workflow (« Recherche enregistrée »)."""

    __tablename__ = "saved_searches"
    __table_args__ = (UniqueConstraint("owner_id", "name", name="uq_saved_searches_owner_name"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    shared: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    params: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


# --- Moteur de workflows (mam.workflows) ------------------------------------------------------------------------

class Workflow(Base):
    """Automatisme construit avec des briques posées sur un canevas et reliées (graphe : mam.workflows.bricks).

    Les actions s'exécutent avec les droits du compte qui a enregistré le workflow (`owner_id`), revérifiés à chaque
    étape ; compte désactivé ou droit retiré : l'étape échoue avec la raison. `version` : +1 à chaque modification
    (une exécution garde la copie des étapes de la version qui l'a lancée)."""

    __tablename__ = "workflows"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    description: Mapped[str | None] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    position: Mapped[int | None] = mapped_column(Integer)       # place dans la liste ; NULL : par nom, après les autres
    trigger: Mapped[dict] = mapped_column(JSON)                 # copie du déclencheur du graphe (recherche rapide)
    graph: Mapped[dict] = mapped_column(JSON)                   # {"nodes": [{id, brick, params, x, y}], "edges": [{from, port, to}]}
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    owner_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    # Workflow interne d'un bouton de Theia (mam.api.archive_routes) : absent des listes, non modifiable ; ses jobs
    # s'exécutent avec les droits de la personne qui a cliqué. NULL : workflow ordinaire.
    builtin: Mapped[str | None] = mapped_column(String(32), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


NO_FOLDER = uuid.UUID(int=0)


class WorkflowRun(Base):
    """Une exécution d'un workflow, sur un média (ou sans, lancement manuel sans média). Créée dans la transaction de
    l'événement déclencheur (indexation terminée…) : jamais perdue ni créée deux fois pour le même événement
    (`trigger_key` unique par workflow : « asset.ready:{asset}:v{version du fichier} », « manual:{uuid} »)."""

    __tablename__ = "workflow_runs"
    __table_args__ = (UniqueConstraint("workflow_id", "trigger_key", name="uq_workflow_runs_trigger"),
                      Index("ix_workflow_runs_status_created", "status", "created_at"))

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    workflow_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workflows.id", ondelete="CASCADE"), index=True)
    workflow_version: Mapped[int] = mapped_column(Integer)
    asset_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("assets.id", ondelete="SET NULL"), index=True)
    # Dossier du média, gardé après sa suppression (pas de clé étrangère) : l'exécution reste réservée à qui pouvait le
    # lire. NULL : exécution sans média ; NO_FOLDER : média hors dossier ou dossier inconnu (administrateurs seulement).
    folder_id: Mapped[uuid.UUID | None] = mapped_column()
    trigger_key: Mapped[str] = mapped_column(String(200))
    graph: Mapped[dict] = mapped_column(JSON)                   # copie du graphe au lancement (version exécutée)
    triggered_by: Mapped[str] = mapped_column(String(32))       # brique déclencheur, ou « manual »
    started_by: Mapped[uuid.UUID | None] = mapped_column()      # lancement manuel : qui
    priority: Mapped[int] = mapped_column(SmallInteger, default=0, server_default="0")   # 0 aucune … 3 urgent (mam.priority)
    status: Mapped[str] = mapped_column(String(16), default="pending")   # pending|running|succeeded|failed|cancelled
    current_step: Mapped[int] = mapped_column(Integer, default=0)      # étapes terminées
    # Exécution sur un subclip : segment [clip_in, clip_out[ (secondes) de l'original, copié au lancement (un subclip
    # modifié ou supprimé ensuite ne change pas l'exécution) ; les traitements du worker ne lisent que ce segment.
    subclip_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("subclips.id", ondelete="SET NULL"), index=True)
    subclip_title: Mapped[str | None] = mapped_column(String(255))
    clip_in: Mapped[float | None] = mapped_column(Float)
    clip_out: Mapped[float | None] = mapped_column(Float)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WorkflowWatchFile(Base):
    """Fichier vu par le déclencheur « Watch folder » d'un workflow (dossier d'un stockage SMB/NFS).

    pending : vu, en attente de stabilité (même taille et même date pendant `stable_seconds`) ; importing : copie en
    cours (repris après 1 h si le service s'est arrêté) ; done : importé et workflow lancé (jamais relancé, sauf si le
    fichier change : taille ou date) ; failed : import en échec (nouvel essai, 3 au plus, puis seulement s'il change)."""

    __tablename__ = "workflow_watch_files"
    __table_args__ = (UniqueConstraint("workflow_id", "storage_id", "path", name="uq_workflow_watch_file"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    workflow_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workflows.id", ondelete="CASCADE"), index=True)
    storage_id: Mapped[uuid.UUID] = mapped_column()
    path: Mapped[str] = mapped_column(String(1024))
    size: Mapped[int] = mapped_column(BigInteger)
    mtime: Mapped[float] = mapped_column(Float)
    state: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    error: Mapped[str | None] = mapped_column(Text)
    asset_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("assets.id", ondelete="SET NULL"), index=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("workflow_runs.id", ondelete="SET NULL"), index=True)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class WorkflowMediaJob(Base):
    """Travail média confié par une étape de workflow au service transcoder (nœud media) : transcodage, contrôle
    qualité, copie de fichier, dépôt sur un stockage SMB/NFS, purge d'un fichier sur un stockage. Le service workflow
    ne lit ni n'écrit jamais de fichier lourd : l'étape attend (« en action ») que le travail soit terminé.
    File en base (comme les envois Send to) : réclamé par mise à jour conditionnelle, repris si le service s'arrête.

    status : pending | processing | done | failed | cancelled."""

    __tablename__ = "workflow_media_jobs"
    __table_args__ = (Index("ix_workflow_media_jobs_status", "status", "created_at"),
                      Index("ix_workflow_media_jobs_to_clean", "created_at", "id",     # fichiers de travail à nettoyer
                            postgresql_where=text("NOT cleaned"), sqlite_where=text("NOT cleaned")))

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("workflow_runs.id", ondelete="SET NULL"), index=True)
    step_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("workflow_steps.id", ondelete="SET NULL"), index=True)
    asset_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("assets.id", ondelete="SET NULL"), index=True)
    kind: Mapped[str] = mapped_column(String(16))                 # transcode | qc | copy | deposit | purge
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    progress: Mapped[int | None] = mapped_column(Integer)
    detail: Mapped[str | None] = mapped_column(Text)
    result: Mapped[dict | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    node: Mapped[str | None] = mapped_column(String(128))          # worker du dernier essai (MAM_NODE ; « local » en Compose)
    # Fichiers de travail (clés « workflow/… » du stockage objet) supprimés : nettoyage après JOBS_RETENTION_DAYS.
    cleaned: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Média supprimé : fichiers de travail supprimés dès la fin du job, sans attendre la rétention.
    discard: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))      # pas avant (panne d'un service)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WorkflowStep(Base):
    """Passage d'un job sur une brique du graphe (une fois par brique et par exécution). Créée quand la brique
    précédente se termine (`from_node_id`), exécutée par le service workflow : action et « étape terminée » validées
    dans la même transaction (ni perdue, ni faite deux fois pour les actions en base).
    États : ready (en attente) · running (en action) · on_hold (en pause) · succeeded · failed · cancelled (abandonnée)."""

    __tablename__ = "workflow_steps"
    __table_args__ = (UniqueConstraint("run_id", "node_id", name="uq_workflow_steps_node"),
                      Index("ix_workflow_steps_ready", "status", "next_attempt_at"))

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workflow_runs.id", ondelete="CASCADE"), index=True)
    position: Mapped[int] = mapped_column(Integer)                     # ordre d'arrivée dans l'exécution
    node_id: Mapped[str] = mapped_column(String(32))
    from_node_id: Mapped[str | None] = mapped_column(String(32))
    brick: Mapped[str] = mapped_column(String(64))
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="ready")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    output: Mapped[dict | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())   # arrivée du job
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class FileCheck(Base):
    """Empreinte d'un fichier original (mam.fixity), par clé : une copie virtuelle partage celle de sa source."""

    __tablename__ = "file_checks"

    storage_key: Mapped[str] = mapped_column(String(512), primary_key=True)
    sha256: Mapped[str | None] = mapped_column(String(64))          # NULL : jamais lu en entier
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    signature: Mapped[str | None] = mapped_column(String(200))      # stockage réseau : date, taille et numéro du fichier
    state: Mapped[str] = mapped_column(String(16), default="ok", index=True)     # ok | changed | missing | unreadable
    accepted: Mapped[bool] = mapped_column(Boolean, default=False)  # contenu actuel accepté par un administrateur
    attempts: Mapped[int] = mapped_column(Integer, default=0)       # lectures ratées de suite
    recorded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    found_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))   # début du problème
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))   # prochain essai (défaut, lecture remise à plus tard)


class ActivityEvent(Base):
    """Média ingéré ou livré, recopié ici (mam.activity_stats) : les statistiques restent justes après la suppression du média
    ou de l'historique des jobs. `folder` : dossier de premier niveau (« service ») au moment du passage."""

    __tablename__ = "activity_events"

    kind: Mapped[str] = mapped_column(String(16), primary_key=True)       # ingest | send | delivery
    ref_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)           # média, envoi ou travail de workflow
    month: Mapped[str] = mapped_column(String(7), index=True)             # AAAA-MM, heure locale
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    folder_id: Mapped[uuid.UUID | None] = mapped_column()
    folder: Mapped[str] = mapped_column(String(255), default="")
    seconds: Mapped[float] = mapped_column(Float, default=0)
    bytes: Mapped[int] = mapped_column(BigInteger, default=0)


class StorageDay(Base):
    """Médias présents chaque jour, par dossier de premier niveau."""

    __tablename__ = "storage_days"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    folder: Mapped[str] = mapped_column(String(255), primary_key=True, default="")
    assets: Mapped[int] = mapped_column(Integer, default=0)
    seconds: Mapped[float] = mapped_column(Float, default=0)
    bytes: Mapped[int] = mapped_column(BigInteger, default=0)


class AirEvent(Base):
    """Passage à l'antenne lu dans un journal du playout (mam.airlog). Gardé après la suppression du média."""

    __tablename__ = "air_events"
    __table_args__ = (Index("ix_air_events_asset", "asset_id", "started_at"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    key: Mapped[str] = mapped_column(String(64), unique=True)             # un même passage relu n'est compté qu'une fois
    channel: Mapped[str] = mapped_column(String(100))
    house_id: Mapped[str | None] = mapped_column(String(255))
    title: Mapped[str | None] = mapped_column(String(255))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    duration: Mapped[float | None] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(16))                       # aired | partial | failed
    source: Mapped[str | None] = mapped_column(String(400))
    asset_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("assets.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Rundown(Base):
    """Conduite tenue par la salle de rédaction (NCS) et reçue par MOS (mam.mos). Theia n'en change jamais l'ordre."""

    __tablename__ = "rundowns"
    __table_args__ = (UniqueConstraint("ncs_id", "ro_id", name="uq_rundowns_ncs_ro"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    ncs_id: Mapped[str] = mapped_column(String(128))
    ro_id: Mapped[str] = mapped_column(String(128))
    slug: Mapped[str] = mapped_column(String(255), default="")
    channel: Mapped[str | None] = mapped_column(String(128))
    starts_at: Mapped[str | None] = mapped_column(String(40))             # texte du NCS (heure locale de la rédaction, sans fuseau)
    duration: Mapped[str | None] = mapped_column(String(40))
    ready: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    stories: Mapped[list] = mapped_column(JSON, default=list)             # [{id, slug, num, text, items: [{id, slug, obj, mos, channel, dur}]}]
    sent: Mapped[dict] = mapped_column(JSON, default=dict)                # derniers états annoncés au NCS, par élément
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class MosMessage(Base):
    """Message MOS à envoyer, gardé jusqu'à l'accusé de réception du NCS. `id` sert de messageID."""

    __tablename__ = "mos_queue"
    __table_args__ = (Index("ix_mos_queue_next", "ncs_id", "port", "id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ncs_id: Mapped[str] = mapped_column(String(128))
    port: Mapped[str] = mapped_column(String(8))                          # lower | upper
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MosObject(Base):
    """Objet déjà annoncé aux NCS : seuls les changements sont renvoyés, et la suppression après celle du média."""

    __tablename__ = "mos_objects"

    obj_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    asset_id: Mapped[uuid.UUID | None] = mapped_column()
    print: Mapped[str] = mapped_column(String(64))


class IngestAgent(Base):
    """Poste où tourne l'agent d'ingest (mam.api.ingest_agent_routes). `offloads` : ses déchargements en cours et les derniers."""

    __tablename__ = "ingest_agents"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("api_tokens.id", ondelete="SET NULL"))
    name: Mapped[str] = mapped_column(String(100))
    platform: Mapped[str] = mapped_column(String(100))
    version: Mapped[str] = mapped_column(String(32))
    ip: Mapped[str | None] = mapped_column(String(64))
    offloads: Mapped[list] = mapped_column(JSON)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    killed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))      # connexion coupée par un administrateur
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ChunkedUpload(Base):
    """Envoi par morceaux en cours (mam.api.chunked_uploads) ; l'identifiant devient celui du média."""

    __tablename__ = "chunked_uploads"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    folder_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("folders.id", ondelete="CASCADE"))
    title: Mapped[str] = mapped_column(String(255))
    filename: Mapped[str] = mapped_column(String(255))
    mime_type: Mapped[str] = mapped_column(String(255))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    part_size: Mapped[int] = mapped_column(Integer)
    s3_id: Mapped[str] = mapped_column(String(1024))
    agent_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("ingest_agents.id", ondelete="SET NULL", name="fk_chunked_uploads_agent_id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MosPlaceholder(Base):
    """Vidéo demandée par un journaliste avant d'exister (mosObjCreate) ; `asset_id` une fois le média associé."""

    __tablename__ = "mos_placeholders"

    obj_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    ncs_id: Mapped[str] = mapped_column(String(128))
    slug: Mapped[str] = mapped_column(String(255))
    duration: Mapped[float | None] = mapped_column(Float)
    description: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str | None] = mapped_column(String(128))
    asset_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("assets.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# Suivi des subclips (l'original d'un enfant est celui de son parent) : enregistré dans tout processus qui charge les modèles. Le service
# `workflow` ne chargeait pas ce module : un média archivé par un workflow laissait ses subclips croire l'original présent.
import mam.subclips  # noqa: E402,F401
