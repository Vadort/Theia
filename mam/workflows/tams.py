"""Échanges avec un serveur TAMS (Paramètres → Destinations, type « TAMS ») : briques « Envoyer vers TAMS » et « Importer depuis TAMS ».

Transferts faits sur le nœud media (service transcoder), jamais dans l'API. Aucun réencodage :
- envoi : si le format le permet (H.264, H.265, MPEG-2 ; AAC, MPEG, AC-3), le fichier est découpé en segments MPEG-TS sur ses images
  clés (copie des flux) ; sinon, il part entier, en un seul segment ;
- import : les segments sont téléchargés puis réassemblés en un fichier (copie des flux), qui devient un nouveau média.

Identifiants du serveur envoyés au serveur lui-même seulement, jamais aux autres hôtes que ses réponses désignent."""
from __future__ import annotations

import base64
import csv
import ipaddress
import json
import os
import re
import socket
import urllib.parse
import uuid
from dataclasses import dataclass

from sqlalchemy.orm import Session

from mam import tams
from mam.auth import Principal
from mam.models import Asset, Folder
from mam.permissions import Right, effective_rights
from mam.workflows import transfer
from mam.workflows.bricks import (ACTIONS, TEMPLATE_HELP, Brick, BrickError, BrickInvalid, Param, StepContext, _check_right, _folder,
                                  _require_asset, _text_param, render_template, template_errors)
from mam.workflows.media_bricks import SOURCES_FILE, _enqueue_index, await_job, safe_name, source_file

TIMEOUT = 30
MAX_JSON = 32 * 1024 * 1024
MAX_SEGMENTS = 100_000
ALLOCATE = 50                          # emplacements d'envoi demandés à la fois
REGISTER = 200                         # segments déclarés à la fois
PIECE = 1024 * 1024
MAX_TS_SECONDS = 26 * 3600             # l'horloge d'un MPEG-TS repasse à zéro au bout de 26 h 30
TS_CODECS = {"h264", "hevc", "mpeg2video", "aac", "mp2", "mp3", "ac3", "eac3"}
MP4_CODECS = {"h264", "hevc", "av1", "aac", "mp3", "ac3", "eac3"}
MODES = {"segments": "Découper si le format le permet", "whole": "Fichier entier, en un seul segment"}
UUID_RE = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.I)
EXTENSIONS = {"video/mp4": "mp4", "video/quicktime": "mov", "application/mxf": "mxf", "video/mp2t": "ts", "video/x-matroska": "mkv", "video/webm": "webm",
              "audio/mp4": "m4a", "audio/mpeg": "mp3", "audio/wav": "wav", "audio/flac": "flac", "audio/ogg": "ogg", "audio/aac": "aac",
              "image/jpeg": "jpg", "image/png": "png", "image/tiff": "tif", "image/webp": "webp"}
MIMES = {"mp4": "video/mp4", "mov": "video/quicktime", "ts": "video/mp2t", "m4a": "audio/mp4"}


# --- Client HTTP ----------------------------------------------------------------------------------------------------

def _origin(url: str) -> tuple:
    u = urllib.parse.urlsplit(url)
    return u.scheme, (u.hostname or "").lower(), u.port or {"https": 443, "http": 80}.get(u.scheme)


class TamsClient:
    """Serveur TAMS. ConnectionError : passager (réseau, 5xx) ; TransferError : définitif."""

    def __init__(self, target: dict):
        import urllib3
        self.name = target.get("name") or "TAMS"
        self.base = (target.get("endpoint_url") or "").rstrip("/")
        secret = transfer._secret(target)
        self.auth = {}
        if target.get("username"):
            self.auth = {"Authorization": "Basic " + base64.b64encode(f"{target['username']}:{secret}".encode()).decode()}
        elif secret:
            self.auth = {"Authorization": f"Bearer {secret}"}
        self.http = urllib3.PoolManager(cert_reqs="CERT_NONE" if target.get("verify_tls") is False else "CERT_REQUIRED", retries=False)

    def _open(self, method: str, url: str, headers: dict, body=None, read_timeout: int = 120):
        import urllib3
        try:
            return self.http.request(method, url, body=body, headers=headers, redirect=False, preload_content=False,
                                     timeout=urllib3.Timeout(connect=TIMEOUT, read=read_timeout))
        except urllib3.exceptions.HTTPError as exc:
            raise ConnectionError(f"serveur TAMS « {self.name} » injoignable : {type(exc).__name__}") from None

    def _refused(self, status: int, detail: str = "") -> Exception:
        if status in (401, 403):
            return transfer.TransferError(f"accès refusé par le serveur TAMS « {self.name} » (HTTP {status})")
        if status == 429 or status >= 500:
            return ConnectionError(f"serveur TAMS « {self.name} » : erreur HTTP {status}")
        return transfer.TransferError(f"serveur TAMS « {self.name} » : réponse HTTP {status} {detail}".strip())

    def call(self, method: str, path: str, query: dict | None = None, body=None, missing: bool = False):
        """Appel de l'API : (document, en-têtes). `missing` : 404 rendu par None au lieu d'une erreur."""
        url = self.base + path + ("?" + urllib.parse.urlencode(query) if query else "")
        headers = {"Accept": "application/json", **self.auth, **({"Content-Type": "application/json"} if body is not None else {})}
        resp = self._open(method, url, headers, json.dumps(body).encode() if body is not None else None)
        try:
            data = resp.read(MAX_JSON + 1, decode_content=True)
        except Exception as exc:
            raise ConnectionError(f"serveur TAMS « {self.name} » : lecture interrompue ({type(exc).__name__})") from None
        finally:
            resp.release_conn()
        if missing and resp.status == 404:
            return None, resp.headers
        if not 200 <= resp.status < 300:
            raise self._refused(resp.status, " ".join(data[:300].decode("utf-8", "replace").split()))
        if len(data) > MAX_JSON:
            raise transfer.TransferError(f"serveur TAMS « {self.name} » : réponse trop grande")
        try:
            return (json.loads(data) if data else None), resp.headers
        except ValueError:
            raise transfer.TransferError(f"serveur TAMS « {self.name} » : réponse illisible (JSON attendu)") from None

    def listing(self, path: str, query: dict, limit: int = MAX_SEGMENTS):
        """Toutes les pages d'une liste."""
        page, n = None, 0
        while True:
            items, headers = self.call("GET", path, {**query, **({"page": page} if page else {})})
            if not isinstance(items, list):
                raise transfer.TransferError(f"serveur TAMS « {self.name} » : liste attendue")
            for item in items:
                n += 1
                if n > limit:
                    raise transfer.TransferError(f"plus de {limit} éléments : trop pour un seul import")
                yield item
            following = headers.get("X-Paging-NextKey")
            if not following and (m := re.search(r'<([^>]+)>\s*;\s*rel="?next"?', headers.get("Link") or "")):
                following = (urllib.parse.parse_qs(urllib.parse.urlsplit(m.group(1)).query).get("page") or [None])[0]
            if not following or following == page:
                return
            page = following

    # Fichiers
    def _file_headers(self, url: str, presigned) -> dict:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise transfer.TransferError("adresse de fichier refusée (http ou https attendu)")
        if _origin(url) == _origin(self.base):
            return {} if presigned else dict(self.auth)
        _public_host(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
        return {}

    def download(self, urls: list[dict], path: str, beat) -> int:
        """Premier fichier lisible parmi les adresses données."""
        error: Exception = transfer.TransferError("le serveur TAMS ne donne aucune adresse pour un segment")
        for u in urls:
            try:
                resp = self._open("GET", u.get("url") or "", self._file_headers(u.get("url") or "", u.get("presigned")), read_timeout=300)
                try:
                    if resp.status != 200:
                        raise self._refused(resp.status, "pour un fichier")
                    size, expected = 0, resp.headers.get("Content-Length")
                    with open(path, "wb") as f:
                        for piece in resp.stream(PIECE, decode_content=False):
                            f.write(piece)
                            size += len(piece)
                            beat(len(piece))
                finally:
                    resp.close()
                if not size or (expected and int(expected) != size):
                    raise ConnectionError("fichier TAMS incomplet")
                return size
            except (transfer.TransferError, ConnectionError) as exc:
                error = exc
            except Exception as exc:
                if type(exc).__module__.split(".")[0] != "urllib3":
                    raise
                error = ConnectionError(f"lecture d'un fichier TAMS interrompue ({type(exc).__name__})")
        raise error

    def upload(self, request: dict, reader, size: int, mime: str) -> None:
        url = request.get("url") or ""
        headers = {**self._file_headers(url, request.get("presigned", True)), **{str(k): str(v) for k, v in (request.get("headers") or {}).items()},
                   "Content-Type": request.get("content-type") or mime, "Content-Length": str(size)}
        resp = self._open("PUT", url, headers, reader, read_timeout=600)
        try:
            if not 200 <= resp.status < 300:
                raise self._refused(resp.status, "à l'envoi d'un fichier")
        finally:
            resp.close()

    def check(self) -> str:
        service, _ = self.call("GET", "/service")
        if not isinstance(service, dict) or not service.get("api_version"):
            raise transfer.TransferError("ce serveur répond, mais ce n'est pas une API TAMS (adresse à vérifier)")
        return f"connexion réussie ; {service.get('name') or 'serveur TAMS'}, API {service['api_version']}"


def _public_host(host: str, port: int) -> None:
    """Refuse les adresses qui viseraient Theia lui-même : une réponse TAMS peut désigner n'importe quel hôte (segments déclarés par
    des tiers). Noms internes de Docker (sans point), machine locale et adresses de lien local."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if "." not in host.rstrip(".") or host.lower().startswith("tasks."):
            raise transfer.TransferError(f"adresse de fichier refusée (hôte interne : {host})") from None
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)}
    except OSError:
        raise ConnectionError(f"hôte {host} introuvable") from None
    for a in addresses:
        ip = ipaddress.ip_address(a.split("%")[0])
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast:
            raise transfer.TransferError(f"adresse de fichier refusée (hôte interne : {host})")


# --- Envoi (service transcoder) -------------------------------------------------------------------------------------

def _codecs(info: dict) -> set[str]:
    return {s.get("codec_name") for s in info.get("streams") or [] if s.get("codec_type") in ("video", "audio")
            and not (s.get("disposition") or {}).get("attached_pic")}


def split_args(src: str, work: str, seconds: int) -> list[str]:
    return ["-i", src, "-map", "0:V:0?", "-map", "0:a?", "-sn", "-dn", "-c", "copy", "-muxdelay", "0", "-muxpreload", "0", "-f", "segment",
            "-segment_time", str(seconds), "-segment_format", "mpegts", "-segment_list", f"{work}/list.csv", "-segment_list_type", "csv",
            f"{work}/seg_%05d.ts"]


def read_split(work: str) -> list[tuple[str, int, int]]:
    """Segments produits : [(chemin, début, fin)] en nanosecondes, sans trou (la fin de l'un est le début du suivant)."""
    with open(os.path.join(work, "list.csv"), encoding="utf-8", newline="") as f:
        rows = [(os.path.basename(r[0]), tams.nanos(float(r[1])), tams.nanos(float(r[2]))) for r in csv.reader(f) if len(r) >= 3]
    rows = [r for r in rows if os.path.getsize(os.path.join(work, r[0])) > 0]
    if not rows:
        return []
    zero = rows[0][1]
    ends = [r[1] for r in rows[1:]] + [rows[-1][2]]
    return [(os.path.join(work, name), start - zero, end - zero) for (name, start, _), end in zip(rows, ends)]


def run_send(runner, job_id, p: dict) -> dict:
    from mam.indexer.probe import summarize
    from mam.workflows.media import JobFailed
    target = _target(runner, p["target_id"])
    with runner.workspace() as work:
        src = os.path.join(work, f"source.{p.get('source_ext') or 'bin'}")
        runner._fetch(job_id, p["source_key"], src, 0, 15)
        info = runner._probe(src)
        kind, duration, meta = summarize(info)
        clip = p.get("clip")
        seconds = float(clip[1]) - float(clip[0]) if clip else float(duration or 0)
        tracks = tams.essences(meta)
        if not tracks or (kind != "image" and not seconds):
            raise JobFailed("ce fichier n'a ni image ni son lisible : rien à envoyer")
        can_split = kind != "image" and _codecs(info) <= TS_CODECS and seconds < MAX_TS_SECONDS
        if clip and not can_split:
            raise JobFailed("subclip : ce format ne se découpe pas sans réencodage ; placez « Transcoder » avant cette brique")
        offset, pieces, mime = 0, [], "video/mp2t"
        if can_split and (p.get("mode") != "whole" or clip):
            runner._ff(job_id, split_args(src, work, int(p.get("seconds") or 10)), seconds, 15, 40)
            pieces = read_split(work)
            if pieces:
                offset = -tams.nanos(((runner._probe(pieces[0][0]).get("format") or {}).get("start_time")) or 0)
                tracks = tracks[:1 + tams.MAX_AUDIO]
        if not pieces:
            start = (info.get("format") or {}).get("start_time")
            offset, mime = -tams.nanos(start) if start and kind != "image" else 0, tams.container(src, p.get("mime"))
            pieces = [(src, 0, tams.nanos(seconds) if kind != "image" else 0)]
        try:
            return _send_pieces(runner, job_id, p, TamsClient(target), pieces, offset, mime, tracks, target)
        except transfer.TransferError as exc:
            raise JobFailed(str(exc)) from None
        except ConnectionError as exc:
            raise RuntimeError(str(exc)) from None                  # passager : nouvel essai automatique


def _send_pieces(runner, job_id, p: dict, client: TamsClient, pieces: list, offset: int, mime: str, tracks: list, target: dict) -> dict:
    total = sum(os.path.getsize(x[0]) for x in pieces)
    flow, source = p["flow_id"], uuid.UUID(p["source_id"])
    size_rate = {"avg_bit_rate": max(1, round(total * 8 / (pieces[-1][2] / tams.NS) / 1000))} if pieces[-1][2] else {}
    common = {"label": p.get("label") or "", "description": p.get("description") or "", "tags": p.get("tags") or {}, "generation": 0, **size_rate}
    if len(pieces) > 1:
        common["segment_duration"] = {"numerator": int(p.get("seconds") or 10), "denominator": 1}
    docs = tams.flow_documents(lambda part: str(uuid.uuid5(uuid.UUID(flow), part)) if part else flow,
                               lambda part: tams.source_uuid(source, part), tracks, mime, common)
    for d in docs:
        d.pop("collected_by", None)                                 # calculé par le serveur
    runner._step(job_id, f"envoi vers « {target['name']} »", 40)
    for d in reversed(docs):                                        # pistes d'abord : le Flow « multi » les désigne
        client.call("PUT", f"/flows/{d['id']}", body=d)
    known = {s.get("timerange") for s in client.listing(f"/flows/{flow}/segments", {"accept_get_urls": "", "limit": 1000})}
    todo = [(path, "[0:0]" if end == start else tams.timerange(start, end)) for path, start, end in pieces]
    todo = [x for x in todo if x[1] not in known]                   # nouvel essai : ce qui est déjà arrivé n'est pas renvoyé
    sent, slots, ready = total - sum(os.path.getsize(x[0]) for x in todo), [], []

    def register() -> None:
        if ready:
            failed, _ = client.call("POST", f"/flows/{flow}/segments", body=list(ready))
            if isinstance(failed, dict) and failed.get("failed_segments"):
                raise transfer.TransferError(f"{len(failed['failed_segments'])} segment(s) refusé(s) par le serveur TAMS « {target['name']} »")
            ready.clear()

    for i, (path, where) in enumerate(todo):
        if not slots:
            answer, _ = client.call("POST", f"/flows/{flow}/storage", body={"limit": min(ALLOCATE, len(todo) - i)})
            slots = list((answer or {}).get("media_objects") or [])
            if not slots:
                raise transfer.TransferError(f"le serveur TAMS « {target['name']} » n'a donné aucun emplacement d'envoi")
        slot, size = slots.pop(0), os.path.getsize(path)
        beat = runner._beat(job_id)

        def pieces_of(fh):
            while data := fh.read(PIECE):
                beat()
                yield data
        with open(path, "rb") as fh:
            client.upload({**slot["put_url"], "presigned": slot.get("presigned", False)}, pieces_of(fh), size, mime)
        ready.append({"object_id": slot["object_id"], "timerange": where, **({"ts_offset": tams.ts(offset)} if offset else {})})
        sent += size
        if len(ready) >= REGISTER:
            register()
        runner._step(job_id, f"envoi vers « {target['name']} » ({len(pieces) - len(todo) + i + 1}/{len(pieces)})", 40 + 58 * sent / max(1, total))
    register()
    return {"target": target["name"], "flow_id": flow, "source_id": str(source), "segments": len(pieces), "size": total,
            "url": f"{client.base}/flows/{flow}"}


def _target(runner, target_id: str) -> dict:
    from mam.workflows.media import JobFailed
    with runner.session() as db:
        target = transfer.get_target(db, target_id)
    if target is None or target.get("kind") != "tams":
        raise JobFailed("serveur TAMS supprimé (Paramètres → Destinations)")
    return target


# --- Import (service transcoder) ------------------------------------------------------------------------------------

def _best(flows: list[dict]) -> dict | None:
    """Meilleure version : le moins de compressions successives, puis le débit le plus élevé."""
    usable = [f for f in flows if f.get("container")]
    return min(usable, key=lambda f: (f.get("generation") if f.get("generation") is not None else 99, -(f.get("avg_bit_rate") or f.get("max_bit_rate") or 0)),
               default=None)


def choose_flows(client: TamsClient, ref: str) -> tuple[dict, list[dict]]:
    """Flow ou Source désigné → (document pour le titre, Flows à télécharger : un seul, ou image et sons séparés)."""
    m = UUID_RE.findall(ref or "")
    if not m:
        raise transfer.TransferError("identifiant de Flow ou de Source TAMS attendu (UUID, ou adresse qui le contient)")
    wanted = m[-1].lower()
    flow, _ = client.call("GET", f"/flows/{wanted}", missing=True) if "/sources/" not in ref else (None, None)
    if flow is None:
        source, _ = client.call("GET", f"/sources/{wanted}", missing=True)
        if source is None:
            raise transfer.TransferError(f"ni Flow ni Source {wanted} sur le serveur TAMS « {client.name} »")
        flow = _best(list(client.listing("/flows", {"source_id": wanted}, 1000)))
        if flow is None:
            legs = [_best(list(client.listing("/flows", {"source_id": c["id"]}, 1000))) for c in source.get("source_collection") or []]
            return source, _legs([x for x in legs if x])
        return source, [flow]
    if flow.get("container"):
        return flow, [flow]
    legs = [client.call("GET", f"/flows/{c['id']}")[0] for c in flow.get("flow_collection") or []]
    return flow, _legs([x for x in legs if x and x.get("container")])


def _legs(flows: list[dict]) -> list[dict]:
    video = [f for f in flows if f.get("format") in (tams.VIDEO, tams.MULTI)][:1]
    legs = video + [f for f in flows if f.get("format") == tams.AUDIO][:tams.MAX_AUDIO]
    if not legs:
        raise transfer.TransferError("ce Flow n'a aucun fichier à télécharger")
    return legs


@dataclass
class Piece:
    path: str
    offset: int
    init: str | None
    cut: tuple[int, int] | None          # partie du fichier à garder, sur sa propre ligne de temps


def _cut(segment: dict) -> tuple[int, int] | None:
    """Segment qui n'emploie qu'une partie de son fichier (montage par référence) ; None : le fichier entier."""
    whole, used = segment.get("object_timerange"), tams.parse_range(segment["timerange"])
    if used is None or used[0] is None or used[2] is None:
        raise transfer.TransferError("segment TAMS sans début ni fin")
    if not whole or (outer := tams.parse_range(whole)) is None or outer[0] is None or outer[2] is None:
        return None
    shift = tams.parse_ts(segment.get("ts_offset") or "0:0")
    start, end, slack = used[0] - shift, used[2] - shift, 1_000_000      # 1 ms : arrondis
    return None if start <= outer[0] + slack and end >= outer[2] - slack else (start, end)


def run_import(runner, job_id, p: dict) -> dict:
    from mam import object_quota
    from mam.workflows.media import JobFailed
    target = _target(runner, p["target_id"])
    client = TamsClient(target)
    try:
        with runner.workspace() as work:
            runner._step(job_id, f"connexion à « {target['name']} »", 0)
            doc, legs = choose_flows(client, p["ref"])
            if any(f.get("status") in ("ingesting", "awaiting_content", "replication_in_progress") for f in legs):
                raise JobFailed("ce Flow est encore en cours d'enregistrement : importez-le une fois terminé")
            files = [_fetch_leg(runner, job_id, client, f, os.path.join(work, f"leg{i}"), 2 + 78 * i / len(legs), 2 + 78 * (i + 1) / len(legs))
                     for i, f in enumerate(legs)]
            path, ext = _assemble(runner, job_id, work, legs, files)
            size = os.path.getsize(path)
            with runner.session() as db:
                if refused := object_quota.refusal(db, size):
                    raise JobFailed(refused)
            mime = MIMES.get(ext) or next((m for m, e in EXTENSIONS.items() if e == ext), "application/octet-stream")
            runner._step(job_id, "enregistrement du média", 92)
            with open(path, "rb") as fh:
                runner._put(job_id, p["dest_key"], fh, mime)
            object_quota.note(size)
            return {"target": target["name"], "size": size, "ext": ext, "mime": mime, "label": doc.get("label") or "", "flow_id": legs[0]["id"],
                    "segments": sum(len(x) for x in files)}
    except transfer.TransferError as exc:
        raise JobFailed(str(exc)) from None
    except ConnectionError as exc:
        raise RuntimeError(str(exc)) from None


def _fetch_leg(runner, job_id, client: TamsClient, flow: dict, directory: str, lo: float, hi: float) -> list[Piece]:
    from mam.workflows.media import JobFailed
    os.makedirs(directory, exist_ok=True)
    segments = list(client.listing(f"/flows/{flow['id']}/segments", {"include_object_timerange": "true", "limit": 1000}))
    if not segments:
        raise JobFailed("ce Flow TAMS ne contient aucun segment")
    segments.sort(key=lambda s: (tams.parse_range(s["timerange"]) or (0,))[0] or 0)
    ext, pieces, have = EXTENSIONS.get(flow.get("container") or "", "bin"), [], {}
    touch = runner._beat(job_id)

    def file_of(oid: str, urls: list[dict], suffix: str) -> str:
        if oid not in have:                                         # objet employé plusieurs fois : téléchargé une seule
            have[oid] = os.path.join(directory, f"f{len(have):06d}.{suffix}")
            client.download(urls or [], have[oid], lambda n: touch())
        return have[oid]
    for i, s in enumerate(segments):
        init = s.get("init_object") or {}
        first = file_of(init["object_id"], init.get("get_urls"), "mp4") if init.get("object_id") else None
        pieces.append(Piece(file_of(s["object_id"], s.get("get_urls"), "m4s" if first else ext), tams.parse_ts(s.get("ts_offset") or "0:0"), first, _cut(s)))
        runner._step(job_id, f"téléchargement ({i + 1}/{len(segments)})", lo + (hi - lo) * (i + 1) / len(segments))
    return pieces


def _append(path: str, sources: list[str]) -> None:
    import shutil
    with open(path, "wb") as out:
        for s in sources:
            with open(s, "rb") as f:
                shutil.copyfileobj(f, out, PIECE)


def _leg_input(directory: str, pieces: list[Piece], container: str) -> list[str]:
    """Un fichier à partir des segments : mis bout à bout tels quels s'ils se suivent dans le même enregistrement, sinon liste FFmpeg."""
    joinable = container in ("video/mp2t", "video/iso.segment", "audio/iso.segment", "video/mp4", "audio/mp4")
    if len(pieces) == 1 and not pieces[0].init and not pieces[0].cut:
        return ["-i", pieces[0].path]
    same = len({(p.offset, p.init) for p in pieces}) == 1 and not any(p.cut for p in pieces) and len({p.path for p in pieces}) == len(pieces)
    if same and joinable and (pieces[0].init or container == "video/mp2t"):
        joined = os.path.join(directory, "joined.mp4" if pieces[0].init else "joined.ts")
        _append(joined, [*([pieces[0].init] if pieces[0].init else []), *[p.path for p in pieces]])
        return ["-i", joined]
    lines, listing = ["ffconcat version 1.0"], os.path.join(directory, "list.ffconcat")
    for i, p in enumerate(pieces):
        path = p.path
        if p.init:
            path = os.path.join(directory, f"whole{i:06d}.mp4")
            _append(path, [p.init, p.path])
        lines.append(f"file {os.path.basename(path)}")
        if p.cut:
            lines += [f"inpoint {p.cut[0] / tams.NS:.6f}", f"outpoint {p.cut[1] / tams.NS:.6f}"]
    with open(listing, "w", encoding="ascii") as f:
        f.write("\n".join(lines) + "\n")
    return ["-f", "concat", "-i", listing]


def _assemble(runner, job_id, work: str, legs: list[dict], files: list[list[Piece]]) -> tuple[str, str]:
    if len(files) == 1 and len(files[0]) == 1 and not files[0][0].init and not files[0][0].cut:
        path = files[0][0].path                                     # un seul fichier : gardé tel quel
        return path, path.rsplit(".", 1)[-1]
    runner._step(job_id, "assemblage sans réencodage", 81)
    inputs = [_leg_input(os.path.dirname(x[0].path), x, legs[i].get("container") or "") for i, x in enumerate(files)]
    codecs = set()
    for x in files:
        first = x[0].path
        if x[0].init:
            first = os.path.join(os.path.dirname(first), "probe.mp4")
            _append(first, [x[0].init, x[0].path])
        codecs |= _codecs(runner._probe(first))
    ext = "mp4" if codecs <= MP4_CODECS else "mov"
    out = os.path.join(work, f"import.{ext}")
    maps = ["-map", "0:V:0?", "-map", "0:a?"] + [a for i in range(1, len(inputs)) for a in ("-map", f"{i}:a?")]
    runner._ff(job_id, [*[a for i in inputs for a in i], *maps, "-c", "copy", "-movflags", "+faststart", out], None, 82, 90)
    return out, ext


# --- Briques --------------------------------------------------------------------------------------------------------

def _tams_target(db: Session, params: dict, errors: dict) -> str:
    target_id = str(params.get("target_id") or "")
    if (transfer.get_target(db, target_id) or {}).get("kind") != "tams":
        errors["target_id"] = "choisissez un serveur TAMS (Paramètres → Destinations)"
    return target_id


def _text(params: dict, key: str, required: bool, size: int, errors: dict) -> str | None:
    try:
        value = _text_param(params, key, required, size)
    except BrickInvalid as exc:
        errors.update(exc.errors)
        return None
    if bad := template_errors(str(value or "")):
        errors[key] = "variable inconnue : " + ", ".join(bad)
    return value


def _validate_send(db: Session, principal: Principal, params: dict) -> dict:
    errors: dict = {}
    out = {"target_id": _tams_target(db, params, errors), "source": params.get("source") or "original", "mode": params.get("mode") or "segments",
           "label": _text(params, "label", False, 255, errors)}
    if out["source"] not in SOURCES_FILE:
        errors["source"] = "choix inconnu"
    if out["mode"] not in MODES:
        errors["mode"] = "choix inconnu"
    try:
        out["seconds"] = int(params.get("seconds") or 10)
    except (TypeError, ValueError):
        out["seconds"] = 0
    if not 1 <= out["seconds"] <= 300:
        errors["seconds"] = "de 1 à 300 secondes"
    if errors:
        raise BrickInvalid(errors)
    return out


def _run_send(ctx: StepContext) -> dict:
    asset = _require_asset(ctx)
    _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.READ, "le dossier du média")
    if (ctx.output or {}).get("media_job") is None:
        target = transfer.get_target(ctx.db, ctx.params["target_id"])
        if target is None:
            raise BrickError("serveur TAMS supprimé (Paramètres → Destinations)")
        src = source_file(ctx, ctx.params.get("source", "original"), media_only=True)
        label = " ".join(render_template(ctx.params.get("label") or "{asset.title}", ctx).split())[:255] or asset.title
        # Même contenu que le média : même Source que dans l'API TAMS de Theia. Subclip ou fichier transformé : Source à part.
        same = src.get("label") in ("original", "proxy") and not ctx.clip
        item = tams.Item(asset.id, asset.folder_id, asset)
        await_job(ctx, "tams_send", {
            "target_id": target["id"], "source_key": src["key"], "source_ext": src.get("ext"), "mime": src.get("mime"), "size": src.get("size"),
            "mode": ctx.params.get("mode"), "seconds": ctx.params.get("seconds"), "flow_id": str(uuid.uuid4()),
            "source_id": str(asset.id if same else uuid.uuid4()), "label": label, "description": f"Theia {asset.code}", "tags": tams.tags_of(item)},
            {"source": src.get("label"), "target": target["name"]})
    r = await_job(ctx, "tams_send", {}).result or {}
    return {"sent": True, **{k: r.get(k) for k in ("target", "flow_id", "source_id", "segments", "size", "url")},
            "vars": {k: r.get(k) for k in ("flow_id", "source_id", "segments", "url")},
            "message": f"{r.get('target')} : {r.get('segments')} segment(s), Flow {r.get('flow_id')}"}


def _validate_import(db: Session, principal: Principal, params: dict) -> dict:
    errors: dict = {}
    out = {"target_id": _tams_target(db, params, errors), "ref": _text(params, "ref", True, 500, errors), "title": _text(params, "title", False, 255, errors),
           "switch": bool(params.get("switch", False)), "folder_id": None}
    if out["ref"] and "{" not in out["ref"] and not UUID_RE.search(out["ref"]):
        errors["ref"] = "identifiant (UUID) d'un Flow ou d'une Source attendu"
    try:
        folder = _folder(db, principal, params.get("folder_id"))
        out["folder_id"] = str(folder.id)
        if Right.UPLOAD not in effective_rights(db, principal, folder):
            errors["folder_id"] = "droit « dépôt » requis sur ce dossier"
    except ValueError as exc:
        errors["folder_id"] = str(exc)
    if errors:
        raise BrickInvalid(errors)
    return out


def _run_import(ctx: StepContext) -> dict:
    folder = ctx.db.get(Folder, uuid.UUID(ctx.params["folder_id"]))
    if folder is None:
        raise BrickError("dossier de destination supprimé")
    _check_right(ctx, folder, Right.UPLOAD, f"le dossier « {folder.name} »")
    out = dict(ctx.output or {})
    if out.get("media_job") is None:
        target = transfer.get_target(ctx.db, ctx.params["target_id"])
        if target is None:
            raise BrickError("serveur TAMS supprimé (Paramètres → Destinations)")
        new_id = uuid.uuid4()
        await_job(ctx, "tams_import", {"target_id": target["id"], "ref": render_template(ctx.params["ref"], ctx).strip(), "dest_key": f"originals/{new_id}"},
                  {"new_id": str(new_id), "target": target["name"]})
    r, new_id = await_job(ctx, "tams_import", {}).result or {}, uuid.UUID(out["new_id"])
    wanted = render_template(ctx.params["title"], ctx) if ctx.params.get("title") else r.get("label") or f"TAMS {r.get('flow_id')}"
    title = " ".join(wanted.split())[:255] or f"TAMS {r.get('flow_id')}"
    new = Asset(id=new_id, title=title, filename=safe_name(title, r.get("ext"))[:255], mime_type=r.get("mime") or "application/octet-stream",
                size_bytes=int(r.get("size") or 0), storage_key=f"originals/{new_id}", folder_id=folder.id,
                origin_id=ctx.asset.id if ctx.asset is not None else None)
    ctx.db.add(new)
    ctx.db.flush()
    _enqueue_index(ctx, str(new.id))
    result = {"created": True, "asset_code": new.code, "new_asset_id": str(new.id), "title": title, "folder_id": str(folder.id), "folder": folder.name,
              "vars": {"flow_id": r.get("flow_id"), "segments": r.get("segments"), "asset_id": str(new.id)},
              "message": f"média importé de {r.get('target')} : {title} ({r.get('segments')} segment(s))"}
    if ctx.params.get("switch"):
        result["_asset"] = str(new.id)
    return result


TAMS_ACTIONS = {
    "tams.send": (Brick("tams.send", "action", "Envoyer vers TAMS",
                        "Envoie le média vers un serveur TAMS (Time-addressable Media Store), sans réencodage : découpé en segments quand le "
                        "format le permet (H.264, H.265, MPEG-2), sinon entier. Serveur : Paramètres → Destinations, type TAMS.", "upload", "Intégrations",
                        (Param("target_id", "tams_target", "Serveur TAMS", required=True),
                         Param("source", "choice", "Fichier", default="original", choices=SOURCES_FILE),
                         Param("mode", "choice", "Découpage", default="segments", choices=MODES),
                         Param("seconds", "number", "Durée visée d'un segment (secondes)", default=10, min=1, max=300, when=("mode", ("segments",)),
                               help="La coupe se fait sur l'image clé suivante."),
                         Param("label", "template", "Titre", default="{asset.title}", help=TEMPLATE_HELP)),
                        produces=(("flow_id", "identifiant du Flow créé"), ("source_id", "identifiant de la Source"), ("segments", "nombre de segments"),
                                  ("url", "adresse du Flow"))),
                  _validate_send, _run_send),
    "tams.import": (Brick("tams.import", "action", "Importer depuis TAMS",
                          "Télécharge un Flow (ou la meilleure version d'une Source) d'un serveur TAMS, l'assemble sans réencodage et en fait un "
                          "nouveau média, indexé avec vignette et proxy.", "download", "Intégrations",
                          (Param("target_id", "tams_target", "Serveur TAMS", required=True),
                           Param("ref", "template", "Flow ou Source", required=True, help="Identifiant, ou adresse qui le contient ; variable possible "
                                 "(ex. {webhook.flow_id}). " + TEMPLATE_HELP),
                           Param("folder_id", "folder", "Dossier du nouveau média", required=True),
                           Param("title", "template", "Titre", help="Vide : titre donné par le serveur TAMS. " + TEMPLATE_HELP),
                           Param("switch", "bool", "Continuer le job sur le nouveau média", default=False)),
                          needs_asset=False,
                          produces=(("asset_id", "identifiant du média créé"), ("flow_id", "Flow importé"), ("segments", "nombre de segments"))),
                    _validate_import, _run_import),
}
ACTIONS.update(TAMS_ACTIONS)
