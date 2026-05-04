# Cogtrix Makefile - Development workflows
# Usage: make <target>

.PHONY: help test lint check helm-lint format all

# Default target
help:
	@echo "Cogtrix Development Commands:"
	@echo "  make test    - Run all tests"
	@echo "  make lint    - Run linters (ruff, black)"
	@echo "  make check   - Run all checks (lint + test)"
	@echo "  make helm-lint - Validate Helm chart for sensitive data"
	@echo "  make format  - Format code with black"

# Run all tests
test:
	uv run pytest tests/ -v --tb=short -m "not agent_workflow and not live_llm and not docker"

# Run linters
lint:
	uv run ruff check src/ cogtrix.py tests/
	uv run black --check src/ cogtrix.py tests/

# Run all checks
check: lint test

# Helm chart lint - prevent sensitive values in ConfigMap
helm-lint:
	@echo "=== Helm Chart Lint: Checking for sensitive values ==="
	uv run pytest tests/helm/ -m helm -v
	@echo "=== Helm lint passed ==="

# Format code
format:
	uv run black src/ cogtrix.py tests/

# Run all targets
all: check helm-lint
