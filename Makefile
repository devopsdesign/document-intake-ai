.PHONY: help lint test evals fmt app

TF := terraform -chdir=terraform

help:
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-8s\033[0m %s\n", $$1, $$2}'

lint: ## Ruff lint
	ruff check lambda tests app evals

test: ## Unit tests (no AWS, no AI calls)
	pytest

evals: ## Score the real model: questions, clean documents, difficult photos (needs GEMINI_API_KEY)
	python evals/run_ask.py
	python evals/run.py
	python evals/run.py --set hard

fmt: ## terraform fmt
	$(TF) fmt -recursive

app: ## Run the web app locally (needs terraform outputs and AWS credentials)
	AWS_REGION=$${AWS_REGION:-us-east-1} \
	INPUT_BUCKET=$$($(TF) output -raw input_bucket) \
	DYNAMODB_TABLE=$$($(TF) output -raw dynamodb_table) \
	COGNITO_USER_POOL_ID=$$($(TF) output -raw cognito_user_pool_id) \
	COGNITO_CLIENT_ID=$$($(TF) output -raw cognito_app_client_id) \
	streamlit run app/app.py
