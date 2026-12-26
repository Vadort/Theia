"""Traitements des briques de livraison, sans état (testables sans FFmpeg) ; exécutés par le service transcoder du
worker (mam.workflows.media), jamais par le moteur ni sur le manager.

- Correction de sonie : mesure EBU R 128 du mixage principal (comme le PAD), gain linéaire si la crête vraie le
  permet, sinon gain + limiteur de crêtes (suréchantillonné ×4) ; image recopiée, son réencodé dans sa famille de codec.
- Sous-titres : incrustation (libass), piste intégrée (MP4 / MOV : mov_text, MKV : SRT) ou conversion SRT / WebVTT /
  TTML / ASS.
- Plans : changements de plan (score « scene » de FFmpeg sur une image réduite).
- Conformité : politique MediaConch (règles MediaInfo) générée depuis un profil et des règles en clair ; rapport JSON.
- Fichier compagnon : lecture JSON / XML / CSV et correspondance champ ← chemin.
- Condition : comparaisons « gauche opérateur droite » sur des textes rendus (variables).
Les arguments FFmpeg ne viennent que de listes fermées, de nombres et de fichiers du dossier du job."""
from __future__ import annotations

import csv
import io
import json
import math
import re
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape, quoteattr

# --- Correction de sonie -----------------------------------------------------------------------------------------------

LOUDNESS_PRESETS = {
    "ebu_r128": ("EBU R 128 : −23 LUFS, crête −1 dBTP", -23.0, -1.0),
    "cst_rt017": ("France (CST-RT-017, PAD) : −23 LUFS, crête −3 dBTP", -23.0, -3.0),
    "atsc_a85": ("ATSC A/85 (États-Unis) : −24 LKFS, crête −2 dBTP", -24.0, -2.0),
    "streaming": ("Plateformes web / podcast : −16 LUFS, crête −1 dBTP", -16.0, -1.0),
    "music": ("Musique en ligne : −14 LUFS, crête −1 dBTP", -14.0, -1.0),
    "custom": ("Cible personnalisée", None, None),
}
LOUDNESS_CONTAINERS = {"same": "Même conteneur que la source", "mov": "QuickTime (MOV)", "mxf": "MXF OP1a",
                       "mp4": "MP4", "mkv": "Matroska (MKV)", "wav": "WAV (son seul)"}
# extension → (muxer FFmpeg, MIME, codec son par défaut)
_LOUD_MUX = {"mov": ("mov", "video/quicktime", "pcm_s24le"), "mxf": ("mxf", "application/mxf", "pcm_s24le"),
             "mp4": ("mp4", "video/mp4", "aac"), "m4a": ("ipod", "audio/mp4", "aac"), "mkv": ("matroska", "video/x-matroska", "pcm_s24le"),
             "wav": ("wav", "audio/wav", "pcm_s24le"), "mp3": ("mp3", "audio/mpeg", "libmp3lame"),
             "flac": ("flac", "audio/flac", "flac"), "ts": ("mpegts", "video/mp2t", "aac"), "aif": ("aiff", "audio/aiff", "pcm_s24be"),
             "aiff": ("aiff", "audio/aiff", "pcm_s24be")}
# codecs permis par conteneur (sinon : codec par défaut du conteneur)
_LOUD_ALLOWED = {"mxf": ("pcm_s24le", "pcm_s16le"), "wav": ("pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le"),
                 "mp4": ("aac", "ac3", "eac3", "libmp3lame", "alac", "flac", "libopus"), "m4a": ("aac", "alac"),
                 "mp3": ("libmp3lame",), "flac": ("flac",), "aif": ("pcm_s16be", "pcm_s24be"), "aiff": ("pcm_s16be", "pcm_s24be")}
_LOUD_ENCODERS = {"aac": "aac", "mp3": "libmp3lame", "ac3": "ac3", "eac3": "eac3", "flac": "flac", "opus": "libopus",
                  "vorbis": "libvorbis", "alac": "alac"}


def loudness_target(params: dict) -> tuple[float, float]:
    _, target, peak = LOUDNESS_PRESETS[params.get("preset") or "ebu_r128"]
    if target is None:
        target, peak = float(params.get("target", -23)), float(params.get("true_peak", -1))
    return target, peak


def loudness_plan(r128: dict, target: float, peak: float, sample_rate: int | None) -> dict:
    """Gain à appliquer et filtre son : linéaire si la crête vraie après gain reste sous la limite, sinon gain puis
    limiteur de crêtes suréchantillonné ×4 (approche de la crête vraie). ValueError : son absent ou trop faible."""
    integrated = r128.get("integrated")
    if integrated is None or integrated < -70:
        raise ValueError("son absent ou trop faible pour être mesuré (sonie sous −70 LUFS)")
    gain = round(target - integrated, 2)
    tp = r128.get("true_peak")
    peak_after = None if tp is None else tp + gain
    if peak_after is None or peak_after <= peak:
        return {"gain": gain, "method": "linear", "filter": f"volume={gain:.2f}dB", "peak_after": peak_after}
    limit = max(0.0625, min(1.0, 10 ** (peak / 20)))
    sr = int(sample_rate or 48000)
    return {"gain": gain, "method": "limiter", "peak_after": peak_after,
            "filter": f"volume={gain:.2f}dB,aresample=192000,alimiter=limit={limit:.4f}:attack=5:release=50:level=0,"
                      f"aresample={sr}"}


def loudness_output(params: dict, source_ext: str | None) -> tuple[str, str, str]:
    """(extension, muxer, MIME) du fichier corrigé."""
    c = params.get("container") or "same"
    ext = (source_ext or "").lower() if c == "same" else c
    if ext not in _LOUD_MUX:
        ext = "mov"
    muxer, mime, _ = _LOUD_MUX[ext]
    return ext, muxer, mime


def loudness_codec(audio: dict | None, ext: str) -> list[str]:
    """Codec son de sortie : même famille que la source quand le conteneur l'accepte (PCM reste PCM, AAC reste AAC)."""
    name = (audio or {}).get("codec_name") or ""
    enc = name if name.startswith("pcm_") else _LOUD_ENCODERS.get(name, "")
    allowed = _LOUD_ALLOWED.get(ext)
    if not enc or (allowed and enc not in allowed):
        enc = _LOUD_MUX[ext][2]
    args = ["-c:a", enc]
    if enc in ("aac", "libmp3lame", "ac3", "eac3", "libopus", "libvorbis"):
        try:
            br = int((audio or {}).get("bit_rate") or 0)
        except ValueError:
            br = 0
        default = {"aac": 256000, "libmp3lame": 320000, "ac3": 448000, "eac3": 448000, "libopus": 192000, "libvorbis": 256000}[enc]
        args += ["-b:a", str(min(max(br, 96000), 640000) if br else default)]
    return args


def loudness_args(src: str, dst: str, info: dict, plan: dict, ext: str, muxer: str, tc: str | None, threads: int = 2) -> list[str]:
    audio = next((s for s in info.get("streams") or [] if s.get("codec_type") == "audio"), None)
    has_video = any(s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")
                    for s in info.get("streams") or [])
    video = ["-map", "0:v?", "-c:v", "copy"] if has_video and ext not in ("wav", "mp3", "flac", "m4a", "aif", "aiff") else ["-vn"]
    subs = ["-map", "0:s?", "-c:s", "copy"] if ext in ("mkv", "mov", "mp4") else ["-sn"]
    mux = ["-movflags", "+faststart"] if muxer in ("mp4", "mov", "ipod") else []
    return ["-i", src, *video, "-map", "0:a", *subs, "-dn", *loudness_codec(audio, ext), "-af", plan["filter"],
            "-map_metadata", "0", *(["-timecode", tc] if tc and has_video and muxer in ("mov", "mxf", "mp4") else []),
            "-threads", str(max(1, threads)), *mux, "-f", muxer, dst]


# --- Sous-titres -----------------------------------------------------------------------------------------------------

SUB_MODES = {"burn": "Incruster dans l'image (réencodé)", "embed": "Intégrer comme piste (sans réencoder l'image)",
             "convert": "Convertir le fichier de sous-titres"}
SUB_SOURCES = {"last": "Le dernier sous-titre produit (Transcription…)", "asset": "Un média sous-titre de Theia (ID court)",
               "video": "Ceux contenus dans la vidéo (Teletext, CEA-608, piste)"}
SUB_FORMATS = {"srt": "SRT", "vtt": "WebVTT", "ttml": "TTML (EBU-TT / IMSC)", "ass": "ASS",
               "stl": "EBU-STL (diffusion, Teletext)", "scc": "SCC (CEA-608)"}
SUB_EMBED_CONTAINERS = {"same": "Même conteneur que la source (MP4, MOV ou MKV)", "mp4": "MP4", "mov": "QuickTime (MOV)",
                        "mkv": "Matroska (MKV)"}
SUB_POSITIONS = {"bottom": "En bas", "top": "En haut"}
SUB_EXTS = {"srt", "vtt", "ass", "ssa", "stl", "scc"}       # STL et SCC : mam.workflows.subtitle_formats (TTML : en sortie seulement)
SUB_LANGUAGES = {"fra": "Français", "eng": "Anglais", "deu": "Allemand", "spa": "Espagnol", "ita": "Italien",
                 "por": "Portugais", "nld": "Néerlandais", "ara": "Arabe", "zho": "Chinois", "jpn": "Japonais", "und": "Non précisée"}
_SUB_OUT = {"srt": ("srt", "srt", "application/x-subrip"), "vtt": ("webvtt", "webvtt", "text/vtt"),
            "ttml": ("ttml", "ttml", "application/ttml+xml"), "ass": ("ass", "ass", "text/x-ssa"),
            # Passage par SRT, puis écriture par Theia (mam.workflows.subtitle_formats)
            "stl": ("srt", "srt", "application/x-ebu-stl"), "scc": ("srt", "srt", "text/x-scc")}
SUB_WRITTEN = ("stl", "scc")
SUB_TEXT_CODECS = ("subrip", "mov_text", "webvtt", "ass", "ssa", "text", "ttml")
_EMBED_MUX = {"mp4": ("mp4", "video/mp4", "mov_text"), "mov": ("mov", "video/quicktime", "mov_text"),
              "mkv": ("matroska", "video/x-matroska", "srt")}


def has_cues(raw: bytes) -> bool:
    """Le fichier de sous-titres contient-il au moins une réplique ? (SRT / WebVTT : « --> », ASS : « Dialogue: »,
    TTML : <p>). Une transcription sans parole donne un fichier vide, que FFmpeg refuse d'ouvrir."""
    text = raw.decode("utf-8", "replace")
    return "-->" in text or "Dialogue:" in text or "<p" in text


def embedded_subtitles_args(info: dict, src: str, dst: str, page: str = "") -> tuple[list[str], bool] | None:
    """(arguments FFmpeg, horodatage du fichier à retirer) pour extraire en SRT les sous-titres d'une vidéo : Teletext
    (MPEG-TS), piste texte, puis CEA-608 (dans l'image ou en piste). None : la vidéo n'en contient pas."""
    streams = info.get("streams") or []
    subs = [s for s in streams if s.get("codec_type") == "subtitle"]
    out = ["-c:s", "srt", "-f", "srt", dst]
    for n, s in enumerate(subs):
        if s.get("codec_name") == "dvb_teletext":
            return ["-fix_sub_duration", "-txt_format", "text", "-txt_page", page or "subtitle", "-i", src, "-map", f"0:s:{n}", *out], False
    for n, s in enumerate(subs):
        if s.get("codec_name") in (*SUB_TEXT_CODECS, "eia_608"):
            return ["-i", src, "-map", f"0:s:{n}", *out], False
    # CEA-608 dans l'image : ffprobe ne le signale pas toujours ; seul le décodage le dit.
    if any(s.get("codec_type") == "video" and s.get("codec_name") in ("h264", "hevc", "mpeg2video") for s in streams):
        return ["-f", "lavfi", "-i", f"movie={src}[out0+subcc]", "-map", "0:s:0", *out], True
    return None


def subtitle_output(o: dict, source_ext: str | None, profile_container: str | None = None) -> tuple[str, str]:
    """(extension, MIME) du fichier produit ; ValueError si le conteneur ne peut pas porter de piste de sous-titres."""
    if o["mode"] == "convert":
        _, _, mime = _SUB_OUT[o["format"]]
        return o["format"], mime
    if o["mode"] == "embed":
        ext = (source_ext or "").lower() if o["container"] == "same" else o["container"]
        if ext not in _EMBED_MUX:
            raise ValueError(f"conteneur « {ext or '?'} » sans piste de sous-titres possible : choisissez MP4, MOV ou MKV")
        return ext, _EMBED_MUX[ext][1]
    raise ValueError("incrustation : conteneur donné par le profil de sortie")


def subtitles_args(o: dict, src: str | None, sub: str, dst: str, ext: str, enc_parts=None, audio_args=None,
                   threads: int = 2) -> list[str]:
    th = ["-threads", str(max(1, threads))]
    if o["mode"] == "convert":
        codec, muxer, _ = _SUB_OUT[o["format"]]
        return ["-i", sub, "-map", "0:s:0", "-c:s", codec, *th, "-f", muxer, dst]
    if o["mode"] == "embed":
        muxer, _, codec = _EMBED_MUX[ext]
        mux = ["-movflags", "+faststart"] if muxer in ("mp4", "mov") else []
        return ["-i", src, "-i", sub, "-map", "0:v?", "-map", "0:a?", "-map", "1:s:0", "-c", "copy", "-c:s", codec,
                "-metadata:s:s:0", f"language={o['language']}", "-disposition:s:0", "default", "-map_metadata", "0",
                *th, *mux, "-f", muxer, dst]
    # Incrustation : styles d'une liste fermée (taille en points ASS sur une hauteur de référence de 288).
    tail, vcodec = enc_parts
    size = max(8, round(288 * o["text_size"] / 100))
    style = (f"FontName=DejaVu Sans,FontSize={size},Alignment={2 if o['position'] == 'bottom' else 8},"
             f"MarginV={max(0, round(288 * o['margin'] / 100))},Outline={0 if o['box'] else 2},Shadow=0,"
             f"BorderStyle={3 if o['box'] else 1},BackColour=&H80000000")
    vf = ",".join([f"subtitles=filename={sub}:charenc=UTF-8:force_style='{style}'", *tail])
    return ["-i", src, "-map", "0:v:0", "-map", "0:a?", "-sn", "-dn", "-vf", vf, *vcodec, *audio_args, *th, dst]


# --- Plans ---------------------------------------------------------------------------------------------------------------

MAX_MARKERS = 500


# Division par deux exacte sur la carte : une moyenne de pixels, sans crénelage.
HALF_CUDA = "scale_cuda=trunc(iw/4)*2:trunc(ih/4)*2:interp_algo=bilinear,"


def scenes_args(src: str, work: str, threshold: float, threads: int = 2, halves: int = 0) -> list[str]:
    """`halves` : images gardées sur la carte (mam.transcoder.gpu, mode « full ») et divisées par deux, une ou deux fois,
    avant d'en sortir pour l'analyse."""
    shrink = HALF_CUDA * halves + "hwdownload,format=nv12," if halves else ""
    # Toutes les images vont jusqu'à la sortie, seuls les changements de plan sont écrits : si `select` les écartait, une vidéo
    # sans changement de plan n'avancerait jamais aux yeux de la surveillance, qui l'arrêtait à tort au bout de 5 min.
    return ["-i", src, "-map", "0:v:0", "-an", "-sn", "-dn", "-vf",
            f"{shrink}scale=320:-2,select='gte(scene,0)',metadata=mode=print:key=lavfi.scene_score:value={threshold:.3f}:function=greater:file={work}/scenes.txt",
            "-threads", str(max(1, threads)), "-f", "null", "-"]


def parse_scenes(text: str, min_gap: float = 0.5) -> list[float]:
    """Instants (s) des changements de plan, espacés d'au moins `min_gap` secondes."""
    out: list[float] = []
    for line in text.splitlines():
        m = re.search(r"pts_time:([0-9.]+)", line)
        if m:
            t = round(float(m.group(1)), 3)
            if not out or t - out[-1] >= min_gap:
                out.append(t)
            if len(out) >= MAX_MARKERS:
                break
    return out


# --- Conformité (MediaConch) ---------------------------------------------------------------------------------------

TRACKS = ("General", "Video", "Audio", "Text", "Other", "Image", "Menu")
RULE_OPS = {"=": "=", "!=": "!=", "<": "<", "<=": "<=", ">": ">", ">=": ">=", "≠": "!=", "≤": "<=", "≥": ">="}
_RULE_RE = re.compile(r"^(?P<track>[A-Za-z]+)\s+(?P<field>[A-Za-z][\w/]*)\s*(?P<op>!=|<=|>=|=|<|>|≠|≤|≥)\s*(?P<value>.+)$")
_EXIST_RE = re.compile(r"^(?P<track>[A-Za-z]+)(?:\s+(?P<field>[A-Za-z][\w/]*))?\s+(?P<kw>présent|present|existe|exists|absent)$", re.I)
CONFORM_PROFILES = {
    "pad_hd": ("PAD HD (CST-RT-040) : MXF OP1a XDCAM HD422 1080i25, 8 pistes PCM 24 bits", [
        "General Format = MXF", "General Format_Profile = OP-1a", "Video Format = MPEG Video", "Video Width = 1920",
        "Video Height = 1080", "Video FrameRate = 25.000", "Video ScanType = Interlaced", "Video ScanOrder = TFF",
        "Video ChromaSubsampling = 4:2:2", "Video BitRate <= 50000000", "Audio Format = PCM", "Audio SamplingRate = 48000",
        "Audio BitDepth = 24", "General AudioCount = 8"]),
    "web_h264": ("Web : MP4 H.264 4:2:0 8 bits, AAC 48 kHz", [
        "General Format = MPEG-4", "Video Format = AVC", "Video ChromaSubsampling = 4:2:0", "Video BitDepth = 8",
        "Audio Format = AAC", "Audio SamplingRate = 48000"]),
    "prores_hq": ("Mezzanine : QuickTime ProRes 422 HQ, PCM 48 kHz", [
        "General Format = MPEG-4", "General Format_Profile = QuickTime", "Video Format = ProRes",
        "Video Format_Profile = 422 HQ", "Audio Format = PCM", "Audio SamplingRate = 48000"]),
    "dnxhd": ("Mezzanine : MXF DNxHD / DNxHR, PCM 48 kHz 24 bits", [
        "General Format = MXF", "Video Format = VC-3", "Audio Format = PCM", "Audio SamplingRate = 48000",
        "Audio BitDepth = 24"]),
    "custom": ("Règles personnalisées seulement", []),
}
CONFORM_RULES_HELP = ("Une règle par ligne : « Piste Champ Opérateur Valeur », champs MediaInfo (ex. Video Format = AVC, "
                      "Video Width = 1920, Audio SamplingRate >= 48000, General Duration <= 3600000), ou « Text absent », "
                      "« Audio présent ». Pistes : General, Video, Audio, Text. Opérateurs : = != < <= > >=.")


def parse_rules(text: str) -> tuple[list[dict], dict[int, str]]:
    """Règles en clair → [{track, field, op, value, name}] ; erreurs par numéro de ligne (1…)."""
    rules, errors = [], {}
    for i, raw in enumerate((text or "").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _EXIST_RE.match(line)
        if m and m.group("track").capitalize() in TRACKS:
            absent = m.group("kw").lower() == "absent"
            rules.append({"track": m.group("track").capitalize(), "field": m.group("field") or "",
                          "op": "must not exist" if absent else "exists", "value": "", "name": line[:120]})
            continue
        m = _RULE_RE.match(line)
        if not m or m.group("track").capitalize() not in TRACKS:
            errors[i] = f"ligne {i} : « {line[:60]} » (attendu : Piste Champ Opérateur Valeur, ex. Video Format = AVC)"
            continue
        rules.append({"track": m.group("track").capitalize(), "field": m.group("field"), "op": RULE_OPS[m.group("op")],
                      "value": m.group("value").strip()[:200], "name": line[:120]})
    return rules, errors


def policy_xml(name: str, rules: list[dict]) -> str:
    """Politique MediaConch (type « and ») : toutes les règles doivent passer."""
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', f'<policy type="and" name={quoteattr(name[:120])}>']
    for r in rules:
        attrs = f'name={quoteattr(r["name"])} tracktype="{r["track"]}" occurrence="*" operator={quoteattr(r["op"])}'
        if r["field"]:
            attrs += f' value={quoteattr(r["field"])}'
        if r["op"] in ("exists", "must not exist"):
            lines.append(f"  <rule {attrs}/>")
        else:
            lines.append(f"  <rule {attrs}>{escape(r['value'])}</rule>")
    lines.append("</policy>")
    return "\n".join(lines) + "\n"


def parse_mediaconch(text: str) -> dict:
    """Rapport JSON de `mediaconch -mc -fj -pv 1` → {passed, rules: [{name, requested, actual, outcome}], counts}."""
    data = json.loads(text)
    media = ((data.get("MediaConch") or {}).get("media") or [{}])[0]
    rules: list[dict] = []

    def walk(p: dict) -> None:
        for r in p.get("rules") or []:
            rules.append({"name": r.get("name") or r.get("value") or "?", "requested": r.get("requested"),
                          "actual": r.get("actual"), "outcome": r.get("outcome") or "fail"})
        for sub in p.get("policies") or []:
            walk(sub)
    policies = media.get("policies") or []
    for p in policies:
        walk(p)
    failed = [r for r in rules if r["outcome"] == "fail"]
    passed = bool(policies) and all((p.get("outcome") or "fail") == "pass" for p in policies)
    return {"passed": passed, "rules": rules[:200], "failed": len(failed), "total": len(rules),
            "first_failure": failed[0]["name"] if failed else ""}


# --- Fichier compagnon (sidecar) -----------------------------------------------------------------------------------

SIDECAR_FORMATS = {"auto": "D'après l'extension", "json": "JSON", "xml": "XML", "csv": "CSV"}
SIDECAR_MAX = 5 * 1024 * 1024
_MAP_RE = re.compile(r"^(?P<field>[a-z][a-z0-9_]{0,63})\s*=\s*(?P<path>.+)$")


def parse_mapping(text: str) -> tuple[list[tuple[str, str]], dict[int, str]]:
    out, errors = [], {}
    for i, raw in enumerate((text or "").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _MAP_RE.match(line)
        if not m:
            errors[i] = f"ligne {i} : « {line[:60]} » (attendu : champ = chemin, ex. programme = Programme/Titre)"
            continue
        out.append((m.group("field"), m.group("path").strip()[:300]))
    return out, errors


def _local(tag) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _xml_pick(root, path: str):
    """Chemin simple : « Programme/Titre », « //Titre » (n'importe où), « Programme/@id » (attribut)."""
    attr = None
    if "/@" in path or path.startswith("@"):
        path, _, attr = path.rpartition("@")
        path = path.rstrip("/")
    parts = [p for p in path.split("/") if p]
    if path.startswith("//"):
        node = next((e for e in root.iter() if parts and _local(e.tag) == parts[-1]), None)
    else:
        if parts and parts[0] == _local(root.tag):
            parts = parts[1:]
        node = root
        for p in parts:
            m = re.match(r"^(.+?)\[(\d+)\]$", p)
            name, idx = (m.group(1), int(m.group(2)) - 1) if m else (p, 0)
            kids = [c for c in node if _local(c.tag) == name]
            node = kids[idx] if 0 <= idx < len(kids) else None
            if node is None:
                break
    if node is None:
        return None
    if attr is not None:
        return next((v for k, v in node.attrib.items() if _local(k) == attr), None)
    return "".join(node.itertext()).strip()


def sidecar_values(text: str, fmt: str, mapping: list[tuple[str, str]], match_column: str = "", match_value: str = "") -> dict:
    """{champ: valeur ou None} lue dans le fichier compagnon ; ValueError si le fichier est illisible."""
    if len(text) > SIDECAR_MAX:
        raise ValueError("fichier compagnon trop gros (5 Mo au plus)")
    if fmt == "json":
        from mam.workflows.integrations import json_pick
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise ValueError(f"JSON illisible : {exc}") from None
        return {f: _plain(json_pick(data, p)) for f, p in mapping}
    if fmt == "xml":
        if "<!ENTITY" in text or "<!DOCTYPE" in text:
            raise ValueError("XML refusé : déclarations DOCTYPE / ENTITY interdites")
        try:
            root = ET.fromstring(text)
        except ET.ParseError as exc:
            raise ValueError(f"XML illisible : {exc}") from None
        return {f: _xml_pick(root, p) for f, p in mapping}
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    rows = list(csv.DictReader(io.StringIO(text), dialect=dialect))
    if match_column:
        row = next((r for r in rows if (r.get(match_column) or "").strip() == match_value.strip()), None)
    else:
        row = rows[0] if rows else None
    if row is None:
        return {f: None for f, _ in mapping}
    return {f: (row.get(p) or "").strip() or None for f, p in mapping}


def _plain(v):
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)[:2000]
    return v


# --- Condition -----------------------------------------------------------------------------------------------------

COND_OPS = {">=": ">=", "<=": "<=", "!=": "!=", "≠": "!=", "≥": ">=", "≤": "<=", "=": "=", "==": "=", ">": ">", "<": "<",
            "ne contient pas": "not_contains", "contient": "contains", "commence par": "starts", "finit par": "ends"}
_COND_RE = re.compile(r"^(?P<a>.+?)\s+(?P<op>ne contient pas|contient|commence par|finit par|==|>=|<=|!=|≠|≥|≤|=|>|<)\s+(?P<b>.*)$", re.I)
_COND_UNARY = re.compile(r"^(?P<a>.+?)\s+(?P<op>est vide|est renseigné|est renseigne|est vrai|est faux)$", re.I)
COND_MODES = {"all": "Toutes les conditions (ET)", "any": "Au moins une condition (OU)"}
COND_HELP = ("Une condition par ligne, opérateur entouré d'espaces : {var.analyse.loudness} > -23 ; "
             "{var.analyse.duration} <= 60 ; {var.qc.passed} = oui ; {asset.filename} contient PROMO ; "
             "{asset.fields.client} est renseigné. Opérateurs : = != > >= < <= contient, ne contient pas, commence par, "
             "finit par, est vide, est renseigné, est vrai, est faux. Nombres : 12,5 ou 12.5 ; durées HH:MM:SS.")


def parse_conditions(text: str) -> tuple[list[tuple[str, str, str]], dict[int, str]]:
    out, errors = [], {}
    for i, raw in enumerate((text or "").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _COND_UNARY.match(line)
        if m:
            op = m.group("op").lower().replace("renseigne", "renseigné")
            out.append((m.group("a").strip(), {"est vide": "empty", "est renseigné": "not_empty", "est vrai": "true",
                                               "est faux": "false"}[op], ""))
            continue
        m = _COND_RE.match(line)
        if not m:
            errors[i] = f"ligne {i} : « {line[:60]} » (attendu : gauche opérateur droite, ex. {{var.analyse.loudness}} > -23)"
            continue
        out.append((m.group("a").strip(), COND_OPS[m.group("op").lower()], m.group("b").strip()))
    return out, errors


def _num(text: str) -> float | None:
    s = str(text).strip().replace("\u202f", "").replace(" ", "")
    m = re.match(r"^(-?)(\d+):([0-5]?\d):([0-5]?\d(?:[.,]\d+)?)$", s)
    if m:
        v = int(m.group(2)) * 3600 + int(m.group(3)) * 60 + float(m.group(4).replace(",", "."))
        return -v if m.group(1) else v
    try:
        v = float(s.replace(",", "."))
    except ValueError:
        return None
    return v if math.isfinite(v) else None


TRUE_WORDS = {"oui", "true", "vrai", "yes", "1", "ok"}
FALSE_WORDS = {"non", "false", "faux", "no", "0", ""}


def condition_holds(a: str, op: str, b: str) -> bool:
    """Comparaison sur des textes rendus : numérique si les deux côtés sont des nombres (ou des durées), sinon texte
    (majuscules indifférentes)."""
    a, b = str(a).strip(), str(b).strip()
    if op == "empty":
        return a == ""
    if op == "not_empty":
        return a != ""
    if op == "true":
        return a.lower() in TRUE_WORDS
    if op == "false":
        return a.lower() in FALSE_WORDS
    x, y = _num(a), _num(b)
    if op in (">", ">=", "<", "<="):
        if x is None or y is None:
            return False
        return {">": x > y, ">=": x >= y, "<": x < y, "<=": x <= y}[op]
    if op in ("=", "!="):
        if x is not None and y is not None:
            same = abs(x - y) < 1e-9
        elif a.lower() in TRUE_WORDS | FALSE_WORDS and b.lower() in TRUE_WORDS | FALSE_WORDS:
            same = (a.lower() in TRUE_WORDS) == (b.lower() in TRUE_WORDS)
        else:
            same = a.casefold() == b.casefold()
        return same if op == "=" else not same
    al, bl = a.casefold(), b.casefold()
    return {"contains": bl in al, "not_contains": bl not in al, "starts": al.startswith(bl), "ends": al.endswith(bl)}[op]


# --- Empreinte -------------------------------------------------------------------------------------------------------

HASH_ALGOS = {"md5": "MD5", "sha1": "SHA-1", "sha256": "SHA-256", "xxh64": "xxHash64 (rapide)"}


def new_hasher(algo: str):
    import hashlib
    if algo == "xxh64":
        import xxhash
        return xxhash.xxh64()
    if algo not in ("md5", "sha1", "sha256"):
        raise ValueError(f"algorithme inconnu : {algo}")
    return hashlib.new(algo)
