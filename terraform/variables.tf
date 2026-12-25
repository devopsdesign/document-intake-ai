variable "aws_region" {
  description = "AWS region for all resources."
  type        = string
  default     = "us-east-1"
}

variable "project_name" {
  description = "Name prefix applied to every resource."
  type        = string
  default     = "document-intake"
}

variable "sns_email" {
  description = "Email for alarms and budget alerts. AWS sends a confirmation email on first apply."
  type        = string

  validation {
    condition     = can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", var.sns_email))
    error_message = "sns_email must be a valid email address."
  }
}

variable "gemini_model" {
  description = "Gemini model that reads documents and answers questions. Pick one with a free tier: https://ai.google.dev/gemini-api/docs/pricing"
  type        = string
  default     = "gemini-3.1-flash-lite"
}

variable "input_retention_days" {
  description = "Days before objects under uploads/ in the input bucket are purged."
  type        = number
  default     = 7
}

variable "log_retention_days" {
  description = "CloudWatch Logs retention, in days."
  type        = number
  default     = 7
}

variable "dlq_alarm_threshold" {
  description = "Number of visible messages in the DLQ that trips the backlog alarm."
  type        = number
  default     = 1
}

variable "monthly_budget_usd" {
  description = "AWS Budgets monthly cost threshold (USD) for an early warning if this ever stops being free."
  type        = number
  default     = 5
}

variable "tags" {
  description = "Extra tags merged onto every resource."
  type        = map(string)
  default     = {}
}

variable "owner_email" {
  description = "Bootstrap Owner account email (Cognito). Empty = reuse sns_email."
  type        = string
  default     = ""
}
