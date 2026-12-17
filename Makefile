# Makefile for mosswork
# Usage:
#   make              - Show this help
#   make all          - scoped docs/tools/frontend, otherwise the full application gate
#   make build        - Build frontend + Python wheel
#   make publish      - Disabled until an independent release channel exists
#
# Prerequisites:
#   - Node.js + npm   (frontend)
#   - Python 3.12+    (backend)
#   - uv              (recommended) or pip
#   - twine           (publish: pip install twine / make install-tools)

SHELL := /bin/bash
.DEFAULT_GOAL := help

# Git's Windows shell launchers can otherwise supply different default contexts.
# Preserve explicit caller values; fill only the missing installed-Git default.
ifeq ($(OS),Windows_NT)
ifeq ($(strip $(EXEPATH)),)
MOSSWORK_GIT_SHELL_BIN := $(shell git_bin="$$(git --exec-path)/../../../bin"; if [ -f "$$git_bin/git.exe" ]; then cygpath -aw "$$git_bin"; fi)
ifneq ($(MOSSWORK_GIT_SHELL_BIN),)
export EXEPATH := $(MOSSWORK_GIT_SHELL_BIN)
endif
endif
endif

REPO_ROOT     := $(shell pwd)
DASHBOARD_DIR := $(REPO_ROOT)/dashboard
DASHBOARD_DEST := $(REPO_ROOT)/src/octop/dashboard
DIST_DIR      := $(REPO_ROOT)/dist

# PyPI repository (override: make publish PYPI_REPO=testpypi)
PYPI_REPO  ?= pypi
PYPI_TOKEN ?=

# Prefer uv when available; fall back to plain commands (CI / pip install -e ".[dev]")
UV   := $(shell command -v uv 2>/dev/null)
RUN  := $(if $(UV),uv run --frozen,)
PYTHON := $(if $(UV),uv run python,python3)
PIP  := $(if $(UV),uv pip,python3 -m pip)
# Keep foreground interaction responsive; explicit worker overrides remain available.
PYTEST_JOBS ?= 2
TEST_PYTHON := $(if $(UV),uv run --frozen python,python3)
# The shared pytest defaults also cover direct CI invocations.
PYTEST_FAILURE_MESSAGE := previous failures/new files first; all cases retained. Stop after first failure; in-flight tests finish. For all failures: PYTEST_ADDOPTS=--maxfail=0
FORMAT_GATE_MESSAGE := Follow the original command error above. For formatting errors, run make format-all and refresh staged/frozen inputs. For dependency metadata or network errors, restore the locked environment/connectivity, retain this failure, then rerun the original gate.

# ─── Help ────────────────────────────────────────────────────────────────────

.PHONY: help
help:
	@echo "mosswork Build System"
	@echo ""
	@echo "Usage: make <target>"
	@echo ""
	@echo "Build targets:"
	@echo "  build            Build frontend + Python wheel (full package)"
	@echo "  build-frontend   Build React dashboard only → $(DASHBOARD_DEST)"
	@echo "  build-wheel      Build Python wheel only (assumes frontend built)"
	@echo ""
	@echo "Publish targets:"
	@echo "  publish          Disabled for this distribution (see docs/open-source-release.md)"
	@echo "  publish-test     Disabled for this distribution"
	@echo ""
	@echo "Development targets:"
	@echo "  dev              Start frontend + backend dev servers"
	@echo "  dev-frontend     Start Vite dev server only"
	@echo "  dev-backend      Start mosswork run only"
	@echo ""
	@echo "Separate dev environment targets (both local workspace packages):"
	@echo "  install-online   Create .venv-online: mosswork + moss-harness editable"
	@echo "  test-online      pytest against .venv-online (not live)"
	@echo "  run-online       Start mosswork run from .venv-online"
	@echo ""
	@echo "Quality targets (ship bar):"
	@echo "  all              complete branch/worktree docs/tools/frontend, otherwise application checks"
	@echo "  precommit        fast change-aware gate for the git pre-commit hook (testmon-scoped tests)"
	@echo "  lint             Ruff check + format check (src, tests)"
	@echo "  format           Ruff auto-fix + format (src, tests)"
	@echo "  typecheck        mypy --strict src/octop"
	@echo "  test             pytest -m \"not live\""
	@echo "  test-live        pytest -m live"
	@echo ""
	@echo "Quality targets (frontend):"
	@echo "  lint-frontend    ESLint + Prettier check"
	@echo "  format-frontend  Prettier write"
	@echo "  format-check-frontend  Prettier check before backend tests"
	@echo "  typecheck-frontend  tsc -b --force (check current source)"
	@echo ""
	@echo "Quality targets (full stack):"
	@echo "  lint-all         lint + lint-frontend"
	@echo "  format-all       format + format-frontend (run before staging/freezing inputs)"
	@echo "  typecheck-all    typecheck + typecheck-frontend"
	@echo "  check-all        lint-all + typecheck-all + test"
	@echo ""
	@echo "Utility targets:"
	@echo "  install-hooks    Configure the optional Git hooks"
	@echo "  install          Install Python dev dependencies (alias: install-dev)"
	@echo "  install-dev      uv sync / pip install -e \".[dev]\""
	@echo "  install-tools    Install build + twine for publishing"
	@echo "  clean            Remove build artifacts and caches"
	@echo "  clean-online     Remove the .venv-online environment"
	@echo "  version          Show current project version"

# ─── Build ───────────────────────────────────────────────────────────────────

.PHONY: build
build: build-frontend build-wheel

BRAND ?= mosswork
.PHONY: build-frontend
build-frontend:
	@echo "[build-frontend] Installing npm dependencies..."
	cd $(DASHBOARD_DIR) && npm ci
	@echo "[build-frontend] Building dashboard (output: $(DASHBOARD_DEST))..."
	cd $(DASHBOARD_DIR) && MOSSWORK_BUILD_BRAND="$(BRAND)" NODE_ENV=production NODE_OPTIONS="--max-old-space-size=4096" npm run build
	@echo "[build-frontend] Done."

.PHONY: build-wheel
build-wheel:
	@echo "[build-wheel] Generating README.pypi.md (CHANGELOG + README)..."
	@{ cat $(REPO_ROOT)/CHANGELOG.md; echo; cat $(REPO_ROOT)/README.md; } > $(REPO_ROOT)/README.pypi.md
	@cp $(REPO_ROOT)/pyproject.toml $(REPO_ROOT)/pyproject.toml.bak
	@$(PYTHON) -c "from pathlib import Path; p=Path('$(REPO_ROOT)/pyproject.toml'); p.write_text(p.read_text().replace('readme = \"README.md\"', 'readme = \"README.pypi.md\"', 1))"
	@echo "[build-wheel] Cleaning previous build artifacts..."
	rm -rf $(DIST_DIR)/*
	rm -rf $(REPO_ROOT)/build
	@echo "[build-wheel] Building wheel + sdist..."
	@set -e; \
	status=0; \
	if [ -n "$(UV)" ]; then \
		uv build --all-packages --out-dir $(DIST_DIR) || status=$$?; \
	else \
		$(PIP) install --quiet build; \
		$(PYTHON) -m build --no-isolation --outdir $(DIST_DIR) packages/moss-harness || status=$$?; \
		$(PYTHON) -m build --no-isolation --outdir $(DIST_DIR) . || status=$$?; \
	fi; \
	mv $(REPO_ROOT)/pyproject.toml.bak $(REPO_ROOT)/pyproject.toml; \
	rm -f $(REPO_ROOT)/README.pypi.md; \
	exit $$status
	@echo "[build-wheel] Done. Artifacts in: $(DIST_DIR)/"
	@ls -lh $(DIST_DIR)/

# ─── Publish ─────────────────────────────────────────────────────────────────

.PHONY: publish
publish:
	@echo "mosswork: automated package publishing is disabled. See docs/open-source-release.md."
	@exit 1

.PHONY: publish-test
publish-test: publish


# ─── Development ─────────────────────────────────────────────────────────────

.PHONY: dev
dev:
	@echo "[dev] Starting frontend and backend dev servers (Ctrl-C to stop both)..."
	@trap 'kill 0' SIGINT; \
	(cd $(DASHBOARD_DIR) && npm run dev) & \
	($(RUN) mosswork run) & \
	wait

.PHONY: dev-frontend
dev-frontend:
	cd $(DASHBOARD_DIR) && npm run dev

.PHONY: dev-backend
dev-backend:
	$(RUN) mosswork run

# ─── Separate dev environment (both local workspace packages) ────────────────
VENV_ONLINE := $(REPO_ROOT)/.venv-online
PY_ONLINE   := $(VENV_ONLINE)/bin

.PHONY: install-online
install-online:
	@echo "[install-online] Creating $(VENV_ONLINE) (local mosswork + moss-harness)..."
	uv venv $(VENV_ONLINE) --python 3.12
	uv pip install --python $(PY_ONLINE)/python -e "packages/moss-harness[all]" -e ".[dev]"
	@echo "[install-online] Done. mosswork and moss-harness=editable(local)."

.PHONY: test-online
test-online:
	@echo "[test-online] pytest against $(VENV_ONLINE) (not live)..."
	$(PY_ONLINE)/pytest -m "not live"

.PHONY: run-online
run-online:
	$(PY_ONLINE)/mosswork run

# ─── Quality (backend) ───────────────────────────────────────────────────────

.PHONY: all
all:
	@if [ -f tools/precommit.py ]; then \
		status=0; $(TEST_PYTHON) tools/precommit.py --worktree || status=$$?; \
		if [ $$status -eq 0 ]; then exit 0; fi; \
		if [ $$status -ne 3 ]; then exit $$status; fi; \
	fi; \
	$(MAKE) validate-application

.PHONY: validate-application
validate-application:
	@echo "[all] Checking backend lint and frontend formatting before validation..."
	@$(MAKE) lint format-check-frontend || { echo "[all] $(FORMAT_GATE_MESSAGE)"; exit 1; }
	$(MAKE) typecheck-frontend
	$(MAKE) typecheck
	$(MAKE) test-current

.PHONY: lint
lint:
	@echo "[lint] Ruff check..."
	$(RUN) ruff check src tests
	@echo "[lint] Ruff format check..."
	$(RUN) ruff format --check src tests

.PHONY: format
format:
	@echo "[format] Ruff fix + format..."
	$(RUN) ruff check --fix src tests
	$(RUN) ruff format src tests

.PHONY: typecheck
typecheck:
	@echo "[typecheck] mypy..."
	$(RUN) mypy src/octop

.PHONY: test
test:
	@echo "[test] explicit full non-live suite (-n $(PYTEST_JOBS)); make all/test-current shares its verified history with the commit hook."
	@echo "[test] $(PYTEST_FAILURE_MESSAGE)"
	$(RUN) pytest --testmon-noselect -n $(PYTEST_JOBS) -m "not live"

.PHONY: test-current
test-current:
	@echo "[test-current] Reuse only verified real testmon history in this worktree; failed/unexecuted cases remain required. Unknown inputs use the full non-live suite."
	@echo "[test-current] Previous failures/new files first within the selected scope; first failure stops queued work."
	$(TEST_PYTHON) tools/test_gate.py --workers $(PYTEST_JOBS)

.PHONY: test-fast
test-fast:
	@echo "[test-fast] pytest (not live, not slow, -n $(PYTEST_JOBS))..."
	$(RUN) pytest -n $(PYTEST_JOBS) -m "not live and not slow"

.PHONY: test-live
test-live:
	@echo "[test] pytest (live)..."
	$(RUN) pytest -m live

# Fast, change-aware gate for the local pre-commit hook. Runs ruff/mypy (cheap
# and kept full for accuracy) plus only the tests affected by changed files via
# pytest-testmon. Explicit make test remains full; make all uses the source-bound
# test-current gate and falls back to full when reuse cannot be proved.
.PHONY: precommit
precommit:
	@echo "[precommit] Checking backend lint and frontend formatting before validation..."
	@$(MAKE) lint format-check-frontend || { echo "[precommit] $(FORMAT_GATE_MESSAGE)"; exit 1; }
	$(MAKE) typecheck-frontend
	$(MAKE) typecheck
	$(MAKE) test-affected

# The hook uses the same private graph as make all, including source/environment
# guards. Live tests remain eligible here; a non-live baseline cannot skip a live
# case that it never executed. Archives lacking the helper keep the legacy command.
.PHONY: test-affected
test-affected:
	@echo "[test] pytest (testmon: only tests affected by changes)..."
	@echo "[test] $(PYTEST_FAILURE_MESSAGE)"
	@if [ -f tools/test_gate.py ]; then \
		$(TEST_PYTHON) tools/test_gate.py --workers $(PYTEST_JOBS) --include-live; \
	else \
		$(RUN) pytest --testmon; \
	fi

# ─── Quality (frontend) ──────────────────────────────────────────────────────

.PHONY: lint-frontend
lint-frontend:
	@echo "[lint-frontend] ESLint..."
	cd $(DASHBOARD_DIR) && npm run lint
	$(MAKE) format-check-frontend

.PHONY: format-check-frontend
format-check-frontend:
	@echo "[format-check-frontend] Prettier check..."
	cd "$(DASHBOARD_DIR)" && npm run format:check

.PHONY: format-frontend
format-frontend:
	@echo "[format-frontend] Prettier..."
	cd "$(DASHBOARD_DIR)" && npm run format

.PHONY: typecheck-frontend
typecheck-frontend:
	@echo "[typecheck-frontend] Checking current TypeScript source before tests..."
	cd "$(DASHBOARD_DIR)" && npx tsc -b --force

# ─── Quality (full stack) ────────────────────────────────────────────────────

.PHONY: lint-all
lint-all: lint lint-frontend

.PHONY: format-all
format-all: format format-frontend

.PHONY: typecheck-all
typecheck-all: typecheck typecheck-frontend

.PHONY: check-all
check-all: lint-all typecheck-all test

# ─── Utilities ───────────────────────────────────────────────────────────────

.PHONY: install-hooks
install-hooks:
	@echo "[install-hooks] Setting core.hooksPath=.githooks"
	git config core.hooksPath .githooks
	@chmod +x "$(REPO_ROOT)/.githooks/"* 2>/dev/null || true
	@echo "[install-hooks] Automatic commit checks are disabled."
	@echo "[install-hooks] Opt in for one commit: SKIP_PRECOMMIT=0 git commit …"

.PHONY: install install-dev
install install-dev:
	@echo "[install] Installing Python dev dependencies..."
ifdef UV
	uv sync
else
	$(PIP) install -e ".[dev]"
endif

.PHONY: install-tools
install-tools:
	$(PIP) install --quiet build twine
	@echo "[install-tools] build and twine installed."

.PHONY: clean
clean:
	@echo "[clean] Removing build artifacts..."
	rm -rf $(DIST_DIR)/*
	rm -rf $(DASHBOARD_DIR)/dist
	rm -rf $(REPO_ROOT)/build
	rm -rf $(REPO_ROOT)/*.egg-info
	rm -rf $(REPO_ROOT)/src/*.egg-info
	rm -rf $(REPO_ROOT)/.mypy_cache $(REPO_ROOT)/.ruff_cache $(REPO_ROOT)/.pytest_cache
	rm -rf $(REPO_ROOT)/htmlcov
	find $(REPO_ROOT)/src -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	@echo "[clean] Done."

.PHONY: clean-online
clean-online:
	@echo "[clean-online] Removing $(VENV_ONLINE)..."
	rm -rf $(VENV_ONLINE)
	@echo "[clean-online] Done."

.PHONY: version
version:
	@$(PYTHON) -c "import pathlib, re; t = pathlib.Path('pyproject.toml').read_text(); m = re.search(r'^version\\s*=\\s*\"([^\"]+)\"', t, re.M); print(m.group(1) if m else 'unknown')"

.PHONY: check-enterprise
check-enterprise:
	uv run python tools/check_enterprise.py $(ARGS)
