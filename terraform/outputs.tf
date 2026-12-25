output "input_bucket" {
  description = "Photos go to s3://<this>/uploads/<channel>/<ref>/<file>."
  value       = aws_s3_bucket.input.id
}

output "output_bucket" {
  description = "Full result JSON is written to s3://<this>/results/<image_id>.json."
  value       = aws_s3_bucket.output.id
}

output "dynamodb_table" {
  description = "DynamoDB table holding the result of each document."
  value       = aws_dynamodb_table.results.name
}

output "sns_topic_arn" {
  description = "SNS topic for the failure alarm and deploy notices."
  value       = aws_sns_topic.notifications.arn
}

output "sns_confirmation_reminder" {
  description = "Email notifications only arrive AFTER you confirm the subscription."
  value       = "Check ${var.sns_email} for 'AWS Notification - Subscription Confirmation' and click the link. Verify with: aws sns list-subscriptions-by-topic --topic-arn ${aws_sns_topic.notifications.arn} --query 'Subscriptions[].SubscriptionArn'"
}

output "dlq_url" {
  description = "Dead-letter queue: uploads that still failed after the retries."
  value       = aws_sqs_queue.dlq.id
}

output "lambda_function_name" {
  description = "Lambda that reads each document."
  value       = aws_lambda_function.processor.function_name
}

output "dashboard_url" {
  description = "Direct link to the CloudWatch dashboard."
  value       = "https://${var.aws_region}.console.aws.amazon.com/cloudwatch/home?region=${var.aws_region}#dashboards/dashboard/${aws_cloudwatch_dashboard.main.dashboard_name}"
}

output "xray_traces_url" {
  description = "Direct link to the X-Ray trace list (CloudWatch console)."
  value       = "https://${var.aws_region}.console.aws.amazon.com/cloudwatch/home?region=${var.aws_region}#xray:traces/query"
}

output "xray_service_map_url" {
  description = "Direct link to the X-Ray service map."
  value       = "https://${var.aws_region}.console.aws.amazon.com/cloudwatch/home?region=${var.aws_region}#xray:service-map/map"
}

output "budget_name" {
  description = "AWS Budgets monthly cost alert (80% actual / 100% forecasted -> email)."
  value       = aws_budgets_budget.monthly_cost.name
}

output "state_machine_arn" {
  description = "Step Functions state machine that orchestrates each upload (visual execution graph in the console)."
  value       = aws_sfn_state_machine.processor.arn
}

output "state_machine_console_url" {
  description = "Direct link to the state machine's execution list."
  value       = "https://${var.aws_region}.console.aws.amazon.com/states/home?region=${var.aws_region}#/statemachines/view/${aws_sfn_state_machine.processor.arn}"
}

output "cognito_user_pool_id" {
  description = "Cognito User Pool ID - put in the app's secrets as COGNITO_USER_POOL_ID."
  value       = aws_cognito_user_pool.app.id
}

output "cognito_app_client_id" {
  description = "Cognito App Client ID - put in the app's secrets as COGNITO_CLIENT_ID."
  value       = aws_cognito_user_pool_client.app.id
}

output "owner_bootstrap_username" {
  description = "Bootstrap Owner login (email). Check that inbox for the Cognito temporary-password email."
  value       = aws_cognito_user.owner_bootstrap.username
}

output "app_iam_access_key_id" {
  description = "Access key ID for the app's IAM user - put in the app's secrets as AWS_ACCESS_KEY_ID."
  value       = aws_iam_access_key.app.id
}

output "app_iam_secret_access_key" {
  description = "Secret access key - put in the app's secrets as AWS_SECRET_ACCESS_KEY. Sensitive: only shown with -raw or terraform output -json."
  value       = aws_iam_access_key.app.secret
  sensitive   = true
}

output "ask_function_name" {
  description = "Lambda that answers questions - the app invokes it (ASK_FUNCTION)."
  value       = aws_lambda_function.ask.function_name
}

output "upload_prefix" {
  description = "Where a channel puts a photo: <this>/<channel>/<ref>/<file>. Channels learn the outcome from the 'Document processed' event (source document-intake) on the default event bus."
  value       = "s3://${aws_s3_bucket.input.id}/uploads"
}
