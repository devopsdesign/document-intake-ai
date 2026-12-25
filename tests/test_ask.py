import json
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

import ask
import boto3
import document_ai
import pytest
from moto import mock_aws
from test_index import REGION, provision

sys.path.insert(0, str(Path(__file__).parent.parent / "evals"))
import run_ask  # noqa: E402

TODAY = date(2026, 12, 25)
DOCS, PENDING = run_ask.stored_documents()


def _calls(*args_list):
    return {"candidates": [{"content": {"role": "model", "parts": [
        {"functionCall": {"name": "find_documents", "args": args, "id": f"c{i}"}, "thoughtSignature": "sig"}
        for i, args in enumerate(args_list)
    ]}}]}


def _says(text):
    return {"candidates": [{"content": {"role": "model", "parts": [{"text": text}]}}]}


@pytest.fixture
def model(monkeypatch):
    """Play back scripted model turns and record what was sent."""
    sent = []

    def script(*turns):
        turns = list(turns)
        monkeypatch.setattr(document_ai, "_post", lambda body, key, model: sent.append(body) or turns.pop(0))
        return sent

    return script


# --------------------------------------------------------------------------- search


def test_filters_combine_and_only_receipts_count_as_spending():
    feb = ask.find_documents(DOCS, doc_type="receipt", date_from="2026-02-01", date_to="2026-02-28")
    assert (feb["count"], feb["totals"]) == (3, {"MXN": "25154.33"})
    assert ask.find_documents(DOCS, date_from="2026-02-01", date_to="2026-02-28")["count"] == 5  # with 2 quotes


def test_text_filters_ignore_accents_and_case():
    assert ask.find_documents(DOCS, business="PAPELERIA")["count"] == 1
    assert ask.find_documents(DOCS, business="papelería luna")["count"] == 1


def test_item_filter_adds_up_only_the_matching_lines():
    found = ask.find_documents(DOCS, item="balata")
    assert (found["count"], found["totals"], found["added_up"]) == (1, {"MXN": "4026.93"}, "matching line items")
    assert Decimal(found["totals"]["MXN"]) < Decimal("12459.62")  # the whole receipt


def test_documents_without_a_price_are_counted_but_add_nothing():
    orders = ask.find_documents(DOCS, doc_type="work_order")
    assert (orders["count"], orders["without_amount"]) == (5, 2)


def test_long_results_are_cut_but_fully_added_up():
    everything = ask.find_documents(DOCS)
    assert (everything["count"], len(everything["documents"]), everything["not_listed"]) == (26, 15, 11)


def test_currencies_are_never_mixed():
    docs = [{"total": Decimal(10), "currency": "MXN"}, {"total": Decimal(5), "currency": "USD"}]
    assert ask.find_documents(docs)["totals"] == {"MXN": "10.00", "USD": "5.00"}


# --------------------------------------------------------------------------- loop


def test_first_turn_must_search_and_the_reply_goes_back_as_received(model):
    sent = model(_calls({"doc_type": "quote"}), _says("Hay 8 cotizaciones por 62,393.41 MXN."))
    result = ask.answer("¿Cuántas cotizaciones hay?", DOCS, "k", today=TODAY, pending_review=PENDING)

    assert result["answer"].startswith("Hay 8")
    assert result["steps"][0]["count"] == 8
    assert (result["pending_review"], result["unverified_numbers"]) == (4, [])
    assert [b["toolConfig"]["functionCallingConfig"]["mode"] for b in sent] == ["ANY", "AUTO"]
    model_turn, reply = sent[1]["contents"][1:]
    assert model_turn["parts"][0]["thoughtSignature"] == "sig"
    assert reply["parts"][0]["functionResponse"]["id"] == "c0"
    assert "2026-12-25" in sent[0]["systemInstruction"]["parts"][0]["text"]


def test_a_number_the_searches_did_not_return_is_flagged(model):
    model(_calls({"doc_type": "quote"}), _says("Hay 8 cotizaciones por 99,999.00 MXN."))
    assert ask.answer("¿Cuántas?", DOCS, "k", today=TODAY)["unverified_numbers"] == ["99999.00"]


def test_bad_arguments_go_back_to_the_model_as_an_error(model):
    sent = model(_calls({"date_from": "February", "made_up": "x"}), _calls({"doc_type": "quote"}), _says("8."))
    result = ask.answer("q", DOCS, "k", today=TODAY)
    assert "error" in result["steps"][0] and result["steps"][0]["filters"] == {"date_from": "February"}
    assert "error" in sent[1]["contents"][2]["parts"][0]["functionResponse"]["response"]


def test_it_stops_after_a_few_turns(model):
    model(*[_calls({"doc_type": "quote"})] * ask.MAX_TURNS)
    result = ask.answer("q", DOCS, "k", today=TODAY)
    assert result["answer"] is None and len(result["steps"]) == ask.MAX_TURNS


def test_no_answer_from_the_model_is_unreadable(model):
    model({"promptFeedback": {"blockReason": "SAFETY"}})
    with pytest.raises(document_ai.UnreadableError):
        ask.answer("q", DOCS, "k", today=TODAY)


# --------------------------------------------------------------------------- Lambda


@pytest.fixture
def stored(monkeypatch):
    for name, value in {"DYNAMODB_TABLE": "results", "GEMINI_KEY_PARAMETER": "/t/key",
                        "AWS_DEFAULT_REGION": REGION}.items():
        monkeypatch.setenv(name, value)
    with mock_aws():
        provision()
        table = boto3.resource("dynamodb", region_name=REGION).Table("results")
        base = {"timestamp": "t"}
        receipt = {"doc_type": "receipt", "business_name": "A", "date": "2026-03-01", "currency": "MXN"}
        table.put_item(Item={**base, "image_id": "1", "classification": "document_ok",
                             "document": {**receipt, "total": Decimal("100.50")}})
        table.put_item(Item={**base, "image_id": "2", "classification": "needs_review",
                             "review_status": "checked",
                             "document": {**receipt, "total": Decimal("999")}})
        yield


def test_handler_counts_only_accepted_documents(stored, model):
    model(_calls({"doc_type": "receipt"}), _says("100.50 MXN en 1 recibo."))
    result = ask.handler({"question": "¿Cuánto gastamos?"}, None)
    assert result["steps"][0]["totals"] == {"MXN": "100.50"}
    assert result["pending_review"] == 1
    json.dumps(result)  # the Lambda runtime must be able to return it


def test_handler_turns_failures_into_messages(stored, monkeypatch):
    def down(*_):
        raise document_ai.ServiceError("HTTP 429 secret detail")

    monkeypatch.setattr(document_ai, "_post", down)
    assert "secret detail" not in ask.handler({"question": "q"}, None)["error"]
    assert "characters" in ask.handler({"question": "x" * 301}, None)["error"]
    assert "characters" in ask.handler({}, None)["error"]


def test_every_eval_question_has_a_scorable_answer():
    cases = json.loads((run_ask.HERE / "ask_questions.json").read_text(encoding="utf-8"))
    perfect = {"answer": "x", "unverified_numbers": []}
    for case in cases:
        steps = [{"filters": case["filters"], **ask.find_documents(DOCS, **case["filters"])}]
        assert run_ask.score(case, {**perfect, "steps": steps}, DOCS)["correct"]
    wrong = [{"filters": {}, **ask.find_documents(DOCS)}]
    assert not run_ask.score(cases[1], {**perfect, "steps": wrong}, DOCS)["correct"]
