"""Postes d'ingest : annonces de l'agent, journal d'audit, coupure (kill), origine des médias."""
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from mam.api.main import app
from mam.auth import utcnow
from mam.models import Asset, AuditEvent, IngestAgent, User
from mam.storage import S3Storage, get_storage
from tests.test_chunked_uploads import FakeS3

POST = str(uuid.UUID(int=7))
BODY = {"name": "REGIE-1", "platform": "Windows 11", "version": "0.2.0", "offloads": []}
CARD = {"id": 1, "name": "Mairie", "kind": "Sony XDCAM", "state": "copying", "files": 4, "size": 1000, "clips": 1}


def pat(client, headers, scopes=("read", "upload", "edit")):
    made = client.post("/tokens", headers=headers, json={"name": "agent", "scopes": list(scopes), "expires_in_days": 1}).json()
    return {"Authorization": f"Bearer {made['token']}"}


def announce(client, headers, *offloads, agent=POST, **changes):
    return client.put(f"/ingest/agents/{agent}", headers=headers, json={**BODY, "offloads": list(offloads), **changes}).status_code


def events(Session):
    with Session() as s:
        return [(e.action, (e.details or {}).get("agent"), (e.details or {}).get("offload")) for e in
                s.scalars(select(AuditEvent).where(AuditEvent.target_type == "ingest_agent").order_by(AuditEvent.id))]


@pytest.fixture
def admin(ctx, auth_headers):
    with ctx[2]() as s:
        s.scalar(select(User).where(User.email == "tester@example.org")).is_admin = True
        s.commit()
    return auth_headers


def test_list_and_journal(ctx, admin):
    client, _, Session, _ = ctx
    agent = pat(client, admin)
    assert announce(client, agent) == 204
    for state, times in (("copying", 3), ("sending", 2), ("sent", 2)):
        for _ in range(times):
            assert announce(client, agent, {**CARD, "state": state}) == 204
    assert announce(client, agent, {**CARD, "id": 2, "name": "Stade", "state": "failed", "error": "carte retirée"}, {**CARD, "state": "sent"}) == 204
    assert events(Session) == [("ingest_agent_added", "REGIE-1", None), ("ingest_offload_started", "REGIE-1", "Mairie"), ("ingest_offload_copied", "REGIE-1", "Mairie"),
                               ("ingest_offload_sent", "REGIE-1", "Mairie"), ("ingest_offload_failed", "REGIE-1", "Stade")]
    [row] = client.get("/ingest/agents", headers=admin).json()
    assert (row["name"], row["state"], row["username"], row["version"]) == ("REGIE-1", "online", client.get("/auth/me", headers=admin).json()["username"], "0.2.0")
    assert [o["name"] for o in row["offloads"]] == ["Stade", "Mairie"]


def test_known_offloads_are_not_logged_on_first_contact(ctx, admin):
    client, _, Session, _ = ctx
    announce(client, pat(client, admin), {**CARD, "state": "sent"})
    assert [e[0] for e in events(Session)] == ["ingest_agent_added"]


def test_offline_then_back(ctx, admin):
    client, _, Session, _ = ctx
    agent = pat(client, admin)
    announce(client, agent)
    with Session() as s:
        s.get(IngestAgent, uuid.UUID(POST)).last_seen_at = utcnow() - timedelta(minutes=5)
        s.commit()
    assert client.get("/ingest/agents", headers=admin).json()[0]["state"] == "offline"
    announce(client, agent)
    assert events(Session)[-1][0] == "ingest_agent_connected"


def test_kill_then_sign_in_again(ctx, admin):
    client, _, Session, _ = ctx
    agent = pat(client, admin)
    announce(client, agent)
    for _ in range(2):
        assert client.post(f"/ingest/agents/{POST}/kill", headers=admin).json()["state"] == "killed"
    assert announce(client, agent) == 401 and client.get("/folders", headers=agent).status_code == 401
    assert client.post("/uploads", headers=agent, json={"title": "a", "filename": "a.mp4", "size_bytes": 1}).status_code == 401
    assert announce(client, pat(client, admin)) == 204
    assert client.get("/ingest/agents", headers=admin).json()[0]["state"] == "online"
    assert [e[0] for e in events(Session)] == ["ingest_agent_added", "ingest_agent_killed", "ingest_agent_connected"]


def test_remove(ctx, admin):
    client = ctx[0]
    agent = pat(client, admin)
    announce(client, agent)
    assert client.delete(f"/ingest/agents/{POST}", headers=admin).status_code == 204
    assert client.get("/ingest/agents", headers=admin).json() == [] and announce(client, agent) == 401
    assert client.delete(f"/ingest/agents/{POST}", headers=admin).status_code == 404


def test_rights(ctx, auth_headers):
    client, _, Session, _ = ctx
    agent = pat(client, auth_headers)
    assert announce(client, agent) == 204
    assert announce(client, auth_headers) == 403                                 # session : l'agent a son token
    assert announce(client, pat(client, auth_headers, ["read"])) == 403
    for headers in (agent, auth_headers):                                        # ni token, ni compte ordinaire
        assert client.get("/ingest/agents", headers=headers).status_code == 403
        assert client.post(f"/ingest/agents/{POST}/kill", headers=headers).status_code == 403
        assert client.delete(f"/ingest/agents/{POST}", headers=headers).status_code == 403
    with Session() as s:
        other = User(username="autre", email="autre@example.org", password_hash="x")
        s.add(other)
        s.flush()
        s.add(IngestAgent(id=uuid.UUID(int=8), user_id=other.id, name="X", platform="", version="", offloads=[], last_seen_at=utcnow()))
        s.commit()
    assert announce(client, agent, agent=str(uuid.UUID(int=8))) == 409


@pytest.mark.parametrize("agent_id,origin", [(POST, [{"key": "Origine", "value": "Agent d'ingest"}, {"key": "Poste d'ingest", "value": "REGIE-1"}]),
                                             (str(uuid.UUID(int=9)), []), (None, [])])
def test_origin_is_written_on_the_asset(ctx, admin, monkeypatch, agent_id, origin):
    client, _, Session, _ = ctx
    fake = FakeS3()
    monkeypatch.setitem(app.dependency_overrides, get_storage, lambda: S3Storage(fake, "b"))
    agent = pat(client, admin)
    announce(client, agent)
    up = client.post("/uploads", headers=agent, json={"title": "a", "filename": "a.mp4", "size_bytes": 3, "agent_id": agent_id}).json()
    assert client.put(f"/uploads/{up['id']}/parts/1", headers=agent, content=b"abc").status_code == 204
    assert client.post(f"/uploads/{up['id']}/complete", headers=agent).status_code == 201
    assert client.get(f"/assets/{up['id']}", headers=agent).json()["custom_metadata"] == origin
    with Session() as s:
        assert s.get(Asset, uuid.UUID(up["id"])) is not None
    [event] = client.get(f"/assets/{up['id']}/history", headers=agent).json()["items"]
    assert event["details"].get("agent") == ("REGIE-1" if origin else None)
