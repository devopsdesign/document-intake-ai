"""Document intake - process one uploaded photo.

Any channel (the web app, WhatsApp, anything that can write to S3) drops a photo
at  uploads/<channel>/<ref>/<file>  and learns the outcome from one event.

  1. Not a photo we read            -> skipped
  2. Same file seen before (ETag)   -> the stored result is reused, not re-read
  3. Gemini reads it, code checks it (document_ai.py)
  4. Row in DynamoDB + full JSON in the output bucket
  5. "Document processed" event on EventBridge, so the channel can answer its user

A failure of the AI service is raised: Step Functions retries, and the last
failure lands in the dead-letter queue, which has an alarm.
"""

import json
import logging
import os
from datetime import UTC, datetime
from decimal import Decimal
from urllib.parse import unquote_plus

import boto3
import document_ai
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

OUTPUT_BUCKET = os.environ["OUTPUT_BUCKET"]
DYNAMODB_TABLE = os.environ["DYNAMODB_TABLE"]
GEMINI_KEY_PARAMETER = os.environ["GEMINI_KEY_PARAMETER"]
GEMINI_MODEL = os.environ.get("GEMINI_MODEL") or document_ai.DEFAULT_MODEL
EVENT_BUS = os.environ.get("EVENT_BUS", "default")
EVENT_SOURCE = "document-intake"
EVENT_TYPE = "Document processed"
# What a channel needs to answer its user. Line items stay in the table.
EVENT_FIELDS = ("doc_type", "business_name", "date", "total", "currency", "category")

s3 = boto3.client("s3")
ssm = boto3.client("ssm")
events = boto3.client("events")
table = boto3.resource("dynamodb").Table(DYNAMODB_TABLE)


def handler(event, _context):
    return {"processed": [_process_record(r) for r in event.get("Records", [])]}


def _process_record(record):
    bucket = record["s3"]["bucket"]["name"]
    # S3 event keys are URL-encoded; decode once or accented file names fail.
    key = unquote_plus(record["s3"]["object"]["key"])
    image_id = record["s3"]["object"].get("eTag", "").strip('"')

    if not document_ai.mime_type(key):
        logger.warning("Unsupported file type: %s", key)
        return {"key": key, "status": "skipped", "reason": "unsupported_type"}
    if not image_id:
        image_id = s3.head_object(Bucket=bucket, Key=key)["ETag"].strip('"')

    stored = _stored(image_id)
    if stored:
        logger.info("Same file as an earlier upload (%s) - reusing its result", image_id)
        _announce(stored, key, duplicate=True)
        return {"key": key, "image_id": image_id, "status": "skipped", "reason": "duplicate"}

    doc, reasons = _read(bucket, key)
    channel, ref = _origin(key)
    item = {
        "image_id": image_id,
        "timestamp": datetime.now(UTC).isoformat(),
        "image_key": key,
        "channel": channel,
        "uploaded_by": ref,
        "classification": "needs_review" if reasons else "document_ok",
        "review_status": "pending" if reasons else "not_needed",
        "review_reasons": reasons,
        "summary": document_ai.summarize(doc) if doc else "not read automatically",
        "document": doc,
        "model": GEMINI_MODEL if doc else None,
    }
    # Result file first: once the row exists, a retry is treated as a duplicate.
    s3.put_object(
        Bucket=OUTPUT_BUCKET,
        Key=f"results/{image_id}.json",
        Body=json.dumps(item, default=_json_number),
        ContentType="application/json",
    )
    table.put_item(Item=item)
    _announce(item, key, duplicate=False)
    logger.info("%s: %s", item["classification"], key)
    return {
        "key": key,
        "image_id": image_id,
        "status": "processed",
        "classification": item["classification"],
        "summary": item["summary"],
    }


def _origin(key):
    """uploads/<channel>/<ref>/<file> -> (channel, ref). Anything else -> ("direct", "unknown")."""
    parts = key.split("/")
    return (parts[1], parts[2]) if len(parts) >= 4 and parts[0] == "uploads" else ("direct", "unknown")


def _read(bucket, key):
    """(fields or None, reasons a person should look). ServiceError is left to propagate."""
    image = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    if len(image) > document_ai.MAX_IMAGE_BYTES:
        return None, ["photo is larger than 5 MB"]
    key_value = ssm.get_parameter(Name=GEMINI_KEY_PARAMETER, WithDecryption=True)["Parameter"]["Value"]
    try:
        doc = document_ai.extract(image, document_ai.mime_type(key), key_value, GEMINI_MODEL)
    except document_ai.UnreadableError as exc:
        return None, [str(exc)]
    return doc, document_ai.validate(doc)


def _stored(image_id):
    try:
        found = table.query(KeyConditionExpression=Key("image_id").eq(image_id), Limit=1)
        return found["Items"][0] if found.get("Items") else None
    except ClientError:
        logger.warning("Could not check for an earlier upload of %s - reading it", image_id, exc_info=True)
        return None


def _announce(item, key, duplicate):
    """Tell whoever sent the file. Best effort: the result is already stored."""
    channel, ref = _origin(key)
    doc = item.get("document") or {}
    detail = {
        "image_id": item["image_id"],
        "key": key,
        "channel": channel,
        "ref": ref,
        "duplicate": duplicate,
        "classification": item["classification"],
        "review_reasons": item.get("review_reasons") or [],
        "summary": item["summary"],
        "document": {field: doc.get(field) for field in EVENT_FIELDS} if doc else None,
    }
    try:
        events.put_events(
            Entries=[
                {
                    "Source": EVENT_SOURCE,
                    "DetailType": EVENT_TYPE,
                    "Detail": json.dumps(detail, default=_json_number),
                    "EventBusName": EVENT_BUS,
                }
            ]
        )
    except ClientError:
        logger.error("Could not send the event for %s", key, exc_info=True)


def _json_number(value):
    return float(value) if isinstance(value, Decimal) else str(value)
