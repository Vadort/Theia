"""Format pivot (mezzanine) du MAM : version normalisée de chaque vidéo, dans un format professionnel unique,
produite à côté de l'original (conservé tel quel). Choisi dans « Paramètres » ; MXF par défaut.

Chaque profil fixe le conteneur, le codec, la résolution (1920×1080, image entière conservée et complétée
par des bandes), la cadence (conservée si c'est une cadence de diffusion, sinon 25 i/s) et l'audio (PCM
24 bits 48 kHz, toutes les pistes). Les arguments FFmpeg sont construits ici à partir de valeurs fixes.
Une source déjà au format pivot n'est pas transcodée : l'original sert de pivot (aucune copie).
"""
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

DEFAULT_PROFILE = "mxf_xdcam_hd422"
NONE = "none"
SETTINGS_KEY = "pivot"
BROADCAST_RATES = {"25/1": "25", "50/1": "50", "24/1": "24", "24000/1001": "24000/1001",
                   "30000/1001": "30000/1001", "60000/1001": "60000/1001"}
SCALE = ("scale=1920:1080:force_original_aspect_ratio=decrease:flags=lanczos,"
         "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1")
AUDIO = ["-c:a", "pcm_s24le", "-ar", "48000"]


@dataclass(frozen=True)
class PivotProfile:
    id: str
    label: str
    description: str
    container: str            # mxf | mov
    extension: str
    mime: str
    video_codec: str          # nom ffprobe du codec attendu (détection « déjà au format pivot »)
    pix_fmts: tuple[str, ...]
    video_args: list[str] = field(default_factory=list)
    mbit_per_s: float = 0.0   # débit vidéo approximatif (estimation de taille)
    keeps_rate: bool = True   # cadence de diffusion conservée (sinon 25 i/s)

    def bytes_per_second(self) -> float:
        return self.mbit_per_s * 1e6 / 8 + 48000 * 3 * 2          # vidéo + 2 canaux PCM 24 bits

    def estimate_bytes(self, duration: float | None) -> int:
        return int(self.bytes_per_second() * (duration or 60) * 1.05)

    def args(self, src: str, dst: str, source_rate: str | None, threads: int, max_bytes: int) -> list[str]:
        rate = BROADCAST_RATES.get(source_rate or "", "25") if self.keeps_rate else "25"
        return ["-i", src, "-map", "0:v:0", "-map", "0:a?", "-vf", f"{SCALE},fps={rate}", *self.video_args, *AUDIO,
                "-threads", str(threads), "-fs", str(max_bytes), "-f", self.container, dst]

    def matches(self, probe: dict) -> bool:
        """La source est-elle déjà dans ce format (conteneur, codec, échantillonnage, 1920×1080) ?"""
        fmt = (probe.get("format") or {}).get("format_name", "")
        video = next((s for s in probe.get("streams", []) if s.get("codec_type") == "video"), None)
        if video is None or self.container not in fmt.split(","):
            return False
        return (video.get("codec_name") == self.video_codec and video.get("pix_fmt") in self.pix_fmts
                and (video.get("width"), video.get("height")) == (1920, 1080))


PROFILES: dict[str, PivotProfile] = {p.id: p for p in (
    PivotProfile(
        id="mxf_xdcam_hd422", label="MXF OP1a — XDCAM HD422 (MPEG-2 4:2:2, 50 Mbit/s)",
        description="Standard de diffusion le plus répandu (Sony XDCAM HD422) : accepté par la plupart des régies, "
                    "serveurs de diffusion et logiciels de montage. Environ 375 Mo par minute.",
        container="mxf", extension="mxf", mime="application/mxf", video_codec="mpeg2video", pix_fmts=("yuv422p",),
        video_args=["-c:v", "mpeg2video", "-pix_fmt", "yuv422p", "-b:v", "50M", "-minrate", "50M", "-maxrate", "50M",
                    "-bufsize", "17825792", "-rc_init_occupancy", "17825792", "-g", "12", "-bf", "2", "-intra_vlc", "1",
                    "-non_linear_quant", "1", "-dc", "10", "-qmin", "1", "-qmax", "12"],
        mbit_per_s=50),
    PivotProfile(
        id="mxf_dnxhr_hq", label="MXF OP1a — Avid DNxHR HQ (8 bits 4:2:2)",
        description="Qualité de montage élevée, natif Avid Media Composer. Fichiers volumineux : environ 1,4 Go par minute en 1080p25.",
        container="mxf", extension="mxf", mime="application/mxf", video_codec="dnxhd", pix_fmts=("yuv422p",),
        video_args=["-c:v", "dnxhd", "-profile:v", "dnxhr_hq", "-pix_fmt", "yuv422p"], mbit_per_s=180),
    PivotProfile(
        id="mov_prores_422", label="QuickTime MOV — Apple ProRes 422 (10 bits)",
        description="Format de montage courant (Final Cut, Premiere, DaVinci). Environ 1 Go par minute en 1080p25.",
        container="mov", extension="mov", mime="video/quicktime", video_codec="prores", pix_fmts=("yuv422p10le",),
        video_args=["-c:v", "prores_ks", "-profile:v", "2", "-pix_fmt", "yuv422p10le", "-vendor", "apl0"], mbit_per_s=147),
)}


def profile(profile_id: str | None) -> PivotProfile | None:
    return PROFILES.get(profile_id or "")


def get_pivot_settings(db: Session) -> dict:
    """Réglage courant : {"profile": id | "none", "auto": bool}. Défaut : MXF XDCAM HD422, automatique."""
    from mam.models import AppSetting
    row = db.get(AppSetting, SETTINGS_KEY)
    value = dict(row.value) if row and isinstance(row.value, dict) else {}
    pid = value.get("profile", DEFAULT_PROFILE)
    if pid != NONE and pid not in PROFILES:
        pid = DEFAULT_PROFILE
    return {"profile": pid, "auto": bool(value.get("auto", True))}


def request_pivot(db: Session, queue, asset_id, prof: PivotProfile) -> bool:
    """Demande (ou redemande) le pivot d'un asset : ligne « pending » créée d'abord (le rattrapage depuis
    PostgreSQL reprend une tâche perdue), puis tâche « pivot » ; un pivot en cours n'est pas relancé.
    Renvoie False si un traitement est déjà en cours."""
    from sqlalchemy import select

    from mam.models import Derivative, DerivativeKind, DerivativeStatus
    d = db.scalar(select(Derivative).where(Derivative.asset_id == asset_id, Derivative.kind == DerivativeKind.PIVOT))
    if d is not None and d.status is DerivativeStatus.PROCESSING:
        return False
    if d is None:
        d = Derivative(asset_id=asset_id, kind=DerivativeKind.PIVOT, format=prof.extension, attempts=0, profile=prof.id,
                       storage_key=f"derivatives/{asset_id}/pivot.{prof.extension}")
        db.add(d)
    else:                                   # la clé et le format sont fixés au traitement (ancien fichier conservé d'ici là)
        d.attempts, d.error, d.progress = 0, None, None
    d.status = DerivativeStatus.PENDING
    db.commit()
    queue.enqueue("derive", DerivativeKind.PIVOT.value, str(asset_id))
    return True
