"""Passerelle MOS : connexions avec les salles de rédaction (NCS) déclarées dans Paramètres → Échanges → Conduites (MOS).

    python -m mam.mos_gateway

Écoute les deux ports du protocole (10540 : médias ; 10541 : conduites) et n'accepte que les adresses des NCS déclarés. Les messages à
envoyer sont dans la base (mos_queue) : gardés, dans l'ordre, jusqu'à l'accusé de réception. Une seule instance."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import signal
import socket
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select

from mam import mos
from mam.models import AppSetting, Asset, AssetStatus, MosMessage, MosObject, MosPlaceholder, Rundown

log = logging.getLogger("mam.mos")
STATUS_KEY = "mam:mos:status"
STATUS_EVERY, STATUS_LATE = 10, 45
ACK_TIMEOUT, RETRY, HEARTBEAT_EVERY = 15, 10, 30
IDLE = 900                               # connexion d'un NCS sans aucun message
MAX_CONNECTIONS = 32
MAX_QUEUE = 20000                        # au-delà (NCS arrêté longtemps), les médias ne sont plus annoncés jusqu'à son retour
CATALOGUE_EVERY, FULL_EVERY, BATCH = 20, 600, 500
ACKS = ("mosAck", "roAck", "heartbeat", "roList", "listMachInfo", "roListAll")


def addresses(host: str) -> set[str]:
    try:
        return {info[4][0].removeprefix("::ffff:") for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)}
    except OSError:
        return set()


class Gateway:
    def __init__(self, session, redis=None, lower: int = mos.LOWER, upper: int = mos.UPPER, bind: str = "0.0.0.0", clock=time.time) -> None:
        self.session, self.redis, self.clock, self.bind = session, redis, clock, bind
        self.ports = {"lower": lower, "upper": upper}
        self.stop, self.lock = threading.Event(), threading.Lock()
        self.cfg: dict = dict(mos.DEFAULTS)
        self.allowed: dict[str, list[dict]] = {}
        self.links: dict[str, dict] = {}                         # par NCS : connexions, derniers échanges, erreur
        self.seen: OrderedDict[tuple, tuple[str, str]] = OrderedDict()   # (ncs, port, messageID) → (message, réponse) : essais répétés
        self.senders: dict[tuple[str, str], Sender] = {}
        self.wake = threading.Event()
        self.changed_since: datetime | None = None
        self.last_full = 0.0
        self.sockets: set[socket.socket] = set()

    # --- Réglages et état ---------------------------------------------------------------------------------------------
    def refresh(self) -> None:
        with self.session() as db:
            cfg = mos.get_config(db)
        allowed: dict[str, list[dict]] = {}
        for ncs in cfg["ncs"] if cfg["enabled"] else []:
            for ip in addresses(ncs["host"]):
                allowed.setdefault(ip, []).append(ncs)
        if cfg != self.cfg:
            self.last_full = 0.0
        self.cfg, self.allowed = cfg, allowed
        wanted = {(n["id"], port): n for n in (cfg["ncs"] if cfg["enabled"] else []) for port in ("lower", "upper")}
        for key, sender in list(self.senders.items()):
            if wanted.get(key) != sender.ncs:
                sender.close()
                del self.senders[key]
        for key, ncs in wanted.items():
            if key not in self.senders:
                self.senders[key] = Sender(self, ncs, key[1])
                self.senders[key].start()
        with self.lock:
            self.links = {n["id"]: self.links.get(n["id"], {"open": 0, "in": None, "out": None, "error": None}) for n in cfg["ncs"]}

    def note(self, ncs_id: str, **values) -> None:
        with self.lock:
            link = self.links.setdefault(ncs_id, {"open": 0, "in": None, "out": None, "error": None})
            link["open"] += values.pop("opened", 0)
            link.update(values)

    def publish(self) -> None:
        with self.session() as db:
            waiting = dict(db.execute(select(MosMessage.ncs_id, func.count()).group_by(MosMessage.ncs_id)).all())
        with self.lock:
            links = [{"id": k, "pending": waiting.get(k, 0), **v} for k, v in self.links.items()]
        if self.redis is not None:
            self.redis.set(STATUS_KEY, json.dumps({"at": self.clock(), "enabled": self.cfg["enabled"], "ncs": links}))

    # --- Réception ----------------------------------------------------------------------------------------------------
    def listen(self, port_name: str) -> socket.socket:
        server = socket.create_server((self.bind, self.ports[port_name]), backlog=16)
        self.ports[port_name] = server.getsockname()[1]
        threading.Thread(target=self._accept, args=(server, port_name), name=f"mos-{port_name}", daemon=True).start()
        return server

    def _accept(self, server: socket.socket, port_name: str) -> None:
        server.settimeout(1)
        while not self.stop.is_set():
            try:
                conn, peer = server.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            ip = peer[0].removeprefix("::ffff:")
            if not self.allowed.get(ip) or len(self.sockets) >= MAX_CONNECTIONS:
                log.warning("connexion MOS refusée : adresse non déclarée ou trop de connexions", extra={"event": "mos_refused", "peer": ip})
                conn.close()
                continue
            threading.Thread(target=self._serve, args=(conn, ip, port_name), daemon=True, name=f"mos-in-{port_name}").start()

    def _serve(self, conn: socket.socket, ip: str, port_name: str) -> None:
        framer, last, ncs = mos.Framer(), self.clock(), None
        self.sockets.add(conn)
        try:
            conn.settimeout(1)
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            while not self.stop.is_set() and ip in self.allowed:
                try:
                    data = conn.recv(65536)
                except TimeoutError:
                    if self.clock() - last > IDLE:
                        return
                    continue
                if not data:
                    return
                last = self.clock()
                for text in framer.feed(data):
                    who, answers = self.receive(ip, port_name, text)
                    if who and who != ncs:
                        if ncs:
                            self.note(ncs, opened=-1)
                        ncs = who
                        self.note(ncs, opened=1)
                    for answer in answers:
                        conn.settimeout(ACK_TIMEOUT)
                        conn.sendall(answer.encode(framer.encoding, "replace"))
                        conn.settimeout(1)
        except (OSError, mos.MosError) as exc:
            log.info("connexion MOS fermée : %s", exc, extra={"event": "mos_closed", "peer": ip})
        finally:
            if ncs:
                self.note(ncs, opened=-1)
            self.sockets.discard(conn)
            conn.close()

    def receive(self, ip: str, port_name: str, text: str) -> tuple[str | None, list[str]]:
        """(NCS reconnu, réponses) d'un message reçu de cette adresse."""
        head, el = mos.parse(text)
        ncs = next((n for n in self.allowed.get(ip, []) if n["id"].lower() == head["ncs"].lower()), None)
        if ncs is None:
            raise mos.MosError(f"ncsID non déclaré pour cette adresse : {head['ncs']}")
        head["ncs"] = ncs["id"]
        self.note(ncs["id"], **{"in": self.clock()})
        wrap = lambda body: mos.message(self.cfg["mos_id"], ncs["id"], head["id"], body)  # noqa: E731
        key, print_ = (ncs["id"], port_name, head["id"]), hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
        repeat = self.seen.get(key) if head["id"] else None
        if repeat and repeat[0] == print_ and el.tag != "heartbeat":
            return ncs["id"], [repeat[1]] if repeat[1] else []     # même message renvoyé après une coupure : déjà appliqué
        mine = head["mos"].lower() in ("", self.cfg["mos_id"].lower())
        family = "ro" if el.tag.startswith("ro") else "mos"
        ro_id = (el.findtext("roID") or "").strip()[:128]
        try:
            if not mine:
                raise mos.MosError(f"mosID inconnu : {head['mos']}")
            with self.session() as db:
                body = mos.handle(db, self.cfg, head, el)
                if family == "ro":
                    db.flush()
                    mos.announce(db, self.cfg)
                db.commit()
        except mos.OutOfSync as exc:
            log.info("conduite redemandée au NCS : %s", exc, extra={"event": "mos_resync", "ncs": ncs["id"]})
            with self.session() as db:
                wanted = f"<roReq>{mos.tag('roID', ro_id)}</roReq>"
                if not db.scalar(select(MosMessage.id).where(MosMessage.ncs_id == ncs["id"], MosMessage.body == wanted).limit(1)):
                    mos.send(db, ncs["id"], "upper", wanted)
                    db.commit()
            body = mos.ro_ack(ro_id, f"NACK : {exc}"[:200])
        except mos.MosError as exc:
            self.note(ncs["id"], error=str(exc)[:200])
            body = mos.ro_ack(ro_id, f"NACK : {exc}"[:200]) if family == "ro" else mos.mos_ack("", False, str(exc)[:200])
        if el.tag == "mosReqAll" and mine:
            return ncs["id"], [wrap(mos.mos_ack()), *self.everything(ncs["id"], el, wrap)]
        answer = wrap(body) if body else None
        if head["id"] and el.tag != "heartbeat":
            self.seen[key] = (print_, answer or "")
            while len(self.seen) > 2000:
                self.seen.popitem(last=False)
        self.wake.set()
        return ncs["id"], [answer] if answer else []

    def everything(self, ncs_id: str, el, wrap) -> list[str]:
        """Réponse à mosReqAll : tous les médias en un message (pause 0), ou un par un dans la file d'envoi."""
        pause = (el.findtext("pause") or "0").strip()
        with self.session() as db:
            bodies = [mos.object_body(a, code, "UPDATED", p) for code, a, p in self._objects(db)]
            if pause.isdigit() and int(pause):
                for body in bodies[:MAX_QUEUE]:
                    mos.send(db, ncs_id, "lower", body)
                db.commit()
                self.wake.set()
                return []
        return [wrap(f"<mosListAll>{''.join(bodies)}</mosListAll>")]

    # --- Médias proposés aux NCS ----------------------------------------------------------------------------------------
    def _objects(self, db, since: datetime | None = None):
        folders = mos.exposed_folders(db, self.cfg)
        if folders:
            q = select(Asset).where(Asset.folder_id.in_(folders), Asset.status == AssetStatus.INDEXED).order_by(Asset.id)
            for a in db.scalars(q if since is None else q.where(Asset.updated_at >= since)):
                yield a.code, a, None
        for p in db.scalars(select(MosPlaceholder)):
            yield p.obj_id, db.get(Asset, p.asset_id) if p.asset_id else None, p

    def catalogue(self) -> int:
        """Annonce les médias nouveaux, modifiés ou supprimés. Toutes les 10 min, tout est comparé ; entre-temps, seulement ce qui a changé."""
        with self.session() as db:
            ncs = [n["id"] for n in self.cfg["ncs"]]
            if (db.scalar(select(func.count()).select_from(MosMessage)) or 0) > MAX_QUEUE:
                return 0
            state = db.get(AppSetting, mos.STATE_KEY)
            synced = set((state.value or {}).get("synced", [])) if state else set()
            fresh = [n for n in ncs if n not in synced]
            full = bool(fresh) or self.changed_since is None or self.clock() - self.last_full > FULL_EVERY
            start = datetime.now(timezone.utc)
            known = {o.obj_id: o for o in db.scalars(select(MosObject))}
            present, n = set(), 0
            for code, a, p in self._objects(db, None if full else self.changed_since):
                present.add(code)
                print_ = hashlib.sha256(repr((a and (a.title, a.duration_seconds, a.file_version, mos.asset_state(a)), p and p.slug)).encode()).hexdigest()
                old = known.get(code)
                to = ncs if old is None or old.print != print_ else fresh
                if not to:
                    continue
                body = mos.object_body(a, code, "UPDATED" if old else "NEW", p)
                for target in to:
                    mos.send(db, target, "lower", body)
                n += 1
                if old is None:
                    db.add(MosObject(obj_id=code, asset_id=a.id if a else None, print=print_))
                else:
                    old.print, old.asset_id = print_, a.id if a else None
                if n % BATCH == 0:
                    db.flush()
            if full:
                gone = [k for k in known if k not in present]
            else:                            # médias supprimés, ou modifiés et sortis des dossiers proposés
                moved = {c for c in db.scalars(select(Asset.code).where(Asset.updated_at >= self.changed_since, Asset.code.in_(select(MosObject.obj_id))))}
                left = set(db.scalars(select(MosObject.obj_id).join(Asset, Asset.id == MosObject.asset_id, isouter=True)
                                      .where(MosObject.asset_id.is_not(None), Asset.id.is_(None))))
                waiting = set(db.scalars(select(MosPlaceholder.obj_id)))
                gone = [k for k in known if k not in present and (k in moved or k in left or (known[k].asset_id is None and k not in waiting))]
            for code in gone:
                for target in ncs:
                    mos.send(db, target, "lower", mos.object_body(None, code, "DELETED"))
            for i in range(0, len(gone), BATCH):
                db.execute(delete(MosObject).where(MosObject.obj_id.in_(gone[i:i + BATCH])))
            if set(ncs) != synced:
                if state is None:
                    db.add(AppSetting(key=mos.STATE_KEY, value={"synced": ncs}))
                else:
                    state.value = {"synced": ncs}
            stat = mos.announce(db, self.cfg)
            self._clean(db, ncs)
            db.commit()
        self.changed_since = start - timedelta(seconds=60)
        if full:
            self.last_full = self.clock()
        if n or gone or stat:
            self.wake.set()
        return n + len(gone)

    def _clean(self, db, ncs: list[str]) -> None:
        """NCS retirés : leurs messages et leurs conduites ne servent plus."""
        db.execute(delete(MosMessage).where(MosMessage.ncs_id.not_in(ncs)))
        db.execute(delete(Rundown).where(Rundown.ncs_id.not_in(ncs)))

    # --- Boucle -------------------------------------------------------------------------------------------------------
    def run(self) -> None:
        servers = [self.listen("lower"), self.listen("upper")]
        next_catalogue = 0.0
        while not self.stop.is_set():
            try:
                self.refresh()
                if self.cfg["enabled"] and self.cfg["ncs"] and self.clock() >= next_catalogue:
                    self.catalogue()
                    next_catalogue = self.clock() + CATALOGUE_EVERY
                self.publish()
            except Exception as exc:
                log.warning("passerelle MOS : %s: %s (nouvel essai)", type(exc).__name__, str(exc)[:200], extra={"event": "mos_error"})
            self.stop.wait(STATUS_EVERY)
        self.close(servers)

    def close(self, servers=()) -> None:
        self.stop.set()
        for s in servers:
            s.close()
        for sender in self.senders.values():
            sender.close()
        for conn in list(self.sockets):
            conn.close()


class Sender(threading.Thread):
    """Envoi des messages d'un NCS sur un port, un par un, dans l'ordre. Sans réponse, la connexion est refaite et le même message renvoyé."""

    def __init__(self, gateway: Gateway, ncs: dict, port: str) -> None:
        super().__init__(name=f"mos-out-{port}", daemon=True)
        self.gateway, self.ncs, self.port = gateway, ncs, port
        self.done = threading.Event()
        self.conn: socket.socket | None = None
        self.framer = mos.Framer()

    def close(self) -> None:
        self.done.set()
        self._drop()

    def _drop(self) -> None:
        conn, self.conn, self.framer = self.conn, None, mos.Framer()
        if conn is not None:
            conn.close()
            self.gateway.note(self.ncs["id"], opened=-1)

    def _next(self) -> tuple[int, str] | None:
        with self.gateway.session() as db:
            return db.execute(select(MosMessage.id, MosMessage.body).where(MosMessage.ncs_id == self.ncs["id"], MosMessage.port == self.port)
                              .order_by(MosMessage.id).limit(1)).tuples().first()

    def run(self) -> None:
        g, last = self.gateway, 0.0
        while not self.done.is_set() and not g.stop.is_set():
            try:
                row = self._next()
                if row is None and g.clock() - last < HEARTBEAT_EVERY:
                    self.done.wait(1)
                    continue
                number, body = row or (0, f"<heartbeat>{mos.tag('time', mos.stamp())}</heartbeat>")
                self._exchange(number, body)
                last = g.clock()
                g.note(self.ncs["id"], out=last)
                if row:
                    with g.session() as db:
                        db.execute(delete(MosMessage).where(MosMessage.id == number))
                        db.commit()
            except (OSError, mos.MosError) as exc:
                self._drop()
                if not self.done.is_set():
                    g.note(self.ncs["id"], error=f"port {self.ncs[self.port]} : {str(exc)[:160] or type(exc).__name__}")
                    self.done.wait(RETRY)
            except Exception as exc:
                log.warning("envoi MOS : %s: %s (nouvel essai)", type(exc).__name__, str(exc)[:200], extra={"event": "mos_error"})
                self.done.wait(RETRY)
        self._drop()

    def _exchange(self, number: int, body: str) -> None:
        """Envoie un message et attend sa réponse. Un refus du NCS (NACK) est noté : le renvoyer ne changerait rien."""
        g = self.gateway
        if self.conn is None:
            self.conn = socket.create_connection((self.ncs["host"], self.ncs[self.port]), timeout=ACK_TIMEOUT)
            g.note(self.ncs["id"], opened=1)
        self.conn.settimeout(ACK_TIMEOUT)
        self.conn.sendall(mos.message(g.cfg["mos_id"], self.ncs["id"], number, body).encode(self.ncs["encoding"], "replace"))
        until = time.monotonic() + ACK_TIMEOUT
        while True:
            left = until - time.monotonic()
            if left <= 0:
                raise mos.MosError("aucune réponse du NCS")
            self.conn.settimeout(left)
            data = self.conn.recv(65536)
            if not data:
                raise mos.MosError("connexion fermée par le NCS")
            for text in self.framer.feed(data):
                head, el = mos.parse(text)
                if el.tag not in ACKS or (head["id"] and head["id"] != str(number)):
                    continue
                if el.tag == "roList":
                    with g.session() as db:
                        mos.handle(db, g.cfg, {**head, "ncs": self.ncs["id"]}, el)
                        db.flush()
                        mos.announce(db, g.cfg)
                        db.commit()
                said = (el.findtext("status") if el.tag == "mosAck" else el.findtext("roStatus") if el.tag == "roAck" else "") or ""
                refused = said.upper().startswith("NACK")
                why = (el.findtext("statusDescription") or said).strip()
                g.note(self.ncs["id"], error=f"message refusé par le NCS : {why[:160]}" if refused else None)
                if refused:
                    log.warning("message MOS refusé par le NCS", extra={"event": "mos_nack", "ncs": self.ncs["id"]})
                return


def read_status(redis) -> dict | None:
    try:
        return json.loads(redis.get(STATUS_KEY) or "null")
    except Exception:
        return None


def online(status: dict | None) -> bool:
    return bool(status) and time.time() - status["at"] < STATUS_LATE


def main() -> None:
    from mam.db import get_session
    from mam.logs import configure_logging
    from mam.queue import get_queue
    configure_logging("mos-gateway")
    gateway = Gateway(get_session, get_queue().r, int(os.environ.get("MOS_LOWER_PORT", mos.LOWER)), int(os.environ.get("MOS_UPPER_PORT", mos.UPPER)))
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: gateway.stop.set())
    log.info("passerelle MOS démarrée", extra={"event": "mos_started"})
    gateway.run()


if __name__ == "__main__":
    main()
