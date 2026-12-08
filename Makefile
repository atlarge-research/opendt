.PHONY: up down clean-volumes export-vitro help test setup clean-env lint

# Default target
.DEFAULT_GOAL := help

# =============================================================================
# Configuration Variables
# =============================================================================

# Configuration file path (can be overridden: make up config=config/custom.yaml)
config ?= ./config/default.yaml

# Build flag - set to 'true' to rebuild images without cache
# Usage: make up build=true
build ?= false

# Datacenter - set to 'true' to read the in-vitro datacenter with dc-vitro instead of replaying the workload
# Usage: make up config=config/example.yaml vitro=true
vitro ?= false

# Virtual environment detection
VENV := .venv
PYTHON := $(VENV)/bin/python
PYTEST := $(VENV)/bin/pytest
UV_BIN ?= $(shell command -v uv 2> /dev/null || echo "$(HOME)/.local/bin/uv")

# =============================================================================
# Core Commands
# =============================================================================

## up: Start OpenDT services (use build=true to rebuild images, vitro=true for the in-vitro datacenter)
up:
	@echo ""
	@echo "Starting OpenDT..."
	@echo "Config: $(config)"
	@echo ""
	@# the config first: a config the services would reject leaves the running twin as it is
	@$(PYTHON) scripts/opendt_cli.py check --config $(config)
	@$(MAKE) --no-print-directory clean-volumes
	@$(PYTHON) scripts/opendt_cli.py init --config $(config) $(if $(filter true,$(vitro)),--vitro)
	@RUN_ID=$$(cat .run_id) && \
	if [ ! -f "data/$$RUN_ID/.env" ]; then \
		echo "Error: data/$$RUN_ID/.env not found after initialization"; \
		exit 1; \
	fi && \
	set -a && . ./data/$$RUN_ID/.env && set +a && \
	if [ "$(build)" = "true" ]; then \
		echo "Rebuilding Docker images..."; \
		docker compose $$PROFILE_FLAG build --no-cache; \
	fi && \
	echo "Starting containers..." && \
	docker compose $$PROFILE_FLAG up -d
	@echo ""
	@echo "Services started:"
	@echo "  Dashboard   http://localhost:3000"
	@echo "  API         http://localhost:3001"
	@echo ""
	@echo "View logs with: make logs-<service>"
	@echo ""

## down: Stop all containers
down:
	@echo ""
	@echo "Stopping OpenDT services..."
	@RUN_ID=$$(cat .run_id 2>/dev/null || true); \
	if [ -n "$$RUN_ID" ] && [ -f "data/$$RUN_ID/.env" ]; then \
		set -a && . ./data/$$RUN_ID/.env && set +a && docker compose $$PROFILE_FLAG down; \
	else \
		docker compose --profile mock --profile vitro --profile calibration down; \
	fi
	@echo "Done."
	@echo ""

## export-vitro: Write what dc-vitro collected on Kafka to data/<run id>/vitro/, a JSONL file per topic
export-vitro:
	@RUN_ID=$$(cat .run_id) && set -a && . ./data/$$RUN_ID/.env && set +a && docker compose $$PROFILE_FLAG exec dc-vitro python -m dc_vitro.export

## clean-volumes: Stop containers and delete all persistent volumes
clean-volumes:
	@RUN_ID=$$(cat .run_id 2>/dev/null || true); \
	if [ -n "$$RUN_ID" ] && [ -f "data/$$RUN_ID/.env" ]; then \
		set -a && . ./data/$$RUN_ID/.env && set +a && docker compose $$PROFILE_FLAG down -v 2>/dev/null || true; \
	else \
		docker compose --profile mock --profile vitro --profile calibration down -v 2>/dev/null || true; \
	fi
	@docker volume rm opendt-kafka-data 2>/dev/null || true
	@docker volume rm opendt-grafana-storage 2>/dev/null || true

# =============================================================================
# Development Commands
# =============================================================================

## setup: Create virtual environment and install dependencies
setup:
	@echo ""
	@echo "Setting up development environment..."
	@if ! command -v $(UV_BIN) >/dev/null 2>&1; then \
		echo "uv not found. Installing uv..."; \
		curl -LsSf https://astral.sh/uv/install.sh | sh; \
	fi
	@echo "Creating virtual environment..."
	@$(UV_BIN) venv --allow-existing
	@echo "Installing dependencies..."
	@# at the versions the tests pass with (constraints.txt)
	@$(UV_BIN) pip install --python $(VENV) -c constraints.txt -e libs/common
	@$(UV_BIN) pip install --python $(VENV) -c constraints.txt -e "libs/common[test]"
	@$(UV_BIN) pip install --python $(VENV) -c constraints.txt -e ".[dev]"
	@echo ""
	@echo "Done. Activate with: source .venv/bin/activate"
	@echo ""

## test: Run the tests of the library, the services, the dashboards, and the tutorial
test:
	@if [ ! -f "$(PYTEST)" ]; then $(MAKE) setup; fi
	@# each suite from its own folder, as their packages would clash in one session
	@for dir in libs/common services/api services/dc-mock services/dc-vitro services/simulator services/calibrator services/grafana; do \
		echo ""; echo "Testing $$dir..."; \
		(cd $$dir && ../../$(PYTHON) -m pytest tests -q) || exit 1; \
	done
	@echo ""; echo "Testing tutorial..."
	@cd tutorial && ../$(PYTHON) -m pytest resources/tests -q
	@echo ""
	@echo "All tests passed."
	@echo ""

# Lint fix flag - set to 'true' to auto-fix issues
# Usage: make lint fix=true
fix ?= false

## lint: Run Ruff linter (use fix=true to auto-fix)
lint:
	@echo ""
	@echo "Running Ruff linter..."
	@if [ "$(fix)" = "true" ]; then \
		$(UV_BIN) run ruff check . --fix; \
		$(UV_BIN) run ruff format .; \
	else \
		$(UV_BIN) run ruff check . && $(UV_BIN) run ruff format --check .; \
	fi
	@echo ""

## clean-env: Remove virtual environment
clean-env:
	@echo ""
	@echo "Removing virtual environment..."
	@rm -rf $(VENV)
	@rm -rf .uv
	@echo "Done."
	@echo ""

# =============================================================================
# Logging Commands
# =============================================================================

## logs-api: Tail logs for api service
logs-api:
	@RUN_ID=$$(cat .run_id) && set -a && . ./data/$$RUN_ID/.env && set +a && docker compose logs -f api

## logs-dc-mock: Tail logs for dc-mock service
logs-dc-mock:
	@RUN_ID=$$(cat .run_id) && set -a && . ./data/$$RUN_ID/.env && set +a && docker compose logs -f dc-mock

## logs-simulator: Tail logs for simulator service
logs-simulator:
	@RUN_ID=$$(cat .run_id) && set -a && . ./data/$$RUN_ID/.env && set +a && docker compose logs -f simulator

## logs-calibrator: Tail logs for calibrator service
logs-calibrator:
	@RUN_ID=$$(cat .run_id) && set -a && . ./data/$$RUN_ID/.env && set +a && docker compose --profile calibration logs -f calibrator

# =============================================================================
# Shell Commands
# =============================================================================

## shell-api: Open a shell in the api container
shell-api:
	@RUN_ID=$$(cat .run_id) && set -a && . ./data/$$RUN_ID/.env && set +a && docker compose exec api /bin/bash

## shell-dc-mock: Open a shell in the dc-mock container
shell-dc-mock:
	@RUN_ID=$$(cat .run_id) && set -a && . ./data/$$RUN_ID/.env && set +a && docker compose exec dc-mock /bin/bash

## shell-simulator: Open a shell in the simulator container
shell-simulator:
	@RUN_ID=$$(cat .run_id) && set -a && . ./data/$$RUN_ID/.env && set +a && docker compose exec simulator /bin/bash

## shell-calibrator: Open a shell in the calibrator container
shell-calibrator:
	@RUN_ID=$$(cat .run_id) && set -a && . ./data/$$RUN_ID/.env && set +a && docker compose --profile calibration exec calibrator /bin/bash

# =============================================================================
# Help
# =============================================================================

## help: Show available commands
help:
	@echo ""
	@echo "OpenDT Commands"
	@echo "==============="
	@echo ""
	@sed -n 's/^##//p' ${MAKEFILE_LIST} | column -t -s ':' | sed -e 's/^/  /'
	@echo ""
