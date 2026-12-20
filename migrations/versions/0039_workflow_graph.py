"""Workflows en graphe (canevas de briques reliées)

workflows.steps (liste) → workflows.graph (briques et liens) ; workflow_runs.graph (copie exécutée) ;
workflow_steps.node_id / from_node_id (brique du graphe, brique d'où vient le job), une étape par brique et par
exécution. Données existantes converties (chaîne → graphe en ligne). Retour arrière : graphe → chaîne en suivant
les liens depuis le déclencheur (branches parallèles perdues).

Revision ID: 0039
Revises: 0038
Create Date: 2026-12-20
"""
import json

import sqlalchemy as sa
from alembic import op

revision = "0039"
down_revision = "0038"
branch_labels = None
depends_on = None


def _load(v):
    return json.loads(v) if isinstance(v, str) else (v or {})


def _linear(trigger, steps):
    nodes = [{"id": "t", "brick": trigger.get("brick"), "params": trigger.get("params") or {}, "x": 40, "y": 80}]
    edges, prev = [], "t"
    for i, s in enumerate(steps or []):
        nodes.append({"id": f"s{i}", "brick": s.get("brick"), "params": s.get("params") or {}, "x": 320 + 280 * i, "y": 80})
        edges.append({"from": prev, "port": "out", "to": f"s{i}"})
        prev = f"s{i}"
    return {"nodes": nodes, "edges": edges}


def upgrade() -> None:
    conn = op.get_bind()
    op.add_column("workflows", sa.Column("graph", sa.JSON(), nullable=True))
    op.add_column("workflow_runs", sa.Column("graph", sa.JSON(), nullable=True))
    op.add_column("workflow_steps", sa.Column("node_id", sa.String(32), nullable=True))
    op.add_column("workflow_steps", sa.Column("from_node_id", sa.String(32), nullable=True))
    op.add_column("workflow_steps", sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False))
    graphs = {}
    for wid, trigger, steps in conn.execute(sa.text("SELECT id, trigger, steps FROM workflows")).all():
        graphs[wid] = _linear(_load(trigger), _load(steps) or [])
        conn.execute(sa.text("UPDATE workflows SET graph = :g WHERE id = :i"), {"g": json.dumps(graphs[wid]), "i": wid})
    for rid, wid in conn.execute(sa.text("SELECT id, workflow_id FROM workflow_runs")).all():
        steps = conn.execute(sa.text("SELECT brick, params FROM workflow_steps WHERE run_id = :r ORDER BY position"), {"r": rid}).all()
        trig = (graphs.get(wid) or {"nodes": [{}]})["nodes"][0]
        g = _linear({"brick": trig.get("brick"), "params": trig.get("params")}, [{"brick": b, "params": _load(p)} for b, p in steps])
        conn.execute(sa.text("UPDATE workflow_runs SET graph = :g WHERE id = :i"), {"g": json.dumps(g), "i": rid})
    conn.execute(sa.text("UPDATE workflow_steps SET node_id = 's' || position, "
                         "from_node_id = CASE WHEN position = 0 THEN 't' ELSE 's' || (position - 1) END"))
    conn.execute(sa.text("UPDATE workflow_steps SET status = 'ready' WHERE status = 'waiting'"))
    # Anciennes étapes « à venir » : créées désormais à l'arrivée du job ; on garde celles déjà prêtes ou passées.
    conn.execute(sa.text("DELETE FROM workflow_steps WHERE status = 'ready' AND position > (SELECT current_step FROM "
                         "workflow_runs r WHERE r.id = workflow_steps.run_id)"))
    op.alter_column("workflows", "graph", nullable=False)
    op.alter_column("workflow_runs", "graph", nullable=False)
    op.alter_column("workflow_steps", "node_id", nullable=False)
    op.drop_constraint("uq_workflow_steps_position", "workflow_steps", type_="unique")
    op.create_unique_constraint("uq_workflow_steps_node", "workflow_steps", ["run_id", "node_id"])
    op.drop_column("workflows", "steps")


def _chain(graph):
    nodes = {n["id"]: n for n in graph.get("nodes", [])}
    trig = next((n for n in graph.get("nodes", []) if n.get("brick") in ("asset.ready", "manual")), None)
    out, cur, seen = [], trig and trig["id"], set()
    while cur and cur not in seen:
        seen.add(cur)
        nxt = next((e["to"] for e in graph.get("edges", []) if e["from"] == cur), None)
        if nxt and nxt in nodes:
            out.append({"brick": nodes[nxt]["brick"], "params": nodes[nxt].get("params") or {}})
        cur = nxt
    return out


def downgrade() -> None:
    conn = op.get_bind()
    op.add_column("workflows", sa.Column("steps", sa.JSON(), nullable=True))
    for wid, graph in conn.execute(sa.text("SELECT id, graph FROM workflows")).all():
        conn.execute(sa.text("UPDATE workflows SET steps = :s WHERE id = :i"), {"s": json.dumps(_chain(_load(graph))), "i": wid})
    op.alter_column("workflows", "steps", nullable=False)
    op.drop_constraint("uq_workflow_steps_node", "workflow_steps", type_="unique")
    conn.execute(sa.text("DELETE FROM workflow_steps s USING workflow_steps t WHERE s.run_id = t.run_id "
                         "AND s.position = t.position AND s.id > t.id"))
    op.create_unique_constraint("uq_workflow_steps_position", "workflow_steps", ["run_id", "position"])
    op.drop_column("workflow_steps", "created_at")
    op.drop_column("workflow_steps", "from_node_id")
    op.drop_column("workflow_steps", "node_id")
    op.drop_column("workflow_runs", "graph")
    op.drop_column("workflows", "graph")
