"""Rapport de livraison d'une exécution de workflow (brique « Rapport », option du Send to) : identité du média,
propriétés techniques, sonie, contrôle qualité, défauts, PSE, conformité, empreintes, marqueurs, étapes.

Deux formats, sans dépendance : HTML autonome (styles intégrés, aucun script ni ressource externe) et PDF 1.4 écrit
directement (polices standard Helvetica, codage WinAnsi : accents français ; pages A4)."""
from __future__ import annotations

import html
import zlib
from datetime import datetime

STATUS_LABELS = {"succeeded": "terminée", "failed": "en échec", "skipped": "ignorée", "cancelled": "annulée",
                 "running": "en cours", "on_hold": "en pause", "ready": "prête", "waiting": "en attente"}


def _fmt(v) -> str:
    if v is None or v == "":
        return "—"
    if isinstance(v, bool):
        return "oui" if v else "non"
    if isinstance(v, float):
        return f"{v:g}"
    if isinstance(v, (list, tuple)):
        return ", ".join(_fmt(x) for x in v) or "—"
    return str(v)


def _tc(seconds) -> str:
    try:
        s = max(0.0, float(seconds))
    except (TypeError, ValueError):
        return "—"
    return f"{int(s // 3600):02d}:{int(s // 60 % 60):02d}:{s % 60:06.3f}"


def build(asset, steps: list, workflow_name: str, run_id: str, now: datetime, title: str, include_steps: bool = True,
          markers: list | None = None, clip: dict | None = None) -> dict:
    """Contenu du rapport : {title, subtitle, verdict, sections: [{title, rows: [(libellé, valeur, état)]}], steps}.
    `steps` : étapes de l'exécution (objets WorkflowStep ou dicts brick / status / output / error / label)."""
    from mam.workflows.bricks import brick_of

    def get(s, k):
        return s.get(k) if isinstance(s, dict) else getattr(s, k, None)
    sections: list[dict] = []
    ident = [("Titre", asset.title if asset else "—", None), ("ID court", asset.code if asset else "—", None),
             ("Fichier", asset.filename if asset else "—", None),
             ("Durée", _tc(asset.duration_seconds) if asset and asset.duration_seconds else "—", None),
             ("Taille", f"{asset.size_bytes / 1024 ** 2:.1f} Mo" if asset and asset.size_bytes else "—", None),
             ("Workflow", workflow_name or "—", None), ("Exécution", run_id or "—", None),
             ("Date du rapport", now.strftime("%d/%m/%Y %H:%M:%S %Z").strip(), None)]
    if clip:
        ident.insert(4, ("Subclip", f"{clip.get('title') or ''} : {_tc(clip['tc_in'])} → {_tc(clip['tc_out'])} "
                                    f"({clip['tc_out'] - clip['tc_in']:.3f} s)", None))
    sections.append({"title": "Média", "rows": ident})
    verdicts: list[bool] = []
    done = [s for s in steps if get(s, "status") == "succeeded"]
    for s in done:
        brick, out = get(s, "brick"), get(s, "output") or {}
        if brick == "media.analyze":
            v = out.get("vars") or {}
            keys = [("Conteneur", "container"), ("Codec vidéo", "video_codec"), ("Résolution", "resolution"), ("Cadence", "fps"),
                    ("Balayage", "scan"), ("Chroma", "chroma"), ("Profondeur (bits)", "bit_depth"), ("HDR", "hdr_format"),
                    ("Timecode de départ", "timecode"), ("Pistes son", "audio_layout"), ("Codec son", "audio_codec"),
                    ("Fréquence", "sample_rate"), ("Débit (kbit/s)", "bitrate_kbps"), ("Sonie intégrée (LUFS)", "loudness"),
                    ("Crête vraie (dBTP)", "true_peak"), ("Plage de sonie (LU)", "lra")]
            sections.append({"title": "Propriétés techniques", "rows": [(lbl, _fmt(v.get(k)), None) for lbl, k in keys if k in v]})
        elif brick == "media.loudness":
            ln = out.get("loudness") or {}
            ok = bool(ln.get("ok"))
            verdicts.append(ok)
            sections.append({"title": "Correction de sonie", "rows": [
                ("Cible", f"{_fmt(ln.get('target'))} LUFS, crête ≤ {_fmt(ln.get('true_peak_max'))} dBTP", None),
                ("Avant", f"{_fmt(ln.get('loudness_before'))} LUFS · crête {_fmt(ln.get('true_peak_before'))} dBTP", None),
                ("Gain appliqué", f"{ln.get('gain_db', 0):+.1f} dB ({'linéaire' if ln.get('method') == 'linear' else 'avec limiteur de crêtes'})", None),
                ("Après", f"{_fmt(ln.get('loudness_after'))} LUFS · crête {_fmt(ln.get('true_peak_after'))} dBTP", ok),
            ]})
        elif brick in ("media.qc", "media.detect", "media.conform") and isinstance(out.get("report"), dict):
            rep = out["report"]
            checks = rep.get("checks") or []
            ok = bool(rep.get("passed", all(c.get("ok") for c in checks)))
            verdicts.append(ok)
            name = {"media.qc": "Contrôle qualité", "media.detect": "Silences, noirs et images figées",
                    "media.conform": "Conformité de livraison"}[brick]
            if rep.get("profile"):
                name += f" — {rep['profile']}"
            rows = []
            for c in checks[:120]:
                val = c.get("value")
                if isinstance(val, list) and val and isinstance(val[0], (list, tuple)):
                    val = ", ".join(f"{_tc(a)} ({b - a:.1f} s)" for a, b in val[:8]) + (" …" if len(val) > 8 else "")
                exp = c.get("expected")
                rows.append((c.get("label") or c.get("key") or "?", f"{_fmt(val)}" + (f"  (attendu : {_fmt(exp)})" if exp not in (None, "") else ""),
                             bool(c.get("ok"))))
            sections.append({"title": name, "rows": rows or [("Résultat", "conforme" if ok else "non conforme", ok)]})
        elif brick == "media.pse" and isinstance(out.get("report"), dict):
            rep = out["report"]
            ok = bool(rep.get("probably_ok"))
            segs = rep.get("segments") or []
            sections.append({"title": "PSE (flashs) — indicatif", "rows": [
                ("Résultat", "probablement conforme" if ok else f"à vérifier : {len(segs)} passage(s)", ok),
                *[(f"Passage {i + 1}", f"{_tc(a)} → {_tc(b)}", False) for i, (a, b) in enumerate(segs[:20])],
                ("Avertissement", rep.get("disclaimer") or "", None)]})
        elif brick == "media.checksum":
            c = out.get("checksum") or {}
            rows = [("Algorithme", c.get("algo_label") or c.get("algo"), None), ("Empreinte", c.get("hash"), None),
                    ("Fichier", out.get("source") or "—", None)]
            if c.get("expected"):
                ok = bool(c.get("match"))
                verdicts.append(ok)
                rows.append(("Attendue", c.get("expected"), ok))
            sections.append({"title": "Empreinte", "rows": rows})
        elif brick == "media.transcribe":
            v = out.get("vars") or {}
            sections.append({"title": "Transcription", "rows": [("Langue", _fmt(v.get("language")), None),
                                                                ("Mots", _fmt(v.get("words")), None),
                                                                ("Sous-titres", _fmt(v.get("segments")), None)]})
    if markers:
        sections.append({"title": f"Marqueurs ({len(markers)})", "rows": [
            (_tc(m["tc"]), m["label"] + (f" ({m['duration']:.1f} s)" if m.get("duration") else ""), None) for m in markers[:200]]})
    step_rows = []
    if include_steps:
        for s in steps:
            b = brick_of(get(s, "brick"))
            out = get(s, "output") or {}
            label = get(s, "label") or (b.label if b else get(s, "brick"))
            detail = get(s, "error") or out.get("message") or ""
            step_rows.append((label, STATUS_LABELS.get(get(s, "status"), get(s, "status")), str(detail)[:200],
                              {"succeeded": True, "failed": False}.get(get(s, "status"))))
    verdict = None if not verdicts else all(verdicts)
    return {"title": title, "subtitle": f"{asset.title if asset else ''} · {workflow_name}".strip(" ·"),
            "verdict": verdict, "sections": sections, "steps": step_rows, "date": now.strftime("%d/%m/%Y %H:%M")}


# --- HTML ---------------------------------------------------------------------------------------------------------

_CSS = """body{font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;color:#1d232a;margin:32px auto;max-width:960px;padding:0 16px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:16px;margin:28px 0 8px;border-bottom:1px solid #d5dbe1;padding-bottom:4px}
.sub{color:#5b6670;margin:0 0 16px}.verdict{display:inline-block;padding:4px 10px;border-radius:4px;font-weight:600}
.ok{color:#126b2f}.ko{color:#b3261e}.verdict.ok{background:#e3f4e8}.verdict.ko{background:#fbe4e2}
table{border-collapse:collapse;width:100%}td,th{text-align:left;vertical-align:top;padding:4px 8px;border-bottom:1px solid #eef1f4}
th{font-weight:600;color:#5b6670;width:32%}footer{margin-top:32px;color:#5b6670;font-size:12px}
@media print{body{margin:0}}"""


def to_html(rep: dict) -> bytes:
    e = html.escape

    def cls(state):
        return "" if state is None else (' class="ok"' if state else ' class="ko"')
    parts = ["<!DOCTYPE html>", '<html lang="fr"><head><meta charset="utf-8">',
             '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">',
             f"<title>{e(rep['title'])}</title><style>{_CSS}</style></head><body>",
             f"<h1>{e(rep['title'])}</h1><p class=\"sub\">{e(rep['subtitle'])} · {e(rep['date'])}</p>"]
    if rep["verdict"] is not None:
        parts.append(f'<p class="verdict {"ok" if rep["verdict"] else "ko"}">'
                     f'{"Conforme" if rep["verdict"] else "Non conforme"}</p>')
    for sec in rep["sections"]:
        parts.append(f"<h2>{e(sec['title'])}</h2><table>")
        for label, value, state in sec["rows"]:
            mark = "" if state is None else (" ✓" if state else " ✗")
            parts.append(f"<tr><th>{e(str(label))}</th><td{cls(state)}>{e(_fmt(value))}{mark}</td></tr>")
        parts.append("</table>")
    if rep["steps"]:
        parts.append("<h2>Étapes</h2><table><tr><th>Brique</th><th>État</th><th>Détail</th></tr>")
        for label, st, detail, state in rep["steps"]:
            parts.append(f"<tr><td>{e(str(label))}</td><td{cls(state)}>{e(st)}</td><td>{e(detail)}</td></tr>")
        parts.append("</table>")
    parts.append("<footer>Rapport produit par Theia (logiciel libre, licence Apache-2.0).</footer></body></html>")
    return "\n".join(parts).encode("utf-8")


# --- PDF ----------------------------------------------------------------------------------------------------------

_W, _H, _M = 595.28, 841.89, 48            # A4 en points, marge
# Largeurs Helvetica (1/1000 em) des caractères ASCII imprimables ; moyenne pour les autres.
_HELV = [278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278, 556, 556, 556, 556, 556, 556, 556,
         556, 556, 556, 278, 278, 584, 584, 584, 556, 1015, 667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667, 556, 833,
         722, 778, 667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469, 556, 333, 556, 556, 500, 556,
         556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556, 556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334,
         260, 334, 584]


def _width(text: str, size: float, bold: bool = False) -> float:
    w = sum(_HELV[ord(c) - 32] if 32 <= ord(c) < 127 else 556 for c in text)
    return w * size / 1000 * (1.05 if bold else 1)


def _wrap(text: str, size: float, width: float, bold: bool = False) -> list[str]:
    out = []
    for para in str(text).split("\n"):
        line = ""
        for word in para.split(" "):
            cand = f"{line} {word}" if line else word
            if _width(cand, size, bold) <= width:
                line = cand
                continue
            if line:
                out.append(line)
            while _width(word, size, bold) > width and len(word) > 1:      # mot trop long : coupé
                cut = len(word)
                while cut > 1 and _width(word[:cut], size, bold) > width:
                    cut -= 1
                out.append(word[:cut])
                word = word[cut:]
            line = word
        out.append(line)
    return out or [""]


def _pdf_text(text: str) -> str:
    raw = str(text).replace("✓", "OK").replace("✗", "X").replace("→", "->").replace("≤", "<=").replace("≥", ">=").replace("−", "-")
    data = raw.encode("cp1252", errors="replace")
    return "".join(f"\\{chr(b)}" if b in (40, 41, 92) else (chr(b) if 32 <= b < 127 else f"\\{b:03o}") for b in data)


class _Pdf:
    def __init__(self):
        self.pages: list[list[str]] = []
        self.y = 0.0
        self.new_page()

    def new_page(self):
        self.pages.append([])
        self.y = _H - _M

    def need(self, h: float):
        if self.y - h < _M:
            self.new_page()

    def text(self, x: float, text: str, size: float = 10, bold: bool = False, color=(0.11, 0.14, 0.16)):
        r, g, b = color
        self.pages[-1].append(f"BT {r:.3f} {g:.3f} {b:.3f} rg /{'F2' if bold else 'F1'} {size:g} Tf {x:.2f} {self.y:.2f} Td "
                              f"({_pdf_text(text)}) Tj ET")

    def rule(self):
        self.pages[-1].append(f"0.84 0.86 0.88 RG 0.6 w {_M:.2f} {self.y:.2f} m {_W - _M:.2f} {self.y:.2f} l S")

    def build(self) -> bytes:
        objs: list[bytes] = []

        def add(b: str | bytes) -> int:
            objs.append(b.encode("latin-1") if isinstance(b, str) else b)
            return len(objs)
        font = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
        bold = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
        pages_id = len(objs) + 1 + 2 * len(self.pages)
        kids = []
        for i, ops in enumerate(self.pages, 1):
            ops = ops + [f"BT 0.36 0.40 0.44 rg /F1 8 Tf {_W - _M - 40:.2f} 24 Td (Page {i}/{len(self.pages)}) Tj ET"]
            stream = zlib.compress("\n".join(ops).encode("latin-1"))
            content = add(b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(stream) + stream + b"\nendstream")
            kids.append(add(f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 {_W} {_H}] "
                            f"/Resources << /Font << /F1 {font} 0 R /F2 {bold} 0 R >> >> /Contents {content} 0 R >>"))
        add(f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {len(kids)} >>")
        catalog = add(f"<< /Type /Catalog /Pages {pages_id} 0 R >>")
        out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets = []
        for i, body in enumerate(objs, 1):
            offsets.append(len(out))
            out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
        xref = len(out)
        out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
        out += "".join(f"{o:010d} 00000 n \n" for o in offsets).encode()
        out += f"trailer\n<< /Size {len(objs) + 1} /Root {catalog} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
        return bytes(out)


_GREEN, _RED, _GREY = (0.07, 0.42, 0.18), (0.70, 0.15, 0.12), (0.36, 0.40, 0.44)


def to_pdf(rep: dict) -> bytes:
    pdf = _Pdf()
    width = _W - 2 * _M
    for line in _wrap(rep["title"], 18, width, True):
        pdf.need(24)
        pdf.text(_M, line, 18, True)
        pdf.y -= 24
    pdf.text(_M, f"{rep['subtitle']} · {rep['date']}"[:140], 10, color=_GREY)
    pdf.y -= 20
    if rep["verdict"] is not None:
        pdf.text(_M, "Conforme" if rep["verdict"] else "Non conforme", 13, True, _GREEN if rep["verdict"] else _RED)
        pdf.y -= 20
    label_w = width * 0.34

    def row(label, value, state, size=9.5):
        left = _wrap(str(label), size, label_w - 8, True)
        mark = "" if state is None else ("  OK" if state else "  X")
        right = _wrap(_fmt(value) + mark, size, width - label_w)
        h = max(len(left), len(right)) * (size + 3)
        pdf.need(h + 4)
        top = pdf.y
        for i, t in enumerate(left):
            pdf.y = top - i * (size + 3)
            pdf.text(_M, t, size, True, _GREY)
        color = (0.11, 0.14, 0.16) if state is None else (_GREEN if state else _RED)
        for i, t in enumerate(right):
            pdf.y = top - i * (size + 3)
            pdf.text(_M + label_w, t, size, False, color)
        pdf.y = top - h - 3
    for sec in rep["sections"]:
        pdf.need(40)
        pdf.y -= 8
        pdf.text(_M, sec["title"], 12.5, True)
        pdf.y -= 6
        pdf.rule()
        pdf.y -= 14
        for label, value, state in sec["rows"]:
            row(label, value, state)
    if rep["steps"]:
        pdf.need(40)
        pdf.y -= 8
        pdf.text(_M, "Étapes", 12.5, True)
        pdf.y -= 6
        pdf.rule()
        pdf.y -= 14
        for label, st, detail, state in rep["steps"]:
            row(label, f"{st}" + (f" — {detail}" if detail else ""), state, 9)
    pdf.need(20)
    pdf.y -= 10
    pdf.text(_M, "Rapport produit par Theia (logiciel libre, licence Apache-2.0).", 8, color=_GREY)
    return pdf.build()
