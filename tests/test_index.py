import importlib
import json
from decimal import Decimal
from urllib.parse import quote

import boto3
import document_ai
import pytest
from moto import mock_aws

REGION = "us-east-1"
KEY = "uploads/whatsapp/ref-123/nota.png"
GOOD = {
    "doc_type": "receipt",
    "business_name": "Papelería Luna de Papel",
    "date": "2026-03-05",
    "currency": "MXN",
    "category": "supplies",
    "items": [{"description": "Cuaderno", "quantity": 2, "amount": 100.0}],
    "subtotal": 100.0,
    "tax": 16.0,
    "total": 116.0,
    "total_as_printed": "$116.00",
    "unclear_fields": [],
    "reason": "Says nota de venta.",
}


def provision():
    """The AWS resources both Lambdas use, in moto."""
    s3 = boto3.client("s3", region_name=REGION)
    s3.create_bucket(Bucket="in-bucket")
    s3.create_bucket(Bucket="out-bucket")
    boto3.client("dynamodb", region_name=REGION).create_table(
        TableName="results",
        BillingMode="PAY_PER_REQUEST",
        KeySchema=[
            {"AttributeName": "image_id", "KeyType": "HASH"},
            {"AttributeName": "timestamp", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "image_id", "AttributeType": "S"},
            {"AttributeName": "timestamp", "AttributeType": "S"},
        ],
    )
    boto3.client("ssm", region_name=REGION).put_parameter(Name="/t/key", Value="k", Type="SecureString")


def answer(fields):
    return {"candidates": [{"content": {"parts": [{"text": json.dumps(fields)}]}, "finishReason": "STOP"}]}


def event(key=KEY, etag="deadbeef"):
    return {"Records": [{"s3": {"bucket": {"name": "in-bucket"}, "object": {"key": quote(key), "eTag": etag}}}]}


@pytest.fixture
def index(monkeypatch):
    for name, value in {
        "AWS_DEFAULT_REGION": REGION,
        "OUTPUT_BUCKET": "out-bucket",
        "DYNAMODB_TABLE": "results",
        "GEMINI_KEY_PARAMETER": "/t/key",
    }.items():
        monkeypatch.setenv(name, value)
    with mock_aws():
        provision()
        boto3.client("s3", region_name=REGION).put_object(Bucket="in-bucket", Key=KEY, Body=b"png")
        import index as module

        importlib.reload(module)
        module.sent = []
        monkeypatch.setattr(module.events, "put_events", lambda Entries: module.sent.extend(Entries))
        yield module


def _detail(index, n=-1):
    return json.loads(index.sent[n]["Detail"])


def test_accepted_document_is_stored_and_announced(index, monkeypatch):
    calls = []
    monkeypatch.setattr(document_ai, "_post", lambda body, key, model: calls.append(key) or answer(GOOD))

    result = index.handler(event(), None)["processed"][0]

    assert (result["status"], result["classification"]) == ("processed", "document_ok")
    assert calls == ["k"]
    row = index.table.scan()["Items"][0]
    assert (row["channel"], row["uploaded_by"], row["review_status"]) == ("whatsapp", "ref-123", "not_needed")
    assert row["document"]["total"] == Decimal("116.0")
    saved = boto3.client("s3", region_name=REGION).get_object(Bucket="out-bucket", Key="results/deadbeef.json")
    assert json.loads(saved["Body"].read())["document"]["total"] == 116.0

    assert (index.sent[0]["Source"], index.sent[0]["DetailType"]) == ("document-intake", "Document processed")
    detail = _detail(index)
    assert (detail["channel"], detail["ref"], detail["duplicate"]) == ("whatsapp", "ref-123", False)
    assert detail["document"] == {
        "doc_type": "receipt", "business_name": "Papelería Luna de Papel", "date": "2026-03-05",
        "total": 116.0, "currency": "MXN", "category": "supplies",
    }


def test_doubtful_document_goes_to_review_with_its_reasons(index, monkeypatch):
    monkeypatch.setattr(document_ai, "_post", lambda *_: answer({**GOOD, "total": 999.0}))
    assert index.handler(event(), None)["processed"][0]["classification"] == "needs_review"
    assert index.table.scan()["Items"][0]["review_status"] == "pending"
    assert _detail(index)["review_reasons"]


def test_unreadable_answer_goes_to_review_without_fields(index, monkeypatch):
    monkeypatch.setattr(document_ai, "_post", lambda *_: {})
    assert index.handler(event(), None)["processed"][0]["classification"] == "needs_review"
    assert _detail(index)["document"] is None


def test_same_file_again_is_not_read_again_but_is_still_answered(index, monkeypatch):
    monkeypatch.setattr(document_ai, "_post", lambda *_: answer(GOOD))
    index.handler(event(), None)
    monkeypatch.setattr(document_ai, "_post", lambda *_: pytest.fail("read twice"))

    again = "uploads/whatsapp/ref-456/otra.png"
    result = index.handler(event(key=again), None)["processed"][0]

    assert (result["status"], result["reason"]) == ("skipped", "duplicate")
    assert len(index.table.scan()["Items"]) == 1
    detail = _detail(index)
    assert (detail["ref"], detail["key"], detail["duplicate"]) == ("ref-456", again, True)
    assert detail["document"]["total"] == 116.0


def test_service_failure_is_raised_and_leaves_nothing_so_a_retry_works(index, monkeypatch):
    def down(*_):
        raise document_ai.ServiceError("HTTP 429")

    monkeypatch.setattr(document_ai, "_post", down)
    with pytest.raises(document_ai.ServiceError):
        index.handler(event(), None)
    assert index.sent == [] and index.table.scan()["Items"] == []

    monkeypatch.setattr(document_ai, "_post", lambda *_: answer(GOOD))
    assert index.handler(event(), None)["processed"][0]["classification"] == "document_ok"


def test_a_failed_event_does_not_fail_the_document(index, monkeypatch):
    def broken(Entries):
        raise index.ClientError({"Error": {"Code": "x", "Message": "y"}}, "PutEvents")

    monkeypatch.setattr(index.events, "put_events", broken)
    monkeypatch.setattr(document_ai, "_post", lambda *_: answer(GOOD))
    assert index.handler(event(), None)["processed"][0]["status"] == "processed"


def test_other_files_are_skipped_without_calling_the_ai(index, monkeypatch):
    monkeypatch.setattr(document_ai, "_post", lambda *_: pytest.fail("called"))
    result = index.handler(event(key="uploads/app/ana/notes.pdf"), None)["processed"][0]
    assert (result["status"], result["reason"]) == ("skipped", "unsupported_type")


def test_too_large_a_photo_goes_to_review(index, monkeypatch):
    monkeypatch.setattr(document_ai, "MAX_IMAGE_BYTES", 2)
    monkeypatch.setattr(document_ai, "_post", lambda *_: pytest.fail("called"))
    assert index.handler(event(), None)["processed"][0]["classification"] == "needs_review"


@pytest.mark.parametrize(
    ("key", "origin"),
    [
        ("uploads/app/ana@example.com/a.png", ("app", "ana@example.com")),
        ("uploads/whatsapp/r1/sub/a.png", ("whatsapp", "r1")),
        ("uploads/a.png", ("direct", "unknown")),
    ],
)
def test_origin(index, key, origin):
    assert index._origin(key) == origin
