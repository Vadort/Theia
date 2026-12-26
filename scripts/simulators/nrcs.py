#!/usr/bin/env python3
"""Salle de rédaction simulée (NCS) : parle MOS 2.8.5 à Theia comme ENPS, iNEWS ou Octopus.

    python3 scripts/simulators/nrcs.py --theia 10.0.0.3

Reçoit les médias annoncés par Theia (port 10540), crée une conduite avec eux, demande une vidéo qui n'existe pas encore, puis modifie la
conduite (ajout, déplacement, échange, remplacement, suppression) et affiche les états « prêt / pas prêt » renvoyés par Theia.
Dans Theia : Paramètres → Échanges → Conduites (MOS), ajouter la rédaction « ncs.simulateur » avec l'adresse de cette machine.
--loop 60 : un changement toutes les 60 s, sans fin. --delete : supprime la conduite à la fin. Python seul."""
import argparse
import random
import re
import socket
import sys
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from xml.sax.saxutils import escape

STORIES = ["Titres", "Incendie du port", "Conseil municipal", "Météo", "Sport : la finale", "Culture", "Plateau", "Grève des transports", "Fermeture"]


class NRCS:
    def __init__(self, a) -> None:
        self.a, self.lock = a, threading.Lock()
        self.objects: dict[str, dict] = {}
        self.states: dict[str, str] = {}
        self.stories: list[dict] = []
        self.number, self.refused, self.sent = int(time.time()), 0, 0
        self.conn: dict[int, tuple[socket.socket, list]] = {}

    def say(self, text: str) -> None:
        print(f"{datetime.now():%H:%M:%S}  {text}", flush=True)

    def wrap(self, number, body: str) -> bytes:
        return (f"<mos><mosID>{self.a.mos_id}</mosID><ncsID>{self.a.ncs_id}</ncsID><messageID>{number}</messageID>{body}</mos>").encode(self.a.encoding)

    def messages(self, conn: socket.socket, buffer: list):
        """Messages complets lus sur cette connexion."""
        end = "</mos>".encode(self.a.encoding)
        while True:
            at = buffer[0].find(end)
            if at >= 0:
                raw, buffer[0] = buffer[0][:at + len(end)], buffer[0][at + len(end):]
                text = raw.decode(self.a.encoding, "replace")
                yield ET.fromstring(re.sub(r"^[^<]*(<\?xml[^>]*\?>)?", "", text))
                continue
            data = conn.recv(65536)
            if not data:
                return
            buffer[0] += data

    # --- Theia → rédaction ---------------------------------------------------------------------------------------------
    def listen(self, port: int) -> None:
        server = socket.create_server((self.a.bind, port))
        def loop() -> None:
            while True:
                conn, _ = server.accept()
                threading.Thread(target=self.serve, args=(conn,), daemon=True).start()
        threading.Thread(target=loop, daemon=True).start()

    def serve(self, conn: socket.socket) -> None:
        try:
            for root in self.messages(conn, [b""]):
                body = next(e for e in root if e.tag not in ("mosID", "ncsID", "messageID"))
                answer = self.answer(body)
                if answer:
                    conn.sendall(self.wrap(root.findtext("messageID") or "", answer))
        except (OSError, ET.ParseError, StopIteration) as exc:
            self.say(f"connexion fermée : {exc}")

    def answer(self, el: ET.Element) -> str:
        text = lambda k: (el.findtext(k) or "").strip()  # noqa: E731
        if el.tag == "heartbeat":
            return f"<heartbeat><time>{datetime.now():%Y-%m-%dT%H:%M:%S}</time></heartbeat>"
        if el.tag == "mosObj":
            obj, status = text("objID"), text("status")
            with self.lock:
                if status == "DELETED":
                    self.objects.pop(obj, None)
                else:
                    self.objects[obj] = {"slug": text("objSlug"), "dur": text("objDur"), "tb": text("objTB"), "air": text("objAir")}
            self.say(f"média {status.lower():8} {obj}  {text('objSlug')}  {text('objAir')}")
            return f"<mosAck><objID>{escape(obj)}</objID><objRev>{text('objRev')}</objRev><status>ACK</status><statusDescription></statusDescription></mosAck>"
        if el.tag == "roElementStat":
            self.states[f"{text('storyID')}/{text('itemID')}"] = text("status")
            self.say(f"état    {text('storyID')} / {text('objID')} : {text('status')}")
            return f"<roAck><roID>{escape(text('roID'))}</roID><roStatus>OK</roStatus></roAck>"
        if el.tag == "roReq":
            self.say("Theia redemande la conduite entière")
            return f"<roList>{self.head()}{''.join(map(self.story, self.stories))}</roList>"
        return ""

    # --- Rédaction → Theia ---------------------------------------------------------------------------------------------
    def send(self, port: int, body: str) -> ET.Element:
        self.number += 1
        self.sent += 1
        for attempt in range(5):                       # même messageID à chaque essai, comme le demande la norme
            try:
                if port not in self.conn:
                    conn = socket.create_connection((self.a.theia, port), timeout=15)
                    self.conn[port] = (conn, [b""])
                conn, buffer = self.conn[port]
                conn.sendall(self.wrap(self.number, body))
                for root in self.messages(conn, buffer):
                    if (root.findtext("messageID") or "") == str(self.number):
                        el = next(e for e in root if e.tag not in ("mosID", "ncsID", "messageID"))
                        said = el.findtext("roStatus") or el.findtext("status") or ""
                        if said.startswith("NACK"):
                            self.refused += 1
                            self.say(f"refusé par Theia : {said} {el.findtext('statusDescription') or ''}")
                        return el
                raise OSError("connexion fermée par Theia (cette adresse est-elle déclarée ?)")
            except OSError as exc:
                self.conn.pop(port, None)
                self.say(f"envoi impossible ({exc}) : nouvel essai")
                time.sleep(2 * (attempt + 1))
        raise SystemExit("Theia ne répond pas")

    def head(self) -> str:
        return f"<roID>{escape(self.a.ro)}</roID><roSlug>{escape(self.a.title)}</roSlug><roEdStart>{datetime.now():%Y-%m-%dT}20:00:00</roEdStart><roEdDur>00:30:00</roEdDur>"

    def item(self, i: dict) -> str:
        return (f"<item><itemID>{i['id']}</itemID><itemSlug>{escape(i['slug'])}</itemSlug><objID>{escape(i['obj'])}</objID><mosID>{self.a.mos_id}</mosID>"
                f"<itemEdDur>{i['dur']}</itemEdDur></item>")

    def story(self, s: dict) -> str:
        return (f"<story><storyID>{s['id']}</storyID><storySlug>{escape(s['slug'])}</storySlug><storyNum>{s['num']}</storyNum>"
                f"{''.join(map(self.item, s['items']))}</story>")

    def new_story(self, slug: str, obj: str | None) -> dict:
        n = max([int(s["id"][1:]) for s in self.stories] or [0]) + 1
        known = self.objects.get(obj or "", {})
        items = [{"id": f"{n}0", "slug": known.get("slug") or slug, "obj": obj, "dur": known.get("dur") or 250}] if obj else []
        return {"id": f"S{n}", "slug": slug, "num": f"A{n}", "items": items}

    def action(self, operation: str, target: str, source: str) -> None:
        where = f"<element_target><storyID>{target}</storyID></element_target>" if target else ""
        self.send(self.a.upper, f'<roElementAction operation="{operation}"><roID>{escape(self.a.ro)}</roID>{where}<element_source>{source}</element_source></roElementAction>')

    def change(self) -> None:
        """Un changement de conduite, pris au hasard ; la conduite de Theia doit rester identique à celle-ci."""
        ids = [s["id"] for s in self.stories]
        kind = random.choice(["INSERT", "MOVE", "SWAP", "REPLACE", "DELETE"] if len(ids) > 4 else ["INSERT"])
        media = random.choice(list(self.objects) or [None])
        if kind == "INSERT":
            s, before = self.new_story(random.choice(STORIES), media), random.choice(ids) if ids else ""
            self.stories.insert(ids.index(before) if before else 0, s)
            self.action(kind, before, self.story(s))
        elif kind == "MOVE":
            moved, before = random.sample(ids, 2)
            s = self.stories.pop(ids.index(moved))
            self.stories.insert(next(i for i, x in enumerate(self.stories) if x["id"] == before), s)
            self.action(kind, before, f"<storyID>{moved}</storyID>")
        elif kind == "SWAP":
            a, b = (ids.index(x) for x in random.sample(ids, 2))
            self.action(kind, "", f"<storyID>{ids[a]}</storyID><storyID>{ids[b]}</storyID>")
            self.stories[a], self.stories[b] = self.stories[b], self.stories[a]
        elif kind == "REPLACE":
            at = random.randrange(len(ids))
            s = self.new_story(random.choice(STORIES), media)
            self.stories[at] = s
            self.action(kind, ids[at], self.story(s))
        else:
            gone = random.choice(ids)
            self.stories = [s for s in self.stories if s["id"] != gone]
            self.action(kind, "", f"<storyID>{gone}</storyID>")
        self.say(f"conduite : {kind} → {' '.join(s['id'] for s in self.stories)}")

    def same(self) -> bool:
        """La conduite tenue par Theia (roReq) est-elle identique à celle-ci ?"""
        el = self.send(self.a.upper, f"<roReq><roID>{escape(self.a.ro)}</roID></roReq>")
        theirs = [(s.findtext("storyID"), [(i.findtext("itemID"), i.findtext("objID")) for i in s.findall("item")]) for s in el.findall("story")]
        return theirs == [(s["id"], [(i["id"], i["obj"]) for i in s["items"]]) for s in self.stories]


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--theia", required=True, help="adresse du serveur qui porte le service mos-gateway")
    p.add_argument("--mos-id", default="theia.mos")
    p.add_argument("--ncs-id", default="ncs.simulateur")
    p.add_argument("--bind", default="0.0.0.0")
    p.add_argument("--lower", type=int, default=10540)
    p.add_argument("--upper", type=int, default=10541)
    p.add_argument("--listen-lower", type=int, default=10540, help="port d'écoute de la rédaction pour les médias")
    p.add_argument("--listen-upper", type=int, default=10541)
    p.add_argument("--encoding", choices=("utf-16-be", "utf-8"), default="utf-16-be")
    p.add_argument("--ro", default=f"JT20-{datetime.now():%Y%m%d}")
    p.add_argument("--title", default="Journal de 20 h (simulé)")
    p.add_argument("--wait", type=float, default=20, help="attente des médias annoncés par Theia, en secondes au plus")
    p.add_argument("--loop", type=float, default=0, help="un changement toutes les N secondes, sans fin")
    p.add_argument("--changes", type=int, default=6)
    p.add_argument("--delete", action="store_true")
    a = p.parse_args()
    n = NRCS(a)
    n.listen(a.listen_lower)
    n.listen(a.listen_upper)
    info = n.send(a.lower, "<reqMachInfo/>")
    n.say(f"relié à {info.findtext('manufacturer')} {info.findtext('model')}, MOS {info.findtext('mosRev')}")
    listing = n.send(a.lower, "<mosReqAll><pause>1</pause></mosReqAll>")
    n.say(f"liste des médias demandée ({listing.tag})")
    end, seen, still = time.time() + a.wait, 0, 0
    while time.time() < end and still < 4:             # la liste est arrivée quand plus rien ne s'ajoute depuis 2 s
        time.sleep(0.5)
        still = still + 1 if n.objects and len(n.objects) == seen else 0
        seen = len(n.objects)
    ack = n.send(a.lower, "<mosObjCreate><objSlug>Reportage grève (à monter)</objSlug><objType>VIDEO</objType><objTB>25</objTB><objDur>2250</objDur>"
                 "<createdBy>Rédaction</createdBy><description><p>1 min 30, avec deux interviews</p></description></mosObjCreate>")
    wanted = ack.findtext("objID")
    n.say(f"vidéo demandée à Theia : {wanted}")
    media = [o for o in n.objects if o != wanted]
    n.stories = []
    for k, slug in enumerate(STORIES):
        n.stories.append(n.new_story(slug, wanted if slug.startswith("Grève") else media[k % len(media)] if media and slug != "Plateau" else None))
    n.send(a.upper, f"<roCreate>{n.head()}{''.join(map(n.story, n.stories))}</roCreate>")
    n.say(f"conduite « {a.title} » créée : {len(n.stories)} sujets")
    s = n.stories[1]
    n.send(a.upper, f"<roStorySend><roID>{escape(a.ro)}</roID><storyID>{s['id']}</storyID><storySlug>{escape(s['slug'])}</storySlug><storyNum>{s['num']}</storyNum>"
           "<storyBody><p>Le feu a pris vers quatre heures ce matin.</p><p>Les pompiers sont restés sur place toute la journée.</p></storyBody></roStorySend>")
    done = 0
    try:
        while a.loop or done < a.changes:
            time.sleep(a.loop or 0.5)
            n.change()
            done += 1
            if not n.same():
                n.say("ÉCART : la conduite de Theia n'est plus la même")
                return 1
    except KeyboardInterrupt:
        pass
    n.send(a.upper, f"<roReadyToAir><roID>{escape(a.ro)}</roID><roAir>READY</roAir></roReadyToAir>")
    time.sleep(3)
    if a.delete:
        n.send(a.upper, f"<roDelete><roID>{escape(a.ro)}</roID></roDelete>")
    n.say(f"fini : {n.sent} messages envoyés, {n.refused} refusés, {done} changements vérifiés, {len(n.objects)} médias connus, {len(n.states)} états reçus")
    return 1 if n.refused else 0


if __name__ == "__main__":
    sys.exit(main())
