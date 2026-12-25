#!/usr/bin/env bash
# One-time setup: lets this repo's Deploy and Destroy workflows sign in to AWS
# without a stored access key (GitHub OIDC). Run it where the AWS CLI is signed
# in as you (AWS CloudShell works):
#
#   bash scripts/setup-github-login.sh [terraform-state-bucket]
#
# Creates one role, github-deploy-document-intake, usable only by workflows
# running on the main branch of this repository. Safe to run again: it updates
# the role. IAM roles and OIDC providers are free.
set -euo pipefail

REPO="${REPO:-devopsdesign/document-intake-ai}"
ROLE="github-deploy-document-intake" # not document-intake-*, so it cannot edit itself
APP="document-intake"
ISSUER="token.actions.githubusercontent.com"

ACCOUNT=$(aws sts get-caller-identity --query Account --output text)

# GitHub puts numeric ids in the token for owners and repos that were ever
# renamed, so the role must accept both spellings.
if [ -z "${OWNER_ID:-}" ] || [ -z "${REPO_ID:-}" ]; then
  IDS=$(curl -fsS "https://api.github.com/repos/${REPO}" |
    python3 -c 'import json,sys; r=json.load(sys.stdin); print(r["owner"]["id"], r["id"])') || {
    echo "Could not look up ${REPO} on GitHub. If it is private, run again with:"
    echo "  OWNER_ID=... REPO_ID=... bash scripts/setup-github-login.sh"
    echo "  (gh api repos/${REPO} --jq '.owner.id, .id')"
    exit 1
  }
  OWNER_ID=${IDS% *}
  REPO_ID=${IDS#* }
fi

STATE_BUCKET="${1:-}"
if [ -z "$STATE_BUCKET" ]; then
  FOUND=$(aws s3api list-buckets --query "Buckets[?contains(Name,'tfstate')].Name" --output text)
  if [ -z "$FOUND" ] || [ "$FOUND" = "None" ] || [ "$(wc -w <<<"$FOUND")" -ne 1 ]; then
    echo "Could not tell which bucket holds Terraform state. Your buckets:"
    aws s3api list-buckets --query 'Buckets[].[Name]' --output text | sed 's/^/  /'
    echo "Run again with its name (any new name works; Deploy creates it):"
    echo "  bash scripts/setup-github-login.sh BUCKET-NAME"
    exit 1
  fi
  STATE_BUCKET="$FOUND"
fi

PROVIDER="arn:aws:iam::${ACCOUNT}:oidc-provider/${ISSUER}"
if aws iam get-open-id-connect-provider --open-id-connect-provider-arn "$PROVIDER" >/dev/null 2>&1; then
  echo "GitHub is already registered in this account"
else
  aws iam create-open-id-connect-provider --url "https://${ISSUER}" --client-id-list sts.amazonaws.com \
    --thumbprint-list 6938fd4d98bab03faadb97b34396831e3780aea1 >/dev/null
  echo "Registered GitHub in this account"
fi

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

cat >"$work/trust.json" <<JSON
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Principal": {"Federated": "${PROVIDER}"},
    "Action": "sts:AssumeRoleWithWebIdentity",
    "Condition": {"StringEquals": {
      "${ISSUER}:aud": "sts.amazonaws.com",
      "${ISSUER}:sub": [
        "repo:${REPO}:ref:refs/heads/main",
        "repo:${REPO%/*}@${OWNER_ID}/${REPO#*/}@${REPO_ID}:ref:refs/heads/main"
      ]
    }}
  }]
}
JSON

# Limited to this project's names wherever AWS allows it. "SharedServices" holds
# the service (Cognito) and the calls that cannot be limited by name.
cat >"$work/policy.json" <<JSON
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "ProjectResources",
      "Effect": "Allow",
      "Action": ["budgets:*", "cloudwatch:*", "dynamodb:*", "events:*", "lambda:*", "logs:*",
                 "sns:*", "sqs:*", "ssm:*", "states:*"],
      "Resource": [
        "arn:aws:budgets::${ACCOUNT}:budget/${APP}-*",
        "arn:aws:cloudwatch:*:${ACCOUNT}:alarm:${APP}-*",
        "arn:aws:cloudwatch::${ACCOUNT}:dashboard/${APP}-*",
        "arn:aws:dynamodb:*:${ACCOUNT}:table/${APP}-*",
        "arn:aws:events:*:${ACCOUNT}:rule/${APP}-*",
        "arn:aws:lambda:*:${ACCOUNT}:function:${APP}-*",
        "arn:aws:logs:*:${ACCOUNT}:log-group:/aws/lambda/${APP}-*",
        "arn:aws:logs:*:${ACCOUNT}:log-group:/aws/states/${APP}-*",
        "arn:aws:sns:*:${ACCOUNT}:${APP}-*",
        "arn:aws:sqs:*:${ACCOUNT}:${APP}-*",
        "arn:aws:ssm:*:${ACCOUNT}:parameter/${APP}/*",
        "arn:aws:states:*:${ACCOUNT}:stateMachine:${APP}-*"
      ]
    },
    {
      "Sid": "ProjectBuckets",
      "Effect": "Allow",
      "Action": "s3:*",
      "Resource": ["arn:aws:s3:::${APP}-*", "arn:aws:s3:::${STATE_BUCKET}", "arn:aws:s3:::${STATE_BUCKET}/*"]
    },
    {
      "Sid": "ProjectRolesAndAppUser",
      "Effect": "Allow",
      "Action": "iam:*",
      "Resource": ["arn:aws:iam::${ACCOUNT}:role/${APP}-*", "arn:aws:iam::${ACCOUNT}:user/${APP}-*"]
    },
    {
      "Sid": "SharedServices",
      "Effect": "Allow",
      "Action": [
        "cognito-idp:*",
        "cloudwatch:DescribeAlarms", "cloudwatch:ListDashboards", "cloudwatch:ListTagsForResource",
        "logs:DescribeLogGroups", "logs:DescribeResourcePolicies", "logs:PutResourcePolicy",
        "logs:CreateLogDelivery", "logs:GetLogDelivery", "logs:UpdateLogDelivery",
        "logs:DeleteLogDelivery", "logs:ListLogDeliveries",
        "sns:GetSubscriptionAttributes", "sns:Unsubscribe", "states:ValidateStateMachineDefinition"
      ],
      "Resource": "*"
    }
  ]
}
JSON

if aws iam get-role --role-name "$ROLE" >/dev/null 2>&1; then
  aws iam update-assume-role-policy --role-name "$ROLE" --policy-document "file://$work/trust.json"
  echo "Updated role $ROLE"
else
  aws iam create-role --role-name "$ROLE" --assume-role-policy-document "file://$work/trust.json" \
    --description "GitHub Actions deploys for ${REPO}" >/dev/null
  echo "Created role $ROLE"
fi
aws iam put-role-policy --role-name "$ROLE" --policy-name deploy --policy-document "file://$work/policy.json"

echo
echo "Done. Save these two in the repository (Settings > Secrets and variables > Actions):"
echo
echo "  gh variable set AWS_DEPLOY_ROLE_ARN -R ${REPO} --body arn:aws:iam::${ACCOUNT}:role/${ROLE}"
echo "  gh secret set TF_STATE_BUCKET -R ${REPO} --body ${STATE_BUCKET}"
