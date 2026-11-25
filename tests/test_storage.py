import io

import boto3
import pytest
from botocore.stub import Stubber

from mam.storage import S3Storage, StorageError


@pytest.fixture
def stubbed():
    client = boto3.client("s3", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")
    with Stubber(client) as stub:
        yield S3Storage(client, "media"), stub


def test_creates_missing_bucket_once(stubbed):
    storage, stub = stubbed
    stub.add_client_error("head_bucket", service_error_code="404", http_status_code=404)
    stub.add_response("create_bucket", {}, {"Bucket": "media"})
    storage.ensure_bucket()
    storage.ensure_bucket()  # aucun appel supplémentaire
    stub.assert_no_pending_responses()


def test_delete_error_is_wrapped(stubbed):
    storage, stub = stubbed
    stub.add_client_error("delete_object", service_error_code="InternalError", http_status_code=500)
    with pytest.raises(StorageError):
        storage.delete("k")


def test_put_error_is_wrapped(stubbed):
    storage, stub = stubbed
    storage._bucket_ready = True
    stub.add_client_error("put_object", service_error_code="AccessDenied", http_status_code=403)
    with pytest.raises(StorageError):
        storage.put("k", io.BytesIO(b"abc"), "video/mp4")


def test_open_range_and_errors(stubbed):
    import io

    from botocore.response import StreamingBody

    from mam.storage import ObjectNotFound, RangeNotSatisfiable
    storage, stub = stubbed
    stub.add_response("get_object", {"Body": StreamingBody(io.BytesIO(b"0123"), 4), "ContentLength": 4,
                                     "ContentRange": "bytes 0-3/10"},
                      {"Bucket": storage.bucket, "Key": "k", "Range": "bytes=0-3"})
    obj = storage.open("k", "bytes=0-3")
    assert b"".join(obj.chunks) == b"0123" and obj.length == 4 and obj.content_range == "bytes 0-3/10"
    obj.close()
    stub.add_client_error("get_object", service_error_code="NoSuchKey", http_status_code=404)
    with pytest.raises(ObjectNotFound):
        storage.open("absent")
    stub.add_client_error("get_object", service_error_code="InvalidRange", http_status_code=416)
    with pytest.raises(RangeNotSatisfiable):
        storage.open("k", "bytes=99-")
