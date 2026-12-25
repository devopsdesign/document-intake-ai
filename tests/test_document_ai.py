import io
import json
import urllib.error
from datetime import date
from decimal import Decimal

import document_ai
import pytest

TODAY = date(2026, 12, 23)
GOOD = {
    "doc_type": "receipt",
    "business_name": "Papelería Luna de Papel",
    "date": "2026-03-05",
    "currency": "MXN",
    "category": "supplies",
    "items": [
        {"description": "Cuaderno", "quantity": 2, "amount": 60.0},
        {"description": "Plumas", "quantity": 1, "amount": 40.0},
    ],
    "subtotal": 100.0,
    "tax": 16.0,
    "total": 116.0,
    "total_as_printed": "$116.00",
    "unclear_fields": [],
    "reason": "Says nota de venta.",
}


def _answer(fields, **candidate):
    return {"candidates": [{"content": {"parts": [{"text": json.dumps(fields)}]}, "finishReason": "STOP", **candidate}]}


def _doc(**changes):
    return document_ai._parse(_answer({**GOOD, **changes}))


# --------------------------------------------------------------------------- checks


def test_good_document_is_accepted():
    assert document_ai.validate(_doc(), TODAY) == []


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"doc_type": "other"}, "not recognized"),
        ({"business_name": " "}, "business name not found"),
        ({"date": None}, "date not found"),
        ({"date": "2026-02-30"}, "not a real date"),
        ({"date": "2027-03-05"}, "in the future"),
        ({"total": None}, "total not found"),
        ({"total": -116}, "not a positive amount"),
        ({"total": 1.0}, "does not match the text"),
        ({"total_as_printed": None}, "does not match the text"),
        ({"subtotal": 90.0}, "does not equal total"),
        ({"currency": "other"}, "currency"),
        ({"items": [{"description": "Cuaderno", "quantity": 2, "amount": 75.0}]}, "line items do not add up"),
        ({"unclear_fields": ["date"]}, "hard to read: date"),
    ],
)
def test_doubtful_documents_need_a_person(changes, reason):
    assert any(reason in r for r in document_ai.validate(_doc(**changes), TODAY))


def test_items_without_amounts_are_not_added_up():
    doc = _doc(items=[{"description": "Cuaderno", "quantity": 2, "amount": None}], category="made up")
    assert document_ai.validate(doc, TODAY) == []
    assert doc["category"] == "other"


def test_items_are_cleaned_and_capped():
    doc = _doc(items=[{"description": 5, "amount": "x"}, "junk"] + [{"description": "a"}] * 60)
    assert doc["items"][0] == {"description": "5", "quantity": None, "amount": None}
    assert len(doc["items"]) == document_ai.MAX_ITEMS


def test_work_order_may_have_no_price_yet():
    doc = _doc(doc_type="work_order", subtotal=None, tax=None, total=None, total_as_printed=None)
    assert document_ai.validate(doc, TODAY) == []


@pytest.mark.parametrize(
    ("text", "amount"),
    [("$1,234.50 MXN", "1234.50"), ("350", "350"), ("", None), (None, None), ("$10.00 / $20.00", None)],
)
def test_parse_amount(text, amount):
    assert document_ai.parse_amount(text) == (Decimal(amount) if amount else None)


# --------------------------------------------------------------------------- AI answers


def test_unexpected_types_and_fields_are_dropped():
    doc = _doc(total="116", date=5, doc_type="invoice", unclear_fields=["made_up"], extra="x")
    assert (doc["total"], doc["date"], doc["doc_type"], doc["unclear_fields"]) == (None, None, "other", [])
    assert set(doc) == set(document_ai.SCHEMA["properties"])


@pytest.mark.parametrize(
    "response",
    [
        {"promptFeedback": {"blockReason": "SAFETY"}},
        _answer(GOOD, finishReason="MAX_TOKENS"),
        {"candidates": [{"content": {"parts": [{"text": "{not json"}]}}]},
        _answer([1, 2]),
    ],
)
def test_unusable_answers_are_unreadable(response):
    with pytest.raises(document_ai.UnreadableError):
        document_ai._parse(response)


def test_request_shape_and_key_stays_out_of_the_url(monkeypatch):
    sent = {}

    def fake_urlopen(request, timeout):
        sent["request"] = request
        return io.BytesIO(json.dumps(_answer(GOOD)).encode())

    monkeypatch.setattr(document_ai.urllib.request, "urlopen", fake_urlopen)
    doc = document_ai.extract(b"img", "image/png", "secret-key")

    request = sent["request"]
    assert doc["total"] == Decimal("116.0")
    assert "secret-key" not in request.full_url
    assert request.get_header("X-goog-api-key") == "secret-key"
    assert json.loads(request.data)["contents"][0]["parts"][0]["inlineData"]["mimeType"] == "image/png"


def test_http_error_is_a_service_error_without_the_key(monkeypatch):
    def quota(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 429, "Too Many", {}, io.BytesIO(b"quota exceeded"))

    monkeypatch.setattr(document_ai.urllib.request, "urlopen", quota)
    with pytest.raises(document_ai.ServiceError, match="429") as caught:
        document_ai.extract(b"img", "image/png", "secret-key")
    assert "secret-key" not in str(caught.value)
