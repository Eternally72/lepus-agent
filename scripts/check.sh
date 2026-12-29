#!/bin/sh
# Shared by local development and CI. No model credentials required.
set -eu
cd "$(dirname "$0")/.."

case "${1:-offline}" in
  offline)
    uv sync --locked --group lint
    .venv/bin/ruff check src tests scripts
    .venv/bin/ruff format --check src tests scripts
    .venv/bin/python scripts/check_release.py
    if [ -n "${RELEASE_TAG:-}" ]; then
      .venv/bin/python scripts/check_release.py --tag "$RELEASE_TAG"
    fi
    export UV_OFFLINE=1
    .venv/bin/python -m unittest discover -s tests/architecture -v
    .venv/bin/python -m unittest discover -s tests -k upgrade -k migration -v
    .venv/bin/python -m unittest discover -s tests -v
    .venv/bin/python scripts/smoke_install.py
    ;;
  sandbox)
    uv sync --locked
    LEPUS_REQUIRE_SANDBOX=1 .venv/bin/python -m unittest \
      tests.test_sandbox tests.test_browser tests.test_plugins tests.test_workflows \
      tests.test_workflow_learning tests.test_learning_system -v
    ;;
  *)
    echo '用法 sh scripts/check.sh [offline|sandbox]' >&2
    exit 2
    ;;
esac
