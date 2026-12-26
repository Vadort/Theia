"""Exécuté DANS le conteneur api d'un Theia en service (stdin de `docker compose exec -T api python -`), précédé par
prod.sh d'une ligne `ARGS = {...}`. Actions : snapshot, prepare, purge, verify. N'écrit jamais de secret sur disque
ni dans les journaux. Ne supprime que des éléments à la fois marqués « LOADTEST » / « loadtest- », créés après le
début du test (ARGS["since"]) ET listés par le test (created.json) ou rattachés au dossier de test préparé."""
import hashlib
import json
import sys
import uuid
from datetime import datetime, timezone

from sqlalchemy import delete, select, update

from mam.auth import Principal, hash_password
from mam.db import get_session
from mam.models import (ActivityEvent, ApiToken, Asset, AssetVersion, AuditEvent, Folder, FolderGrant, FolderRole, Group, GroupFolderGrant, GroupMember, IngestRecording,
                        IngestSource, User, UserSession, Workflow, WorkflowMediaJob, WorkflowRun, WorkflowStep)
from mam.storage import get_storage

ARGS = globals().get("ARGS") or {}
ACTION = ARGS["action"]
out = {"action": ACTION}


def s3_keys(st) -> dict:
    keys, token = {}, None
    while True:
        kw = {"Bucket": st.bucket, "MaxKeys": 1000}
        if token:
            kw["ContinuationToken"] = token
        page = st.client.list_objects_v2(**kw)
        for o in page.get("Contents", []):
            keys[o["Key"]] = o["Size"]
        if not page.get("IsTruncated"):
            return keys
        token = page["NextContinuationToken"]


def assets_digest(db, exclude=()) -> tuple[int, str]:
    rows = sorted((str(a.id), a.storage_key, a.size_bytes, a.folder_id and str(a.folder_id))
                  for a in db.scalars(select(Asset)) if str(a.id) not in exclude)
    return len(rows), hashlib.sha256(json.dumps(rows).encode()).hexdigest()


with get_session() as db:
    st = get_storage()
    if ACTION == "snapshot":
        n, digest = assets_digest(db)
        keys = s3_keys(st)
        out.update(server_now=datetime.now(timezone.utc).isoformat(), assets=n, assets_digest=digest, s3_objects=len(keys), s3_bytes=sum(keys.values()),
                   s3_keys=sorted(keys), users=db.query(User).count(), recordings=db.query(IngestRecording).count(),
                   loadtest_leftovers={"users": [u.username for u in db.scalars(select(User).where(User.username.like("loadtest-%")))],
                                       "folders": [f.name for f in db.scalars(select(Folder).where(Folder.name == "LOADTEST"))],
                                       "sources": [s.name for s in db.scalars(select(IngestSource).where(IngestSource.name.like("LOADTEST%")))]})

    elif ACTION == "prepare":
        assert not db.scalar(select(Folder).where(Folder.name == "LOADTEST")), "dossier LOADTEST déjà présent : test précédent non nettoyé"
        assert not db.scalar(select(User).where(User.username.like("loadtest-%"))), "comptes loadtest-* déjà présents"
        from mam.permissions import create_folder
        folder = create_folder(db, "LOADTEST", None)
        db.flush()
        admin = User(username="loadtest-admin", password_hash=hash_password(ARGS["admin_pw"]), is_admin=True, is_active=True,
                     must_change_password=False)
        db.add(admin)
        ops = []
        for n in range(1, ARGS["ops"] + 1):
            u = User(username=f"loadtest-op-{n:02d}", password_hash=hash_password(ARGS["op_pw"]), is_active=True, must_change_password=False)
            db.add(u)
            db.flush()
            db.add(FolderGrant(folder_id=folder.id, user_id=u.id, role=FolderRole.EDITOR))   # « Modification »
            ops.append(str(u.id))
        db.flush()
        db.add(AuditEvent(action="loadtest_prepared", outcome="success", target_type="folder", target_id=str(folder.id),
                          details={"accounts": 1 + len(ops), "note": "test de charge : comptes et dossier temporaires"}))
        db.commit()
        out.update(folder_id=str(folder.id), admin_id=str(admin.id), op_ids=ops)

    elif ACTION == "purge":
        since = datetime.fromisoformat(ARGS["since"])
        created = ARGS.get("created") or {}
        folder = db.get(Folder, uuid.UUID(ARGS["folder_id"])) if ARGS.get("folder_id") else None
        admin = db.scalar(select(User).where(User.username == "loadtest-admin"))
        report = {"sources": 0, "assets": 0, "recordings": 0, "users": 0, "subfolders": 0, "folder": 0, "workflows": 0, "media_jobs": 0, "audit_events": 0,
                  "skipped": []}
        test_jobs, accounts = [], [u.id for u in db.scalars(select(User).where(User.username.like("loadtest-%"))) if u.created_at >= since]
        # 0. Workflows de test (--workflows) : marqués « LOADTEST », listés et créés après le début ; exécutions annulées
        #    puis supprimées avec leurs étapes (fichiers de travail nettoyés par la rétention : exécution supprimée).
        for wf in db.scalars(select(Workflow).where(Workflow.name.like("LOADTEST%"))):
            if str(wf.id) in created.get("workflows", []) and wf.created_at >= since:
                runs = select(WorkflowRun.id).where(WorkflowRun.workflow_id == wf.id)
                test_jobs += list(db.scalars(select(WorkflowMediaJob.id).where(WorkflowMediaJob.run_id.in_(runs))))
                db.execute(delete(WorkflowStep).where(WorkflowStep.run_id.in_(runs)))
                db.execute(delete(WorkflowRun).where(WorkflowRun.workflow_id == wf.id))
                db.delete(wf)
                report["workflows"] += 1
            else:
                report["skipped"].append(f"workflow {wf.name}")
        db.commit()
        from mam.api.asset_routes import _delete_asset
        from mam.api.auth_routes import _delete_user
        from mam import live
        # Travaux média de ces exécutions : fichiers de travail supprimés, puis lignes (elles resteraient sinon 30 jours en base).
        if test_jobs:
            from mam.workflows.engine import sweep_work_files
            sweep_work_files(get_session, 0, storage=st, max_batches=1000)
            for i in range(0, len(test_jobs), 1000):
                report["media_jobs"] += db.execute(delete(WorkflowMediaJob).where(
                    WorkflowMediaJob.id.in_(test_jobs[i:i + 1000]), WorkflowMediaJob.cleaned.is_(True))).rowcount
            db.commit()
        # 1. Sources de test (réception arrêtée par le service d'ingest à la suppression)
        for s in db.scalars(select(IngestSource).where(IngestSource.name.like("LOADTEST%"))):
            if str(s.id) in created.get("sources", []) and s.created_at >= since:
                db.delete(s)
                report["sources"] += 1
            else:
                report["skipped"].append(f"source {s.name}")
        db.commit()
        # 2. Médias de test : listés par le test ou rangés dans le dossier de test, créés après le début
        listed = set(created.get("assets", [])) | set(created.get("recording_assets", []))
        cands = list(db.scalars(select(Asset).where(Asset.folder_id == folder.id))) if folder else []
        test_subs = [uuid.UUID(i) for i in created.get("folders", [])]            # assets créés par les workflows de test
        cands += [a for a in db.scalars(select(Asset).where(Asset.folder_id.in_(test_subs))) if a not in cands] if test_subs else []
        cands += [a for a in (db.get(Asset, uuid.UUID(i)) for i in listed) if a is not None and a not in cands]
        p = Principal(user=admin) if admin else None
        for aid in [a.id for a in cands]:
            a = db.get(Asset, aid, populate_existing=True)
            if a is None:                                # subclip : déjà supprimé avec son média d'origine
                report["assets"] += 1
            elif a.created_at >= since and (str(aid) in listed or (folder and a.folder_id == folder.id)
                                            or a.folder_id in test_subs) and p:
                _delete_asset(db, st, p, aid)
                report["assets"] += 1
            else:
                report["skipped"].append(f"asset {aid}")
        # 3. Enregistrements d'ingest de test (historique conservé par la suppression des sources)
        rec_ids = set(created.get("recordings", []))
        for r in db.scalars(select(IngestRecording).where(IngestRecording.source_name.like("LOADTEST%"))):
            if (str(r.id) in rec_ids or r.folder_id == (folder.id if folder else None)) and r.started_at >= since:
                live.drop_live(st, r, status="replaced")
                db.delete(r)
                report["recordings"] += 1
            else:
                report["skipped"].append(f"recording {r.id}")
        db.commit()
        # 4. Comptes de test : opérateurs (fonction de suppression de Theia), puis l'administrateur de test
        for u in db.scalars(select(User).where(User.username.like("loadtest-op-%"))):
            if u.created_at >= since and p:
                _delete_user(db, p, u.id)
                report["users"] += 1
        # 5. Sous-dossiers créés par les utilisateurs qui travaillent (--workers) : listés par le test, sous le dossier
        #    de test et créés après le début ; les plus profonds d'abord (un dossier parent ne se supprime que vide).
        if folder is not None:
            listed_f = set(created.get("folders", []))
            subs = list(db.scalars(select(Folder).where(Folder.path.startswith(folder.path), Folder.id != folder.id)))
            for f in sorted(subs, key=lambda f: -f.path.count("/")):
                if str(f.id) in listed_f and f.created_at >= since and not db.scalar(select(Asset.id).where(Asset.folder_id == f.id).limit(1)):
                    db.execute(delete(FolderGrant).where(FolderGrant.folder_id == f.id))
                    db.execute(delete(GroupFolderGrant).where(GroupFolderGrant.folder_id == f.id))
                    db.delete(f)
                    db.flush()
                    report["subfolders"] += 1
                else:
                    report["skipped"].append(f"folder {f.id}")
            db.commit()
        # 5 bis. Travaux média devenus orphelins : le test supprime ses workflows par l'API avant cette purge, le lien avec
        #    l'exécution est alors déjà perdu. Seulement ceux créés pendant le test, terminés, sans exécution ni média.
        from mam.workflows.engine import sweep_work_files
        sweep_work_files(get_session, 0, storage=st, max_batches=1000)
        report["media_jobs"] += db.execute(delete(WorkflowMediaJob).where(
            WorkflowMediaJob.created_at >= since, WorkflowMediaJob.run_id.is_(None), WorkflowMediaJob.asset_id.is_(None),
            WorkflowMediaJob.cleaned.is_(True), WorkflowMediaJob.status.in_(("done", "failed", "cancelled")))).rowcount
        # Archivages lancés depuis la fiche par le test : jobs des workflows intégrés, qui ne portent pas le nom « LOADTEST ».
        mine = select(WorkflowRun.id).where(WorkflowRun.started_by.in_(accounts), WorkflowRun.created_at >= since)
        db.execute(delete(WorkflowStep).where(WorkflowStep.run_id.in_(mine)))
        report["runs"] = db.execute(delete(WorkflowRun).where(WorkflowRun.started_by.in_(accounts), WorkflowRun.created_at >= since)).rowcount
        # Groupes du tour des fonctions
        for g in db.scalars(select(Group).where(Group.name.like("LOADTEST%"), Group.created_at >= since)):
            db.execute(delete(GroupFolderGrant).where(GroupFolderGrant.group_id == g.id))
            db.execute(delete(GroupMember).where(GroupMember.group_id == g.id))
            db.delete(g)
        db.commit()
        # Heures du test retirées des statistiques d'activité (mam.activity_stats les y recopie toutes les 10 min).
        if folder is not None:
            report["activity"] = db.execute(delete(ActivityEvent).where(ActivityEvent.folder_id == folder.id)).rowcount
        db.commit()
        # 6. Dossier de test (vide)
        if folder is not None and folder.created_at >= since:
            db.execute(delete(FolderGrant).where(FolderGrant.folder_id == folder.id))
            db.delete(folder)
            db.commit()
            report["folder"] = 1
        if admin is not None and admin.created_at >= since:
            for model in (UserSession, ApiToken, FolderGrant, GroupMember):        # mêmes effets que _delete_user
                db.execute(delete(model).where(model.user_id == admin.id))
            db.execute(update(Asset).where(Asset.file_version_by == admin.id).values(file_version_by=None))
            db.execute(update(AssetVersion).where(AssetVersion.created_by == admin.id).values(created_by=None))
            db.delete(admin)
            # Journal d'audit des comptes de test (des dizaines de milliers de lignes) : seul le bilan reste.
            report["audit_events"] = db.execute(delete(AuditEvent).where(AuditEvent.actor_user_id.in_(accounts), AuditEvent.created_at >= since)).rowcount
            db.add(AuditEvent(action="loadtest_purged", outcome="success", target_type="folder", target_id=ARGS.get("folder_id"),
                              details={k: v for k, v in report.items() if k != "skipped"}))
            db.commit()
            report["users"] += 1
        out.update(report)

    elif ACTION == "verify":
        created = ARGS.get("created") or {}
        base = ARGS["baseline"]
        all_ids = set(created.get("assets", [])) | set(created.get("recording_assets", []))
        keys = s3_keys(st)
        n, digest = assets_digest(db)
        test_keys = [k for k in keys if any(i in k for i in all_ids | set(created.get("recordings", [])))]
        out.update(
            folder=db.scalar(select(Folder).where(Folder.name == "LOADTEST")) is not None,
            folders_left=[i for i in created.get("folders", []) if db.get(Folder, uuid.UUID(i)) is not None],
            users=[u.username for u in db.scalars(select(User).where(User.username.like("loadtest-%")))],
            groups=[g.name for g in db.scalars(select(Group).where(Group.name.like("LOADTEST%")))],
            workflows_left=[w.name for w in db.scalars(select(Workflow).where(Workflow.name.like("LOADTEST%")))],
            sources=[s.name for s in db.scalars(select(IngestSource).where(IngestSource.name.like("LOADTEST%")))],
            recordings=db.query(IngestRecording).filter(IngestRecording.source_name.like("LOADTEST%")).count(),
            test_assets_left=[i for i in all_ids if db.get(Asset, uuid.UUID(i)) is not None],
            test_s3_keys_left=test_keys,
            preexisting_assets_same=(n, digest) == (base["assets"], base["assets_digest"]),
            assets_now=n, assets_before=base["assets"],
            # Fichiers de travail des workflows (« workflow/… ») : supprimés par la rétention des jobs pendant le test,
            # c'est voulu ; comptés à part, pas comme une perte.
            preexisting_s3_missing=[k for k in base["s3_keys"] if k not in keys and not k.startswith("workflow/")],
            preexisting_workflow_files_swept=sum(1 for k in base["s3_keys"] if k not in keys and k.startswith("workflow/")),
            s3_new_keys=[k for k in keys if k not in set(base["s3_keys"])],
            s3_objects=len(keys), s3_bytes=sum(keys.values()), s3_bytes_before=base["s3_bytes"],
            sessions_left=db.query(UserSession).join(User, User.id == UserSession.user_id).filter(User.username.like("loadtest-%")).count())
json.dump(out, sys.stdout, default=str)
