import os

# Replaces PyInstaller's pyi_rth_gstreamer hook (see ../rthooks.dat).
# PyInstaller's version disables the system GStreamer plugins and only looks in the
# bundle. This binary bundles no plugins, so leave GStreamer's plugin paths alone:
# the system libgstreamer then loads the system plugins (pipewiresrc, videoconvert,
# appsink) from its own default plugin directory.
os.environ["GST_REGISTRY_FORK"] = "no"

# Keep the plugin registry cache in the user's cache dir, not in the temporary
# extraction directory (which is deleted when the binary exits).
if not os.environ.get("GST_REGISTRY") and not os.environ.get("GST_REGISTRY_1_0"):
    cache = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    reg_dir = os.path.join(cache, "gnome-desktop-mcp")
    try:
        os.makedirs(reg_dir, exist_ok=True)
        os.environ["GST_REGISTRY"] = os.path.join(reg_dir, "gstreamer-registry.bin")
    except OSError:
        pass
