# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for a single-file gnome-desktop-mcp binary.
# Build with ./build.sh (creates dist/gnome-desktop-mcp).
#
# GStreamer plugins (pipewiresrc, videoconvert, appsink) and the GLib/GStreamer
# libraries are NOT bundled: the binary uses the ones installed on the GNOME
# desktop. Bundling them would tie pipewiresrc to the build machine's PipeWire
# and GStreamer versions, and would make the binary much larger.

import os

HERE = os.path.abspath(SPECPATH)

# PyGObject namespace packages are imported dynamically, so list them explicitly.
hiddenimports = [
    "gi",
    "gi.repository.GLib",
    "gi.repository.GObject",
    "gi.repository.Gio",
    "gi.repository.Gst",
    "gi.repository.GstApp",
    "gi.repository.Atspi",
]

# Libraries that every GNOME desktop already ships and that must match the
# system's GStreamer plugins and PipeWire daemon. They are loaded from the
# system instead of being bundled.
SYSTEM_LIB_PREFIXES = (
    "libglib-", "libgobject-", "libgio-", "libgmodule-", "libgthread-",
    "libgirepository-", "libffi.",
    "libgstreamer-", "libgst", "liborc-",
    "libatspi.", "libdbus-",
    "libpipewire-", "libspa-",
)

a = Analysis(
    [os.path.join(HERE, "gnome_desktop_mcp.py")],
    pathex=[HERE],
    binaries=[],
    datas=[],
    hiddenimports=hiddenimports,
    hookspath=[os.path.join(HERE, "packaging", "pyinstaller-hooks")],
    hooksconfig={
        # Collect no GStreamer plugins; the runtime hook points GStreamer at the system plugins.
        "gstreamer": {"include_plugins": []},
        # No translations needed.
        "gi": {"languages": []},
    },
    runtime_hooks=[],
    excludes=["tkinter", "numpy", "unittest", "pydoc", "test"],
    noarchive=False,
)

a.binaries = [
    entry for entry in a.binaries
    if not os.path.basename(entry[0]).startswith(SYSTEM_LIB_PREFIXES)
    and not entry[0].startswith("gst_plugins/")
]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="gnome-desktop-mcp",
    debug=False,
    bootloader_ignore_signals=False,
    strip=True,
    upx=False,
    console=True,
)
