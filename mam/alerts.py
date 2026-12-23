"""Alertes envoyées par courriel ou Matrix (Paramètres → Notifications → Alertes), sans harceler.

- Administrateurs : alertes de la supervision. Theia lit celles d'Alertmanager (sourdines de Grafana respectées) ; un message
  groupé quand une alerte apparaît, un seul quand tout est rentré dans l'ordre. Une alerte qui va et vient n'est pas renvoyée
  avant REPEAT_HOURS. Alertes graves seulement, sauf choix contraire.
- Utilisateur à l'origine de l'action : son workflow ou son proxy en échec. Pop-up dans l'interface (failures_for) ; en plus, si
  l'administrateur le choisit, un message groupé toutes les DIGEST_MINUTES au plus.
  Personne à prévenir (déclenchement automatique, compte sans adresse) : les administrateurs.

Tâche du service workflow, un seul réplica à la fois (verrou). État dans Valkey (`mam:alerts`) : perdu, rien n'est renvoyé pour
le passé. Theia arrêté n'envoie rien : c'est le rôle de mam.guardian, sur le worker.
"""
from __future__ import annotations

import json
import logging
import os
import smtplib
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from mam.models import AppSetting, Asset, AuditEvent, Derivative, DerivativeKind, DerivativeStatus, User, Workflow, WorkflowRun
from mam.workflows.notify import get_channels, send_email, send_matrix, split_recipients

log = logging.getLogger("mam.alerts")

SETTING_KEY = "alerts"
DEFAULTS = {"enabled": False, "channel": None, "to": "", "level": "critical", "failures": False}
KEY, LOCK = "mam:alerts", "mam:alerts:lock"
TICK = 60
REPEAT_HOURS = 6
ADMIN_MINUTES = 15                    # au plus un message d'alerte dans ce délai (la première part tout de suite)
CLEAR_MINUTES = 5
DIGEST_MINUTES = 15
SETTLE = timedelta(minutes=2)         # échec aussitôt relancé avec succès : rien à dire
LISTED = 20
GPU_LOST, NO_GPU = "gpu:lost", "aucun GPU"           # début des raisons données par le lanceur
LEVELS = {"critical": ("critical",), "warning": ("critical", "warning")}
ORIGIN = ("asset_uploaded", "asset_version_added", "asset_retried", "derivative_regenerated", "job_retried")


class NotSent(Exception):
    """Canal absent, illisible ou injoignable : nouvel essai au passage suivant."""


def get_config(db: Session) -> dict:
    row = db.get(AppSetting, SETTING_KEY)
    return {**DEFAULTS, **((row.value or {}) if row else {})}


def admin_addresses(db: Session, cfg: dict) -> list[str]:
    """Adresses saisies, sinon celles des comptes administrateurs actifs."""
    if to := split_recipients(cfg.get("to") or ""):
        return to
    return list(db.scalars(select(User.email).where(User.is_admin, User.is_active, User.email.is_not(None)).order_by(User.email)))


def send(db: Session, cfg: dict, to: list[str], subject: str, body: str) -> None:
    ch = next((c for c in get_channels(db) if c["id"] == cfg.get("channel")), None)
    if ch is None:
        raise NotSent("canal retiré : choisissez-en un autre")
    db.commit()                                                        # pas de transaction ouverte pendant l'envoi
    deliver(ch, to, subject, body)


def deliver(ch: dict, to: list[str], subject: str, body: str) -> None:
    """Envoi sur un canal déjà lu (aussi par mam.guardian, base arrêtée)."""
    from mam import secretbox
    try:
        secret = secretbox.decrypt(ch["secret"]) if ch.get("secret") else None
        if ch["kind"] == "smtp":
            if not to:
                raise NotSent("aucune adresse : indiquez-en une, ou renseignez celle d'un administrateur")
            send_email(ch, to, subject, body, secret)
        else:
            send_matrix(ch, f"{subject}\n\n{body}", secret, f"theia-alert-{uuid.uuid4().hex}")
    except NotSent:
        raise
    except smtplib.SMTPAuthenticationError:
        raise NotSent("identifiants SMTP refusés") from None
    except smtplib.SMTPRecipientsRefused:
        raise NotSent("adresse refusée par le serveur de courriel") from None
    except urllib.error.HTTPError as exc:
        raise NotSent(f"Matrix : HTTP {exc.code}") from None
    except (OSError, smtplib.SMTPException) as exc:
        raise NotSent(f"canal injoignable : {type(exc).__name__}: {str(exc)[:200]}") from None
    except Exception as exc:
        raise NotSent(f"secret du canal illisible ({type(exc).__name__}) : ressaisissez-le") from None


def firing(url: str | None = None) -> list[dict] | None:
    """Alertes actives d'Alertmanager ; None : supervision absente ou injoignable (rien à en conclure)."""
    url = (url or os.environ.get("ALERTMANAGER_URL") or "http://alertmanager:9093").rstrip("/")
    try:
        with urllib.request.urlopen(f"{url}/api/v2/alerts?active=true&silenced=false&inhibited=false", timeout=10) as resp:
            return json.loads(resp.read())
    except (OSError, ValueError):
        return None


def _names(alerts: list[dict]) -> str:
    lines = [f"- {(a['annotations'].get('summary') or a['labels'].get('alertname') or '?')[:300]}" for a in alerts[:LISTED]]
    return "\n".join(dict.fromkeys(lines)) + (f"\n… et {len(alerts) - LISTED} autres" if len(alerts) > LISTED else "")


class Alerts:
    def __init__(self, session, r, source=firing, clock=time.time, sender=send):
        self.session, self.r, self.source, self.clock, self.sender = session, r, source, clock, sender

    def poll(self) -> None:
        if not self.r.set(LOCK, "1", nx=True, ex=TICK * 3):
            return
        try:
            with self.session() as db:
                cfg = get_config(db)
                state = json.loads(self.r.get(KEY) or "{}")
                if not cfg["enabled"]:
                    if state:
                        self.r.delete(KEY)                             # réactivé plus tard : repart de ce moment
                    return
                state.setdefault("since", self.clock())
                try:
                    self._supervision(db, cfg, state)
                    if cfg["failures"]:
                        self._failures(db, cfg, state)
                    else:
                        state["since"] = self.clock()
                finally:
                    self.r.set(KEY, json.dumps(state))
        finally:
            self.r.delete(LOCK)

    # Administrateurs ------------------------------------------------------------------------------------------------

    def _supervision(self, db: Session, cfg: dict, state: dict) -> None:
        from mam import fixity
        now, sent, opened = self.clock(), state.setdefault("sent", {}), state.setdefault("open", [])
        supervision, damaged = self.source(), fixity.alerts(db) + self._gpu(state)
        # Alertmanager muet : ses alertes déjà annoncées sont supposées toujours là.
        kept = [fp for fp in opened if not fp.startswith((fixity.ALERT, GPU_LOST))] if supervision is None else []
        alerts = (supervision or []) + damaged
        for fp in [fp for fp, at in sent.items() if now - at > REPEAT_HOURS * 3600 and fp not in opened]:
            del sent[fp]
        alerts = [a for a in alerts if a["labels"].get("severity") in LEVELS[cfg["level"]]]
        active = {a["fingerprint"] for a in alerts}.union(kept)
        new = [a for a in alerts if a["fingerprint"] not in sent]
        if new and now - state.get("admin_at", 0) >= ADMIN_MINUTES * 60:
            new.sort(key=lambda a: a["labels"].get("severity") != "critical")
            subject = f"Theia : {new[0]['annotations'].get('summary') or new[0]['labels'].get('alertname')}"[:150] if len(new) == 1 else f"Theia : {len(new)} alertes"
            self.sender(db, cfg, admin_addresses(db, cfg), " ".join(subject.split()), f"{_names(new)}\n\nDétail : Grafana → Alertes (mise en sourdine possible) ; fichiers : Paramètres → Intégrité des médias.")
            state["admin_at"] = now
            sent.update({a["fingerprint"]: now for a in new})
            opened.extend(a["fingerprint"] for a in new)
            log.info("alerte envoyée aux administrateurs", extra={"event": "alert_sent", "alerts": len(new)})
        if not opened or active & set(opened):
            state.pop("clear_at", None)
        elif now - state.setdefault("clear_at", now) >= CLEAR_MINUTES * 60:
            self.sender(db, cfg, admin_addresses(db, cfg), "Theia : tout est rentré dans l'ordre", "Les alertes annoncées sont terminées.")
            state["open"] = []
            del state["clear_at"]

    def _gpu(self, state: dict) -> list[dict]:
        """Carte graphique qui marchait et ne répond plus (décrochée du bus) : les traitements continuent, plus lents, sur le
        processeur, et rien d'autre ne le signale. Dernier essai de chaque usage, publié par le transcoder."""
        tests = [json.loads(v) for k, v in self.r.hgetall("mam:accel").items() if k in ("nvenc", "opencl", "cuda")]
        latest = max(tests, key=lambda t: t.get("checked_at") or 0, default=None)
        if latest and latest.get("available"):
            state["gpu"] = True
        elif latest and state.get("gpu") and (latest.get("reason") or "").find(NO_GPU) >= 0:
            return [{"fingerprint": GPU_LOST, "labels": {"alertname": "MamGpuLost", "severity": "critical"}, "annotations": {
                "summary": "La carte graphique du worker ne répond plus : traitements plus lents, transcription impossible. Redémarrer ce serveur"}}]
        return []

    # Utilisateurs ---------------------------------------------------------------------------------------------------

    def _failures(self, db: Session, cfg: dict, state: dict) -> None:
        window = state.get("window")
        if window is None:
            if self.clock() - state["since"] < DIGEST_MINUTES * 60:
                return
            window = state["window"] = {"until": self.clock() - SETTLE.total_seconds(), "done": []}
        since, until = (datetime.fromtimestamp(x, timezone.utc) for x in (state["since"], window["until"]))
        smtp = any(c["id"] == cfg["channel"] and c["kind"] == "smtp" for c in get_channels(db))
        groups: dict[str, list[str]] = {}
        for user_id, line in self._failed(db, since, until):
            user = db.get(User, user_id) if user_id else None
            to = user.email if smtp and user and user.is_active and user.email else ""
            groups.setdefault(to, []).append(line if to or not user else f"{line} (demandé par {user.username})")
        for to, lines in groups.items():
            if to in window["done"]:
                continue
            n = len(lines)
            body = "\n".join(f"- {x}" for x in lines[:LISTED]) + (f"\n… et {n - LISTED} autres" if n > LISTED else "")
            try:
                self.sender(db, cfg, [to] if to else admin_addresses(db, cfg), "Theia : 1 traitement en échec" if n == 1 else f"Theia : {n} traitements en échec",
                            f"{body}\n\nDétail et relance : page Jobs de Theia.")
            except NotSent as exc:
                if "adresse refusée" not in str(exc):                  # canal en panne : même période au prochain passage
                    raise
                log.warning("échec non signalé : adresse refusée", extra={"event": "alert_recipient_refused"})
            window["done"].append(to)
        state["since"] = window["until"]
        del state["window"]

    @staticmethod
    def _failed(db: Session, since: datetime, until: datetime):
        """(utilisateur à l'origine, texte) de chaque workflow et proxy encore en échec."""
        for user_id, x in failed(db, since, until):
            what = (f"Workflow « {x['name']} »" + (f", média « {x['title']} »" if x["title"] else "")) if x["kind"] == "workflow" else f"Proxy du média « {x['title']} »"
            yield user_id, _line(what, x["error"])


def failed(db: Session, since: datetime, until: datetime, limit: int | None = None):
    """(utilisateur à l'origine ou None, détail) de chaque workflow et proxy encore en échec, fini entre ces deux dates."""
    def origin(asset_id):
        return asset_id and db.scalar(select(AuditEvent.actor_user_id).where(
            AuditEvent.target_id == str(asset_id), AuditEvent.action.in_(ORIGIN), AuditEvent.actor_user_id.is_not(None)).order_by(AuditEvent.created_at.desc()).limit(1))
    runs = db.execute(select(WorkflowRun, Workflow.name, Asset.title, Asset.code).join(Workflow, Workflow.id == WorkflowRun.workflow_id)
                      .outerjoin(Asset, Asset.id == WorkflowRun.asset_id)
                      .where(WorkflowRun.status == "failed", WorkflowRun.finished_at > since, WorkflowRun.finished_at <= until)
                      .order_by(WorkflowRun.finished_at).limit(limit)).all()
    for run, name, title, code in runs:
        yield run.started_by or origin(run.asset_id), {"kind": "workflow", "name": name, "title": title, "code": code, "error": run.error, "workflow_id": run.workflow_id}
    proxies = db.execute(select(Derivative, Asset.title, Asset.code).join(Asset, Asset.id == Derivative.asset_id)
                         .where(Derivative.kind == DerivativeKind.PROXY, Derivative.status == DerivativeStatus.FAILED, Derivative.removed_at.is_(None),
                                Derivative.updated_at > since, Derivative.updated_at <= until).order_by(Derivative.updated_at).limit(limit)).all()
    for deriv, title, code in proxies:
        yield origin(deriv.asset_id), {"kind": "proxy", "name": None, "title": title, "code": code, "error": deriv.error, "workflow_id": None}


def failures_for(db: Session, user: User, since: datetime, until: datetime) -> list[dict]:
    """Échecs des actions de cet utilisateur ; ceux sans auteur (déclenchement automatique) vont aux administrateurs."""
    return [x for user_id, x in failed(db, since, until, 200) if user_id == user.id or (user_id is None and user.is_admin)]


def _line(what: str, error: str | None) -> str:
    return f"{what} : {' '.join((error or 'erreur inconnue').split())[:200]}"


def run_forever(session, r, stop) -> None:
    alerts, problem = Alerts(session, r), None
    while not stop.wait(TICK):
        try:
            alerts.poll()
            problem = None
        except NotSent as exc:
            if str(exc) != problem:                                    # signalé une fois, pas chaque minute
                problem = str(exc)
                log.warning("alerte non envoyée : %s", exc, extra={"event": "alert_not_sent", "action": "Paramètres → Notifications → Alertes"})
        except Exception:
            log.exception("alertes : erreur (nouvel essai)", extra={"event": "alert_error"})
