#!/usr/bin/env bash
# Installs the web part of 3D Print Library on a Linux machine and (optionally) runs it as a service.
#
#   ./linux/install_linux.sh /path/to/your/3d/library            # install + start at boot (systemd, as root: sudo)
#   ./linux/install_linux.sh /path/to/your/3d/library --user     # as a systemd *user* service, no root needed
#   ./linux/install_linux.sh --no-service                        # only create the virtual environment
#
# Optional: PORT=8765  PIN=123456 (only if you want a PIN; default is none)  SERVICE_USER=youruser   (environment variables)
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
LIB_DIR=""; MODE="system"
for a in "$@"; do
  case "$a" in
    --user) MODE="user" ;;
    --no-service) MODE="none" ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) LIB_DIR="$a" ;;
  esac
done
PORT="${PORT:-8765}"

# Creates $APP_DIR/.venv with pip. A broken leftover .venv (e.g. from a run without python3-venv) is replaced.
make_venv() {
  local PYV; PYV="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
  if [ -d "$APP_DIR/.venv" ] && [ ! -x "$APP_DIR/.venv/bin/python" ]; then rm -rf "$APP_DIR/.venv"; fi
  if [ ! -x "$APP_DIR/.venv/bin/python" ]; then
    python3 -m venv "$APP_DIR/.venv" >/dev/null 2>&1 || true
  fi
  if [ ! -x "$APP_DIR/.venv/bin/python" ] || ! "$APP_DIR/.venv/bin/python" -m pip --version >/dev/null 2>&1; then
    # venv exists but has no pip: try to add it, otherwise ask for the missing package
    "$APP_DIR/.venv/bin/python" -m ensurepip --upgrade >/dev/null 2>&1 || true
  fi
  if [ ! -x "$APP_DIR/.venv/bin/python" ] || ! "$APP_DIR/.venv/bin/python" -m pip --version >/dev/null 2>&1; then
    rm -rf "$APP_DIR/.venv"
    echo "Could not create a Python virtual environment with pip."
    echo "  Debian / Ubuntu / Mint:  sudo apt install python3-venv python3-pip   (or: python${PYV}-venv)"
    echo "  Fedora:                  sudo dnf install python3-pip"
    echo "  Arch / Manjaro:          sudo pacman -S python-pip"
    echo "Then run this script again."
    exit 1
  fi
}

command -v python3 >/dev/null || { echo "python3 is required (e.g. sudo apt install python3 python3-venv)"; exit 1; }
echo "==> Creating virtual environment in $APP_DIR/.venv"
make_venv
"$APP_DIR/.venv/bin/python" -m pip install --quiet Pillow
chmod +x "$APP_DIR/linux/start_web.sh"

if [ "$MODE" = "none" ]; then
  echo "Done. Start it with: $APP_DIR/linux/start_web.sh --folder /path/to/library"
  exit 0
fi
[ -n "$LIB_DIR" ] || { echo "Give the library folder:  $0 /path/to/library [--user]"; exit 1; }
[ -d "$LIB_DIR" ] || { echo "Folder not found: $LIB_DIR"; echo "Use the real path of the folder that holds your artist folders (/srv/3d-library was only an example)."; echo "Not sure of the path? In the folder run: pwd"; exit 1; }
LIB_DIR="$(cd "$LIB_DIR" && pwd)"

ARGS="--folder '$LIB_DIR' --port $PORT"
[ -n "${PIN:-}" ] && ARGS="$ARGS --pin $PIN"

if [ "$MODE" = "user" ]; then
  UNIT_DIR="$HOME/.config/systemd/user"; mkdir -p "$UNIT_DIR"
  cat > "$UNIT_DIR/3d-print-library.service" <<UNIT
[Unit]
Description=3D Print Library (web)
After=network-online.target

[Service]
ExecStart="$APP_DIR/.venv/bin/python" "$APP_DIR/design_server.py" $ARGS
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
UNIT
  systemctl --user daemon-reload
  systemctl --user enable --now 3d-print-library.service
  loginctl enable-linger "$USER" 2>/dev/null || echo "(run 'sudo loginctl enable-linger $USER' so it also starts without you logged in)"
  echo; echo "Running. Show the address with:  journalctl --user -u 3d-print-library -n 20"
else
  [ "$(id -u)" -eq 0 ] || { echo "Run with sudo for a system service, or add --user."; exit 1; }
  SVC_USER="${SERVICE_USER:-${SUDO_USER:-root}}"
  DATA_DIR="/var/lib/3d-print-library"; mkdir -p "$DATA_DIR"; chown "$SVC_USER" "$DATA_DIR"
  cat > /etc/systemd/system/3d-print-library.service <<UNIT
[Unit]
Description=3D Print Library (web)
After=network-online.target
Wants=network-online.target

[Service]
User=$SVC_USER
Environment=DESIGN_BROWSER_HOME=$DATA_DIR
ExecStart="$APP_DIR/.venv/bin/python" "$APP_DIR/design_server.py" $ARGS
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
  systemctl enable --now 3d-print-library.service
  echo; echo "Running as user '$SVC_USER'. Show the address with:  journalctl -u 3d-print-library -n 20"
fi
echo "Open  http://<this-machine>:$PORT  in a browser. The service user needs write access to the library folder"
echo "(downloaded pictures are saved into <Artist>/<Model>/Renders)."
