"""Brique « Notification » : courriel (SMTP) ou message Matrix, texte avec variables. Canaux déclarés dans
Paramètres → Notifications (secrets chiffrés par mam.secretbox, jamais renvoyés ni journalisés)."""
from __future__ import annotations

import json
import re
import smtplib
import ssl
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

from sqlalchemy.orm import Session

from mam.auth import Principal
from mam.workflows.bricks import (ACTIONS, TEMPLATE_HELP, Brick, BrickError, BrickInvalid, Param, StepContext, log,
                                  render_template, template_errors)

SETTING_KEY = "notify_channels"
EMAIL_RE = re.compile(r"^[^@\s,;<>]{1,64}@[^@\s,;<>]{1,255}$")
ROOM_RE = re.compile(r"^[!#][^:\s]{1,200}:[^\s]{1,200}$")
MAX_RECIPIENTS = 20
TIMEOUT = 15


def get_channels(db: Session) -> list[dict]:
    from mam.models import AppSetting
    row = db.get(AppSetting, SETTING_KEY)
    return list(((row.value or {}) if row else {}).get("items") or [])


def split_recipients(text: str) -> list[str]:
    return [x.strip() for x in re.split(r"[,;\s]+", text or "") if x.strip()]


def send_email(ch: dict, to: list[str], subject: str, body: str, secret: str | None) -> str:
    msg = EmailMessage()
    msg["From"] = formataddr((ch.get("from_name") or "Theia", ch["from_addr"]))
    msg["To"] = ", ".join(to)
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid(domain=ch["from_addr"].split("@", 1)[1])
    msg.set_content(body)
    context = ssl.create_default_context()
    if ch.get("security") == "tls":
        server = smtplib.SMTP_SSL(ch["host"], int(ch.get("port") or 465), timeout=TIMEOUT, context=context)
    else:
        server = smtplib.SMTP(ch["host"], int(ch.get("port") or 587), timeout=TIMEOUT)
    try:
        if ch.get("security", "starttls") == "starttls":
            server.starttls(context=context)
        if ch.get("username"):
            server.login(ch["username"], secret or "")
        server.send_message(msg)
    finally:
        try:
            server.quit()
        except Exception:
            pass
    return msg["Message-ID"]


def send_matrix(ch: dict, body: str, secret: str | None, txn: str) -> str:
    room = urllib.parse.quote(ch["room_id"], safe="")
    url = f"{ch['homeserver'].rstrip('/')}/_matrix/client/v3/rooms/{room}/send/m.room.message/{urllib.parse.quote(txn)}"
    req = urllib.request.Request(url, method="PUT", data=json.dumps({"msgtype": "m.text", "body": body}).encode(),
                                 headers={"Authorization": f"Bearer {secret or ''}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:      # même transaction : pas de doublon au nouvel essai
        return json.loads(resp.read() or b"{}").get("event_id", "")


def _validate_notify(db: Session, principal: Principal, params: dict) -> dict:
    errors: dict = {}
    channels = {c["id"]: c for c in get_channels(db)}
    ch = channels.get(str(params.get("channel") or ""))
    if ch is None:
        errors["channel"] = "choisissez un canal (Paramètres → Notifications)"
    to = split_recipients(str(params.get("to") or ""))
    if ch and ch.get("kind") == "smtp":
        if not to:
            errors["to"] = "indiquez au moins un destinataire"
        elif len(to) > MAX_RECIPIENTS:
            errors["to"] = f"{MAX_RECIPIENTS} destinataires au plus"
        elif bad := [x for x in to if "{" not in x and not EMAIL_RE.match(x)]:
            errors["to"] = f"adresse invalide : {bad[0]}"
    subject = str(params.get("subject") or "")[:300]
    message = str(params.get("message") or "")
    if not message.strip():
        errors["message"] = "message requis"
    elif len(message) > 10000:
        errors["message"] = "10 000 caractères au plus"
    for key, text in (("to", str(params.get("to") or "")), ("subject", subject), ("message", message)):
        if bad := template_errors(text):
            errors[key] = "variable inconnue : " + ", ".join(bad)
    if errors:
        raise BrickInvalid(errors)
    return {"channel": ch["id"], "to": ", ".join(to), "subject": subject or "Theia : {workflow.name} — {asset.title}",
            "message": message}


def _run_notify(ctx: StepContext) -> dict:
    from mam import secretbox
    ch = next((c for c in get_channels(ctx.db) if c["id"] == ctx.params.get("channel")), None)
    if ch is None:
        raise BrickError(f"canal « {ctx.params.get('channel')} » retiré des Paramètres : corrigez la brique")
    try:
        secret = secretbox.decrypt(ch["secret"]) if ch.get("secret") else None
    except Exception:
        raise BrickError("secret du canal illisible (clé MAM_SECRET_KEY changée ?) : ressaisissez-le dans les Paramètres") from None
    body = render_template(ctx.params["message"], ctx)
    try:
        if ch["kind"] == "smtp":
            to = [x for x in split_recipients(render_template(ctx.params.get("to") or "", ctx)) if EMAIL_RE.match(x)]
            if not to:
                raise BrickError("aucun destinataire valide après remplacement des variables")
            subject = " ".join(render_template(ctx.params.get("subject") or "", ctx).split())[:300]
            ref = send_email(ch, to[:MAX_RECIPIENTS], subject, body, secret)
            target = ", ".join(to)
        else:
            ref = send_matrix(ch, body, secret, f"theia-{ctx.step_id or ctx.run_id}")
            target = ch["room_id"]
    except smtplib.SMTPAuthenticationError:
        raise BrickError(f"canal « {ch['name']} » : identifiants SMTP refusés") from None
    except smtplib.SMTPRecipientsRefused as exc:
        raise BrickError(f"destinataire refusé par le serveur : {', '.join(exc.recipients)[:200]}") from None
    except urllib.error.HTTPError as exc:
        raise BrickError(f"Matrix : HTTP {exc.code} {exc.read()[:200].decode(errors='replace')}", permanent=exc.code < 500) from None
    except (OSError, smtplib.SMTPException) as exc:          # réseau, serveur indisponible : nouvel essai
        raise BrickError(f"canal « {ch['name']} » injoignable : {type(exc).__name__}: {str(exc)[:200]}", permanent=False) from None
    log.info("notification de workflow envoyée", extra={"event": "workflow_notification_sent", "channel": ch["id"],
                                                         "kind": ch["kind"], "run_id": ctx.run_id})
    return {"channel": ch["name"], "kind": ch["kind"], "to": target, "ref": ref,
            "message": f"{'courriel' if ch['kind'] == 'smtp' else 'Matrix'} → {target}"[:300]}


NOTIFY_ACTIONS = {
    "notify.send": (Brick("notify.send", "action", "Notification",
                          "Envoie un courriel (SMTP) ou un message Matrix, avec variables (titre, résultat d'une analyse, "
                          "{error.message} après une sortie « échec »…). Canaux : Paramètres → Notifications.", "send",
                          "Intégrations",
                          (Param("channel", "notify_channel", "Canal", required=True),
                           Param("to", "template", "Destinataires (courriel)", help="Adresses séparées par des virgules."),
                           Param("subject", "template", "Objet (courriel)", default="Theia : {workflow.name} — {asset.title}"),
                           Param("message", "template", "Message", required=True,
                                 default="Le média « {asset.title} » ({asset.code}) a terminé le workflow {workflow.name}.",
                                 help=TEMPLATE_HELP)),
                          needs_asset=False, produces=(("to", "destinataires"), ("ref", "référence du message"))),
                    _validate_notify, _run_notify),
}

ACTIONS.update(NOTIFY_ACTIONS)
