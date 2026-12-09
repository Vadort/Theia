"""Format pivot (mezzanine) de Theia : version normalisée de chaque vidéo, dans un format professionnel unique,
produite à côté de l'original (conservé tel quel). Choisi dans « Paramètres » ; aucun format pivot par défaut
(MXF XDCAM HD422 est le profil recommandé quand on en active un).

Chaque profil fixe le conteneur, le codec, la résolution (1920×1080, image entière conservée et complétée
par des bandes), la cadence (conservée si c'est une cadence de diffusion, sinon 25 i/s) et l'audio (PCM
24 bits 48 kHz, toutes les pistes). Les arguments FFmpeg sont construits ici à partir de valeurs fixes.
Avant tout transcodage, les caractéristiques RÉELLES de la source (ffprobe, jamais l'extension) sont comparées
au profil, critère par critère (`PivotProfile.conformance`) : conteneur (et motif OP1a pour le MXF, marque
QuickTime pour le MOV), codec et profil du codec, format de pixels, résolution, cadence, balayage, débit vidéo
(XDCAM), audio (PCM 24 bits 48 kHz, toutes les pistes). Source conforme : pas de transcodage, l'original sert de
pivot (aucune copie). Un seul critère hors exigence suffit pour transcoder (conversion ou normalisation).
"""
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

DEFAULT_PROFILE = "mxf_xdcam_hd422"          # profil recommandé quand on active un format pivot
NONE = "none"
DEFAULT_SETTING = NONE                       # réglage par défaut : aucun format pivot tant qu'un admin n'en choisit pas
SETTINGS_KEY = "pivot"
BROADCAST_RATES = {"25/1": "25", "50/1": "50", "24/1": "24", "24000/1001": "24000/1001",
                   "30000/1001": "30000/1001", "60000/1001": "60000/1001"}
SCALE = ("scale=1920:1080:force_original_aspect_ratio=decrease:flags=lanczos,"
         "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1")
AUDIO = ["-c:a", "pcm_s24le", "-ar", "48000"]
INTERLACED = {"tt", "bb", "tb", "bt"}          # field_order ffprobe d'une source entrelacée
DEINTERLACE = "bwdif=mode=send_frame:parity=auto:deint=all"
OP1A = ".0d010201.0101"                        # UL du motif opérationnel OP1a (MXF), qualificatifs compris
RATE_LABELS = {"25/1": "25 i/s", "50/1": "50 i/s", "24/1": "24 i/s", "24000/1001": "23,976 i/s",
               "30000/1001": "29,97 i/s", "60000/1001": "59,94 i/s"}


def _rate_label(rate: str | None) -> str:
    if not rate or rate in ("0/0", "0/1"):
        return "inconnue"
    if rate in RATE_LABELS:
        return RATE_LABELS[rate]
    try:
        num, den = rate.split("/")
        return f"{int(num) / int(den):.3g} i/s".replace(".", ",")
    except (ValueError, ZeroDivisionError):
        return rate


@dataclass(frozen=True)
class Criterion:
    key: str
    label: str
    expected: str
    actual: str
    ok: bool

    def as_dict(self) -> dict:
        return {"key": self.key, "label": self.label, "expected": self.expected, "actual": self.actual, "ok": self.ok}


@dataclass(frozen=True)
class Conformance:
    conform: bool
    criteria: list[Criterion]
    interlaced: bool = False

    @property
    def failed(self) -> list[Criterion]:
        return [c for c in self.criteria if not c.ok]

    def summary(self) -> str:
        if self.conform:
            return "conforme — transcodage ignoré"
        return "conversion nécessaire : " + ", ".join(f"{c.label.lower()} ({c.actual} au lieu de {c.expected})" for c in self.failed)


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
    codec_label: str = ""
    codec_profiles: tuple[str, ...] = ()        # profils ffprobe acceptés (ex. « 4:2:2 » pour le XDCAM HD422)
    exact_bitrate: float | None = None          # débit vidéo exigé (bit/s, ±5 %) pour un format à débit constant
    brand: str | None = None                    # marque du conteneur exigée (MOV : « qt  »)

    def bytes_per_second(self) -> float:
        return self.mbit_per_s * 1e6 / 8 + 48000 * 3 * 2          # vidéo + 2 canaux PCM 24 bits

    def estimate_bytes(self, duration: float | None) -> int:
        return int(self.bytes_per_second() * (duration or 60) * 1.05)

    def args(self, src: str, dst: str, source_rate: str | None, threads: int, max_bytes: int,
             interlaced: bool = False) -> list[str]:
        rate = BROADCAST_RATES.get(source_rate or "", "25") if self.keeps_rate else "25"
        vf = f"{DEINTERLACE + ',' if interlaced else ''}{SCALE},fps={rate}"
        return ["-i", src, "-map", "0:v:0", "-map", "0:a?", "-vf", vf, *self.video_args, *AUDIO,
                "-threads", str(threads), "-fs", str(max_bytes), "-f", self.container, dst]

    def conformance(self, probe: dict) -> Conformance:
        """Compare les caractéristiques réelles de la source (ffprobe) aux exigences du profil, critère par critère."""
        fmt = probe.get("format") or {}
        tags = fmt.get("tags") or {}
        streams = probe.get("streams") or []
        video = next((s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")), None)
        audios = [s for s in streams if s.get("codec_type") == "audio"]
        crit: list[Criterion] = []
        names = (fmt.get("format_name") or "").split(",")
        if self.container == "mxf":
            op = tags.get("operational_pattern_ul") or ""
            ok = "mxf" in names and OP1A in op
            actual = ("MXF OP1a" if ok else "MXF (motif opérationnel non OP1a)") if "mxf" in names else (fmt.get("format_name") or "inconnu")
            crit.append(Criterion("container", "Conteneur", "MXF OP1a", actual, ok))
        else:
            brand = (tags.get("major_brand") or "").strip()
            ok = "mov" in names and brand == (self.brand or "qt").strip()
            actual = "QuickTime MOV" if ok else (f"{fmt.get('format_name') or 'inconnu'} (marque « {brand or '—'} »)")
            crit.append(Criterion("container", "Conteneur", "QuickTime MOV", actual, ok))
        if video is None:
            crit.append(Criterion("video", "Piste vidéo", "présente", "absente", False))
            return Conformance(False, crit)
        codec, prof = video.get("codec_name") or "inconnu", video.get("profile")
        codec_ok = codec == self.video_codec and (not self.codec_profiles or prof in self.codec_profiles)
        crit.append(Criterion("codec", "Codec vidéo", self.codec_label or self.video_codec,
                              f"{codec}{f' ({prof})' if prof else ''}", codec_ok))
        pix = video.get("pix_fmt") or "inconnu"
        crit.append(Criterion("pix_fmt", "Format de pixels", " ou ".join(self.pix_fmts), pix, pix in self.pix_fmts))
        size = (video.get("width"), video.get("height"))
        crit.append(Criterion("resolution", "Résolution", "1920×1080", f"{size[0] or '?'}×{size[1] or '?'}", size == (1920, 1080)))
        rate = video.get("r_frame_rate")
        rate_ok = rate in BROADCAST_RATES if self.keeps_rate else rate == "25/1"
        crit.append(Criterion("frame_rate", "Fréquence d'images", "cadence de diffusion (25, 50, 23,976, 24, 29,97, 59,94 i/s)"
                              if self.keeps_rate else "25 i/s", _rate_label(rate), rate_ok))
        field = (video.get("field_order") or "").lower()
        interlaced = field in INTERLACED
        crit.append(Criterion("scan", "Balayage", "progressif", f"entrelacé ({field})" if interlaced
                              else "progressif" if field == "progressive" else "non signalé (progressif supposé)", not interlaced))
        if self.exact_bitrate:
            try:
                br = float(video.get("bit_rate") or 0)
            except ValueError:
                br = 0
            crit.append(Criterion("bitrate", "Débit vidéo", f"{self.exact_bitrate / 1e6:g} Mbit/s",
                                  f"{br / 1e6:.1f} Mbit/s".replace(".", ",") if br else "non signalé",
                                  bool(br) and abs(br - self.exact_bitrate) <= self.exact_bitrate * 0.05))
        if audios:
            bad = [a for a in audios if a.get("codec_name") != "pcm_s24le" or str(a.get("sample_rate")) != "48000"]
            actual = ", ".join(f"{a.get('codec_name')} {int(a.get('sample_rate') or 0) / 1000:g} kHz {a.get('channels') or '?'} canal(aux)"
                               .replace(".", ",") for a in audios[:4]) + (" …" if len(audios) > 4 else "")
            crit.append(Criterion("audio", "Audio", "PCM 24 bits 48 kHz (toutes les pistes)", actual, not bad))
        else:
            crit.append(Criterion("audio", "Audio", "PCM 24 bits 48 kHz (toutes les pistes)", "aucune piste (conservé tel quel)", True))
        try:
            duration = float(fmt.get("duration") or video.get("duration") or 0)
        except ValueError:
            duration = 0
        crit.append(Criterion("readable", "Lecture du fichier", "durée lisible", f"{duration:.1f} s".replace(".", ",") if duration
                              else "durée illisible", duration > 0))
        return Conformance(all(c.ok for c in crit), crit, interlaced)

    def matches(self, probe: dict) -> bool:
        """La source est-elle déjà conforme à ce format (tous les critères de `conformance`) ?"""
        return self.conformance(probe).conform


PROFILES: dict[str, PivotProfile] = {p.id: p for p in (
    PivotProfile(
        id="mxf_xdcam_hd422", label="MXF OP1a — XDCAM HD422 (MPEG-2 4:2:2, 50 Mbit/s)",
        description="Standard de diffusion le plus répandu (Sony XDCAM HD422) : accepté par la plupart des régies, "
                    "serveurs de diffusion et logiciels de montage. Environ 375 Mo par minute.",
        container="mxf", extension="mxf", mime="application/mxf", video_codec="mpeg2video", pix_fmts=("yuv422p",),
        codec_label="MPEG-2 4:2:2 (XDCAM HD422)", codec_profiles=("4:2:2",), exact_bitrate=50e6,
        video_args=["-c:v", "mpeg2video", "-pix_fmt", "yuv422p", "-b:v", "50M", "-minrate", "50M", "-maxrate", "50M",
                    "-bufsize", "17825792", "-rc_init_occupancy", "17825792", "-g", "12", "-bf", "2", "-intra_vlc", "1",
                    "-non_linear_quant", "1", "-dc", "10", "-qmin", "1", "-qmax", "12"],
        mbit_per_s=50),
    PivotProfile(
        id="mxf_dnxhr_hq", label="MXF OP1a — Avid DNxHR HQ (8 bits 4:2:2)",
        description="Qualité de montage élevée, natif Avid Media Composer. Fichiers volumineux : environ 1,4 Go par minute en 1080p25.",
        container="mxf", extension="mxf", mime="application/mxf", video_codec="dnxhd", pix_fmts=("yuv422p",),
        codec_label="Avid DNxHR HQ", codec_profiles=("DNXHR HQ",),
        video_args=["-c:v", "dnxhd", "-profile:v", "dnxhr_hq", "-pix_fmt", "yuv422p"], mbit_per_s=180),
    PivotProfile(
        id="mov_prores_422", label="QuickTime MOV — Apple ProRes 422 (10 bits)",
        description="Format de montage courant (Final Cut, Premiere, DaVinci). Environ 1 Go par minute en 1080p25.",
        container="mov", extension="mov", mime="video/quicktime", video_codec="prores", pix_fmts=("yuv422p10le",),
        codec_label="Apple ProRes 422", codec_profiles=("Standard",), brand="qt  ",
        video_args=["-c:v", "prores_ks", "-profile:v", "2", "-pix_fmt", "yuv422p10le", "-vendor", "apl0"], mbit_per_s=147),
)}


def profile(profile_id: str | None) -> PivotProfile | None:
    return PROFILES.get(profile_id or "")


def get_pivot_settings(db: Session) -> dict:
    """Réglage courant : {"profile": id | "none", "auto": bool}. Défaut : aucun format pivot (génération automatique
    cochée, sans effet tant qu'aucun profil n'est choisi) ; valeur enregistrée inconnue : aucun format pivot."""
    from mam.models import AppSetting
    row = db.get(AppSetting, SETTINGS_KEY)
    value = dict(row.value) if row and isinstance(row.value, dict) else {}
    pid = value.get("profile", DEFAULT_SETTING)
    if pid != NONE and pid not in PROFILES:
        pid = DEFAULT_SETTING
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
    d.status, d.removed_at = DerivativeStatus.PENDING, None
    db.commit()
    queue.enqueue("derive", DerivativeKind.PIVOT.value, str(asset_id))
    return True
