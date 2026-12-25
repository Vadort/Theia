"""Proxy en cours de création (« growing proxy ») des ingests en direct.

Pendant la réception d'un flux SRT, l'enregistreur écrit le flux tel quel (MPEG-TS) dans
`INGEST_WORK_ROOT/<enregistrement>/stream.ts`. Une tâche « live » prioritaire lance un job FFmpeg (conteneur
dédié, une des 12 places au plus) qui suit ce fichier pendant qu'il grossit (`-follow 1`) et produit un HLS
à segments fMP4 de 2 s en **H.264 / AAC**, lisible dans le navigateur. Le transcoder envoie chaque segment
terminé au stockage objet (`live/<enregistrement>/…`) et enregistre sa durée en base ; l'API sert la liste
de lecture et les segments avec le contrôle des droits du dossier.

Pourquoi MPEG-TS et pas MXF : un TS se lit pendant son écriture (paquets autonomes, pas d'index). Un MXF
écrit ses partitions et son index au fur et à mesure ou à la fin (« growing MXF ») : FFmpeg ne sait pas
suivre un tel fichier de façon fiable, ces fichiers ne sont donc pas pris en charge (ils sont indexés une
fois stables).

Limites : retard d'environ 6 à 10 s sur le direct (segments de 2 s + envoi + interrogation) ; lecture par
Media Source Extensions (Chrome, Edge, Firefox, Safari macOS, Safari iOS ≥ 17.1 via ManagedMediaSource).
À la fin de l'enregistrement, le proxy en direct devient le proxy définitif sans second encodage : ses segments
sont réassemblés en MP4 « faststart » (copie des flux) et validés (lisible dans un navigateur, durée de la
source) par le transcoder (Transcoder._reuse_live_proxy) ; s'il est absent, interrompu, incomplet ou invalide, le
proxy est calculé comme pour un dépôt. Les segments ne sont supprimés qu'une fois le proxy définitif prêt.
"""
import math
import re

from mam.transcoder.ffmpeg import Profile
from mam.transcoder.nvenc import video_encoder_args

SEGMENT_SECONDS = 2
MIN_START_BYTES = 188 * 1000          # ~1 000 paquets TS reçus avant de lancer FFmpeg (fichier non vide, analysable)
PLAYLIST = "live.m3u8"
INIT = "init.mp4"
SEGMENT_RE = re.compile(r"^seg_(\d{5})\.m4s$")
CODECS = 'avc1.640028,mp4a.40.2'   # H.264 High + AAC-LC (annoncé au lecteur)
# États : pending (en attente d'une place FFmpeg), live (segments en cours), complete, failed, skipped
# (réception terminée avant le démarrage), replaced (proxy définitif prêt, segments supprimés).
ACTIVE = ("pending", "live")
PLAYABLE = ("live", "complete", "failed")
# File des jobs de proxy en direct (longs : toute la réception) : séparée de « derive » pour qu'ils ne prennent jamais
# toutes les places FFmpeg (quota : mam.ffmpeg_slots.live_quota) ; servie en premier dans la limite de ce quota.
LIVE_QUEUE = "derive-live"


def recording_file(root: str, recording_id) -> str:
    return f"{root.rstrip('/')}/{recording_id}/stream.ts"


def init_key(recording_id) -> str:
    return f"live/{recording_id}/{INIT}"


def segment_key(recording_id, index: int) -> str:
    return f"live/{recording_id}/seg_{index:05d}.m4s"


def live_args(src: str, out_dir: str, profile: Profile, idle_seconds: int, nvenc: bool = False, cuda: bool = False) -> list[str]:
    """FFmpeg : suit le fichier en cours d'écriture (fin après `idle_seconds` sans nouvelle donnée), proxy
    H.264 High 4:2:0 + AAC stéréo comme le proxy définitif, image clé toutes les 2 s (segments réguliers et
    indépendants), HLS fMP4 en liste « EVENT » (segments ajoutés, jamais retirés). `nvenc` : encodage vidéo par le
    GPU NVIDIA (mêmes réglages que le proxy définitif en NVENC), ce qui laisse le CPU aux autres jobs ; `cuda` : décodage,
    désentrelacement et taille aussi, l'image ne quitte pas la carte (source 4:2:0 ; refusé dès le départ sinon)."""
    # Images clés aux seuls instants forcés (pas de coupure de scène) : IDR avec NVENC, segments indépendants.
    gop = ["-forced-idr", "1", "-no-scenecut", "1"] if nvenc else ["-sc_threshold", "0"]
    height = f"'trunc(min({profile.proxy_max_height},ih)/2)*2'"
    encoder = video_encoder_args(profile.proxy_video_codec, profile.proxy_crf, profile.proxy_preset, nvenc)
    vf, hw = f"yadif=deint=interlaced,scale=-2:{height}", []
    if cuda and nvenc:
        vf, hw = f"yadif_cuda=deint=interlaced,scale_cuda=-2:{height}:format=nv12", ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
        i = encoder.index("-pix_fmt")                          # image restée sur la carte : pas de conversion possible
        encoder = encoder[:i] + encoder[i + 2:]
    return [*hw, "-follow", "1", "-rw_timeout", str(int(idle_seconds) * 1_000_000), "-i", src,
            "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn",
            "-vf", vf, *encoder,
            "-force_key_frames", f"expr:gte(t,n_forced*{SEGMENT_SECONDS})", *gop,
            "-c:a", "aac", "-ac", "2", "-ar", "48000", "-b:a", profile.proxy_audio_bitrate,
            "-threads", str(profile.threads),
            "-f", "hls", "-hls_time", str(SEGMENT_SECONDS), "-hls_playlist_type", "event",
            "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", INIT,
            "-hls_flags", "independent_segments+temp_file",
            "-hls_segment_filename", f"{out_dir}/seg_%05d.m4s", f"{out_dir}/{PLAYLIST}"]


def parse_ffmpeg_playlist(text: str) -> list[tuple[int, float]]:
    """Segments terminés annoncés par FFmpeg (qui réécrit sa liste après chaque segment) : [(index, durée)].
    Noms inattendus ignorés ; s'arrête au premier trou (ordre strict exigé pour la publication)."""
    out: list[tuple[int, float]] = []
    duration = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            try:
                duration = float(line[8:].split(",", 1)[0])
            except ValueError:
                duration = None
        elif line and not line.startswith("#"):
            m = SEGMENT_RE.match(line)
            if m is None or duration is None or not 0 < duration <= 60:
                break
            index = int(m.group(1))
            if index != len(out):
                break
            out.append((index, duration))
            duration = None
    return out


def build_playlist(durations: list[float], ended: bool) -> str:
    """Liste HLS servie au navigateur (noms relatifs : init.mp4, seg_00000.m4s…). « EVENT » tant que le
    proxy grossit ; ENDLIST quand il est terminé (ou interrompu : ce qui est publié reste lisible)."""
    target = max([SEGMENT_SECONDS, *[math.ceil(d) for d in durations]])
    lines = ["#EXTM3U", "#EXT-X-VERSION:7", f"#EXT-X-TARGETDURATION:{target}", "#EXT-X-MEDIA-SEQUENCE:0",
             "#EXT-X-PLAYLIST-TYPE:EVENT", "#EXT-X-INDEPENDENT-SEGMENTS", f'#EXT-X-MAP:URI="{INIT}"']
    for i, d in enumerate(durations):
        lines += [f"#EXTINF:{d:.3f},", f"seg_{i:05d}.m4s"]
    if ended:
        lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def clear_objects(storage, recording_id, known_segments: int = 0) -> None:
    """Supprime les objets du proxy en direct de l'enregistrement : tout le dossier live/<enregistrement>/, lu dans le
    stockage (constaté en test de charge : un proxy en direct relancé après l'arrêt brutal du transcoder repartait de
    zéro segment en base, et les segments déjà publiés restaient orphelins). Stockage sans listage : segments connus.
    Les erreurs n'empêchent rien (au mieux)."""
    deleter = getattr(storage, "delete_prefix", None)
    if deleter is not None:
        try:
            deleter(f"live/{recording_id}/")
            return
        except Exception:
            pass
    for key in [init_key(recording_id), *[segment_key(recording_id, i) for i in range(known_segments)]]:
        try:
            storage.delete(key)
        except Exception:
            pass


def drop_live(storage, recording, status: str = "replaced") -> None:
    """Supprime les segments publiés d'un enregistrement (proxy définitif prêt, média supprimé…)."""
    clear_objects(storage, recording.id, len(recording.live_segments or []))
    recording.live_status, recording.live_segments = status, []
