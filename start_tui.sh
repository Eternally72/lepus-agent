#!/bin/sh
exec uv run --project "$(dirname "$0")" lepus-tui "$@"
