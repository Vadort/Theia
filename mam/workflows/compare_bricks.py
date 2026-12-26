"""Brique « Comparer deux fichiers » : le fichier produit est-il fidèle à l'original (ou à un autre média) ?"""
from __future__ import annotations

from sqlalchemy.orm import Session

from mam.auth import Principal
from mam.workflows import compare_ops as cmp
from mam.workflows.bricks import ACTIONS, Brick, BrickError, BrickInvalid, Param, StepContext, _require_asset, render_template, template_errors
from mam.workflows.delivery_bricks import _choice, _num, _readable_folder, media_source
from mam.workflows.media_bricks import await_job

REFERENCES = {"original": "L'original", "asset": "Un autre média de Theia (ID court)"}
COMPARED = {"last": "Le dernier fichier produit par le workflow", "asset": "Un autre média de Theia (ID court)", "original": "L'original"}


def _validate_compare(db: Session, principal: Principal, params: dict) -> dict:
    e: dict = {}
    out = {"reference": _choice(params, "reference", "original", REFERENCES, e), "compared": _choice(params, "compared", "last", COMPARED, e),
           "reference_asset": str(params.get("reference_asset") or "").strip()[:200],
           "compared_asset": str(params.get("compared_asset") or "").strip()[:200],
           "mode": _choice(params, "mode", "visual", cmp.MODES, e), "ssim_min": _num(params, "ssim_min", 0.95, 0.5, 1, e),
           "duration_tolerance": _num(params, "duration_tolerance", 0.1, 0, 60, e), "same_size": bool(params.get("same_size", False))}
    for side in ("reference", "compared"):
        if out[side] == "asset" and not out[f"{side}_asset"]:
            e[f"{side}_asset"] = "indiquez l'ID court du média (ex. A1B2C3)"
        elif bad := template_errors(out[f"{side}_asset"]):
            e[f"{side}_asset"] = "variable inconnue : " + ", ".join(bad)
    if out["reference"] == out["compared"] == "original":
        e["compared"] = "choisissez un autre fichier que la référence"
    if e:
        raise BrickInvalid(e)
    return out


def _file(ctx: StepContext, side: str) -> dict:
    if ctx.params[side] != "asset":
        return media_source(ctx, ctx.params[side])
    from mam.storage_refs import archived_reason
    from mam.workflows.advanced_bricks import find_asset
    a = find_asset(ctx, render_template(ctx.params[f"{side}_asset"], ctx))
    if reason := archived_reason(a):
        raise BrickError(reason)
    return {"key": a.storage_key, "ext": (a.filename or "").rpartition(".")[2].lower() if "." in (a.filename or "") else None,
            "name": a.filename, "label": a.title}


def _run_compare(ctx: StepContext) -> dict:
    asset = _require_asset(ctx)
    _readable_folder(ctx, asset)
    if (ctx.output or {}).get("media_job") is None:
        ref, other = _file(ctx, "reference"), _file(ctx, "compared")
        if ref["key"] == other["key"]:
            raise BrickError("la référence et le fichier comparé sont le même fichier : placez cette brique après un traitement")
        await_job(ctx, "compare", {"source_key": ref["key"], "source_ext": ref.get("ext"), "other_key": other["key"],
                                   "other_ext": other.get("ext"), "options": dict(ctx.params)}, {"source": other.get("label")})
    r = await_job(ctx, "compare", {}).result or {}
    report, m = r.get("report") or {}, r.get("measures") or {}
    ok = bool(report.get("passed"))
    bad = ", ".join(c["label"] for c in report.get("checks") or [] if not c["ok"])
    seen = f"SSIM {m['ssim']:.4f}, PSNR {m.get('psnr', 0):.1f} dB" if m else cmp.MODES[ctx.params["mode"]].lower()
    return {"_port": "same" if ok else "different", "report": report, "vars": {**m, "same": ok, "failed": report.get("failed", 0)},
            "message": f"fidèle à la référence ({seen})" if ok else f"différent de la référence : {bad} ({seen})"}


ACTIONS["media.compare"] = (
    Brick("media.compare", "action", "Comparer deux fichiers",
          "Compare le fichier produit à l'original, ou à un autre média : durée, cadence, canaux son, puis ressemblance de chaque "
          "image (SSIM, PSNR), ou égalité stricte de l'image et du son décodés (ex. après un rewrap). Utile pour vérifier qu'un "
          "traitement n'a pas dégradé l'image.", "check", "Traitements",
          (Param("reference", "choice", "Référence", default="original", choices=REFERENCES),
           Param("reference_asset", "template", "Média de référence (ID court)", when=("reference", ("asset",))),
           Param("compared", "choice", "Fichier à comparer", default="last", choices=COMPARED),
           Param("compared_asset", "template", "Média à comparer (ID court)", when=("compared", ("asset",))),
           Param("mode", "choice", "Comparer", default="visual", choices=cmp.MODES),
           Param("ssim_min", "number", "Ressemblance moyenne minimale (SSIM)", default=0.95, min=0, max=1, when=("mode", ("visual",)),
                 help="1 : identique. Au-dessus de 0,98, la différence ne se voit pas ; sous 0,95, elle se remarque."),
           Param("duration_tolerance", "number", "Écart de durée toléré (secondes)", default=0.1, min=0, max=60),
           Param("same_size", "bool", "Exiger la même taille d'image", default=False,
                 help="Sinon, le fichier comparé est ramené à la taille de la référence.")),
          outputs=(("same", "fidèle"), ("different", "différent")),
          produces=(("same", "fidèle (oui / non)"), ("ssim", "SSIM moyen"), ("ssim_worst", "SSIM de l'image la plus différente"),
                    ("worst_at", "position de cette image (s)"), ("psnr", "PSNR moyen (dB)"), ("failed", "contrôles en échec"))),
    _validate_compare, _run_compare)
