"""Secrets Swarm (/run/secrets) exposés comme variables d'environnement, sans écraser ni lire hors du dossier."""
from mam import secretfiles


def test_loads_secret_files_into_variables(tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "db").write_text("postgresql+psycopg://mam:s3cr3t@postgres/mam\n")
    (secrets / "token").write_text("abc")
    outside = tmp_path / "ailleurs"
    outside.write_text("ne pas lire")
    env = {"DATABASE_URL_FILE": str(secrets / "db"), "LAUNCHER_TOKEN_FILE": str(secrets / "token"),
           "S3_SECRET_KEY_FILE": str(outside), "REDIS_URL_FILE": str(secrets / "absent"),
           "ES_PASSWORD": "déjà définie", "ES_PASSWORD_FILE": str(secrets / "token"), "_FILE": "x"}
    loaded = secretfiles.load(env, str(secrets) + "/")
    assert sorted(loaded) == ["DATABASE_URL", "LAUNCHER_TOKEN"]
    assert env["DATABASE_URL"] == "postgresql+psycopg://mam:s3cr3t@postgres/mam" and env["LAUNCHER_TOKEN"] == "abc"
    assert "S3_SECRET_KEY" not in env and "REDIS_URL" not in env and env["ES_PASSWORD"] == "déjà définie"


def test_symlink_escaping_the_secrets_dir_is_ignored(tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (tmp_path / "x").write_text("secret hors dossier")
    (secrets / "lien").symlink_to(tmp_path / "x")
    env = {"S3_SECRET_KEY_FILE": str(secrets / "lien")}
    assert secretfiles.load(env, str(secrets) + "/") == [] and "S3_SECRET_KEY" not in env
