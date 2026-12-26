"""Type MIME des médias, indépendamment de ce qu'annonce le navigateur.

Le navigateur (ou le système) ne connaît pas toujours les formats vidéo professionnels ou d'appareils : un
`.MOV` de caméra arrive souvent en `application/octet-stream`. Règles :
- au dépôt, un type absent ou générique est remplacé par celui déduit de l'extension (`resolve`) ;
- à l'indexation, ffprobe a le dernier mot : un fichier lisible comme vidéo, audio ou image reçoit un type
  cohérent avec ce qui a été détecté (`corrected`), le type annoncé étant conservé dans les métadonnées.
Le type sert à l'affichage et aux filtres ; vignettes et proxys dépendent du type détecté par ffprobe.
"""
import mimetypes

GENERIC = {"", "application/octet-stream", "binary/octet-stream", "application/binary", "application/x-binary",
           "application/unknown", "application/download", "application/force-download", "application/x-download"}

# Extensions absentes ou mal typées dans la base mimetypes de Python (comparées en minuscules).
EXTRA_TYPES = {
    # vidéo
    "mov": "video/quicktime", "qt": "video/quicktime", "mp4": "video/mp4", "m4v": "video/x-m4v",
    "mkv": "video/x-matroska", "mk3d": "video/x-matroska", "webm": "video/webm", "avi": "video/x-msvideo",
    "mxf": "application/mxf", "ts": "video/mp2t", "m2ts": "video/mp2t", "mts": "video/mp2t", "m2t": "video/mp2t",
    "mpg": "video/mpeg", "mpeg": "video/mpeg", "m2v": "video/mpeg", "m1v": "video/mpeg", "mpv": "video/mpeg",
    "vob": "video/mpeg", "wmv": "video/x-ms-wmv", "asf": "video/x-ms-asf", "flv": "video/x-flv", "f4v": "video/mp4",
    "3gp": "video/3gpp", "3g2": "video/3gpp2", "ogv": "video/ogg", "dv": "video/dv", "dif": "video/dv",
    "mj2": "video/mj2", "y4m": "video/x-yuv4mpeg", "h264": "video/h264", "264": "video/h264", "h265": "video/h265",
    "hevc": "video/h265", "265": "video/h265", "nut": "video/x-nut", "rm": "video/x-pn-realvideo",
    "rmvb": "video/x-pn-realvideo", "divx": "video/x-msvideo", "gxf": "video/x-gxf", "lxf": "video/x-lxf",
    "ivf": "video/x-ivf", "mjpeg": "video/x-motion-jpeg", "mjpg": "video/x-motion-jpeg",
    # audio
    "wav": "audio/wav", "bwf": "audio/wav", "aif": "audio/aiff", "aiff": "audio/aiff", "flac": "audio/flac",
    "m4a": "audio/mp4", "aac": "audio/aac", "mp3": "audio/mpeg", "ogg": "audio/ogg", "oga": "audio/ogg",
    "opus": "audio/opus", "wma": "audio/x-ms-wma", "ac3": "audio/ac3", "eac3": "audio/eac3",
    # images
    "tif": "image/tiff", "tiff": "image/tiff", "dpx": "image/x-dpx", "exr": "image/x-exr", "heic": "image/heic",
    "webp": "image/webp",
    # projets de montage (mam.projects)
    "prproj": "application/x-premiere-project", "aep": "application/x-aftereffects-project", "aepx": "application/x-aftereffects-project",
    "drp": "application/x-davinci-resolve-project", "drt": "application/x-davinci-resolve-project",
    "cube": "application/x-lut", "3dl": "application/x-lut", "cdl": "application/x-cdl", "ale": "text/plain",
    "fcpxml": "application/x-fcpxml", "otio": "application/x-otio+json", "edl": "text/x-edl",
}
PROJECT_TYPES = tuple(dict.fromkeys(EXTRA_TYPES[ext] for ext in ("prproj", "aep", "drp")))    # Premiere Pro, After Effects, Resolve
MXF_TYPE = "application/mxf"                           # vidéo, malgré la famille « application » de son type officiel
# Conteneur détecté par ffprobe (premier nom de format_name) → type, si l'extension ne dit rien d'utile.
FORMAT_TYPES = {
    "mov": "video/quicktime", "matroska": "video/x-matroska", "avi": "video/x-msvideo", "mxf": "application/mxf",
    "mpegts": "video/mp2t", "mpeg": "video/mpeg", "mpegvideo": "video/mpeg", "flv": "video/x-flv",
    "asf": "video/x-ms-asf", "ogg": "video/ogg", "dv": "video/dv", "gxf": "video/x-gxf", "h264": "video/h264",
    "hevc": "video/h265", "wav": "audio/wav", "aiff": "audio/aiff", "flac": "audio/flac", "mp3": "audio/mpeg",
}
# Types acceptés comme cohérents avec un type détecté (MXF : conteneur vidéo au type officiel application/mxf).
COMPATIBLE = {"video": ("video/", "application/mxf"), "audio": ("audio/",), "image": ("image/",)}
# Pseudo-formats que ffprobe trouve dans des fichiers qui ne sont pas des médias (texte affiché comme « vidéo »).
NOT_MEDIA_FORMATS = {"tty", "txt", "lrc", "srt", "webvtt", "ass", "jacosub", "microdvd", "subviewer"}


def extension(filename: str) -> str:
    return filename.rsplit(".", 1)[-1].lower() if "." in (filename or "") else ""


def mime_for(filename: str) -> str:
    """Type déduit de l'extension (insensible à la casse) ; application/octet-stream si inconnue."""
    ext = extension(filename)
    return EXTRA_TYPES.get(ext) or (mimetypes.guess_type(f"x.{ext}")[0] if ext else None) or "application/octet-stream"


def is_generic(mime: str | None) -> bool:
    return (mime or "").split(";", 1)[0].strip().lower() in GENERIC


def resolve(declared: str | None, filename: str) -> str:
    """Type à enregistrer au dépôt : celui du navigateur, sauf s'il est absent ou générique."""
    declared = (declared or "").split(";", 1)[0].strip().lower()
    return mime_for(filename) if declared in GENERIC else declared


def is_media_name(filename: str) -> bool:
    """Extension d'un format audio, vidéo ou image connu."""
    return mime_for(filename).startswith(("video/", "audio/", "image/", "application/mxf"))


def corrected(declared: str, filename: str, kind: str, format_name: str) -> str | None:
    """Nouveau type si celui enregistré ne correspond pas au type détecté par ffprobe ; sinon None."""
    prefixes = COMPATIBLE.get(kind)
    if not prefixes or declared.startswith(prefixes):
        return None
    by_name = mime_for(filename)
    if by_name.startswith(prefixes):
        return by_name
    by_format = FORMAT_TYPES.get((format_name or "").split(",", 1)[0])
    if by_format and by_format.startswith(prefixes):
        return by_format
    return f"{kind}/x-{(format_name or 'inconnu').split(',', 1)[0]}"[:100]
