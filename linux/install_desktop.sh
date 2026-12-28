#!/usr/bin/env bash
# Installs the desktop app on Linux and adds "3D Print Library" to your applications menu (and desktop).
#   bash linux/install_desktop.sh
set -euo pipefail
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"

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

command -v python3 >/dev/null || { echo "python3 is required."; exit 1; }
if ! python3 -c "import tkinter" 2>/dev/null; then
  echo "tkinter (Tk) is missing. Install it first:"
  echo "  Debian / Ubuntu / Mint:  sudo apt install python3-tk python3-venv"
  echo "  Fedora:                  sudo dnf install python3-tkinter"
  echo "  Arch / Manjaro:          sudo pacman -S tk"
  echo "  openSUSE:                sudo zypper install python3-tk"
  exit 1
fi
echo "==> Creating virtual environment in $APP_DIR/.venv"
make_venv
"$APP_DIR/.venv/bin/python" -m pip install --quiet Pillow
"$APP_DIR/.venv/bin/python" -c "import tkinter; from PIL import ImageTk" \
  || { echo "Pillow / Tk do not work together. On Debian/Ubuntu: sudo apt install python3-pil.imagetk"; exit 1; }
chmod +x "$APP_DIR/linux/"*.sh

APPS="${XDG_DATA_HOME:-$HOME/.local/share}/applications"; mkdir -p "$APPS"
ENTRY="$APPS/3d-print-library.desktop"
cat > "$ENTRY" <<DESKTOP
[Desktop Entry]
Type=Application
Name=3D Print Library
Comment=Browse your 3D-printable designs by artist
Exec="$APP_DIR/linux/start_desktop.sh"
Path=$APP_DIR
Icon=$APP_DIR/app_icon.png
Terminal=false
Categories=Graphics;Utility;
StartupWMClass=3dprintlibrary
DESKTOP
chmod +x "$ENTRY"
if [ -d "$HOME/Desktop" ]; then
  cp "$ENTRY" "$HOME/Desktop/3d-print-library.desktop"; chmod +x "$HOME/Desktop/3d-print-library.desktop"
  command -v gio >/dev/null && gio set "$HOME/Desktop/3d-print-library.desktop" metadata::trusted true 2>/dev/null || true
fi
command -v update-desktop-database >/dev/null && update-desktop-database "$APPS" 2>/dev/null || true
echo
echo "Done. Start it from your applications menu (3D Print Library) or with:  $APP_DIR/linux/start_desktop.sh"
echo "(If the desktop icon says 'untrusted', right-click it and choose 'Allow Launching'.)"
