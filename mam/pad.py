"""Profil de livraison PAD (« prêt à diffuser ») pour les stockages de playout : CST-RT-040-TV v1.2 (13/12/2016),
EBU R 103 v3.0 (2020), EBU R 128. Construction des jobs et analyse de conformité, sans état (testable).

Profil appliqué (sources : CST-RT-040 §1.4, §2.1, §2.2.2, §3.1, §3.2 ; EBU R 103 Annexe 1 ; AMWA AS-10) :
- conteneur MXF OP1a, AMWA AS-10 shim HIGH_HD_2014 (métadonnées AS-10 écrites par bmx), essences entrelacées
  image par image (frame wrapping), aucune piste de données SMPTE 436 ;
- vidéo MPEG-2 4:2:2P@HL Long GOP 50 Mbit/s CBR (XDCAM HD422), 1920×1080, 25 images/s entrelacées, trame haute
  en premier, 16:9, BT.709, GOP fermé et constant (12 images, 2 images B au plus) ;
- niveaux vidéo (EBU R 103) : R, G, B (et donc Y, combinaison convexe de R, G, B) entre 20 et 984 en 10 bits
  (5–246 en 8 bits), après filtrage horizontal 1/16·[1 2 3 4 3 2 1] et vertical 1/4·[1 2 1] par trame ; hors
  tolérance si plus de 1 % des pixels de l'image active ;
- audio : 8 pistes AES3 mono, PCM 24 bits 48 kHz. Pistes 1-2 : mixage principal stéréo (impaire = gauche) ; mono
  dupliqué à l'identique ; 5.1 réduit en Lo/Ro (centre et arrières à −3 dB, LFE ignoré). Pistes 3 à 8 : autres
  canaux de la source dans l'ordre, sinon silence ;
- sonie (EBU R 128, CST §2.2.2.3) mesurée sur les pistes 1-2 : programme > 2 min : −23,0 LUFS ± 1,0 LU, LRA ≤ 20 LU ;
  ≤ 2 min : −23,0 LUFS, sonie court terme maximale ≤ −20 LUFS ; crêtes vraies ≤ −3,0 dBTP. Correction autorisée :
  gain linéaire seulement (aucune compression ni limiteur), si les crêtes le permettent ; sinon refus ;
- timecode de début 10:00:00:00 (heure entière, CST §3.1), identique dans le Material Package, le File Source
  Package et le System Item (CST §3.2.1).
Non vérifiable automatiquement (signalé dans chaque rapport) : plage des dialogues en court terme (−30 à −16 LUFS),
qualité subjective, compatibilité du downmix, suppression verticale propre au cadrage, fiche XML de l'éditeur.
"""
import math
import re
from dataclasses import dataclass, field

PROFILE_ID = "pad_cst_rt040"
PROFILE_LABEL = "PAD HD CST-RT-040 v1.2 — MXF OP1a AS-10 HIGH_HD_2014, XDCAM HD422 1080i25, 8 pistes PCM 24 bits"
SHIM = "HIGH_HD_2014"
START_TC = "10:00:00:00"
TRACKS = 8
RATE = 48000
VIDEO_BITRATE = 50_000_000
LOUD_TARGET = -23.0
LOUD_TOL_LONG = 1.0
LOUD_TOL_SHORT = 0.2            # « −23,0 LUFS » pour un programme court : écart d'affichage seulement
SHORT_MAX_SECONDS = 120.0
TRUE_PEAK_MAX = -3.0
SHORT_TERM_MAX_SHORT = -20.0
LRA_MAX = 20.0
GAMUT_LO, GAMUT_HI = 20, 984     # 10 bits (EBU R 103 tableau 1 : « Preferred Min./Max. »)
GAMUT_MAX_RATIO = 0.01
# Compression affine des codes Y'CbCr dans la plage nominale avant conversion RGB (zimg, sans écrêtage dans la zone
# utile) : R16 = R·65535/1024 → seuils 20 et 984 (10 bits) = 1280 et 62976 (16 bits). Y'c = 64 + k·Y', C = 512 + k·(C−512).
K = 876 / 1024
LO16, HI16 = 1280, 62976
H_TAPS, V_TAPS = "1 2 3 4 3 2 1", "1 2 1"
# Masque des pixels hors tolérance : MASK (puissance de 2, sous le maximum de lutrgb) ou 0. Sa moyenne par trame est
# la part de pixels hors tolérance ; réduite d'abord par blocs de 4×2 (moyenne exacte : multiples de 512) pour que
# signalstats n'ait que 1/8 des pixels à traiter. (L'ancien masque « 65535 » valait en fait 65280 après lutrgb :
# part sous-estimée de 0,4 % relatifs.)
MASK = 4096
# Moteurs de l'analyse EBU R 103 : CPU (filtres FFmpeg), ou GPU par OpenCL (noyau mam/pad_r103.cl, même résultat au
# pixel près, vérifié par les tests) quand un GPU NVIDIA est réellement utilisable (mam.transcoder.opencl).
ENGINE_LABELS = {"opencl": "GPU OpenCL (NVIDIA)", "cpu": "CPU"}
KERNEL_FILE = "pad_r103.cl"
OPENCL_DEVICE = "opencl=r103:,device_type=gpu"
LIMITS = [
    "plage des dialogues en sonie court terme (−30 à −16 LUFS, CST §2.2.2.3) : non mesurable sans détection de la parole",
    "qualité subjective de l'image et du son, compatibilité du downmix et phase (CST §2.1.4, §2.2.3) : contrôle humain",
    "suppression verticale selon le format d'image (CST §2.1.2) : dépend du cadrage, non vérifiée",
    "fiche de métadonnées XML et sous-titres STL (CST §3.2.4, §3.2.5) : format propre à chaque éditeur, non produits",
]


# --- Analyse de la source (ffprobe) ------------------------------------------------------------------

def _rate(value: str | None) -> float:
    try:
        num, den = (value or "0/1").split("/")
        return int(num) / int(den) if int(den) else 0.0
    except (ValueError, ZeroDivisionError):
        return 0.0


def video_stream(info: dict) -> dict | None:
    return next((s for s in info.get("streams", []) if s.get("codec_type") == "video"
                 and not (s.get("disposition") or {}).get("attached_pic")), None)


def audio_streams(info: dict) -> list[dict]:
    return [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]


def duration_of(info: dict) -> float:
    try:
        return float((info.get("format") or {}).get("duration") or 0)
    except ValueError:
        return 0.0


def video_conform(v: dict | None) -> list[str]:
    """Écarts entre la vidéo source et le profil (vide : la vidéo peut être recopiée sans réencodage)."""
    if v is None:
        return ["aucune piste vidéo"]
    out = []
    if v.get("codec_name") != "mpeg2video" or v.get("profile") != "4:2:2":
        out.append(f"codec {v.get('codec_name')} {v.get('profile') or ''} (attendu MPEG-2 4:2:2)".strip())
    if (v.get("width"), v.get("height")) != (1920, 1080):
        out.append(f"résolution {v.get('width')}×{v.get('height')} (attendu 1920×1080)")
    if abs(_rate(v.get("r_frame_rate")) - 25.0) > 0.01:
        out.append(f"cadence {v.get('r_frame_rate')} (attendu 25 i/s)")
    if v.get("field_order") != "tt":
        out.append(f"balayage {v.get('field_order') or 'inconnu'} (attendu entrelacé, trame haute en premier)")
    if v.get("pix_fmt") != "yuv422p":
        out.append(f"échantillonnage {v.get('pix_fmt')} (attendu 4:2:2 8 bits)")
    if v.get("color_primaries") != "bt709":
        out.append(f"colorimétrie {v.get('color_primaries') or 'non signalée'} (attendu BT.709)")
    try:
        br = int(v.get("bit_rate") or 0)
    except ValueError:
        br = 0
    if br and abs(br - VIDEO_BITRATE) > 1_000_000:
        out.append(f"débit {br / 1e6:.1f} Mbit/s (attendu 50 Mbit/s)")
    return out


@dataclass
class AudioPlan:
    """Huit sorties mono (expressions pan sur des canaux d'entrée) et texte explicatif."""
    graph: str                  # filtergraph produisant [a1]…[a8] puis [main] (stéréo des pistes 1-2, pour la mesure)
    layout: list[str]           # description de chaque piste
    note: str


def audio_plan(info: dict, gain_db: float = 0.0, measure_only: bool = False) -> AudioPlan | None:
    """Pistes 1-2 : mixage principal ; 3-8 : canaux restants dans l'ordre, sinon silence. None : aucun son."""
    streams = audio_streams(info)
    if not streams:
        return None
    chans: list[tuple[int, int]] = []           # (index audio relatif, canal)
    for i, s in enumerate(streams):
        for c in range(int(s.get("channels") or 1)):
            chans.append((i, c))
    first = int(streams[0].get("channels") or 1)
    vol = f",volume={gain_db:.2f}dB" if abs(gain_db) >= 0.005 else ""
    parts: list[str] = []
    used: set[tuple[int, int]] = set()
    if first >= 6:      # 5.1 (L R C LFE Ls Rs, EBU R 91) : Lo/Ro, centre et arrières à −3 dB, LFE ignoré
        parts.append("[0:a:0]pan=stereo|c0=c0+0.7071*c2+0.7071*c4|c1=c1+0.7071*c2+0.7071*c5[mainsrc]")
        layout_main = "réduction Lo/Ro du 5.1 de la piste source 1"
        extras = list(chans)                       # les 6 canaux discrets suivent sur 3-8
    elif first == 2:
        parts.append("[0:a:0]pan=stereo|c0=c0|c1=c1[mainsrc]")
        layout_main = "stéréo de la piste source 1"
        used |= {(0, 0), (0, 1)}
        extras = [c for c in chans if c not in used]
    elif len(streams) >= 2 and int(streams[1].get("channels") or 1) == 1:
        parts.append("[0:a:0][0:a:1]amerge=inputs=2,pan=stereo|c0=c0|c1=c1[mainsrc]")
        layout_main = "pistes source 1 (gauche) et 2 (droite)"
        used |= {(0, 0), (1, 0)}
        extras = [c for c in chans if c not in used]
    else:
        parts.append("[0:a:0]pan=stereo|c0=c0|c1=c0[mainsrc]")
        layout_main = "mono de la piste source 1, dupliqué à l'identique"
        used |= {(0, 0)}
        extras = [c for c in chans if c not in used]
    if measure_only:
        parts.append("[mainsrc]aresample=48000[main]")
        return AudioPlan(";".join(parts), [], layout_main)
    extras = extras[: TRACKS - 2]
    n_sil = TRACKS - 2 - len(extras)
    # Silence : copie du mixage principal à gain nul (même durée exacte, jamais une source infinie).
    parts.append(f"[mainsrc]aresample=48000{vol},asplit={2 + n_sil}[mL][mR]" + "".join(f"[z{k}]" for k in range(n_sil)))
    parts += ["[mL]pan=mono|c0=c0[a1]", "[mR]pan=mono|c0=c1[a2]"]
    labels = [f"1 : gauche — {layout_main}", f"2 : droite — {layout_main}"]
    by_stream: dict[int, list[int]] = {}
    for i, c in extras:
        by_stream.setdefault(i, []).append(c)
    track = 3
    for i, cs in by_stream.items():
        tags = "".join(f"[s{i}c{c}]" for c in cs)
        parts.append(f"[0:a:{i}]aresample=48000{vol}" + (f",asplit={len(cs)}" if len(cs) > 1 else "") + tags)
        for c in cs:
            parts.append(f"[s{i}c{c}]pan=mono|c0=c{c}[a{track}]")
            labels.append(f"{track} : piste source {i + 1}, canal {c + 1}")
            track += 1
    for k in range(n_sil):
        parts.append(f"[z{k}]pan=mono|c0=0*c0[a{track}]")
        labels.append(f"{track} : silence")
        track += 1
    return AudioPlan(";".join(parts), labels, layout_main)


# --- Vidéo -------------------------------------------------------------------------------------------

SCALE = ("scale=1920:1080:force_original_aspect_ratio=decrease:flags=bicubic{interl},"
         "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1")
COLOR = "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv"
ENCODE = ["-c:v", "mpeg2video", "-pix_fmt", "yuv422p", "-b:v", "50M", "-minrate", "50M", "-maxrate", "50M",
          "-bufsize", "17825792", "-rc_init_occupancy", "17825792", "-g", "12", "-bf", "2",
          "-flags", "+ildct+ilme+cgop", "-sc_threshold", "1000000000", "-intra_vlc", "1", "-non_linear_quant", "1",
          "-dc", "10", "-qmin", "1", "-qmax", "12", "-alternate_scan", "1", "-seq_disp_ext", "always",
          "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]


def video_filter(v: dict) -> tuple[str, str]:
    """Filtre vers 1080i25 TFF 4:2:2 16:9, et explication de la conversion de balayage/cadence."""
    rate = _rate(v.get("r_frame_rate"))
    order = v.get("field_order") or "progressive"
    interlaced = order in ("tt", "bb", "tb", "bt")
    same = (v.get("width"), v.get("height")) == (1920, 1080)
    scale = "" if same and (v.get("sample_aspect_ratio") in (None, "1:1", "0:1")) else SCALE.format(interl=":interl=1" if interlaced else "") + ","
    if interlaced and abs(rate - 25) < 0.01:
        chain = f"{scale}{'fieldorder=tff,' if order in ('bb', 'bt') else ''}setfield=tff"
        note = "source entrelacée 25 i/s : trames conservées" + (" (ordre des trames inversé)" if order in ("bb", "bt") else "")
    elif not interlaced and abs(rate - 50) < 0.01:
        chain = f"{scale}tinterlace=mode=interleave_top,setfield=tff"
        note = "source 50p : deux images successives forment une image entrelacée (1080i25)"
    elif not interlaced and abs(rate - 25) < 0.01:
        chain = f"{scale}setfield=tff"
        note = "source 25p : images transportées en 1080i25 (deux trames d'une même image)"
    else:
        chain = f"{scale}fps=25,setfield=tff"
        note = f"cadence source {v.get('r_frame_rate')} convertie en 25 i/s (images dupliquées ou supprimées) : à vérifier"
    return f"{chain},format=yuv422p,{COLOR}", note


def transcode_args(src: str, out: str, info: dict, gain_db: float, copy_video: bool) -> tuple[list[str], list[str]]:
    """Arguments FFmpeg : flux vidéo MPEG-2 élémentaire (copié ou encodé) + 8 fichiers WAV mono 24 bits.
    Retourne (args, notes)."""
    v = video_stream(info)
    plan = audio_plan(info, gain_db)
    vf_note = "vidéo recopiée sans réencodage (déjà conforme)"
    graph = [plan.graph]
    if copy_video:
        vmap = ["-map", "0:v:0", "-c:v", "copy"]
    else:
        vf, vf_note = video_filter(v)
        graph.insert(0, f"[0:v:0]{vf}[v]")
        vmap = ["-map", "[v]", *ENCODE]
    args = ["-i", src, "-filter_complex", ";".join(graph), *vmap, "-f", "mpeg2video", f"{out}/v.m2v"]
    for t in range(1, TRACKS + 1):
        args += ["-map", f"[a{t}]", "-c:a", "pcm_s24le", "-ar", str(RATE), "-f", "wav", f"{out}/a{t}.wav"]
    return args, [vf_note, *plan.layout]


def wrap_args(out: str, target: str) -> list[str]:
    """raw2bmx : MXF AS-10 HIGH_HD_2014 (bmx vérifie aussi les paramètres vidéo/son exigés par le shim)."""
    return ["-l", f"{out}/bmx.log", "-t", "as10", "--shim-name", SHIM, "-y", START_TC, "-o", target,
            "--mpeg2lg_422p_hl_1080i", f"{out}/v.m2v", *sum((["--wave", f"{out}/a{t}.wav"] for t in range(1, TRACKS + 1)), [])]


def inspect_args(out: str, target: str) -> list[str]:
    """mxf2raw : structure (OP1a, frame wrapping, pistes), métadonnées AS-10, intégrité, timecodes image par image."""
    return ["-l", f"{out}/mxf2raw.log", "--check-complete", "--info", "--as10", "--info-file", f"{out}/qc_info.txt",
            "--all-tc", f"{out}/qc_tc.txt", target]


def loudness_args(src: str, out: str, info: dict, name: str = "r128") -> list[str]:
    """Mesure EBU R 128 du mixage principal (pistes 1-2 du fichier PAD, ou leur équivalent dans la source)."""
    plan = audio_plan(info, measure_only=True)
    graph = f"{plan.graph};[main]ebur128=peak=true:metadata=1,ametadata=print:file={out}/{name}.txt"
    return ["-i", src, "-filter_complex", graph, "-vn", "-f", "null", "-"]


def kernel_path() -> str:
    """Noyau OpenCL de l'analyse R 103, installé avec le paquet (même chemin dans l'image du transcoder et dans les
    conteneurs de jobs, qui utilisent la même image)."""
    from importlib.resources import files
    path = str(files("mam").joinpath(KERNEL_FILE))
    if re.search(r"[:,;\[\]'\\=]", path):                 # caractères spéciaux d'un graphe de filtres FFmpeg
        raise ValueError(f"chemin du noyau OpenCL inutilisable dans un graphe FFmpeg : {path}")
    return path


def _sampler(sample_fps: float) -> str:
    """Au plus `sample_fps` images par seconde, sans jamais dupliquer une image (contrairement à fps=) : avec le
    décodage des seules images clés, deux images clés peuvent être plus espacées que 1/sample_fps."""
    if not sample_fps or sample_fps <= 0:
        return ""
    return f"select='isnan(prev_selected_t)+gte(t-prev_selected_t,{1 / sample_fps:.6g})',"


def _reduce(size: tuple[int, int] | None) -> str:
    """Réduction exacte du masque par blocs de 4×2 (moyenne par surface) si la trame recadrée s'y prête (1080i :
    1912×538 → 478×269) ; sinon aucune (résultat identique, calcul plus long)."""
    if not size:
        return ""
    w, h = size[0] - 8, size[1] // 2 - 2
    return "scale=iw/4:ih/2:flags=area," if w > 0 and h > 0 and w % 4 == 0 and h % 2 == 0 else ""


def gamut_filter(out_file: str, sample_fps: float, engine: str = "cpu", kernel: str | None = None,
                 size: tuple[int, int] | None = None) -> str:
    """EBU R 103 : filtrage par trame, conversion RGB exacte, part des pixels hors 20–984 par trame.
    Moteur « cpu » : filtres FFmpeg (zimg pour la conversion) ; « opencl » : noyau mam/pad_r103.cl sur le GPU (même
    calcul, même résultat au pixel près). Bords exclus (effet du filtre), hors image active au sens de R 103."""
    sample = _sampler(sample_fps)
    tail = f"crop=iw-8:ih-2:4:1,{_reduce(size)}" if engine == "opencl" else ""
    stats = f"signalstats,metadata=print:key=lavfi.signalstats.YAVG:file={out_file}"
    if engine == "opencl":
        return (f"[0:v:0]{sample}format=yuv422p10le,separatefields,format=yuv422p16le,extractplanes=y+u+v[r103y][r103u][r103v];"
                "[r103y]hwupload[r103gy];[r103u]hwupload[r103gu];[r103v]hwupload[r103gv];"
                f"[r103gy][r103gu][r103gv]program_opencl=source={kernel or kernel_path()}:kernel=r103:inputs=3,"
                # plage complète déclarée (comme zscale sur CPU) : aucune conversion de plage avant signalstats
                f"hwdownload,format=gray16le,setparams=range=pc,{tail}{stats}")
    out16 = f"if(lt(val,{LO16})+gt(val,{HI16}),{MASK},0)"
    conv = lambda mode: ":".join(f"{p}m='{H_TAPS if mode == 'row' else V_TAPS}':{p}rdiv=1/{16 if mode == 'row' else 4}:{p}mode={mode}" for p in range(3))
    return (f"[0:v:0]{sample}format=yuv422p10le,separatefields,convolution={conv('row')},convolution={conv('column')},"
            f"crop=iw-8:ih-2:4:1,lutyuv=y='64+val*{K}':u='512+(val-512)*{K}':v='512+(val-512)*{K}',"
            "zscale=matrixin=709:rangein=limited:range=full:filter=bilinear,format=gbrp16le,"
            f"lutrgb=r='{out16}':g='{out16}':b='{out16}',extractplanes=r+g+b[gr][gg][gb];"
            f"[gr][gg]blend=all_mode=lighten[grg];[grg][gb]blend=all_mode=lighten,{_reduce(size)}{stats}")


def qc_args(target: str, out: str, info: dict, sample_fps: float, engine: str = "cpu", threads: int | None = None,
            kernel: str | None = None) -> list[str]:
    """Une passe FFmpeg sur le fichier final : niveaux vidéo et sonie (tout le programme).
    Échantillonnage (sample_fps > 0) : seules les images clés sont décodées, une par seconde au plus analysée.
    `threads` : fils de décodage et de filtrage (CPU du conteneur) ; moteur « opencl » : GPU (voir gamut_filter)."""
    plan = audio_plan(info, measure_only=True)
    v = video_stream(info) or {}
    size = (int(v["width"]), int(v["height"])) if v.get("width") and v.get("height") else None
    graph = (gamut_filter(f"{out}/qc_gamut.txt", sample_fps, engine, kernel, size) + ";" + plan.graph
             + f";[main]ebur128=peak=true:metadata=1,ametadata=print:file={out}/qc_r128.txt")
    pre: list[str] = []
    if threads:
        pre += ["-filter_complex_threads", str(threads), "-threads", str(threads)]
    if engine == "opencl":
        pre += ["-init_hw_device", OPENCL_DEVICE, "-filter_hw_device", "r103"]
    if sample_fps and sample_fps > 0:
        pre += ["-skip_frame:v", "nokey"]
    return [*pre, "-i", target, "-filter_complex", graph, "-f", "null", "-"]


# --- Lecture des mesures -----------------------------------------------------------------------------

def parse_r128(text: str) -> dict:
    """Dernière valeur intégrée (I, LRA), maximum court terme (S) et crête vraie maximale (dBTP)."""
    integ = lra = None
    s_max = -math.inf
    tp_max = 0.0
    for line in text.splitlines():
        key, _, val = line.partition("=")
        try:
            num = float(val)
        except ValueError:
            continue
        if key == "lavfi.r128.I":
            integ = num
        elif key == "lavfi.r128.LRA":
            lra = num
        elif key == "lavfi.r128.S":
            s_max = max(s_max, num)
        elif key == "lavfi.r128.true_peak":
            tp_max = max(tp_max, num)
    tp_db = 20 * math.log10(tp_max) if tp_max > 0 else -math.inf
    return {"integrated": integ, "lra": lra, "short_term_max": s_max if s_max > -math.inf else None,
            "true_peak": tp_db if tp_db > -math.inf else None}


def parse_gamut(text: str, sample_fps: float, max_ratio: float = GAMUT_MAX_RATIO) -> dict:
    """Part des pixels hors gamut par trame ; trame la plus fautive et instant (secondes) correspondant."""
    ratios: list[tuple[float, float]] = []
    pts = 0.0
    for line in text.splitlines():
        if line.startswith("frame:"):
            m = re.search(r"pts_time:([0-9.]+)", line)
            pts = float(m.group(1)) if m else pts
        elif line.startswith("lavfi.signalstats.YAVG="):
            ratios.append((float(line.split("=", 1)[1]) / MASK, pts))
    if not ratios:
        return {"fields": 0, "max_ratio": None, "over": 0, "worst_time": None}
    worst = max(ratios)
    return {"fields": len(ratios), "max_ratio": worst[0], "over": sum(1 for r, _ in ratios if r > max_ratio),
            "worst_time": worst[1], "sample_fps": sample_fps}


def parse_mxf_info(text: str) -> dict:
    """Champs utiles du rapport texte de mxf2raw --info --as10."""
    kinds = re.findall(r"essence_kind\s*:\s*(\w+)", text)
    return {
        "op1a": bool(re.search(r"op_label\s*:\s*OP1A", text)),
        "frame_wrapped": bool(re.search(r"frame_wrapped\s*:\s*true", text)),
        "shim": (re.search(r"shim_name\s*:\s*(\S+)", text) or [None, None])[1],
        "material_tc": (re.search(r"material\s*:\s*(\d\d:\d\d:\d\d[:;]\d\d)", text) or [None, None])[1],
        "file_source_tc": (re.search(r"file_source\s*:\s*(\d\d:\d\d:\d\d[:;]\d\d)", text) or [None, None])[1],
        "pictures": kinds.count("Picture"), "sounds": kinds.count("Sound"),
        "others": len([k for k in kinds if k not in ("Picture", "Sound")]),
        "essence": (re.search(r"essence_type\s*:\s*(MPEG_2\S*)", text) or [None, None])[1],
    }


def first_system_tc(text: str) -> str | None:
    """Timecode du System Item (colonne « sys user ») de la première image, d'après mxf2raw --all-tc."""
    for line in text.splitlines():
        if line.startswith("#") or not line.strip():
            continue
        cols = line.split()
        return cols[9] if len(cols) > 9 and cols[9] != "__:__:__:__" else None
    return None


# --- Décisions et rapport ----------------------------------------------------------------------------

def loudness_gain(m: dict, duration: float) -> tuple[float, str | None]:
    """Gain linéaire à appliquer pour atteindre −23 LUFS, ou raison du refus (correction impossible sans limiteur)."""
    integ = m.get("integrated")
    if integ is None or integ < -70:
        return 0.0, "aucun son mesurable sur le mixage principal (pistes 1-2)"
    short = duration <= SHORT_MAX_SECONDS
    tol = LOUD_TOL_SHORT if short else LOUD_TOL_LONG
    gain = 0.0 if abs(integ - LOUD_TARGET) <= tol else round(LOUD_TARGET - integ, 2)
    tp = m.get("true_peak")
    if tp is not None and tp + gain > TRUE_PEAK_MAX + 1e-9:
        return gain, (f"sonie {integ:.1f} LUFS : un gain de {gain:+.1f} dB porterait les crêtes vraies à {tp + gain:.1f} dBTP "
                      f"(maximum {TRUE_PEAK_MAX:.1f}) — correction impossible sans limiteur, à reprendre au mixage")
    smax = m.get("short_term_max")
    if short and smax is not None and smax + gain > SHORT_TERM_MAX_SHORT + 1e-9:
        return gain, (f"programme court : sonie court terme maximale {smax + gain:.1f} LUFS après correction "
                      f"(maximum {SHORT_TERM_MAX_SHORT:.0f}) — à reprendre au mixage")
    lra = m.get("lra")
    if not short and lra is not None and lra > LRA_MAX:
        return gain, f"plage de sonie (LRA) {lra:.1f} LU > {LRA_MAX:.0f} LU — à reprendre au mixage (un gain ne la change pas)"
    return gain, None


def _check(key, label, expected, actual, ok, ref) -> dict:
    return {"key": key, "label": label, "expected": expected, "actual": actual, "ok": bool(ok), "ref": ref}


def evaluate(probe: dict, mxf: dict | None, system_tc: str | None, gamut: dict | None, loud: dict | None,
             duration_expected: float | None) -> list[dict]:
    """Contrôles de conformité du fichier final, dans l'ordre d'affichage."""
    checks: list[dict] = []
    v = video_stream(probe)
    a = audio_streams(probe)
    if mxf is not None:
        checks.append(_check("container", "Conteneur", "MXF OP1a, essences image par image",
                             f"{'OP1a' if mxf['op1a'] else 'autre motif'}, {'frame wrapping' if mxf['frame_wrapped'] else 'clip wrapping'}",
                             mxf["op1a"] and mxf["frame_wrapped"], "CST §3.1, §3.2.1"))
        checks.append(_check("as10", "AMWA AS-10", f"shim {SHIM}", mxf["shim"] or "absent", mxf["shim"] == SHIM, "CST §3.2.1"))
        checks.append(_check("tracks", "Pistes", "1 vidéo, 8 son, aucune piste de données (SMPTE 436)",
                             f"{mxf['pictures']} vidéo, {mxf['sounds']} son, {mxf['others']} autre(s)",
                             mxf["pictures"] == 1 and mxf["sounds"] == TRACKS and mxf["others"] == 0, "CST §3.2.1, §3.2.3"))
        tcs = {mxf["material_tc"], mxf["file_source_tc"], system_tc}
        checks.append(_check("timecode", "Timecode de début", f"{START_TC} (Material, Source, System Item)",
                             f"{mxf['material_tc'] or '—'} / {mxf['file_source_tc'] or '—'} / {system_tc or '—'}",
                             tcs == {START_TC}, "CST §3.1, §3.2.1"))
    issues = video_conform(v)
    checks.append(_check("video", "Vidéo", "MPEG-2 4:2:2P@HL 50 Mbit/s, 1920×1080, 25 i/s entrelacées TFF, 4:2:2, BT.709",
                         "conforme" if not issues else " ; ".join(issues), not issues, "CST §1.4.2, §2.1.1 ; AS-10"))
    if v is not None:
        dar = v.get("display_aspect_ratio")
        checks.append(_check("aspect", "Format d'image", "16:9", dar or "inconnu", dar == "16:9", "CST §2.1.1"))
    audio_ok = len(a) == TRACKS and all(s.get("codec_name") == "pcm_s24le" and int(s.get("sample_rate") or 0) == RATE
                                         and int(s.get("channels") or 0) == 1 for s in a)
    checks.append(_check("audio", "Audio", "8 pistes mono PCM 24 bits 48 kHz",
                         f"{len(a)} piste(s) : " + ", ".join(sorted({f"{s.get('codec_name')} {s.get('sample_rate')} Hz {s.get('channels')} can." for s in a})) if a else "aucune",
                         audio_ok, "CST §2.2.2.5, §3.2.3"))
    if duration_expected:
        got = duration_of(probe)
        checks.append(_check("duration", "Durée", f"{duration_expected:.2f} s (source)", f"{got:.2f} s",
                             abs(got - duration_expected) <= max(0.1, duration_expected * 0.002), "intégrité"))
    if gamut is not None:
        r = gamut.get("max_ratio")
        sample = gamut.get("sample_fps")
        how = "toutes les images" if not sample else f"images clés, {sample:g} par seconde au plus"
        checks.append(_check("levels", "Niveaux vidéo (EBU R 103)",
                             f"R, G, B dans 20–984 (10 bits) ; ≤ 1 % de pixels hors tolérance par trame",
                             "non mesuré" if r is None else (f"{r * 100:.2f} % au pire" + (f" à {gamut['worst_time']:.1f} s" if gamut.get('worst_time') is not None else "")
                                                             + f", {gamut['over']} trame(s) hors tolérance sur {gamut['fields']} analysées ({how})"),
                             r is not None and gamut["over"] == 0, "CST §2.1.3 ; EBU R 103 v3.0"))
    if loud is not None:
        d = duration_of(probe) or (duration_expected or 0)
        short = d <= SHORT_MAX_SECONDS
        integ, tp, lra, smax = loud.get("integrated"), loud.get("true_peak"), loud.get("lra"), loud.get("short_term_max")
        tol = LOUD_TOL_SHORT if short else LOUD_TOL_LONG
        checks.append(_check("loudness", "Sonie intégrée (EBU R 128)",
                             f"−23,0 LUFS{' ± 1,0 LU' if not short else ''} ({'programme court' if short else 'programme long'})",
                             "non mesurée" if integ is None else f"{integ:.1f} LUFS",
                             integ is not None and abs(integ - LOUD_TARGET) <= tol + 1e-9, "CST §2.2.2.3"))
        checks.append(_check("true_peak", "Crêtes vraies", "≤ −3,0 dBTP", "—" if tp is None else f"{tp:.1f} dBTP",
                             tp is None or tp <= TRUE_PEAK_MAX + 1e-9, "CST §2.2.2.2"))
        if short:
            checks.append(_check("short_term", "Sonie court terme maximale", "≤ −20,0 LUFS",
                                 "—" if smax is None else f"{smax:.1f} LUFS", smax is None or smax <= SHORT_TERM_MAX_SHORT + 1e-9, "CST §2.2.2.3"))
        else:
            checks.append(_check("lra", "Plage de sonie (LRA)", "≤ 20,0 LU", "—" if lra is None else f"{lra:.1f} LU",
                                 lra is None or lra <= LRA_MAX + 1e-9, "CST §2.2.2.3"))
    return checks


def analysis_info(engine: str, reason: str | None = None, fallback: str | None = None) -> dict:
    """Moteur de l'analyse EBU R 103 d'un envoi, affiché dans son rapport : « GPU OpenCL (NVIDIA) » ou « CPU »."""
    info = {"engine": engine, "label": ENGINE_LABELS.get(engine, engine)}
    if reason:
        info["reason"] = reason
    if fallback:
        info["fallback"] = fallback
    return info


def report(checks: list[dict], mode: str, notes: list[str], corrections: list[str], analysis: dict | None = None) -> dict:
    rep = {"profile": PROFILE_ID, "profile_label": PROFILE_LABEL, "conform": all(c["ok"] for c in checks), "mode": mode,
           "checks": checks, "notes": notes, "corrections": corrections, "limits": LIMITS}
    if analysis:
        rep["analysis"] = analysis
    return rep


def estimate_final_bytes(duration: float) -> int:
    """Taille du fichier PAD : vidéo 50 Mbit/s + 8 pistes PCM 24 bits 48 kHz (+2 % d'encapsulation)."""
    return int(max(duration, 1) * (VIDEO_BITRATE / 8 + TRACKS * RATE * 3) * 1.02)


# --- Réglage de l'analyse (Paramètres → Contrôle PAD) ------------------------------------------------------

QC_SETTINGS_KEY = "pad_qc"
QC_ENGINES = ("auto", "cpu")      # auto : GPU OpenCL si réellement utilisable, sinon CPU ; cpu : CPU imposé
QC_FPS_MAX = 25.0


def qc_settings(value: dict | None, default_fps: float) -> dict:
    """Réglage effectif : {"engine": auto | cpu, "fps": images analysées par seconde (0 : toutes), "short_all":
    toutes les images des programmes courts (≤ 2 min)}. Valeurs invalides ramenées aux valeurs par défaut."""
    value = value if isinstance(value, dict) else {}
    engine = value.get("engine") if value.get("engine") in QC_ENGINES else "auto"
    try:
        fps = float(value.get("fps", default_fps))
    except (TypeError, ValueError):
        fps = default_fps
    if not 0 <= fps <= QC_FPS_MAX:
        fps = max(0.0, min(QC_FPS_MAX, default_fps))
    return {"engine": engine, "fps": fps, "short_all": bool(value.get("short_all", False))}


def get_qc_settings(db, default_fps: float) -> dict:
    from mam.models import AppSetting
    row = db.get(AppSetting, QC_SETTINGS_KEY)
    return qc_settings(row.value if row else None, default_fps)


def sample_rate(settings: dict, duration: float) -> float:
    """Images analysées par seconde pour ce programme (0 : toutes)."""
    if settings["short_all"] and duration <= SHORT_MAX_SECONDS:
        return 0.0
    return settings["fps"]
