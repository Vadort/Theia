"""Analyse EBU R 103 du contrôle PAD (« Send to ») sur GPU NVIDIA par OpenCL, quand elle est réellement utilisable.

Même principe que NVENC pour les proxys (mam.transcoder.nvenc) : la présence d'une carte ne suffit pas.
1. FFmpeg compilé avec le filtre `program_opencl` ;
2. périphériques NVIDIA accessibles (`/dev/nvidiactl`, `/dev/nvidia0`… : dans un conteneur, seulement si le GPU lui
   est attribué par le runtime NVIDIA, avec la capacité « compute » qui fournit la bibliothèque OpenCL du pilote) ;
3. **une vraie analyse d'essai** : le noyau mam/pad_r103.cl est compilé et exécuté sur une image connue, dont le
   résultat attendu est vérifié (25/56 des pixels hors gamut, comme sur CPU).
Résultat mis en cache FFMPEG_OPENCL_CHECK_SECONDS (300 s), invalidé après un échec d'OpenCL en cours d'envoi (l'analyse
est alors refaite sur CPU : elle n'écrit que des mesures, aucun fichier livré). FFMPEG_OPENCL=off désactive le GPU
pour cette analyse ; le réglage « Analyse EBU R 103 » des Paramètres permet aussi d'imposer le CPU.

Seule l'analyse des niveaux vidéo (R 103) en profite : le décodage MPEG-2 4:2:2 et l'encodage XDCAM HD422 n'ont pas
d'équivalent matériel (NVDEC/NVENC ne traitent pas le MPEG-2 4:2:2), la sonie (R 128) reste sur CPU (calcul léger).
"""
import glob
import os
import subprocess
import tempfile
import time
from collections.abc import Callable

from mam import pad
from mam.transcoder.nvenc import NvencStatus

OPENCL_LABEL = pad.ENGINE_LABELS["opencl"]
CPU_LABEL = pad.ENGINE_LABELS["cpu"]


def test_args(kernel: str, out_file: str) -> list[str]:
    """Analyse d'essai : image 64×32 dont la moitié gauche est hors gamut (Y' = 1010) et la moitié droite neutre.
    Après le retrait des bords (56 colonnes) et le filtre passe-bas (qui adoucit la frontière), 25 colonnes sur 56
    restent hors tolérance : TEST_EXPECTED, résultat identique du moteur CPU. Aucun fichier d'entrée."""
    src = "color=c=gray:s=64x32:r=25:d=0.08,format=yuv422p10le,geq=lum='if(lt(X,32),1010,512)':cb=512:cr=512"
    return ["-init_hw_device", pad.OPENCL_DEVICE, "-filter_hw_device", "r103", "-f", "lavfi", "-i", src,
            "-filter_complex", pad.gamut_filter(out_file, 0, "opencl", kernel, (64, 32)), "-f", "null", "-"]


TEST_EXPECTED = 25 / 56


def check_result(text: str) -> str | None:
    """None si l'analyse d'essai a donné le résultat attendu, sinon la raison."""
    g = pad.parse_gamut(text, 0)
    if not g["fields"]:
        return "analyse d'essai OpenCL sans résultat"
    if g["max_ratio"] is None or abs(g["max_ratio"] - TEST_EXPECTED) > 1e-4:
        return (f"analyse d'essai OpenCL incorrecte ({(g['max_ratio'] or 0) * 100:.3f} % au lieu de "
                f"{TEST_EXPECTED * 100:.3f} %, résultat du CPU)")
    return None


def explain_failure(stderr: str) -> str:
    """Raison lisible d'un échec d'OpenCL (le détail technique suit)."""
    text = stderr.lower()
    lines = [ln.strip() for ln in stderr.splitlines() if ln.strip()]
    useful = [ln for ln in lines if any(k in ln.lower() for k in ("opencl", "device", "nvidia", "failed", "error", "kernel"))]
    detail = " ".join((useful[0] if useful else " ".join(lines[-2:])).split())[:240]
    if "no such filter" in text and "program_opencl" in text:
        hint = "FFmpeg compilé sans OpenCL (filtre program_opencl absent)"
    elif "device creation failed" in text or "no such device" in text or "no matching devices" in text:
        hint = "aucun GPU OpenCL accessible (pilote NVIDIA ou capacité « compute » absents du conteneur) ; si le GPU marchait avant, carte décrochée : « nvidia-smi » sur le worker, puis redémarrer ce serveur"
    elif "build" in text and "program" in text:
        hint = "noyau OpenCL refusé par le pilote (compilation en échec)"
    elif "out of memory" in text or "out_of_resources" in text:
        hint = "mémoire GPU insuffisante"
    else:
        hint = "analyse d'essai OpenCL en échec"
    return f"{hint} — {detail}" if detail else hint


def detect_local(run: Callable = subprocess.run, devices: Callable[[], list[str]] | None = None,
                 timeout: int = 60) -> NvencStatus:
    """Disponibilité réelle de l'analyse OpenCL pour le FFmpeg de ce processus (ou de ce conteneur)."""
    try:
        filters = run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return NvencStatus(False, f"FFmpeg introuvable ou bloqué : {exc}", time.time())
    if "program_opencl" not in (filters.stdout or ""):
        return NvencStatus(False, "FFmpeg compilé sans OpenCL (filtre program_opencl absent)", time.time())
    nodes = (devices or (lambda: glob.glob("/dev/nvidia[0-9]*") + glob.glob("/dev/nvidiactl")))()
    if not any(n.endswith("nvidiactl") for n in nodes) or not any(n[len("/dev/nvidia"):].isdigit() for n in nodes):
        return NvencStatus(False, "aucun GPU NVIDIA accessible (périphériques /dev/nvidia* absents)", time.time())
    with tempfile.TemporaryDirectory(prefix="mam-opencl-") as tmp:
        out = os.path.join(tmp, "g.txt")
        try:
            p = run(["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-y", *test_args(pad.kernel_path(), out)],
                    capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return NvencStatus(False, "GPU NVIDIA présent mais analyse d'essai OpenCL bloquée (délai dépassé)", time.time())
        if p.returncode != 0:
            return NvencStatus(False, f"GPU NVIDIA présent mais OpenCL indisponible : {explain_failure(p.stderr or '')}",
                               time.time())
        problem = check_result(open(out).read() if os.path.exists(out) else "")
    if problem:
        return NvencStatus(False, f"GPU NVIDIA présent mais {problem}", time.time())
    return NvencStatus(True, "analyse d'essai OpenCL réussie (résultat vérifié)", time.time())
