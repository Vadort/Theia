"""Décodage vidéo sur GPU NVIDIA (NVDEC) et chaîne entièrement GPU (décodage, désentrelacement, redimensionnement,
encodage NVENC) pour les jobs FFmpeg qui en profitent ; le CPU reste le mode de repli.

Le GPU n'est utilisé que si l'essai NVENC du lanceur a réussi (GPU NVIDIA réellement attribuable aux conteneurs de
jobs, capacité « video ») ET si la source est décodable par NVDEC. Mesures sur une GTX 1050 Ti, 30 s de vidéo,
conteneur à 1 CPU : décodage H.264 1080i 11,5 s → 1,5 s ; proxy 1080i → 720p 21,2 s → 8,6 s ; Transcoder 1080p
H.264 10,3 s → 2,4 s ; incrustation 11,1 s → 2,9 s ; détection des plans 9,3 s → 2,8 s.

Trois modes :
- « full » : images gardées sur le GPU (yadif_cuda / bwdif_cuda, fps, h264_nvenc / hevc_nvenc ; scale_cuda pour les proxys seulement,
  moins fidèle que le processeur) ; seulement
  pour une source 8 bits 4:2:0 et des filtres qui ont un équivalent CUDA ;
- « decode » : décodage NVDEC, images rapatriées en mémoire, filtres CPU inchangés (incrustation, sous-titres, plans,
  contrôle qualité…) ; FFmpeg repasse de lui-même au décodage logiciel si NVDEC refuse le flux ;
- None : CPU (aucun GPU détecté, format que NVDEC ne décode pas : 4:2:2, 4:4:4, ProRes, DNxHR, XDCAM HD422…).

Un échec sur GPU est toujours rattrapé par une nouvelle exécution complète en mode CPU (appelants)."""
from __future__ import annotations

# NVDEC (Pascal et plus récents) : codec ffprobe → formats de pixels décodés sur le GPU.
NVDEC_8BIT = {"h264": {"yuv420p", "yuvj420p"}, "hevc": {"yuv420p", "yuvj420p"}, "mpeg2video": {"yuv420p"},
              "vp9": {"yuv420p"}, "vc1": {"yuv420p"}, "mpeg4": {"yuv420p"}}
NVDEC_HIGH = {"hevc": {"yuv420p10le", "yuv420p12le"}, "vp9": {"yuv420p10le", "yuv420p12le"}}
LABELS = {"full": "NVENC (NVIDIA), décodage et filtres sur GPU", "decode": "NVENC (NVIDIA), décodage sur GPU"}
# Images trop courtes pour amortir le démarrage du GPU (vignette : 0,15 s sur CPU, 6,8 s sur GPU mesurés).
# Filtres CUDA : le pilote les compile au premier usage (8 s mesurées sur une GTX 1050 Ti), et ce résultat partait avec
# chaque conteneur. Le lanceur les compile une fois, sur une image fabriquée, et en donne une copie à chaque job GPU.
CACHE_DIR = ".cuda"
WARM_ARGS = ["-init_hw_device", "cuda=cu", "-filter_hw_device", "cu", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=25:d=0.4",
             "-vf", "format=nv12,hwupload,yadif_cuda,bwdif_cuda,scale_cuda=-2:192", "-frames:v", "5",
             "-c:v", "h264_nvenc", "-f", "null", "-"]
MIN_SECONDS = 2.0


def video_stream(info: dict | None) -> dict | None:
    return next((s for s in (info or {}).get("streams") or [] if s.get("codec_type") == "video"
                 and not (s.get("disposition") or {}).get("attached_pic")), None)


def nvdec_mode(info: dict | None) -> str | None:
    """« full » (8 bits 4:2:0), « decode » (10 / 12 bits 4:2:0) ou None (NVDEC ne décode pas cette source)."""
    v = video_stream(info)
    if v is None:
        return None
    codec, pix = (v.get("codec_name") or "").lower(), (v.get("pix_fmt") or "").lower()
    if pix in NVDEC_8BIT.get(codec, ()):
        return "full"
    if pix in NVDEC_HIGH.get(codec, ()):
        return "decode"
    return None


def worth_it(info: dict | None) -> bool:
    try:
        duration = float(((info or {}).get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0
    return duration >= MIN_SECONDS                          # durée inconnue : CPU (cas prudent)


def with_hwaccel(args: list[str], src: str, full: bool = False) -> list[str]:
    """Décodage NVDEC de l'entrée `src` (options d'entrée placées juste avant son « -i ») ; `full` : images gardées
    sur le GPU (filtres CUDA et NVENC obligatoires ensuite)."""
    hw = ["-hwaccel", "cuda"] + (["-hwaccel_output_format", "cuda"] if full else [])
    out: list[str] = []
    done = False
    for i, a in enumerate(args):
        if not done and a == "-i" and i + 1 < len(args) and args[i + 1] == src:
            out += hw
            done = True
        out.append(a)
    return out if done else list(args)               # entrée introuvable : arguments inchangés (décodage CPU)
