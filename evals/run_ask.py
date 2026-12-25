"""Measure whether questions about the documents get the right figures.

    GEMINI_API_KEY=... python evals/run_ask.py

The stored documents are the answer key of the clean set, so this tests the
asking, not the reading. Each question has the search a careful person would
run; it passes when the model ran a search with the same count and total.
Exit code: 0 passed, 1 below the limit, 2 could not be measured.
"""

import argparse
import json
import os
import sys
import time
from datetime import date
from decimal import Decimal
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent / "lambda"))

import ask  # noqa: E402
import document_ai  # noqa: E402

TODAY = date(2026, 12, 25)  # fixed, so "this year" and "in February" always mean the same


def stored_documents():
    """(accepted documents, number held for review), as the Lambda would load them."""
    accepted, pending = [], 0
    for entry in json.loads((HERE / "answers.json").read_text(encoding="utf-8")).values():
        if entry["expect"] != "accept":
            pending += 1
            continue
        fields, extra = entry["fields"], entry["extra"]
        accepted.append(
            {
                **fields,
                "total": Decimal(fields["total"]) if fields["total"] else None,
                "currency": "MXN",
                "category": extra["category"],
                "items": [
                    {"description": i["description"], "amount": Decimal(i["amount"]) if i["amount"] else None}
                    for i in extra["items"]
                ],
            }
        )
    return accepted, pending


def score(case, result, docs):
    expected = ask.find_documents(docs, **case["filters"])
    found = any(s.get("count") == expected["count"] and s.get("totals") == expected["totals"] for s in result["steps"])
    return {
        "question": case["question"],
        "expected": f"{expected['count']} documents, {expected['totals'] or 'no total'}",
        "correct": found and bool(result["answer"]),
        "searches": len(result["steps"]),
        "unverified": result["unverified_numbers"],
        "answer": result["answer"] or "(no answer)",
    }


def report(rows, model):
    correct = sum(r["correct"] for r in rows)
    flagged = sum(bool(r["unverified"]) for r in rows)
    lines = [
        f"## Questions: {correct} of {len(rows)} answered from the right figures",
        "",
        f"Model `{model}`. Answers with a number that no search returned: {flagged}.",
        "",
        "| Question | Should find | Right | Searches | Answer |",
        "|---|---|---|---|---|",
    ]
    for r in rows:
        mark = "yes" if r["correct"] else "**no**"
        text = r["answer"].replace("|", "/").replace("\n", " ")
        lines.append(f"| {r['question']} | {r['expected']} | {mark} | {r['searches']} | {text} |")
    return "\n".join(lines) + "\n"


def ask_once(case, docs, pending, api_key, model, attempts=4):
    for attempt in range(1, attempts + 1):
        try:
            return ask.answer(case["question"], docs, api_key, model, TODAY, pending)
        except document_ai.UnreadableError:
            return {"answer": None, "steps": [], "unverified_numbers": []}
        except document_ai.ServiceError as exc:
            permanent = "HTTP 4" in str(exc) and "HTTP 429" not in str(exc)
            if permanent or attempt == attempts:
                raise
            print(f"  waiting {30 * attempt}s after: {str(exc)[:80]}", flush=True)
            time.sleep(30 * attempt)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=document_ai.DEFAULT_MODEL)
    parser.add_argument("--pause", type=float, default=13, help="seconds between questions (free tier)")
    parser.add_argument("--min-correct", type=float, default=0.8)
    args = parser.parse_args()

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print("Set GEMINI_API_KEY first.")
        return 2

    docs, pending = stored_documents()
    rows = []
    for i, case in enumerate(json.loads((HERE / "ask_questions.json").read_text(encoding="utf-8"))):
        if i:
            time.sleep(args.pause)
        try:
            result = ask_once(case, docs, pending, api_key, args.model)
        except document_ai.ServiceError as exc:
            message = f"Questions not measured: stopped after {len(rows)}. {exc}"
            (HERE / "report-ask.md").write_text(f"## {message}\n", encoding="utf-8")
            print(message)
            return 2
        rows.append(score(case, result, docs))
        print("ok " if rows[-1]["correct"] else "NO ", case["question"], "->", rows[-1]["answer"], flush=True)

    text = report(rows, args.model)
    (HERE / "report-ask.md").write_text(text, encoding="utf-8")
    print("\n" + text)
    return 0 if sum(r["correct"] for r in rows) >= args.min_correct * len(rows) else 1


if __name__ == "__main__":
    sys.exit(main())
