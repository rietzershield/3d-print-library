#!/usr/bin/env bash
# Start the 3D Print Library desktop app (needs a screen). For a server without a screen use start_web.sh.
cd "$(dirname "$0")/.." || exit 1
if [ -x .venv/bin/python ]; then PY=.venv/bin/python; else PY=python3; fi
exec "$PY" design_browser.py "$@"
