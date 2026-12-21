"""Paramètres → Variables : {const.<nom>} dans toutes les briques ; valeur lue à chaque étape ; nom inconnu refusé à
l'enregistrement du workflow ; variable employée non supprimable ; lecture : gestionnaires des workflows ou des
paramètres, écriture : paramètres seulement."""
import uuid

from sqlalchemy import select

from mam.models import WorkflowRun
from tests.test_workflow_media import steps_of
from tests.test_workflows import drain, grant, link, node, world  # noqa: F401


def _manual(client, h, nodes, name="Constantes"):
    trigger = {"id": "t", "brick": "manual", "params": {}, "x": 0, "y": 0}
    return client.post("/workflows", headers=h["alice"], json={"name": name, "graph": {
        "nodes": [trigger] + nodes, "edges": [link("t", nodes[0]["id"])] + [link(a["id"], b["id"]) for a, b in zip(nodes, nodes[1:])]}})


def test_constants_rights_usage_and_rendering(world):
    client, Session, h, ids = world
    assert client.get("/settings/workflow-constants", headers=h["bob"]).status_code == 403
    assert client.get("/settings/workflow-constants", headers=h["alice"]).json() == {"items": []}   # workflows.manage
    assert client.put("/settings/workflow-constants", headers=h["alice"], json={"items": []}).status_code == 403
    with Session() as s:
        grant(s, ids["alice"], "settings.manage")
        s.commit()
    bad = client.put("/settings/workflow-constants", headers=h["alice"], json={"items": [{"name": "Client"}]})
    assert bad.status_code == 422
    dup = client.put("/settings/workflow-constants", headers=h["alice"], json={"items": [{"name": "a"}, {"name": "a"}]})
    assert dup.status_code == 422
    r = _manual(client, h, [node("n", "log", message="client {const.client}")])
    assert r.status_code == 422 and "{const.client}" in r.text and "Paramètres" in r.text
    r = client.put("/settings/workflow-constants", headers=h["alice"],
                   json={"items": [{"name": "client", "value": "ACME", "description": "client principal"}]})
    assert r.status_code == 200, r.text
    r = _manual(client, h, [node("n", "log", message="client {const.client}")])
    assert r.status_code == 201, r.text
    wf_id = r.json()["id"]
    listed = client.get("/settings/workflow-constants", headers=h["alice"]).json()["items"]
    assert listed == [{"name": "client", "value": "ACME", "description": "client principal", "used_by": ["Constantes"]}]
    gone = client.put("/settings/workflow-constants", headers=h["alice"], json={"items": []})
    assert gone.status_code == 409 and "Constantes" in gone.text
    assert client.put("/settings/workflow-constants", headers=h["alice"],
                      json={"items": [{"name": "client", "value": "Globex"}]}).status_code == 200
    r = client.post(f"/workflows/{wf_id}/runs", headers=h["alice"], json={})
    assert r.status_code == 201, r.text
    drain(Session)
    with Session() as s:
        run = s.scalars(select(WorkflowRun).where(WorkflowRun.workflow_id == uuid.UUID(wf_id))).one()
    assert steps_of(Session, run.id)["n"].output["message"] == "client Globex"      # valeur du moment


def test_const_is_a_reserved_variable_name(world):
    client, Session, h, ids = world
    r = _manual(client, h, [node("v", "var.set", name="const", value="x")])
    assert r.status_code == 422
