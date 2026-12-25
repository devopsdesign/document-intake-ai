#!/usr/bin/env bash
# Send one photo through the deployed pipeline and check what comes out.
#
#   ./scripts/smoke-test.sh path/to/photo.jpg
#
# Uploads as channel "smoke", waits for the result, prints it, then removes the
# photo, the row and the result file so test documents never count in answers.
# Needs AWS credentials and `terraform init` done in terraform/.
set -euo pipefail

IMAGE="${1:?usage: smoke-test.sh path/to/photo.jpg}"
TF="terraform -chdir=terraform"
TIMEOUT="${TIMEOUT:-120}"
[ -f "$IMAGE" ] || { echo "photo not found: $IMAGE"; exit 1; }

INPUT_BUCKET=$($TF output -raw input_bucket)
OUTPUT_BUCKET=$($TF output -raw output_bucket)
TABLE=$($TF output -raw dynamodb_table)

# The ETag of a single-part upload is the MD5 of its bytes.
if command -v md5sum >/dev/null; then ID=$(md5sum "$IMAGE" | awk '{print $1}'); else ID=$(md5 -q "$IMAGE"); fi
KEY="uploads/smoke/$(date +%s)/$(basename "$IMAGE")"

echo "==> Uploading s3://$INPUT_BUCKET/$KEY"
aws s3api put-object --bucket "$INPUT_BUCKET" --key "$KEY" --body "$IMAGE" >/dev/null

echo "==> Waiting up to ${TIMEOUT}s for the result"
ROW=""
for _ in $(seq 1 "$((TIMEOUT / 3))"); do
  ROW=$(aws dynamodb query --table-name "$TABLE" \
    --key-condition-expression 'image_id = :id' \
    --expression-attribute-values "{\":id\":{\"S\":\"$ID\"}}" \
    --query 'Items[0]' --output json 2>/dev/null || true)
  [ -n "$ROW" ] && [ "$ROW" != "null" ] && break
  sleep 3
done
if [ -z "$ROW" ] || [ "$ROW" = "null" ]; then
  echo "FAIL - no result after ${TIMEOUT}s. See the Step Functions execution and the processor's logs."
  exit 1
fi

echo "$ROW" | python3 -c '
import json, sys
row = json.load(sys.stdin)
print("classification:", row["classification"]["S"])
print("summary:       ", row["summary"]["S"])
for reason in row.get("review_reasons", {}).get("L", []):
    print("review reason: ", reason["S"])
'

echo "==> Cleaning up the test document"
STAMP=$(echo "$ROW" | python3 -c 'import json,sys; print(json.load(sys.stdin)["timestamp"]["S"])')
aws dynamodb delete-item --table-name "$TABLE" \
  --key "{\"image_id\":{\"S\":\"$ID\"},\"timestamp\":{\"S\":\"$STAMP\"}}"
aws s3api delete-object --bucket "$OUTPUT_BUCKET" --key "results/$ID.json" >/dev/null
aws s3api delete-object --bucket "$INPUT_BUCKET" --key "$KEY" >/dev/null

CLASS=$(echo "$ROW" | python3 -c 'import json,sys; print(json.load(sys.stdin)["classification"]["S"])')
if [ "${EXPECT:-}" ] && [ "$CLASS" != "$EXPECT" ]; then
  echo "FAIL - expected $EXPECT, got $CLASS"
  exit 1
fi
echo "PASS - the pipeline read the document ($CLASS)"
