"""scripts/lib/diagnose.sh : cause probable et remède reconnus dans les logs d'un service qui ne démarre pas
(scripts/install.sh en Compose, scripts/swarm.sh deploy / status en Swarm)."""
import subprocess
from pathlib import Path

LIB = Path(__file__).resolve().parents[1] / "scripts" / "lib" / "diagnose.sh"

CASES = [
    ('psycopg.OperationalError: connection failed: connection to server at "10.0.1.29", port 5432 failed: '
     'FATAL:  password authentication failed for user "mam"', "PostgreSQL refuse le mot de passe", "pg-password.sh"),
    ('connection to server at "172.18.0.2", port 5432 failed: Connection refused', "PostgreSQL injoignable", "postgres"),
    ("redis.exceptions.ConnectionError: Error 111 connecting to redis:6379. Connection refused.", "Redis injoignable", "redis"),
    ("Rejected 3 seconds ago : No such image: mam-runtime:c0dd81e", "image absente", "swarm.sh build"),
    ("timeout: the monitored command dumped core\nIllegal instruction", "instruction CPU", "MXL_TARGET_ARCH"),
    ("Pending : no suitable node (scheduling constraints not satisfied on 2 nodes)", "aucun nœud", "swarm.sh label"),
    ("botocore.exceptions.ClientError: An error occurred (InvalidAccessKeyId)", "MinIO refuse", "mam_minio"),
    ("OSError: [Errno 28] No space left on device", "disque plein", "df -h"),
]


def diagnose(mode, logs):
    return subprocess.run(["bash", "-c", f". {LIB}; diagnose_cause {mode}"], input=logs, capture_output=True, text=True)


def test_known_causes_give_cause_and_remedy():
    for logs, cause, remedy in CASES:
        r = diagnose("swarm", logs)
        assert r.returncode == 0, logs
        first, second = r.stdout.splitlines()
        assert cause in first and remedy in second, (logs, r.stdout)


def test_compose_remedy_differs_from_swarm():
    logs = 'FATAL:  password authentication failed for user "mam"'
    assert "docker compose up -d" in diagnose("compose", logs).stdout
    assert "docker service update --force mam_api" in diagnose("swarm", logs).stdout


def test_unknown_logs_give_nothing():
    r = diagnose("swarm", '{"level": "info", "message": "Application startup complete."}')
    assert r.returncode == 1 and r.stdout == ""


def test_excerpt_keeps_error_lines_without_traceback():
    logs = "\n".join(['{"level": "info", "message": "démarrage"}', "Traceback (most recent call last):",
                      '  File "/opt/venv/x.py", line 3, in connect', "The above exception was the direct cause of the following exception:",
                      'sqlalchemy.exc.OperationalError: FATAL:  password authentication failed for user "mam"',
                      "(Background on this error at: https://sqlalche.me/e/21/e3q8)"])
    out = subprocess.run(["bash", "-c", f". {LIB}; diagnose_excerpt"], input=logs, capture_output=True, text=True).stdout
    assert out.strip() == 'sqlalchemy.exc.OperationalError: FATAL:  password authentication failed for user "mam"'
