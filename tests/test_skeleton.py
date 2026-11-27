from mam.api.main import app
from mam.config import get_settings


def test_app_importable():
    assert app.title == "Theia API"


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("S3_BUCKET", "test-bucket")
    assert get_settings().s3_bucket == "test-bucket"
