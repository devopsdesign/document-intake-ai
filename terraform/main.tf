terraform {
  required_version = ">= 1.5"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.4"
    }
  }
}

provider "aws" {
  region = var.aws_region
}

data "aws_caller_identity" "current" {}

locals {
  name        = var.project_name
  account_id  = data.aws_caller_identity.current.account_id
  lambda_name = "${var.project_name}-processor"
  owner_email = var.owner_email != "" ? var.owner_email : var.sns_email

  gemini_key_parameter = "/${var.project_name}/gemini-api-key"

  tags = merge({
    Project   = "Document Intake"
    ManagedBy = "Terraform"
  }, var.tags)
}

# ---------------------------------------------------------------------------
# S3 buckets
# ---------------------------------------------------------------------------

resource "aws_s3_bucket" "input" {
  bucket = "${local.name}-input-${local.account_id}"
  tags   = local.tags
}

resource "aws_s3_bucket" "output" {
  bucket = "${local.name}-output-${local.account_id}"
  tags   = local.tags
}

resource "aws_s3_bucket_public_access_block" "input" {
  bucket                  = aws_s3_bucket.input.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_public_access_block" "output" {
  bucket                  = aws_s3_bucket.output.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "input" {
  bucket = aws_s3_bucket.input.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "output" {
  bucket = aws_s3_bucket.output.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# Deny any request over plain HTTP - the buckets hold document photos and results.
data "aws_iam_policy_document" "require_tls" {
  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = ["${aws_s3_bucket.input.arn}", "${aws_s3_bucket.input.arn}/*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "input" {
  bucket = aws_s3_bucket.input.id
  policy = data.aws_iam_policy_document.require_tls.json
}

data "aws_iam_policy_document" "require_tls_output" {
  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = ["${aws_s3_bucket.output.arn}", "${aws_s3_bucket.output.arn}/*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "output" {
  bucket = aws_s3_bucket.output.id
  policy = data.aws_iam_policy_document.require_tls_output.json
}

resource "aws_s3_bucket_lifecycle_configuration" "input" {
  bucket = aws_s3_bucket.input.id

  rule {
    id     = "purge-uploads"
    status = "Enabled"

    filter {
      prefix = "uploads/"
    }

    expiration {
      days = var.input_retention_days
    }
  }
}

# ---------------------------------------------------------------------------
# Lambda packages - plain Python files, no dependencies to install.
# ---------------------------------------------------------------------------

data "archive_file" "lambda" {
  type        = "zip"
  output_path = "${path.module}/dist/processor.zip"

  source {
    filename = "index.py"
    content  = file("${path.module}/../lambda/index.py")
  }
  source {
    filename = "document_ai.py"
    content  = file("${path.module}/../lambda/document_ai.py")
  }
}

data "archive_file" "ask" {
  type        = "zip"
  output_path = "${path.module}/dist/ask.zip"

  source {
    filename = "ask.py"
    content  = file("${path.module}/../lambda/ask.py")
  }
  source {
    filename = "document_ai.py"
    content  = file("${path.module}/../lambda/document_ai.py")
  }
}

# ---------------------------------------------------------------------------
# IAM (least privilege)
# ---------------------------------------------------------------------------

data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "lambda" {
  name               = "${local.name}-lambda-role"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
  tags               = local.tags
}

data "aws_iam_policy_document" "lambda" {
  statement {
    sid       = "ReadUploads"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.input.arn}/uploads/*"]
  }

  statement {
    sid       = "WriteResults"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.output.arn}/results/*"]
  }

  statement {
    sid       = "StoreAndFindEarlierUploads"
    actions   = ["dynamodb:PutItem", "dynamodb:Query"]
    resources = [aws_dynamodb_table.results.arn]
  }

  # The key itself is written by the deploy workflow, not by Terraform, so it
  # never lands in the state file.
  statement {
    sid       = "ReadGeminiKey"
    actions   = ["ssm:GetParameter"]
    resources = ["arn:aws:ssm:${var.aws_region}:${local.account_id}:parameter${local.gemini_key_parameter}"]
  }

  # Tells the channel that sent the photo (the app, WhatsApp) what came out.
  statement {
    sid       = "AnnounceResult"
    actions   = ["events:PutEvents"]
    resources = ["arn:aws:events:${var.aws_region}:${local.account_id}:event-bus/default"]
  }

  statement {
    sid = "XRayTracing"
    actions = [
      "xray:PutTraceSegments",
      "xray:PutTelemetryRecords",
    ]
    resources = ["*"]
  }

  statement {
    sid = "ScopedLogging"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents",
    ]
    resources = ["${aws_cloudwatch_log_group.lambda.arn}:*"]
  }
}

resource "aws_iam_role_policy" "lambda" {
  name   = "${local.name}-lambda-policy"
  role   = aws_iam_role.lambda.id
  policy = data.aws_iam_policy_document.lambda.json
}

# ---------------------------------------------------------------------------
# Lambda function
# ---------------------------------------------------------------------------

resource "aws_cloudwatch_log_group" "lambda" {
  name              = "/aws/lambda/${local.lambda_name}"
  retention_in_days = var.log_retention_days
  tags              = local.tags
}

resource "aws_lambda_function" "processor" {
  function_name    = local.lambda_name
  role             = aws_iam_role.lambda.arn
  handler          = "index.handler"
  runtime          = "python3.11"
  architectures    = ["x86_64"]
  memory_size      = 256
  timeout          = 60
  filename         = data.archive_file.lambda.output_path
  source_code_hash = data.archive_file.lambda.output_base64sha256

  tracing_config {
    mode = "Active"
  }

  # No dead_letter_config: retry and the dead-letter queue belong to the Step
  # Functions state machine below, which invokes this function synchronously.

  environment {
    variables = {
      OUTPUT_BUCKET        = aws_s3_bucket.output.id
      DYNAMODB_TABLE       = aws_dynamodb_table.results.name
      GEMINI_MODEL         = var.gemini_model
      GEMINI_KEY_PARAMETER = local.gemini_key_parameter
    }
  }

  tags = local.tags

  depends_on = [
    aws_iam_role_policy.lambda,
    aws_cloudwatch_log_group.lambda,
  ]
}

# ---------------------------------------------------------------------------
# Event trigger: S3 -> EventBridge -> Step Functions -> Lambda.
#
# Decouples the trigger from the processor (events are archivable/replayable
# on the bus) and moves retry/DLQ from Lambda's built-in async config to an
# explicit, visualisable state machine. The Lambda itself is unchanged - it
# still receives the same {"Records": [...]} shape it always has, built by
# the Pass state below.
# ---------------------------------------------------------------------------
resource "aws_s3_bucket_notification" "input" {
  bucket      = aws_s3_bucket.input.id
  eventbridge = true
}

resource "aws_cloudwatch_event_rule" "photo_uploaded" {
  name        = "${local.name}-photo-uploaded"
  description = "New photo under uploads/ in the input bucket"

  event_pattern = jsonencode({
    source      = ["aws.s3"]
    detail-type = ["Object Created"]
    detail = {
      bucket = { name = [aws_s3_bucket.input.id] }
      object = { key = [{ prefix = "uploads/" }] }
    }
  })

  tags = local.tags
}

data "aws_iam_policy_document" "eventbridge_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "eventbridge" {
  name               = "${local.name}-eventbridge-role"
  assume_role_policy = data.aws_iam_policy_document.eventbridge_assume.json
  tags               = local.tags
}

resource "aws_iam_role_policy" "eventbridge_start_execution" {
  name = "${local.name}-eventbridge-start-execution"
  role = aws_iam_role.eventbridge.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "states:StartExecution"
      Resource = aws_sfn_state_machine.processor.arn
    }]
  })
}

resource "aws_cloudwatch_event_target" "processor" {
  rule     = aws_cloudwatch_event_rule.photo_uploaded.name
  arn      = aws_sfn_state_machine.processor.arn
  role_arn = aws_iam_role.eventbridge.arn
}

# ---------------------------------------------------------------------------
# Step Functions - one Task invoking the existing Lambda, with Retry (mirrors
# the previous 2-attempt async policy) and a Catch that forwards to the same
# SQS DLQ on final failure.
# ---------------------------------------------------------------------------

data "aws_iam_policy_document" "sfn_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["states.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "sfn" {
  name               = "${local.name}-sfn-role"
  assume_role_policy = data.aws_iam_policy_document.sfn_assume.json
  tags               = local.tags
}

data "aws_iam_policy_document" "sfn" {
  statement {
    sid       = "InvokeProcessor"
    actions   = ["lambda:InvokeFunction"]
    resources = [aws_lambda_function.processor.arn]
  }

  statement {
    sid       = "SendToDeadLetterQueue"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.dlq.arn]
  }

  statement {
    sid = "ExecutionLogging"
    actions = [
      "logs:CreateLogDelivery",
      "logs:GetLogDelivery",
      "logs:UpdateLogDelivery",
      "logs:DeleteLogDelivery",
      "logs:ListLogDeliveries",
      "logs:PutResourcePolicy",
      "logs:DescribeResourcePolicies",
      "logs:DescribeLogGroups",
    ]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "sfn" {
  name   = "${local.name}-sfn-policy"
  role   = aws_iam_role.sfn.id
  policy = data.aws_iam_policy_document.sfn.json
}

resource "aws_cloudwatch_log_group" "sfn" {
  name              = "/aws/states/${local.name}-processor"
  retention_in_days = var.log_retention_days
  tags              = local.tags
}

resource "aws_sfn_state_machine" "processor" {
  name     = "${local.name}-processor"
  role_arn = aws_iam_role.sfn.arn
  type     = "STANDARD"

  logging_configuration {
    log_destination        = "${aws_cloudwatch_log_group.sfn.arn}:*"
    include_execution_data = true
    level                  = "ERROR"
  }

  definition = jsonencode({
    Comment = "Document intake - process one S3 upload, retry, DLQ on final failure"
    StartAt = "BuildS3Event"
    States = {
      BuildS3Event = {
        Type = "Pass"
        Parameters = {
          Records = [{
            s3 = {
              bucket = { "name.$" = "$.detail.bucket.name" }
              object = {
                "key.$"  = "$.detail.object.key"
                "eTag.$" = "$.detail.object.etag"
              }
            }
          }]
        }
        Next = "ReadDocument"
      }
      ReadDocument = {
        Type     = "Task"
        Resource = "arn:aws:states:::lambda:invoke"
        Parameters = {
          FunctionName = aws_lambda_function.processor.arn
          "Payload.$"  = "$"
        }
        ResultSelector = { "result.$" = "$.Payload" }
        TimeoutSeconds = 90
        Retry = [{
          ErrorEquals     = ["States.ALL"]
          IntervalSeconds = 60
          MaxAttempts     = 2
          BackoffRate     = 2.0
        }]
        Catch = [{
          ErrorEquals = ["States.ALL"]
          ResultPath  = "$.error"
          Next        = "SendToDLQ"
        }]
        End = true
      }
      SendToDLQ = {
        Type     = "Task"
        Resource = "arn:aws:states:::sqs:sendMessage"
        Parameters = {
          QueueUrl        = aws_sqs_queue.dlq.id
          "MessageBody.$" = "$"
        }
        End = true
      }
    }
  })

  tags = local.tags
}

# ---------------------------------------------------------------------------
# SQS dead-letter queue + backlog alarm
# ---------------------------------------------------------------------------

resource "aws_sqs_queue" "dlq" {
  name                      = "${local.name}-dlq"
  message_retention_seconds = 1209600 # 14 days
  tags                      = local.tags
}

resource "aws_sqs_queue_policy" "dlq" {
  queue_url = aws_sqs_queue.dlq.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sqs:SendMessage"
      Resource  = aws_sqs_queue.dlq.arn
      Condition = {
        ArnEquals = { "aws:SourceArn" = aws_lambda_function.processor.arn }
      }
    }]
  })
}

resource "aws_cloudwatch_metric_alarm" "dlq_backlog" {
  alarm_name          = "${local.name}-dlq-backlog"
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = aws_sqs_queue.dlq.name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = var.dlq_alarm_threshold
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_description   = "Async Lambda invocations are failing and landing in the DLQ."
  alarm_actions       = [aws_sns_topic.notifications.arn]
  ok_actions          = [aws_sns_topic.notifications.arn]
  tags                = local.tags
}

# ---------------------------------------------------------------------------
# DynamoDB
# ---------------------------------------------------------------------------

resource "aws_dynamodb_table" "results" {
  name         = "${local.name}-results"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "image_id"
  range_key    = "timestamp"

  attribute {
    name = "image_id"
    type = "S"
  }

  attribute {
    name = "timestamp"
    type = "S"
  }

  attribute {
    name = "status"
    type = "S"
  }

  global_secondary_index {
    name            = "StatusIndex"
    hash_key        = "status"
    range_key       = "timestamp"
    projection_type = "ALL"
  }

  # Continuous backups, to recover from an accidental delete or overwrite.
  # Cost scales with table size: pennies at this size.
  point_in_time_recovery {
    enabled = true
  }

  tags = local.tags
}

# ---------------------------------------------------------------------------
# SNS
# ---------------------------------------------------------------------------

resource "aws_sns_topic" "notifications" {
  name = "${local.name}-notifications"
  tags = local.tags
}

resource "aws_sns_topic_subscription" "email" {
  topic_arn = aws_sns_topic.notifications.arn
  protocol  = "email"
  endpoint  = var.sns_email
}

# ---------------------------------------------------------------------------
# CloudWatch dashboard
# ---------------------------------------------------------------------------

resource "aws_cloudwatch_dashboard" "main" {
  dashboard_name = "${local.name}-dashboard"

  dashboard_body = jsonencode({
    widgets = [
      {
        type   = "metric"
        x      = 0
        y      = 0
        width  = 12
        height = 6
        properties = {
          title   = "Lambda invocations / errors / throttles"
          region  = var.aws_region
          view    = "timeSeries"
          stacked = false
          period  = 300
          metrics = [
            ["AWS/Lambda", "Invocations", "FunctionName", local.lambda_name, { stat = "Sum" }],
            ["AWS/Lambda", "Errors", "FunctionName", local.lambda_name, { stat = "Sum" }],
            ["AWS/Lambda", "Throttles", "FunctionName", local.lambda_name, { stat = "Sum" }],
          ]
        }
      },
      {
        type   = "metric"
        x      = 12
        y      = 0
        width  = 12
        height = 6
        properties = {
          title  = "Lambda duration (ms)"
          region = var.aws_region
          view   = "timeSeries"
          period = 300
          metrics = [
            ["AWS/Lambda", "Duration", "FunctionName", local.lambda_name, { stat = "Average", label = "avg" }],
            ["AWS/Lambda", "Duration", "FunctionName", local.lambda_name, { stat = "p99", label = "p99" }],
          ]
        }
      },
      {
        type   = "metric"
        x      = 0
        y      = 6
        width  = 12
        height = 6
        properties = {
          title  = "DynamoDB consumed capacity units"
          region = var.aws_region
          view   = "timeSeries"
          period = 300
          metrics = [
            ["AWS/DynamoDB", "ConsumedReadCapacityUnits", "TableName", aws_dynamodb_table.results.name, { stat = "Sum" }],
            ["AWS/DynamoDB", "ConsumedWriteCapacityUnits", "TableName", aws_dynamodb_table.results.name, { stat = "Sum" }],
          ]
        }
      },
      {
        type   = "metric"
        x      = 12
        y      = 6
        width  = 12
        height = 6
        properties = {
          title  = "DLQ backlog (final-failure messages)"
          region = var.aws_region
          view   = "timeSeries"
          period = 300
          metrics = [
            ["AWS/SQS", "ApproximateNumberOfMessagesVisible", "QueueName", aws_sqs_queue.dlq.name, { stat = "Maximum" }],
          ]
        }
      },
      {
        type   = "metric"
        x      = 0
        y      = 12
        width  = 12
        height = 6
        properties = {
          title  = "Step Functions executions"
          region = var.aws_region
          view   = "timeSeries"
          period = 300
          metrics = [
            ["AWS/States", "ExecutionsSucceeded", "StateMachineArn", aws_sfn_state_machine.processor.arn, { stat = "Sum" }],
            ["AWS/States", "ExecutionsFailed", "StateMachineArn", aws_sfn_state_machine.processor.arn, { stat = "Sum" }],
          ]
        }
      },
    ]
  })
}

# ---------------------------------------------------------------------------
# Cost guardrail - account-wide monthly budget with email alerts. Catches any
# spend in the account (S3 storage growth, anything else), not just this
# project's resources.
# ---------------------------------------------------------------------------

resource "aws_budgets_budget" "monthly_cost" {
  name         = "${local.name}-monthly-budget"
  budget_type  = "COST"
  limit_amount = tostring(var.monthly_budget_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 80
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.sns_email]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = [var.sns_email]
  }
}

# ---------------------------------------------------------------------------
# Ask - answers questions about the stored documents (lambda/ask.py). The
# Streamlit app invokes it directly; it has no public endpoint.
# ---------------------------------------------------------------------------

resource "aws_cloudwatch_log_group" "ask" {
  name              = "/aws/lambda/${local.name}-ask"
  retention_in_days = var.log_retention_days
  tags              = local.tags
}

resource "aws_iam_role" "ask" {
  name               = "${local.name}-ask-role"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
  tags               = local.tags
}

data "aws_iam_policy_document" "ask" {
  statement {
    sid       = "ReadDocuments"
    actions   = ["dynamodb:Scan"]
    resources = [aws_dynamodb_table.results.arn]
  }

  statement {
    sid       = "ReadGeminiKey"
    actions   = ["ssm:GetParameter"]
    resources = ["arn:aws:ssm:${var.aws_region}:${local.account_id}:parameter${local.gemini_key_parameter}"]
  }

  statement {
    sid = "XRayTracing"
    actions = [
      "xray:PutTraceSegments",
      "xray:PutTelemetryRecords",
    ]
    resources = ["*"]
  }

  statement {
    sid = "ScopedLogging"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents",
    ]
    resources = ["${aws_cloudwatch_log_group.ask.arn}:*"]
  }
}

resource "aws_iam_role_policy" "ask" {
  name   = "${local.name}-ask-policy"
  role   = aws_iam_role.ask.id
  policy = data.aws_iam_policy_document.ask.json
}

resource "aws_lambda_function" "ask" {
  function_name    = "${local.name}-ask"
  role             = aws_iam_role.ask.arn
  handler          = "ask.handler"
  runtime          = "python3.11"
  architectures    = ["x86_64"]
  memory_size      = 256
  timeout          = 60
  filename         = data.archive_file.ask.output_path
  source_code_hash = data.archive_file.ask.output_base64sha256

  tracing_config {
    mode = "Active"
  }

  environment {
    variables = {
      DYNAMODB_TABLE       = aws_dynamodb_table.results.name
      GEMINI_MODEL         = var.gemini_model
      GEMINI_KEY_PARAMETER = local.gemini_key_parameter
    }
  }

  tags = local.tags

  depends_on = [
    aws_iam_role_policy.ask,
    aws_cloudwatch_log_group.ask,
  ]
}

# ---------------------------------------------------------------------------
# Cognito - authentication + role groups for the triage app.
#
# admin_create_user_config.allow_admin_create_user_only = true: no public
# self-signup. The Owner (bootstrapped below) creates every other account
# in-app via AdminCreateUser - appropriate for a fixed ~10-person community.
# ---------------------------------------------------------------------------

resource "aws_cognito_user_pool" "app" {
  name = "${local.name}-users"

  password_policy {
    minimum_length    = 8
    require_lowercase = true
    require_numbers   = true
    require_symbols   = false
    require_uppercase = true
  }

  auto_verified_attributes = ["email"]

  admin_create_user_config {
    allow_admin_create_user_only = true
  }

  account_recovery_setting {
    recovery_mechanism {
      name     = "verified_email"
      priority = 1
    }
  }

  tags = local.tags
}

resource "aws_cognito_user_pool_client" "app" {
  name         = "${local.name}-app-client"
  user_pool_id = aws_cognito_user_pool.app.id

  explicit_auth_flows = [
    "ALLOW_USER_PASSWORD_AUTH",
    "ALLOW_ADMIN_USER_PASSWORD_AUTH",
    "ALLOW_REFRESH_TOKEN_AUTH",
  ]

  generate_secret = false # public client - called directly from the Streamlit backend

  access_token_validity  = 4
  id_token_validity      = 4
  refresh_token_validity = 30
  token_validity_units {
    access_token  = "hours"
    id_token      = "hours"
    refresh_token = "days"
  }
}

resource "aws_cognito_user_group" "owner" {
  name         = "owner"
  user_pool_id = aws_cognito_user_pool.app.id
  description  = "Everything a reviewer can do, plus user management"
  precedence   = 10
}

resource "aws_cognito_user_group" "reviewer" {
  name         = "reviewer"
  user_pool_id = aws_cognito_user_pool.app.id
  description  = "Review queue, questions, upload on behalf of others"
  precedence   = 20
}

resource "aws_cognito_user_group" "member" {
  name         = "member"
  user_pool_id = aws_cognito_user_pool.app.id
  description  = "Own uploads and own results only"
  precedence   = 30
}

# Bootstrap account so there is always at least one Owner able to log in and
# provision everyone else. Cognito emails the temporary password.
resource "aws_cognito_user" "owner_bootstrap" {
  user_pool_id = aws_cognito_user_pool.app.id
  username     = local.owner_email

  attributes = {
    email          = local.owner_email
    email_verified = true
  }

  desired_delivery_mediums = ["EMAIL"]
}

resource "aws_cognito_user_in_group" "owner_bootstrap" {
  user_pool_id = aws_cognito_user_pool.app.id
  username     = aws_cognito_user.owner_bootstrap.username
  group_name   = aws_cognito_user_group.owner.name
}

# ---------------------------------------------------------------------------
# App IAM user - the credentials the Streamlit backend runs as. Declared here
# so its access is reviewable and reproducible.
# ---------------------------------------------------------------------------

resource "aws_iam_user" "app" {
  name = "${local.name}-app"
  tags = local.tags
}

resource "aws_iam_access_key" "app" {
  user = aws_iam_user.app.name
}

data "aws_iam_policy_document" "app" {
  statement {
    sid       = "UploadFromTheApp"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.input.arn}/uploads/app/*"]
  }

  # Reviewers need to see the photo they are checking, whatever channel sent it.
  statement {
    sid       = "ShowPhotosInReviewQueue"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.input.arn}/uploads/*"]
  }

  statement {
    sid       = "ReadAndReviewResults"
    actions   = ["dynamodb:Query", "dynamodb:Scan", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.results.arn]
  }

  statement {
    sid       = "AskAboutDocuments"
    actions   = ["lambda:InvokeFunction"]
    resources = [aws_lambda_function.ask.arn]
  }

  # Admin-prefixed Cognito actions need IAM credentials; the plain sign-in
  # calls (InitiateAuth, RespondToAuthChallenge) do not - see app/app.py.
  statement {
    sid = "ManageUsers"
    actions = [
      "cognito-idp:AdminCreateUser",
      "cognito-idp:AdminAddUserToGroup",
      "cognito-idp:AdminRemoveUserFromGroup",
      "cognito-idp:AdminGetUser",
      "cognito-idp:AdminSetUserPassword",
      "cognito-idp:AdminDeleteUser",
      "cognito-idp:AdminListGroupsForUser",
      "cognito-idp:ListUsers",
      "cognito-idp:ListUsersInGroup",
    ]
    resources = [aws_cognito_user_pool.app.arn]
  }
}

resource "aws_iam_user_policy" "app" {
  name   = "${local.name}-app-policy"
  user   = aws_iam_user.app.name
  policy = data.aws_iam_policy_document.app.json
}
