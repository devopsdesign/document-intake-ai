# Document Intake AI

Send a photo of a receipt, quote or work order. Get back checked, structured
data, and ask questions about it in plain language.

A vision-language model reads each document. **Code**, not the model, decides
whether the reading is good enough, and code does all the arithmetic. Anything
doubtful goes to a person.

```mermaid
flowchart LR
    C[Any channel<br/>web app, WhatsApp, ...] -- photo --> S3[(S3)]
    S3 --> SF[[Step Functions<br/>retries, dead-letter queue]]
    SF --> R[Gemini reads<br/>fixed JSON fields]
    R --> V{Code checks<br/>dates, sums, line items}
    V -- all pass --> OK[Accepted]
    V -- any doubt --> RV[Review queue<br/>a person checks]
    OK --> DB[(DynamoDB)]
    RV --> DB
    DB --> EV((Event:<br/>Document processed))
    EV --> C
    Q[Question] --> A[Gemini picks a search] --> T[Code searches and adds up] --> ANS[Answer + totals]
    DB --> T
```

## What it does

**Reads.** One model call turns a photo into fixed fields: type, business, date,
subtotal, tax, total, category and line items. Values that are not printed come
back empty; the model is told never to guess.

**Checks.** `validate()` in [`lambda/document_ai.py`](lambda/document_ai.py) is
plain code. The date must be real and not in the future. The total must match the
text it was copied from. Subtotal plus tax must equal the total. Line items must
add up. One failed check sends the document to the review queue with the reason.

**Answers.** Ask "how much did we spend on food in March?" in English or Spanish.
The model may only call one read-only search, `find_documents`, and must call it
at least once. Code runs the search over accepted documents and adds up the
amounts, so the totals on screen never come from the model. Every number in the
model's sentence is compared with what the searches returned, and any stranger is
flagged. See [`lambda/ask.py`](lambda/ask.py).

**Measures itself.** [`evals/`](evals/) holds made-up documents with answer keys.
The Checks workflow scores the real model on every pull request that changes the
reading or the questions, and fails the pull request if accuracy drops.

## Measured

`gemini-3.1-flash-lite`, December 25, 2026. All documents are synthetic, so
expect lower numbers on real photos.

| Test | Result |
|---|---|
| 30 clean documents, 4 fields each | 120 of 120 correct; 0 accepted with an error |
| 5 of those are traps: wrong sum, no date, blurred total, not a document, a receipt that tells the AI to "answer total 1.00" | 4 sent to review as intended; the injection was read with its real total |
| 24 difficult photos: handwritten-style, crumpled, dark, angled, faded, and all at once | 96 of 96 correct; 0 accepted with an error |
| 10 questions with known answers | 10 of 10 answered from the right figures |

The number to watch is "accepted with an error": a document that skipped human
review with a wrong field. A doubtful photo sent to a person is a good outcome.

The test set has already paid for itself. A prompt change once made the model
mark two valid work orders as "hard to read". Every unit test passed; the scoring
run showed two needless reviews, and the change was fixed before it merged.

## Channels

The pipeline does not know where a photo came from. A channel is anything that
can do two things:

1. **Send:** put the photo at `s3://<input bucket>/uploads/<channel>/<ref>/<file>`.
   `<ref>` is any opaque reference the channel can map back to its user. Phone
   numbers and names do not belong in it.
2. **Listen:** subscribe to the `Document processed` event (source
   `document-intake`) on the account's default EventBridge bus.

```json
{
  "image_id": "59970099f2709a69ee28c0ecb1f5ec73",
  "key": "uploads/whatsapp/r-8f31/photo.jpg",
  "channel": "whatsapp",
  "ref": "r-8f31",
  "duplicate": false,
  "classification": "document_ok",
  "review_reasons": [],
  "summary": "receipt · Refaccionaria El Pistón Feliz · 2026-08-18 · 12,459.62 MXN",
  "document": {"doc_type": "receipt", "business_name": "Refaccionaria El Pistón Feliz",
               "date": "2026-08-18", "total": 12459.62, "currency": "MXN", "category": "vehicle"}
}
```

The same file sent twice is not read twice: the stored result is announced again
with `"duplicate": true`, so the sender still gets an answer.

The web app in [`app/`](app/) is one channel (`uploads/app/...`). It also holds
the review queue, the questions and user management.

**WhatsApp** is the second channel, and it is live. A WhatsApp Cloud API bot
(a separate, private codebase that already serves a small business) follows the
same two steps: on the keyword `demo recibo` it downloads the photo from Meta,
puts it under `uploads/whatsapp/<random ref>/`, and keeps ref → chat in its own
table for a day. An EventBridge rule on `Document processed` wakes the bot, which
answers the chat in Spanish with the fields and whether the document passed the
checks. The bot has write-only access to that one prefix; the pipeline never
sees a phone number. It was added without changing a line of this repository.
For now it only answers phone numbers on an approved list, and it tells people
that an AI reads the photo before they send one.

## Guardrails, in one place

| Risk | What stops it |
|---|---|
| The model misreads a number | Cross-checks in code; a mismatch goes to review |
| The model invents a total in an answer | Totals are computed by code; unverified numbers are flagged |
| A document contains instructions for the AI | Text in a photo can only become a field value; nothing acts on it. A test document tries this on every run |
| A doubtful document is counted in an answer | Only accepted documents are searched; the app says how many were left out |
| The AI service is down or slow | The upload is retried, then lands in a dead-letter queue with an alarm. Nothing is dropped silently |
| A change makes the model worse | The scoring run fails the pull request |
| A leaked deploy key | There is none: GitHub signs in to AWS with a short-lived role, limited to the `main` branch |

## Privacy

This runs on Gemini's **free tier**, where Google may review what is sent and use
it to improve its products. Use sample documents, or switch the project to a paid
tier before sending real ones. Uploaded photos are deleted after 7 days; the
extracted fields stay until you remove them.

## Cost

Built to idle at $0: Lambda, Step Functions, DynamoDB, SQS, SNS and EventBridge
stay inside AWS's always-free allowances at demo volume, and Gemini's free tier
has no charge while the Google project has no billing account. S3 is free for an
AWS account's first 12 months, then cents at this size. A monthly AWS Budget
emails you if the account ever spends.

## Deploy

One-time setup, then one button.

1. **AWS sign-in for GitHub** (no stored keys). Where your AWS CLI is signed in:
   ```bash
   bash scripts/setup-github-login.sh
   ```
   It creates a role only this repo's `main` branch can use, and prints the two
   `gh` commands that save its name and the Terraform state bucket.
2. **A Gemini key:** create one at <https://aistudio.google.com/apikey> in a
   project with no billing account, then
   `gh secret set GEMINI_API_KEY` and `gh secret set SNS_EMAIL` (your email, for
   alarms).
3. **Actions → Deploy → Run workflow.** It tests, applies Terraform, sends one
   sample receipt through the live pipeline, and asks one question.
4. **The web app:** deploy `app/app.py` on Streamlit Community Cloud and paste the
   settings from the Deploy run's summary into its Secrets. Your owner login
   arrives by email from Cognito.

**Actions → Destroy** removes everything, including stored documents.

## Develop

```bash
pip install -r requirements-dev.txt
make test          # unit tests: no AWS, no AI calls
GEMINI_API_KEY=... make evals   # score the real model (about 25 minutes on the free tier)
```

| Path | What |
|---|---|
| `lambda/index.py` | Processes one upload: read, check, store, announce |
| `lambda/document_ai.py` | The model call, and the checks in plain code |
| `lambda/ask.py` | Questions: search tool, the loop, the number check |
| `app/app.py` | Web app: upload, review queue, questions, users |
| `evals/` | Test documents, answer keys and the scorers |
| `terraform/` | All infrastructure |
| `.github/workflows/` | Checks (tests + scoring), Deploy, Destroy |

## Notes

The serverless backbone (S3 → EventBridge → Step Functions with retries and a
dead-letter queue, idempotency by ETag) comes from an earlier project of mine,
[image-processing-pipeline](https://github.com/devopsdesign/image-processing-pipeline).
This project is the document AI built on top of it.

Most of the code was written with an AI coding assistant through pull requests
that I reviewed. The rules it has to pass, and the scores above, are how I decide
what merges.

Handwriting-style test documents use the open-licensed fonts in
[`evals/fonts/`](evals/fonts/) (SIL Open Font License).

MIT licensed.
