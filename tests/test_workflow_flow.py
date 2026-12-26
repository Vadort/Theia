"""Socle des briques : variables, sorties personnalisées, sortie « échec », nouvelles tentatives par brique."""
from datetime import timedelta

from sqlalchemy import select

from mam.models import Asset, WorkflowRun, WorkflowStep
from mam.workflows import bricks, engine, flow
from tests.test_workflows import add_asset, drain, graph_body, index, link, node, world  # noqa: F401


def _steps(Session):
    with Session() as s:
        run = s.scalars(select(WorkflowRun)).one()
        return run, {st.node_id: st for st in s.scalars(select(WorkflowStep).where(WorkflowStep.run_id == run.id))}


def test_variables_and_custom_outputs_drive_decisions(world):
    client, Session, h, ids = world
    meta = {**node("m", "metadata.set", fields={"programme": "JT"}), "alias": "meta"}
    level = node("v", "var.set", name="niveau", value="-18", type="number")
    decide = {**node("d", "var.set", name="libelle", value="{asset.title} à {var.niveau} LUFS ({var.meta.changed})"),
              "routes": [{"label": "trop fort", "subject": "{var.niveau}", "condition": "gt", "value": "-23"},
                         {"label": "silencieux", "subject": "{var.niveau}", "condition": "lt", "value": "-60"}]}
    loud = node("f", "metadata.set", fields={"programme": "{var.libelle}"})
    normal = node("n", "metadata.set", fields={"programme": "normal"})
    g = graph_body(ids, [meta, level, decide, loud, normal],
                   [link("t", "m"), link("m", "v"), link("v", "d"), link("d", "f", "r1"), link("d", "n")])
    r = client.post("/workflows", headers=h["alice"], json=g)
    assert r.status_code == 201, r.text
    saved = {n["id"]: n for n in r.json()["graph"]["nodes"]}
    assert saved["m"]["alias"] == "meta" and [x["key"] for x in saved["d"]["routes"]] == ["r1", "r2"]
    a = add_asset(Session, ids["rushes"])
    index(Session, a)
    drain(Session)
    run, steps = _steps(Session)
    assert run.status == "succeeded" and "n" not in steps
    assert steps["d"].output["_port"] == "r1" and steps["d"].output["route"] == "trop fort"
    with Session() as s:
        assert s.get(Asset, a).fields["programme"] == "rush à -18 LUFS (programme)"
    with Session() as s:
        assert flow.run_variables(s, s.get(WorkflowRun, run.id)) == {
            "meta": {"changed": "programme", "unchanged": ""} if "unchanged" in steps["m"].output else {"changed": "programme"},
            "niveau": -18, "libelle": "rush à -18 LUFS (programme)"}


def test_graph_checks_names_variables_and_routes(world):
    client, Session, h, ids = world
    unknown = graph_body(ids, [node("v", "var.set", name="x", value="{var.inconnue.cle}")], [link("t", "v")])
    r = client.post("/workflows", headers=h["alice"], json=unknown)
    assert r.status_code == 422 and "{var.inconnue}" in r.text
    twice = graph_body(ids, [{**node("a", "var.set", name="x", value="1"), "alias": "same"},
                             {**node("b", "var.set", name="y", value="2"), "alias": "same"}], [link("t", "a"), link("a", "b")])
    assert "déjà pris" in client.post("/workflows", headers=h["alice"], json=twice).text
    bad_route = graph_body(ids, [{**node("a", "var.set", name="x", value="1"),
                                  "routes": [{"label": "grand", "subject": "{var.x}", "condition": "gt", "value": "beaucoup"}]}],
                           [link("t", "a")])
    assert "un nombre est attendu" in client.post("/workflows", headers=h["alice"], json=bad_route).text
    no_port = graph_body(ids, [node("a", "var.set", name="x", value="1"), node("b", "var.set", name="y", value="1")],
                         [link("t", "a"), link("a", "b", "r1")])
    assert "sortie inconnue" in client.post("/workflows", headers=h["alice"], json=no_port).text
    end = graph_body(ids, [node("e", "end", outcome="success"), node("b", "var.set", name="y", value="1")],
                     [link("t", "e"), link("e", "b", flow.ERROR_PORT)])
    assert "sortie inconnue" in client.post("/workflows", headers=h["alice"], json=end).text      # « Fin » : pas de suite
    retry = graph_body(ids, [{**node("a", "var.set", name="x", value="1"), "retry": {"attempts": 50, "delay": 1}}], [link("t", "a")])
    assert "de 1 à 10 essais" in client.post("/workflows", headers=h["alice"], json=retry).text


def test_error_output_continues_the_job_with_error_variables(world):
    client, Session, h, ids = world
    g = graph_body(ids, [node("v", "var.set", name="n", value="pas un nombre", type="number"),
                         node("e", "metadata.set", fields={"programme": "{error.brick} : {error.message}"})],
                   [link("t", "v"), link("v", "e", flow.ERROR_PORT)])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    a = add_asset(Session, ids["rushes"])
    index(Session, a)
    drain(Session)
    run, steps = _steps(Session)
    assert run.status == "succeeded" and run.error is None
    assert steps["v"].status == "failed" and steps["v"].output["error_handled"] and steps["e"].status == "succeeded"
    with Session() as s:
        assert s.get(Asset, a).fields["programme"] == "Variable : « pas un nombre » n'est pas un nombre (variable n)"


def test_per_brick_retry_policy_then_failure(world, monkeypatch):
    client, Session, h, ids = world
    calls = []

    def flaky(ctx):
        calls.append(ctx.now)
        raise bricks.BrickError("service indisponible", permanent=False)
    b, validate, _ = bricks.ACTIONS["var.set"]
    monkeypatch.setitem(bricks.ACTIONS, "var.set", (b, validate, flaky))
    g = graph_body(ids, [{**node("v", "var.set", name="n", value="1"), "retry": {"attempts": 2, "delay": 600, "factor": 1}}],
                   [link("t", "v")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    index(Session, add_asset(Session, ids["rushes"]))
    now = engine.utcnow()
    drain(Session, now=now)
    run, steps = _steps(Session)
    assert len(calls) == 1 and steps["v"].status == "ready" and "nouvelle tentative 2/2" in steps["v"].error
    assert abs((steps["v"].next_attempt_at.replace(tzinfo=now.tzinfo) - now).total_seconds() - 600) < 2
    drain(Session, now=now + timedelta(seconds=300))
    assert len(calls) == 1                                                   # délai de la brique respecté
    drain(Session, now=now + timedelta(seconds=601))
    run, steps = _steps(Session)
    assert len(calls) == 2 and run.status == "failed" and steps["v"].status == "failed"


def test_step_vars_flatten_outputs():
    out = flow.step_vars({"file": {"name": "a.mp4", "size": 3}, "report": {"x": 1}, "status": 200, "_port": "ok",
                          "tags": ["a", "b"], "vars": {"Loudness LUFS": -23.1}, "message": "m"})
    assert out == {"file_name": "a.mp4", "file_size": 3, "status": 200, "tags": "a, b", "loudness_lufs": -23.1}
    assert flow.route_holds("-22,5", "gt", "-23") and not flow.route_holds("abc", "gt", "1")
    assert flow.route_holds("JT", "not_equals", "sport") and flow.route_holds("", "empty", "")


def test_history_tells_which_output_was_taken(world):
    """Condition, sortie personnalisée et sortie « échec » : nommées dans le job et dans l'historique de la brique ; sinon rien."""
    client, Session, h, ids = world
    custom = {**node("d", "var.set", name="niveau", value="-18", type="number"),
              "routes": [{"label": "trop fort", "subject": "{var.niveau}", "condition": "gt", "value": "-23"}]}
    g = graph_body(ids, [custom, node("c", "flow.condition", conditions="{var.niveau} > 0"), node("e", "var.set", name="n", value="x", type="number"),
                         node("z", "log", message="fin")],
                   [link("t", "d"), link("d", "c", "r1"), link("c", "e", "no"), link("e", "z", flow.ERROR_PORT)])
    wf = client.post("/workflows", headers=h["alice"], json=g)
    assert wf.status_code == 201, wf.text
    index(Session, add_asset(Session, ids["rushes"]))
    drain(Session)
    run, _ = _steps(Session)
    want = {"d": {"key": "r1", "label": "trop fort"}, "c": {"key": "no", "label": "faux"}, "e": {"key": flow.ERROR_PORT, "label": "échec"}, "z": None}
    steps = client.get(f"/workflow-runs/{run.id}", headers=h["alice"]).json()["steps"]
    assert {s["node_id"]: s["exit"] for s in steps} == want
    for nid, expected in want.items():
        past = client.get(f"/workflows/{wf.json()['id']}/nodes/{nid}/history", headers=h["alice"]).json()["items"]
        assert [p["exit"] for p in past] == [expected], nid


def test_every_output_with_a_name_can_be_shown():
    from mam.api.workflow_routes import _exit
    for key, (b, *_) in bricks.ACTIONS.items():
        for port, label in b.outputs:
            assert _exit(key, "succeeded", port, None) == ({"key": port, "label": label} if label else None), key
    assert _exit("media.conform", "cancelled", "fail", None) is None and _exit("retirée", "succeeded", "x", None) is None
