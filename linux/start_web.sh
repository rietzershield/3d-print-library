#!/usr/bin/env bash
# Start the 3D Print Library web server (Linux / macOS).
#   ./start_web.sh                       -> uses the saved library folder, no PIN (add --pin 123456 to ask for one)
#   ./start_web.sh --folder /srv/3d --pin 123456 --port 8765
cd "$(dirname "$0")/.." || exit 1
if [ -x .venv/bin/python ]; then PY=.venv/bin/python; else PY=python3; fi
exec "$PY" design_server.py "$@"
