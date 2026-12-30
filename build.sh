#!/usr/bin/env bash
# Build a single-file gnome-desktop-mcp binary with PyInstaller.
# Works on Fedora and Ubuntu/Debian. Output: dist/gnome-desktop-mcp
#
# Needs: python3 with venv, PyGObject + GStreamer/AT-SPI typelibs, Pillow, binutils (strip).
#   Fedora: sudo dnf install python3 python3-gobject python3-pillow gstreamer1 pipewire-gstreamer at-spi2-core binutils
#   Ubuntu: sudo apt install python3 python3-venv python3-gi gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 gir1.2-atspi-2.0 python3-pil binutils
set -euo pipefail

cd "$(dirname "$0")"

VENV="${BUILD_VENV:-build/venv}"
PYTHON="${PYTHON:-python3}"

# --system-site-packages so the system PyGObject (gi) and Pillow are visible.
"$PYTHON" -m venv --system-site-packages "$VENV"
"$VENV/bin/python" -m pip install --quiet --upgrade pyinstaller
"$VENV/bin/python" -c "import gi, PIL" || {
  echo "PyGObject (gi) or Pillow is missing for $PYTHON; install the system packages listed above." >&2
  exit 1
}

"$VENV/bin/pyinstaller" --clean --noconfirm \
  --distpath dist --workpath build/pyinstaller \
  gnome-desktop-mcp.spec

ls -lh dist/gnome-desktop-mcp
