##@ Project's Makefile, with utility commands for the project development lifecycle.

MAKEFLAGS += --no-print-directory

UV=uv
PYTHON=$(UV) run python
PRE_COMMIT=$(UV) run --group vcs prek
COMMITIZEN=$(UV) run --group vcs cz
RUFF=$(UV) run --group lint ruff
MYPY=$(UV) run --group lint mypy
PYTEST=$(UV) run --group test pytest
MLFLOW=$(UV) run --env-file .env mlflow

DEV=1

IMAGE_NAME=$(shell basename $(PWD))
IMAGE_TAG=$(shell \
  git describe --tags --exact-match 2>/dev/null || \
  echo dev.g$$(git rev-list HEAD -1 --abbrev-commit) \
)

MLFLOW_SERVER_ARGS=--backend-store-uri sqlite:///data/mlflow.db --artifacts-destination ./data/mlartifacts --app-name sharinghub

.PHONY: default pipeline release dev-release setup install install-dev shell
.PHONY: pre-commit build lint test run docker-build docker-run clean help

default: help

pipeline: clean build lint test ## Run clean, build, lint, test.

release: ## Bump version, create tag and update 'CHANGELOG.md'.
	@$(COMMITIZEN) bump --yes --changelog $(VERSION)
	@./scripts/update_latest_tag_msg.sh

dev-release: ## Bump dev version, create tag, update Helm Chart version.
	@$(COMMITIZEN) bump --yes --devrelease $(DEV)

setup: install-dev ## Run 'install-dev' and install pre-commit hooks, copy 'env.template' to '.env'.
	@$(PRE_COMMIT) install --install-hooks
	@[ ! -f .env ] && cp env.template .env || true

install: ## Install in the python venv.
	@$(UV) sync --no-dev --no-editable --all-extras

install-dev: ## Install in editable mode inside the python venv with all extras and dev dependencies.
	@$(UV) sync --all-extras --inexact

shell: ## Open Python shell.
	@$(PYTHON)

pre-commit: ## Run all pre-commit hooks.
	@$(PRE_COMMIT) run --all-files --hook-stage pre-push

build: ## Build wheel and tar.gz in 'dist/'.
	@$(UV) build

lint: ## Lint python source code.
	@$(RUFF) format --force-exclude --exit-non-zero-on-format src tests
	@$(RUFF) check --fix --force-exclude --exit-non-zero-on-fix src tests
	@$(MYPY) src

test: export COVERAGE_FILE = tests-reports/py314/coverage-data
test: ## Run automated tests.
	@$(PYTEST) \
        --junit-xml=tests-reports/junit-report.xml \
        --cov-report=html:tests-reports/coverage-html \
        --cov-report=xml:tests-reports/coverage.xml \
        --html=tests-reports/index.html \
        --self-contained-html

run: ## Run mlflow server with sharinghub plugin
	@mkdir -p data
	@$(MLFLOW) server $(MLFLOW_SERVER_ARGS)

docker-build: ## Build docker image.
	@echo "Building $(IMAGE_NAME):$(IMAGE_TAG)"
	@docker build . -t $(IMAGE_NAME):$(IMAGE_TAG)

docker-run: ## Run docker container.
	@docker run \
		--rm \
		--env-file .env \
		--publish 5000:5000 \
		--volume $(PWD)/data:/app/data \
		--name $(IMAGE_NAME) \
		$(IMAGE_NAME):$(IMAGE_TAG)

clean: ## Clean temporary files, like python '__pycache__', dist build, tests reports.
	@find src tests -regex "^.*\(__pycache__\|\.py[co]\)$$" -delete
	@rm -rf dist .coverage tests-reports .*_cache

HELP_COLUMN=12
help: ## Show this help.
	@printf "\033[1m################\n#     Help     #\n################\033[0m\n"
	@awk 'BEGIN {FS = ":.*##@"; printf "\n"} /^##@/ { printf "%s\n", substr($$0, 5) } ' $(MAKEFILE_LIST)
	@awk 'BEGIN {FS = ":.*##"; printf "\nUsage:\n\n  make \033[36m<target>\033[0m\n\n"} /^[$$()% a-zA-Z_-]+:.*?##/ { printf "  \033[36m%-$(HELP_COLUMN)s\033[0m %s\n", $$1, $$2 } ' $(MAKEFILE_LIST)
	@printf "\n"
