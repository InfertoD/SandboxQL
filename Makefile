COMPOSE      := docker compose
TEST_RUN     := $(COMPOSE) --profile test run --rm --build backend-test
FRONTEND_RUN := $(COMPOSE) run --rm --no-deps --build frontend

.PHONY: env up down test lint check front-check test-down

env:  ## create .env from the example if it does not exist
	@test -f .env || cp .env.example .env

up: env  ## start db + backend + frontend
	$(COMPOSE) up --build

down:  ## stop the dev stack
	$(COMPOSE) down

test: env  ## run backend tests against a throwaway database
	$(TEST_RUN) pytest

lint: env  ## ruff + mypy (strict)
	$(TEST_RUN) sh -c "ruff check . && ruff format --check . && mypy"

front-check: env  ## TypeScript type-check + production build
	$(FRONTEND_RUN) sh -c "npm run typecheck && npm run build"

check: lint test front-check  ## everything CI runs

test-down:  ## remove the test database container
	$(COMPOSE) --profile test down
