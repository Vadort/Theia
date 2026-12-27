"""Travaux média regroupés : moins de décodages et de compressions sur les longues vidéos.

1. **Encodages qui se suivent** (Transcoder, Convertir, Incruster, Agrandir, Réduire, puis l'une d'elles) : la première
   brique n'encode rien, elle confie son traitement à la suivante, qui fait tout en un seul passage FFmpeg (filtres mis
   bout à bout). Une compression de moins : plus rapide, et image plus fidèle. Seulement si personne d'autre ne peut lire
   le fichier intermédiaire (`next_encode`) ; dans le doute, les briques restent séparées.
2. **Analyses d'un même fichier** (flashs, contrôle qualité, silences et noirs, changements de plan, sonie) : la première qui démarre fait
   aussi celles que l'exécution atteindra à coup sûr (`sure_nodes`), en un seul décodage. Les arguments de chaque analyse
   sont inchangés, donc ses résultats aussi ; les briques suivantes trouvent leur résultat prêt.

Échec d'un passage regroupé : tout est refait séparément, comme sans regroupement (mam.workflows.media).
WORKFLOW_GROUPING=0 désactive les deux."""
from __future__ import annotations

import json
import re

# Brique → traitement réencodé qui peut être confié à la suivante, ou recevoir le précédent.
ENCODE_BRICKS = {"media.convert": "convert", "media.overlay": "overlay", "media.upscale": "upscale", "media.downscale": "downscale",
                 "media.transcode": "transcode"}
FINAL_BRICKS = ENCODE_BRICKS
MAX_CHAIN = 4
MAX_ANALYSES = 4
_LABEL = re.compile(r"\[([a-z]\w*)\]")
_INPUT = re.compile(r"\[(\d+):v\]")


# --- Graphe ---------------------------------------------------------------------------------------------------------

def _edges(graph: dict, key: str, node_id: str) -> list[dict]:
    return [e for e in (graph or {}).get("edges") or [] if e.get(key) == node_id]


def _closure(graph: dict, node_id: str, a: str, b: str) -> set[str]:
    seen, todo = set(), [node_id]
    while todo:
        for e in _edges(graph, a, todo.pop()):
            if e[b] not in seen:
                seen.add(e[b])
                todo.append(e[b])
    return seen


def downstream(graph: dict, node_id: str) -> set[str]:
    """Briques placées après celle-ci."""
    return _closure(graph, node_id, "from", "to")


def _node(graph: dict, node_id: str) -> dict | None:
    return next((n for n in (graph or {}).get("nodes") or [] if n.get("id") == node_id), None)


def next_encode(graph: dict, node_id: str) -> dict | None:
    """Brique qui peut faire le traitement de `node_id` en même temps que le sien : seule suite, qui n'attend rien d'autre
    et part de son fichier. None si le fichier intermédiaire ou les variables de la brique peuvent servir ailleurs."""
    node = _node(graph, node_id)
    out = _edges(graph, "from", node_id)
    if node is None or node.get("brick") not in ENCODE_BRICKS or node.get("routes") or len(out) != 1 or (out[0].get("port") or "out") != "out":
        return None
    after = _node(graph, out[0]["to"])
    if (after is None or after.get("brick") not in FINAL_BRICKS or (after.get("params") or {}).get("source") != "last"
            or len(_edges(graph, "to", after["id"])) != 1):
        return None
    alias = node.get("alias")
    if alias and any(f"var.{alias}." in json.dumps(n, ensure_ascii=False) for n in graph["nodes"] if n is not node):
        return None
    # Branche parallèle qui prend « le dernier fichier produit » : elle pourrait tomber sur celui-ci.
    related = {node_id, after["id"]} | _closure(graph, node_id, "to", "from") | _closure(graph, node_id, "from", "to")
    for n in graph["nodes"]:
        # « sub_source » (Sous-titres) : le dernier fichier de sous-titres, jamais une vidéo.
        if n["id"] not in related and any(v == "last" for k, v in (n.get("params") or {}).items() if k != "sub_source"):
            return None
    return after


def previous_of(graph: dict, node_id: str) -> str | None:
    before = _edges(graph, "to", node_id)
    return before[0]["from"] if len(before) == 1 else None


def sure_nodes(graph: dict, node_id: str) -> set[str]:
    """Briques atteintes après `node_id` quelle que soit la sortie prise (« Échec » mis à part)."""
    from mam.workflows.bricks import brick_of
    from mam.workflows.flow import ERROR_PORT, node_outputs
    memo: dict[str, set[str]] = {}

    def visit(nid: str) -> set[str]:
        if nid in memo:
            return memo[nid]
        node = _node(graph, nid) or {}
        ports = [k for k, _ in node_outputs(brick_of(node.get("brick")), node) if k != ERROR_PORT]
        branches = []
        for port in ports:
            reached: set[str] = set()
            for e in _edges(graph, "from", nid):
                if (e.get("port") or "out") == port:
                    reached |= {e["to"]} | visit(e["to"])
            branches.append(reached)
        memo[nid] = set.intersection(*branches) if branches else set()
        return memo[nid]
    return visit(node_id)


# --- Réglages compatibles -------------------------------------------------------------------------------------------

def merge_audio(first: dict, second: dict) -> dict | None:
    """Réglages du second encodage, avec ce que le premier faisait au son ; None s'ils se contredisent."""
    if second["audio_codec"] == "none":
        return dict(second)
    if second["audio_codec"] == "copy":
        return None
    out = dict(second)
    if first["audio_codec"] == "none":
        return {**out, "audio_codec": "none"}
    for key, neutral in (("channels", "keep"), ("loudness", "none"), ("sample_rate", "keep")):
        a, b = first.get(key, neutral), second.get(key, neutral)
        if a != neutral and b != neutral and a != b and key != "sample_rate":
            return None
        if b == neutral:
            out[key] = a
    return out


def _whole_picture(enc: dict) -> bool:
    """« Transcoder » en premier : image réencodée, média entier, toutes les pistes son (sinon la suite lirait autre chose)."""
    return enc["video_codec"] not in ("none", "copy") and not enc["trim_start"] and not enc["trim_duration"] and enc["audio_tracks"] == "all"


def can_group(first: dict, second_op: str, second: dict) -> bool:
    """`first` : traitement nettoyé (media_ops.clean_op) ; `second` : le suivant, ou les options d'un Transcoder."""
    enc = second if second_op == "transcode" else second["enc"]
    if first["op"] == "transcode" and not _whole_picture(first["enc"]):
        return False
    if first["enc"]["video_codec"] == "xdcam":            # intermédiaire entrelacé : lu autrement par la brique suivante
        return False
    if any(o.get("color") == "hdr_sdr" for o in (first, second)):       # conversion faite par la carte graphique : gardée à part
        return False
    if second_op == "transcode" and (enc["video_codec"] in ("none", "copy") or enc["trim_start"] or enc["trim_duration"]):
        return False
    return merge_audio(first["enc"], enc) is not None


# --- Arguments FFmpeg -----------------------------------------------------------------------------------------------

def _split(args: list[str]) -> tuple[list[str], str, list[str]]:
    """(entrées, graphe vidéo de [0:v:0] à [vout], reste) d'un traitement."""
    cut = max(i for i, a in enumerate(args) if a == "-i") + 2
    inputs, rest = args[:cut], list(args[cut:])
    if "-filter_complex" in rest:
        i = rest.index("-filter_complex")
        return inputs, rest[i + 1], rest[:i] + rest[i + 2:]
    chain = "null"
    if "-vf" in rest:
        i = rest.index("-vf")
        chain = rest[i + 1]
        del rest[i:i + 2]
    return inputs, f"[0:v:0]{chain}[vout]", ["[vout]" if a == "0:v:0" else a for a in rest]


def join_encodes(first: list[str], second: list[str], n: int = 0) -> list[str]:
    """Un seul passage pour deux traitements : l'image filtrée par le premier entre dans les filtres du second, encodée une
    fois avec les réglages du second. Le son est lu dans la source. `n` : rang, pour des noms de flux uniques."""
    in1, graph1, _ = _split(first)
    in2, graph2, rest = _split(second)
    extra = in2[in2.index("-i") + 2:]
    shift = in1.count("-i") - 1
    graph1 = _LABEL.sub(lambda m: f"[g{n}{m.group(1)}]", graph1)
    graph2 = _INPUT.sub(lambda m: f"[{int(m.group(1)) + shift}:v]", graph2).replace("[0:v:0]", f"[g{n}vout]")
    return [*in1, *extra, "-filter_complex", f"{graph1};{graph2}", *rest]


def preview(args: list[str], dst: str) -> list[str]:
    """Même traitement, limité à une seconde : le fichier obtenu dit exactement ce que la brique suivante aurait lu."""
    return [*args[:-1], "-t", "1", dst]


def join_analyses(parts: list[list[str]]) -> list[str] | None:
    """Une seule lecture de la source pour plusieurs analyses « -i source … -f null - » : une sortie par analyse, avec ses
    propres filtres. None si l'une lit la source autrement (images clés seulement…)."""
    if any(p[0] != "-i" or p[1] != parts[0][1] or p.count("-i") != 1 for p in parts):
        return None
    return parts[0][:2] + [a for p in parts for a in p[2:]]
