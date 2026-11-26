#!/usr/bin/env python3
"""Génère les règles Prometheus de la pile Docker Compose (rules/*.yml) depuis celles de Kubernetes.

    python3 deploy/monitoring/build_rules.py          # régénère rules/mam-alerts.yml et rules/mam-thresholds.yml
    python3 deploy/monitoring/build_rules.py --check  # échoue s'ils ne sont pas à jour

Source unique : deploy/k8s/components/observability/alerts.yaml et alert-thresholds.yaml (mêmes seuils, mêmes
annotations). Les règles propres à Kubernetes (réplicas, limites, redémarrages, volumes) sont remplacées par
leurs équivalents cAdvisor / node-exporter, et les requêtes de logs visent service.name (Filebeat Compose).
Seuils : modifier rules/mam-thresholds.yml sur le serveur puis recharger Prometheus (voir README).
"""
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "deploy/k8s/components/observability"
OUT = Path(__file__).resolve().parent / "rules"
HEADER = ("# FICHIER GÉNÉRÉ par deploy/monitoring/build_rules.py depuis deploy/k8s/components/observability/{src}.\n"
          "# Ne pas modifier dans le dépôt : modifier la source puis régénérer.\n")

LIMIT = {
    "cpu": '((container_spec_cpu_quota{namespace="mam", pod!=""} > 0) / container_spec_cpu_period{namespace="mam", pod!=""})',
    "memory": '(container_spec_memory_limit_bytes{namespace="mam", pod!=""} > 0 < 1e15)',
}
RUNBOOK = "README.md#supervision-alertes"


def _ann(summary: str, description: str, dashboard: str, logs: str) -> dict:
    return {"summary": summary, "description": description, "dashboard": dashboard, "logs": logs, "runbook": RUNBOOK}


REPLACEMENTS = {
    "MamDeploymentUnavailable": {
        "alert": "MamContainerMissing",
        "expr": 'count by (pod) (container_start_time_seconds{namespace="mam", pod!="", pod!="ffmpeg-job"} offset 15m)\n'
                '  unless count by (pod) (container_start_time_seconds{namespace="mam", pod!=""})',
        "for": "3m",
        "labels": {"severity": "critical", "component": "mam"},
        "annotations": _ann("Conteneur {{ $labels.pod }} arrêté",
                            "Le service Compose {{ $labels.pod }} tournait il y a 15 min et n'a plus de conteneur en marche "
                            "(arrêt, plantage, ou suppression volontaire).",
                            "mam-containers", 'service.name:"{{ $labels.pod }}"'),
    },
    "MamContainerCpuSaturated": {
        "expr": 'sum by (pod, container) (rate(container_cpu_usage_seconds_total{namespace="mam", pod!=""}[5m]))\n'
                f'  / sum by (pod, container) {LIMIT["cpu"]}\n  > scalar(mam:threshold:cpu_saturation_ratio)',
    },
    "MamContainerMemorySaturated": {
        "expr": 'sum by (pod, container) (container_memory_working_set_bytes{namespace="mam", pod!=""})\n'
                f'  / sum by (pod, container) {LIMIT["memory"]}\n  > scalar(mam:threshold:memory_saturation_ratio)',
    },
    "MamContainerRestarting": {
        "expr": 'max by (pod, container) (changes(container_start_time_seconds{namespace="mam", pod!=""}[30m]))'
                ' > scalar(mam:threshold:restarts_30m)',
        "annotations": _ann("{{ $labels.pod }} redémarre en boucle",
                            "{{ $value | printf \"%.0f\" }} redémarrages du même conteneur en 30 min (politique de redémarrage "
                            "ou docker restart). Une recréation (mise à jour) n'est pas comptée.",
                            "mam-containers", 'service.name:"{{ $labels.pod }}"'),
    },
    "MamContainerOOMKilled": {
        "expr": 'sum by (pod, container) (increase(container_oom_events_total{namespace="mam", pod!=""}[15m])) > 0',
        "annotations": _ann("{{ $labels.pod }} a manqué de mémoire",
                            "Le conteneur a atteint sa limite mémoire (mem_limit) : processus tué par le noyau.",
                            "mam-containers", 'service.name:"{{ $labels.pod }}"'),
    },
    "MamVolumeFilling": {
        "alert": "MamHostDiskFilling",
        "expr": 'node_filesystem_avail_bytes{fstype!~"tmpfs|overlay|squashfs|nsfs|fuse.*", mountpoint!~"/(run|boot).*"}\n'
                '  / node_filesystem_size_bytes{fstype!~"tmpfs|overlay|squashfs|nsfs|fuse.*", mountpoint!~"/(run|boot).*"}\n'
                '  < scalar(mam:threshold:volume_free_ratio)',
        "annotations": _ann("Disque {{ $labels.mountpoint }} de l'hôte presque plein ({{ $value | humanizePercentage }} libre)",
                            "Les volumes Docker (PostgreSQL, MinIO, Redis, Elasticsearch) et les images sont sur ce disque : "
                            "risque d'écritures impossibles.",
                            "mam-containers", "log.level:(error or critical)"),
    },
}


def _compose_logs(value: str) -> str:
    return re.sub(r"kubernetes\.(labels\.app|pod\.name)", "service.name", value)


def build() -> dict[str, str]:
    alerts = yaml.safe_load((SRC / "alerts.yaml").read_text())["spec"]["groups"]
    thresholds = yaml.safe_load((SRC / "alert-thresholds.yaml").read_text())["spec"]["groups"]
    for group in alerts:
        rules = []
        for rule in group["rules"]:
            rule = dict(rule)
            rule.update(REPLACEMENTS.get(rule.get("alert"), {}))
            if "annotations" in rule:
                rule["annotations"] = {k: _compose_logs(v) if k == "logs" else v for k, v in rule["annotations"].items()}
            rules.append(rule)
        group["rules"] = rules
    dump = lambda groups: yaml.safe_dump({"groups": groups}, allow_unicode=True, sort_keys=False, width=140)  # noqa: E731
    return {"mam-alerts.yml": HEADER.format(src="alerts.yaml") + dump(alerts),
            "mam-thresholds.yml": HEADER.format(src="alert-thresholds.yaml")
            + "# Seuils ajustables sur le serveur (fichier monté) : puis `docker compose kill -s HUP prometheus`.\n"
            + dump(thresholds)}


def main(argv: list[str]) -> int:
    files = build()
    if "--check" in argv:
        stale = [n for n, c in files.items() if not (OUT / n).exists() or (OUT / n).read_text() != c]
        if stale:
            print("règles à régénérer :", ", ".join(stale))
            return 1
        return 0
    OUT.mkdir(exist_ok=True)
    for name, content in files.items():
        (OUT / name).write_text(content)
    print(f"{len(files)} fichiers de règles écrits dans {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
