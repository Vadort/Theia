"""Lien avec la conduite d'une salle de rédaction (NCS : ENPS, iNEWS, Octopus…) par le protocole ouvert MOS 2.8.5.

Theia est le serveur de médias (« MOS ») : il annonce ses médias au NCS, qui les propose au journaliste ; il reçoit les conduites, sait
quels sujets attendent encore leur vidéo, et prévient le NCS dès qu'elle est prête. Ce module lit et écrit les messages et applique les
changements de conduite ; les connexions sont dans mam.mos_gateway. MOS n'a ni mot de passe ni chiffrement : seules les adresses des NCS
déclarés dans Paramètres sont acceptées."""
from __future__ import annotations

import re
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime
from xml.sax.saxutils import escape

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from mam.models import AppSetting, Asset, AssetStatus, MosMessage, MosPlaceholder, Rundown

SETTING_KEY, STATE_KEY = "mos", "mos_state"
DEFAULTS = {"enabled": False, "mos_id": "theia.mos", "ncs": [], "folder_ids": []}
LOWER, UPPER = 10540, 10541
MAX_MESSAGE = 16 * 1024 * 1024
MAX_STORIES, MAX_ITEMS = 2000, 200
BAD_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]|[\ud800-\udfff]")
END = "</mos>"


class MosError(ValueError):
    """Message refusé : la raison est renvoyée au NCS (NACK)."""


class OutOfSync(MosError):
    """Conduite, sujet ou élément inconnu : la conduite entière est redemandée au NCS (roReq)."""


# --- Messages -----------------------------------------------------------------------------------------------------------

class Framer:
    """Découpe un flux d'octets en messages `<mos>…</mos>`. L'encodage est reconnu au premier octet (UCS-2 ou UTF-8)."""

    def __init__(self) -> None:
        self.buffer, self.encoding = b"", None

    def feed(self, data: bytes) -> list[str]:
        self.buffer += data
        if self.encoding is None:
            head = self.buffer.lstrip(b"\xef\xbb\xbf\xfe\xff \r\n\t")
            if len(self.buffer) < 4 or not head:
                return []
            i = self.buffer.find(b"<")
            if i < 0:
                raise MosError("ce n'est pas du MOS")
            self.encoding = "utf-16-be" if i and self.buffer[i - 1] == 0 else "utf-16-le" if self.buffer[i + 1:i + 2] == b"\0" else "utf-8"
        mark, out = END.encode(self.encoding), []
        step = 2 if self.encoding.startswith("utf-16") else 1
        while True:
            at = self.buffer.find(mark)
            while at >= 0 and at % step:
                at = self.buffer.find(mark, at + 1)
            if at < 0:
                break
            raw, self.buffer = self.buffer[:at + len(mark)], self.buffer[at + len(mark):]
            text = raw.decode(self.encoding, "replace")
            out.append(text[text.find("<"):])
        if len(self.buffer) > MAX_MESSAGE:
            raise MosError("message trop long")
        return out


def parse(text: str) -> tuple[dict, ET.Element]:
    """({mos, ncs, id}, élément du message)."""
    text = BAD_CHARS.sub("", re.sub(r"^\s*<\?xml[^>]*\?>", "", text.lstrip("\ufeff")))
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        raise MosError("définition de type (DOCTYPE) refusée")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise MosError(f"XML illisible : {exc}") from None
    head = {"mos": _text(root, "mosID"), "ncs": _text(root, "ncsID"), "id": _text(root, "messageID")}
    body = next((e for e in root if e.tag not in ("mosID", "ncsID", "messageID")), None)
    if root.tag != "mos" or body is None:
        raise MosError("message MOS sans contenu")
    return head, body


def _text(el: ET.Element, tag: str, limit: int = 128) -> str:
    return (el.findtext(tag) or "").strip()[:limit]


def tag(name: str, value, **attrs) -> str:
    extra = "".join(f' {k}="{escape(str(v), {chr(34): "&quot;"})}"' for k, v in attrs.items())
    return f"<{name}{extra}>{escape(BAD_CHARS.sub('', str(value if value is not None else '')))}</{name}>"


def message(mos_id: str, ncs_id: str, number, body: str) -> str:
    return f"<mos>{tag('mosID', mos_id)}{tag('ncsID', ncs_id)}{tag('messageID', number)}{body}</mos>"


def stamp(at: datetime | None = None) -> str:
    return (at or datetime.now()).strftime("%Y-%m-%dT%H:%M:%S")


def mos_ack(obj_id: str = "", ok: bool = True, why: str = "") -> str:
    return f"<mosAck>{tag('objID', obj_id)}{tag('objRev', 0)}{tag('status', 'ACK' if ok else 'NACK')}{tag('statusDescription', why)}</mosAck>"


def ro_ack(ro_id: str, status: str = "OK") -> str:
    return f"<roAck>{tag('roID', ro_id)}{tag('roStatus', status)}</roAck>"


def mach_info(mos_id: str) -> str:
    known = {0, 1, 2}
    profiles = "".join(f'<mosProfile number="{n}">{"YES" if n in known else "NO"}</mosProfile>' for n in range(8))
    return ("<listMachInfo><manufacturer>Theia</manufacturer><model>Theia</model><hwRev></hwRev><swRev>1</swRev><DOM></DOM><SN></SN>"
            f"{tag('ID', mos_id)}{tag('time', stamp())}<mosRev>2.8.5</mosRev><supportedProfiles deviceType=\"MOS\">{profiles}</supportedProfiles></listMachInfo>")


# --- Conduite -----------------------------------------------------------------------------------------------------------

def _item(el: ET.Element) -> dict:
    dur, base = _text(el, "itemUserTimingDur") or _text(el, "itemEdDur"), el.findtext("objTB")
    return {"id": _text(el, "itemID"), "slug": _text(el, "itemSlug", 255), "obj": _text(el, "objID"), "mos": _text(el, "mosID"),
            "channel": _text(el, "itemChannel"), "dur": int(dur) if dur.isdigit() else None, **({"tb": base.strip()[:12]} if base else {})}


def _story(el: ET.Element) -> dict:
    return {"id": _text(el, "storyID"), "slug": _text(el, "storySlug", 255), "num": _text(el, "storyNum", 32),
            "items": [_item(x) for x in el.findall("item")][:MAX_ITEMS]}


def stories_of(el: ET.Element) -> list[dict]:
    return [_story(x) for x in el.findall("story")][:MAX_STORIES]


def _place(rows: list[dict], before: str, new: list[dict], what: str) -> list[dict]:
    """`new` placés avant l'élément `before` (vide : à la fin). Un identifiant déjà présent est remplacé, jamais en double : un message
    répété après une coupure ne change rien."""
    ids = {n["id"] for n in new}
    rest = [r for r in rows if r["id"] not in ids]
    if not before or before in ids:
        at = len(rest) if not before else next((i for i, r in enumerate(rows) if r["id"] == before), len(rest))
        return rest[:at] + new + rest[at:]
    at = _index(rest, before, what)
    return rest[:at] + new + rest[at:]


def _index(rows: list[dict], key: str, what: str) -> int:
    for i, r in enumerate(rows):
        if r["id"] == key:
            return i
    raise OutOfSync(f"{what} inconnu : {key}")


def edit(rows: list[dict], operation: str, target: str, new: list[dict], ids: list[str], what: str) -> list[dict]:
    """INSERT, REPLACE, MOVE, DELETE, SWAP sur une liste de sujets ou d'éléments."""
    if operation == "INSERT":
        return _place(rows, target, new, what)
    if operation == "REPLACE":
        at = _index(rows, target, what)
        fresh = {n["id"] for n in new}
        return [r for r in rows[:at] if r["id"] not in fresh] + new + [r for r in rows[at + 1:] if r["id"] not in fresh]
    if operation == "MOVE":
        moved = [rows[_index(rows, i, what)] for i in ids]
        return rows if target in ids else _place(rows, target, moved, what)
    if operation == "DELETE":
        gone = set(ids)
        return [r for r in rows if r["id"] not in gone]
    if operation == "SWAP":
        if len(ids) != 2:
            raise MosError("échange : deux identifiants attendus")
        a, b = _index(rows, ids[0], what), _index(rows, ids[1], what)
        out = list(rows)
        out[a], out[b] = rows[b], rows[a]
        return out
    raise MosError(f"opération inconnue : {operation}")


LEGACY = {"roStoryAppend": "INSERT", "roStoryInsert": "INSERT", "roStoryReplace": "REPLACE", "roStoryMove": "MOVE", "roStoryMoveMultiple": "MOVE",
          "roStorySwap": "SWAP", "roStoryDelete": "DELETE", "roItemInsert": "INSERT", "roItemReplace": "REPLACE", "roItemMoveMultiple": "MOVE",
          "roItemDelete": "DELETE"}
CHANGES = {*LEGACY, "roElementAction"}


def apply(stories: list[dict], el: ET.Element) -> list[dict]:
    """Conduite après un message de changement (roElementAction, ou l'un des anciens messages équivalents)."""
    if el.tag == "roElementAction":
        operation, source, target = (el.get("operation") or "").upper(), el.find("element_source"), el.find("element_target")
        if source is None:
            raise MosError("element_source absent")
        story, item = (_text(target, "storyID"), _text(target, "itemID")) if target is not None else ("", "")
        new_items, item_ids = [_item(x) for x in source.findall("item")], [(x.text or "").strip() for x in source.findall("itemID")]
        new, ids = stories_of(source), [(x.text or "").strip() for x in source.findall("storyID")]
        on_items = bool(new_items or item_ids)
    else:
        operation = LEGACY[el.tag]
        on_items = el.tag.startswith("roItem")
        all_stories, all_items = ([(x.text or "").strip() for x in el.findall(t)] for t in ("storyID", "itemID"))
        new, new_items = stories_of(el), [_item(x) for x in el.findall("item")]
        story, item, ids, item_ids = "", "", [], []
        if on_items:
            story = all_stories[0] if all_stories else ""
            if operation in ("INSERT", "REPLACE"):
                item = all_items[0] if all_items else ""
            elif operation == "MOVE":
                item_ids, item = all_items[:-1], all_items[-1] if all_items else ""
            else:
                item_ids = all_items
        elif operation in ("INSERT", "REPLACE"):
            story = all_stories[0] if all_stories else ""
        elif operation == "MOVE":                        # le dernier identifiant est la place d'arrivée ; absent ou vide : la fin
            ids, story = (all_stories[:-1], all_stories[-1]) if len(all_stories) > 1 else (all_stories, "")
        else:
            ids = all_stories
    if not on_items:
        out = edit(stories, operation, story, _keep_text(stories, new), ids, "sujet")
    else:
        at = _index(stories, story, "sujet")
        out = list(stories)
        out[at] = {**stories[at], "items": edit(stories[at]["items"], operation, item, new_items, item_ids, "élément")[:MAX_ITEMS]}
    return out[:MAX_STORIES]


def _keep_text(old: list[dict], new: list[dict]) -> list[dict]:
    texts = {s["id"]: s["text"] for s in old if s.get("text")}
    return [{**s, "text": texts[s["id"]]} if s["id"] in texts else s for s in new]


def story_body(el: ET.Element) -> tuple[str, list[dict]]:
    """(texte du sujet, éléments cités dans le texte) d'un roStorySend."""
    body = el.find("storyBody")
    if body is None:
        return "", []
    lines = [" ".join("".join(p.itertext()).split()) for p in body.iter("p")]
    return "\n".join(x for x in lines if x)[:8000], [_item(x) for x in body.iter("storyItem")][:MAX_ITEMS]


# --- États -------------------------------------------------------------------------------------------------------------

READY = "ready"

def get_config(db: Session) -> dict:
    row = db.get(AppSetting, SETTING_KEY)
    return {**DEFAULTS, **((row.value or {}) if row else {})}


def asset_state(a: Asset) -> str:
    if a.missing_since is not None:
        return "missing"
    if (a.archive or {}).get("kind") == "remote":
        return "archived"
    return READY if a.status == AssetStatus.INDEXED else "processing"


def resolve(db: Session, obj_ids) -> dict[str, dict]:
    """{objID : {state, asset, placeholder}} des objets de Theia."""
    ids = {i for i in obj_ids if i}
    out: dict[str, dict] = {}
    if not ids:
        return out
    waiting = {p.obj_id: p for p in db.scalars(select(MosPlaceholder).where(MosPlaceholder.obj_id.in_(ids)))}
    linked = {p.asset_id for p in waiting.values() if p.asset_id}
    assets = db.scalars(select(Asset).where(Asset.code.in_({i.upper() for i in ids}) | Asset.id.in_(linked))).all()
    by_code, by_id = {a.code: a for a in assets}, {a.id: a for a in assets}
    for i in ids:
        p = waiting.get(i)
        a = by_id.get(p.asset_id) if p else by_code.get(i.upper())
        out[i] = {"state": asset_state(a) if a else "waiting" if p else "unknown", "asset": a, "placeholder": p}
    return out


def own_items(rundown: Rundown, mos_id: str) -> list[tuple[dict, dict]]:
    return [(s, i) for s in rundown.stories or [] for i in s["items"] if i["mos"].lower() == mos_id.lower()]


def send(db: Session, ncs_id: str, port: str, body: str) -> None:
    db.add(MosMessage(ncs_id=ncs_id, port=port, body=body))


def announce(db: Session, cfg: dict) -> int:
    """États (READY / NOT READY) nouveaux ou changés annoncés aux NCS. Renvoie le nombre de messages."""
    known, n = {c["id"] for c in cfg["ncs"]}, 0
    rows = [r for r in db.scalars(select(Rundown)) if r.ncs_id in known]
    states = resolve(db, {i["obj"] for r in rows for _, i in own_items(r, cfg["mos_id"])})
    for r in rows:
        now = {}
        for s, i in own_items(r, cfg["mos_id"]):
            status = "READY" if states.get(i["obj"], {}).get("state") == READY else "NOT READY"
            key = f"{s['id']}|{i['id']}|{i['obj']}"
            now[key] = status
            if (r.sent or {}).get(key) != status:
                channel = tag("itemChannel", i["channel"]) if i["channel"] else ""
                send(db, r.ncs_id, "upper", f'<roElementStat element="ITEM">{tag("roID", r.ro_id)}{tag("storyID", s["id"])}{tag("itemID", i["id"])}'
                     f'{tag("objID", i["obj"])}{channel}{tag("status", status)}{tag("time", stamp())}</roElementStat>')
                n += 1
        if now != (r.sent or {}):
            r.sent, r.updated_at = now, r.updated_at      # un état annoncé ne change pas la conduite
    return n


def object_body(a: Asset | None, obj_id: str, status: str, placeholder: MosPlaceholder | None = None) -> str:
    """mosObj d'un média (ou d'une vidéo attendue, ou d'un média supprimé)."""
    from mam.workflows.media_ops import probe_fps
    kind = ((a.media_metadata or {}).get("detected_kind") if a else None) or "video"
    fps = round(probe_fps(a.media_metadata or {}), 2) if a and kind == "video" else 0
    base = f"{fps:g}" if fps else "25" if kind == "video" else "100"
    seconds = (a.duration_seconds if a else placeholder.duration if placeholder else 0) or 0
    title = a.title if a else placeholder.slug if placeholder else obj_id
    created = stamp((a or placeholder).created_at if a or placeholder else None)
    changed = stamp(a.updated_at if a else None)
    return (f"<mosObj>{tag('objID', obj_id)}{tag('objSlug', title[:128])}{tag('objType', {'video': 'VIDEO', 'audio': 'AUDIO'}.get(kind, 'STILL'))}"
            f"{tag('objTB', base)}{tag('objRev', (a.file_version if a else 0) or 1)}{tag('objDur', round(seconds * float(base)))}{tag('status', status)}"
            f"{tag('objAir', 'READY' if a and asset_state(a) == READY else 'NOT READY')}"
            f"<createdBy>Theia</createdBy>{tag('created', created)}<changedBy>Theia</changedBy>{tag('changed', changed)}"
            f"{tag('description', (placeholder.description or '')[:2000] if placeholder else '')}</mosObj>")


def item_reference(mos_id: str, a: Asset) -> str:
    """Référence d'un média, à glisser dans un sujet du NCS (ncsItem, MOS 2.8.5 § 5.3.8)."""
    from mam.workflows.media_ops import probe_fps
    fps = round(probe_fps(a.media_metadata or {}), 2) or 25
    return (f"<mos><ncsItem><item><itemID>0</itemID>{tag('itemSlug', a.title[:128])}{tag('objID', a.code)}{tag('mosID', mos_id)}"
            f"{tag('mosAbstract', a.title[:128])}{tag('itemEdStart', 0)}{tag('itemEdDur', round((a.duration_seconds or 0) * fps))}</item></ncsItem></mos>")


def new_placeholder(db: Session, ncs_id: str, el: ET.Element) -> MosPlaceholder:
    base, dur = _text(el, "objTB"), _text(el, "objDur")
    try:
        seconds = float(dur) / float(base) if dur and base and float(base) else None
    except ValueError:
        seconds = None
    slug = _text(el, "objSlug", 255)
    if not slug:
        raise MosError("objSlug absent")
    if (db.scalar(select(func.count()).select_from(MosPlaceholder).where(MosPlaceholder.ncs_id == ncs_id, MosPlaceholder.asset_id.is_(None))) or 0) >= 5000:
        raise MosError("trop de vidéos attendues")
    desc = el.find("description")
    row = MosPlaceholder(obj_id=f"ATT-{uuid.uuid4().hex[:10].upper()}", ncs_id=ncs_id, slug=slug, duration=seconds,
                         description=" ".join("".join(desc.itertext()).split())[:4000] if desc is not None else None, created_by=_text(el, "createdBy") or None)
    db.add(row)
    db.flush()
    return row


def handle(db: Session, cfg: dict, head: dict, el: ET.Element) -> str | None:
    """Traite un message d'un NCS déclaré ; renvoie le contenu de la réponse (None : aucune). L'appelant valide la transaction."""
    ncs, mos_id = head["ncs"], cfg["mos_id"]
    if el.tag == "heartbeat":
        return f"<heartbeat>{tag('time', stamp())}</heartbeat>"
    if el.tag == "reqMachInfo":
        return mach_info(mos_id)
    if el.tag in ("mosAck", "roAck", "listMachInfo", "roListAll"):
        return None
    if el.tag == "mosReqObj":
        obj = _text(el, "objID")
        found = resolve(db, [obj]).get(obj) or {}
        if found.get("state") in (None, "unknown") or not _exposed(db, cfg, found["asset"], found["placeholder"]):
            return mos_ack(obj, False, "objet inconnu")
        return object_body(found["asset"], obj, "UPDATED", found["placeholder"])
    if el.tag == "mosReqAll":
        return None                                       # réponse en plusieurs messages : mam.mos_gateway
    if el.tag == "mosObjCreate":
        row = new_placeholder(db, ncs, el)
        send(db, ncs, "lower", object_body(None, row.obj_id, "NEW", row))
        return mos_ack(row.obj_id, True, row.obj_id)
    if not el.tag.startswith("ro"):
        return mos_ack("", False, f"message non pris en charge : {el.tag}")
    ro_id = _text(el, "roID")
    if not ro_id:
        raise MosError("roID absent")
    row = db.scalar(select(Rundown).where(Rundown.ncs_id == ncs, Rundown.ro_id == ro_id).with_for_update())
    if el.tag in ("roCreate", "roReplace", "roList"):
        if row is None:
            row = Rundown(ncs_id=ncs, ro_id=ro_id, stories=[], sent={})
            db.add(row)
        _describe(row, el)
        row.stories = _keep_text(row.stories or [], stories_of(el))
        return None if el.tag == "roList" else ro_ack(ro_id)
    if el.tag == "roDelete":
        if row is not None:
            db.delete(row)
        return ro_ack(ro_id)
    if el.tag in ("roElementStat", "roStat", "roItemStat"):
        return ro_ack(ro_id)
    if row is None:
        raise OutOfSync(f"conduite inconnue : {ro_id}")
    if el.tag in CHANGES:
        row.stories = apply(row.stories or [], el)
    elif el.tag == "roMetadataReplace":
        _describe(row, el)
    elif el.tag == "roReadyToAir":
        row.ready = _text(el, "roAir").upper() == "READY"
    elif el.tag == "roStorySend":
        story, (text, items) = _text(el, "storyID"), story_body(el)
        at, stories = _index(row.stories or [], story, "sujet"), list(row.stories)
        old = stories[at]
        stories[at] = {**old, "slug": _text(el, "storySlug", 255) or old["slug"], "num": _text(el, "storyNum", 32) or old["num"], "text": text,
                       "items": old["items"] or items}
        row.stories = stories
    elif el.tag == "roReq":
        return ro_list(row)
    else:
        return ro_ack(ro_id, f"NACK : message non pris en charge ({el.tag})")
    return ro_ack(ro_id)


def _describe(row: Rundown, el: ET.Element) -> None:
    for field, name, limit in (("slug", "roSlug", 255), ("channel", "roChannel", 128), ("starts_at", "roEdStart", 40), ("duration", "roEdDur", 40)):
        if el.find(name) is not None or field == "slug" and not row.slug:
            setattr(row, field, _text(el, name, limit) or ("" if field == "slug" else None))


def ro_list(row: Rundown) -> str:
    def item(i: dict) -> str:
        return (f"<item>{tag('itemID', i['id'])}{tag('itemSlug', i['slug'])}{tag('objID', i['obj'])}{tag('mosID', i['mos'])}"
                + (tag("itemChannel", i["channel"]) if i["channel"] else "") + (tag("itemEdDur", i["dur"]) if i["dur"] is not None else "") + "</item>")
    stories = "".join(f"<story>{tag('storyID', s['id'])}{tag('storySlug', s['slug'])}{tag('storyNum', s['num'])}{''.join(map(item, s['items']))}</story>"
                      for s in row.stories or [])
    return f"<roList>{tag('roID', row.ro_id)}{tag('roSlug', row.slug)}{stories}</roList>"


def exposed_folders(db: Session, cfg: dict) -> set[uuid.UUID]:
    """Dossiers proposés à la rédaction, sous-dossiers compris."""
    from mam.models import Folder
    roots = set(cfg.get("folder_ids") or [])
    if not roots:
        return set()
    return {i for i, path in db.execute(select(Folder.id, Folder.path)) if roots & set(path.strip("/").split("/")) or str(i) in roots}


def _exposed(db: Session, cfg: dict, asset: Asset | None, placeholder: MosPlaceholder | None) -> bool:
    return placeholder is not None or (asset is not None and asset.folder_id in exposed_folders(db, cfg))
