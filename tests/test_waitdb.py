from mam.waitdb import wait_for_db


def test_api_waits_for_postgres_restarted_by_the_same_deploy():
    """Déploiement qui recrée aussi PostgreSQL : l'API attend la base au lieu de s'arrêter (Swarm revenait à
    l'ancienne version de l'API, constaté en production)."""
    tries, now = [], [0.0]

    def connect():
        tries.append(now[0])
        if len(tries) < 4:
            raise OSError("failed to resolve host 'postgres'")
    assert wait_for_db("x", 180, connect=connect, clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s))
    assert len(tries) == 4


def test_gives_up_with_a_clear_failure_after_the_timeout():
    now = [0.0]

    def down():
        raise OSError("refused")
    assert not wait_for_db("x", 10, interval=3, connect=down, clock=lambda: now[0],
                           sleep=lambda s: now.__setitem__(0, now[0] + s))
    assert now[0] >= 10


def test_real_engine_failure_is_retried_then_reported():
    assert not wait_for_db("postgresql+psycopg://u:p@127.0.0.1:1/db", 0.1, interval=0.05)
