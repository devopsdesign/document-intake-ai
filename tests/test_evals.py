"""The scorer itself, without calling the model."""

import json
import sys
from decimal import Decimal
from pathlib import Path

import document_ai

EVALS = Path(__file__).parent.parent / "evals"
sys.path.insert(0, str(EVALS))
import run  # noqa: E402

ANSWERS = json.loads((EVALS / "answers.json").read_text(encoding="utf-8"))


def _perfect(answer):
    f = answer["fields"]
    total = Decimal(f["total"]) if f["total"] else None
    lines = sum((Decimal(i["amount"]) for i in answer["extra"]["items"] if i["amount"]), Decimal(0))
    tax = total - lines if total and lines else None
    return {**f, "total": total, "total_as_printed": f["total"], "currency": "MXN", "subtotal": None, "tax": tax,
            "unclear_fields": [], "reason": None,
            "category": answer["extra"]["category"],
            "items": [{"description": i["description"], "quantity": None,
                       "amount": Decimal(i["amount"]) if i["amount"] else None} for i in answer["extra"]["items"]]}


def test_every_document_has_an_answer():
    assert {p.name for p in (EVALS / "documents").iterdir()} == set(ANSWERS)
    assert len(ANSWERS) == 30


def test_perfect_reader_scores_100_and_ordinary_documents_are_accepted():
    rows = []
    for name, answer in ANSWERS.items():
        doc = _perfect(answer)
        rows.append(run.score(name, answer, doc, document_ai.validate(doc)))
    totals = run.totals(rows)
    assert totals["field_accuracy"] == 1
    assert totals["needless_review"] == 0
    # This stand-in takes the tax to be whatever is left over, so only the wrong-sum trap gets past.
    assert [r["name"] for r in rows if r["accepted_wrong"]] == ["trap-wrong-sum.png"]


def test_hard_set_is_complete_and_grouped():
    answers = json.loads((EVALS / "hard-answers.json").read_text(encoding="utf-8"))
    assert {p.name for p in (EVALS / "hard").iterdir()} == set(answers)
    rows = [run.score(name, a, _perfect(a), []) for name, a in answers.items()]
    groups = run.by_group(rows)
    assert set(groups) == {"handwritten", "crumpled", "dark", "angled", "faded", "combined"}
    assert all(g["documents"] == 4 for g in groups.values())


def test_a_wrong_total_that_was_accepted_is_counted():
    name = "receipt-01.png"
    doc = {**_perfect(ANSWERS[name]), "total": Decimal("1.00")}
    row = run.score(name, ANSWERS[name], doc, [])
    assert row["wrong"] == ["total"] and row["accepted_wrong"]


def test_unreadable_document_counts_as_wrong_but_not_accepted():
    row = run.score("x", ANSWERS["receipt-01.png"], None, ["blocked"])
    assert len(row["wrong"]) == 4 and not row["accepted_wrong"]
