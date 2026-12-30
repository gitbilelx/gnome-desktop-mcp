#!/usr/bin/env python3
"""
gnome-desktop-mcp - a small, auditable local MCP server for GNOME on Wayland.

Lets an MCP client see ONE monitor and send mouse/keyboard input, but only
after you approve GNOME's own "Share screen" dialog. GNOME then shows its
screen-sharing indicator in the top bar until the session ends.

  * JSON-RPC 2.0, one JSON object per line, over stdin/stdout.
    No sockets, no network, no telemetry, no root.
  * Uses the standard desktop portals on the session D-Bus:
      org.freedesktop.portal.RemoteDesktop  (keyboard + pointer permission)
      org.freedesktop.portal.ScreenCast     (monitor video via PipeWire)
  * Keeps ONE persistent PipeWire GStreamer pipeline alive during a session so
    screenshots grab the latest RGB frame from memory in ~10-30 ms, with
    Pillow cropping/scaling.
  * Optional AT-SPI2 UI tree inspection (ui_tree, click_ui) and Wayland
    clipboard tools (wl-copy / wl-paste).
  * Local reflexes: wait_for_stable watches the in-memory PipeWire frames and
    returns as soon as the screen stops changing; click_ui finds a named UI
    element through AT-SPI2 and clicks its center without a screenshot.
  * Safety guardrails: optional read_only mode + local append-only audit.log
    (sensitive text is never logged; only its character length is recorded).
  * Only system packages are used (python3-gobject, gstreamer,
    pipewire-gstreamer, python3-pillow, wl-clipboard, at-spi2-core).

stdout carries only JSON-RPC replies; logs go to stderr.
"""

import base64
import difflib
from datetime import datetime
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time

import gi
from PIL import Image, ImageChops, ImageStat

gi.require_version("Gst", "1.0")
gi.require_version("GstApp", "1.0")
from gi.repository import Gio, GLib, Gst, GstApp  # noqa: E402,F401  (GstApp adds appsink methods)

try:
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi
except (ImportError, ValueError):
    Atspi = None

SERVER_NAME = "gnome-desktop-mcp"
SERVER_VERSION = "2.1.0"

PORTAL_BUS = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
RD = "org.freedesktop.portal.RemoteDesktop"
SC = "org.freedesktop.portal.ScreenCast"
BUTTONS = {"left": 272, "right": 273, "middle": 274}  # evdev BTN_LEFT / BTN_RIGHT / BTN_MIDDLE

def _audit_log_path():
    """Resolve the audit log path: explicit override, then XDG_STATE_HOME, then ~/.local/state."""
    override = os.environ.get("GNOME_DESKTOP_MCP_AUDIT_LOG")
    if override:
        return os.path.abspath(os.path.expanduser(override))
    state_home = os.environ.get("XDG_STATE_HOME", "")
    if not os.path.isabs(state_home):
        state_home = os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(state_home, "gnome-desktop-mcp", "audit.log")


AUDIT_LOG_PATH = _audit_log_path()

# X11 keysym names accepted by key_press (single characters also work).
KEYSYMS = {
    "Return": 0xFF0D, "Enter": 0xFF0D, "Escape": 0xFF1B, "BackSpace": 0xFF08,
    "Tab": 0xFF09, "space": 0x20, "Delete": 0xFFFF, "Insert": 0xFF63,
    "Home": 0xFF50, "End": 0xFF57, "Page_Up": 0xFF55, "Page_Down": 0xFF56,
    "Left": 0xFF51, "Up": 0xFF52, "Right": 0xFF53, "Down": 0xFF54,
    "Shift_L": 0xFFE1, "Shift_R": 0xFFE2, "Control_L": 0xFFE3, "Control_R": 0xFFE4,
    "Alt_L": 0xFFE9, "Alt_R": 0xFFEA, "Super_L": 0xFFEB, "Super_R": 0xFFEC,
    "Caps_Lock": 0xFFE5, "Menu": 0xFF67, "Print": 0xFF61,
}
KEYSYMS.update({f"F{i}": 0xFFBE + i - 1 for i in range(1, 13)})

# AT-SPI2 roles worth reporting even when they carry no accessible name.
INTERACTIVE_ROLES = {
    "push button", "toggle button", "check box", "radio button", "combo box",
    "menu item", "check menu item", "radio menu item", "menu", "link",
    "text", "password text", "entry", "spin button", "slider", "page tab",
    "list item", "tree item", "table cell", "icon", "frame", "dialog",
    "alert", "document web", "heading",
}


def log(*args):
    print(f"[{SERVER_NAME}]", *args, file=sys.stderr, flush=True)


def ensure_env():
    """Populate XDG_RUNTIME_DIR, DBUS_SESSION_BUS_ADDRESS, and WAYLAND_DISPLAY
    when spawned from a minimal desktop MCP runner environment."""
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    if os.path.isdir(runtime):
        os.environ.setdefault("XDG_RUNTIME_DIR", runtime)
        bus_sock = os.path.join(runtime, "bus")
        if "DBUS_SESSION_BUS_ADDRESS" not in os.environ and os.path.exists(bus_sock):
            os.environ["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_sock}"
        if "WAYLAND_DISPLAY" not in os.environ:
            try:
                sockets = sorted(
                    n for n in os.listdir(runtime)
                    if n.startswith("wayland-") and not n.endswith(".lock")
                )
            except OSError:
                sockets = []
            if sockets:
                os.environ["WAYLAND_DISPLAY"] = "wayland-0" if "wayland-0" in sockets else sockets[0]


def _safe_args(tool_name, args):
    """Return a sanitized dict of arguments for audit.log (never logs typed/pasted text)."""
    if not isinstance(args, dict):
        return {}
    out = {}
    for k, v in args.items():
        if k == "text" and tool_name in ("type_text", "paste_text", "clipboard_set"):
            out["text"] = f"len={len(str(v))}"
        elif k == "actions" and tool_name == "run_actions" and isinstance(v, list):
            steps = []
            for step in v:
                if isinstance(step, dict):
                    act = str(step.get("action", "?"))
                    steps.append(_safe_args(act, step))
                else:
                    steps.append(str(type(step).__name__))
            out["actions"] = steps
        else:
            out[k] = v
    return out


def audit_log(tool_name, args, status="ok", error_msg=None):
    """Append one local audit record to audit.log. Sensitive text is redacted to len=N."""
    ts = datetime.now().astimezone().isoformat(timespec="seconds")
    entry = {"ts": ts, "tool": tool_name, "status": status, "args": _safe_args(tool_name, args)}
    if error_msg:
        entry["error"] = str(error_msg)[:200]
    try:
        os.makedirs(os.path.dirname(AUDIT_LOG_PATH), mode=0o700, exist_ok=True)
        with open(AUDIT_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as e:
        log("audit_log write failed:", e)


def char_to_keysym(ch):
    if ch == "\n":
        return 0xFF0D  # Return
    if ch == "\t":
        return 0xFF09  # Tab
    cp = ord(ch)
    if 0x20 <= cp <= 0x7E or 0xA0 <= cp <= 0xFF:
        return cp  # Latin-1 characters are their own keysym
    return 0x01000000 | cp  # Unicode keysym


def key_name_to_keysym(name):
    if name in KEYSYMS:
        return KEYSYMS[name]
    if len(name) == 1:
        return char_to_keysym(name)
    raise ValueError(f"unknown key {name!r}; use one character or one of: " + ", ".join(sorted(KEYSYMS)))


class PortalError(Exception):
    pass


class ScreenSession:
    """One approved RemoteDesktop + ScreenCast portal session with a persistent PipeWire stream."""

    def __init__(self):
        self.bus = None
        self.sender = None
        self.counter = 0
        self.closed_sub = None
        self.read_only = False
        self.pipeline = None
        self._frame_lock = threading.Lock()
        self._frame_cond = threading.Condition(self._frame_lock)
        self._frame = None        # (rgb_bytes, width, height, monotonic_ts)
        self._frame_error = None  # string if pipeline reported ERROR/EOS
        self.reset()

    def _ensure_bus(self):
        if self.bus is None:
            ensure_env()
            self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            self.sender = self.bus.get_unique_name()[1:].replace(".", "_")

    def reset(self):
        self.session = None                 # portal session object path
        self.node_id = self.serial = None   # PipeWire node id / object serial of the monitor
        self.width = self.height = None     # monitor size in pixels
        self.pw_fd = None                   # PipeWire remote fd, kept open for the session
        self.mouse_x = self.mouse_y = None  # last known pointer position for smooth gliding

    @property
    def active(self):
        return self.session is not None and self.pw_fd is not None

    def _iterate(self, seconds):
        """Let pending D-Bus signal callbacks run."""
        ctx = GLib.MainContext.default()
        end = time.monotonic() + seconds
        while True:
            while ctx.pending():
                ctx.iteration(False)
            if time.monotonic() >= end:
                return
            time.sleep(0.01)

    def _request(self, iface, method, params, options, timeout):
        """Call a portal method whose result arrives via a Request.Response signal."""
        self.counter += 1
        token = f"gnomedesktop{os.getpid()}_{self.counter}"
        req_path = f"/org/freedesktop/portal/desktop/request/{self.sender}/{token}"
        options = dict(options, handle_token=GLib.Variant("s", token))
        reply = {}

        def on_response(_c, _s, _p, _i, _sig, parameters):
            reply["code"], reply["results"] = parameters.unpack()

        # Subscribe BEFORE calling, so a fast response cannot be missed.
        sub = self.bus.signal_subscribe(PORTAL_BUS, "org.freedesktop.portal.Request", "Response",
                                        req_path, None, Gio.DBusSignalFlags.NONE, on_response)
        try:
            types = "".join(p.get_type_string() for p in params)
            args = GLib.Variant("(" + types + "a{sv})", tuple(p.unpack() for p in params) + (options,))
            self.bus.call_sync(PORTAL_BUS, PORTAL_PATH, iface, method, args, None,
                               Gio.DBusCallFlags.NONE, 30000, None)
            deadline = time.monotonic() + timeout
            while "code" not in reply and time.monotonic() < deadline:
                self._iterate(0.05)
        finally:
            self.bus.signal_unsubscribe(sub)
        if "code" not in reply:
            raise PortalError(f"{method}: timed out after {timeout}s waiting for the portal")
        if reply["code"] == 1:
            raise PortalError(f"{method}: the GNOME share dialog was cancelled")
        if reply["code"] != 0:
            raise PortalError(f"{method}: the portal refused the request (code {reply['code']})")
        return reply["results"]

    def _require_active(self):
        self._iterate(0)  # notice if sharing was stopped from the top bar
        if not self.active:
            raise PortalError("no active session; call start_session first and approve the dialog")

    def _require_writable(self):
        self._require_active()
        if self.read_only:
            raise PortalError("session is in read_only mode; input is blocked (call set_read_only(false) to allow)")

    def _notify(self, method, signature, values):
        self._require_writable()
        args = GLib.Variant(signature, (self.session, {}) + tuple(values))
        self.bus.call_sync(PORTAL_BUS, PORTAL_PATH, RD, method, args, None,
                           Gio.DBusCallFlags.NONE, 10000, None)

    # ---- persistent PipeWire capture pipeline ----

    def _on_new_sample(self, sink):
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK
        buf = sample.get_buffer()
        caps = sample.get_caps().get_structure(0)
        w, h = int(caps.get_value("width")), int(caps.get_value("height"))
        ok, info = buf.map(Gst.MapFlags.READ)
        if ok:
            try:
                rgb = bytes(info.data)
            finally:
                buf.unmap(info)
            with self._frame_cond:
                self._frame = (rgb, w, h, time.monotonic())
                self._frame_error = None
                self._frame_cond.notify_all()
        return Gst.FlowReturn.OK

    def _start_pipeline(self):
        """Start one background GStreamer pipeline feeding the latest RGB frame into memory."""
        self._stop_pipeline()
        if not Gst.is_initialized():
            Gst.init(None)
        target = f"target-object={int(self.serial)}" if self.serial is not None else f"path={int(self.node_id)}"
        # pipewiresrc closes the fd it is given, so hand it one duplicate and keep pw_fd intact.
        dup_fd = os.dup(self.pw_fd)
        desc = (
            f"pipewiresrc fd={dup_fd} {target} do-timestamp=true keepalive-time=100 ! "
            "videoconvert ! video/x-raw,format=RGB ! "
            "appsink name=sink max-buffers=1 drop=true sync=false emit-signals=true enable-last-sample=false"
        )
        try:
            pipeline = Gst.parse_launch(desc)
        except Exception:
            os.close(dup_fd)
            raise
        sink = pipeline.get_by_name("sink")
        sink.connect("new-sample", self._on_new_sample)
        ret = pipeline.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            pipeline.set_state(Gst.State.NULL)
            raise PortalError("failed to start persistent PipeWire GStreamer pipeline")
        self.pipeline = pipeline

    def _stop_pipeline(self):
        if self.pipeline is not None:
            try:
                self.pipeline.set_state(Gst.State.NULL)
            except Exception as e:
                log("pipeline stop:", e)
            self.pipeline = None
        with self._frame_cond:
            self._frame = None
            self._frame_error = None

    def _poll_pipeline_bus(self):
        if self.pipeline is None:
            return
        bus = self.pipeline.get_bus()
        if bus is None:
            return
        msg = bus.pop_filtered(Gst.MessageType.ERROR | Gst.MessageType.EOS)
        if msg is not None:
            if msg.type == Gst.MessageType.ERROR:
                err, _dbg = msg.parse_error()
                self._frame_error = f"PipeWire stream error: {err.message}"
            else:
                self._frame_error = "PipeWire stream ended (EOS)"

    def _release_local(self):
        self._stop_pipeline()
        if self.pw_fd is not None:
            try:
                os.close(self.pw_fd)
            except OSError:
                pass
        if self.closed_sub is not None and self.bus is not None:
            self.bus.signal_unsubscribe(self.closed_sub)
            self.closed_sub = None
        self.reset()

    # ---- session lifecycle ----

    def start(self, read_only=False):
        self._ensure_bus()
        self.read_only = bool(read_only)
        if self.active:
            mode = "read_only" if self.read_only else "read+write"
            return f"Session already active: monitor {self.width}x{self.height} ({mode})."
        self.stop()
        self.read_only = bool(read_only)
        try:
            res = self._request(RD, "CreateSession", [], {
                "session_handle_token": GLib.Variant("s", f"gnomedesktop{os.getpid()}")}, 30)
            self.session = str(res["session_handle"])
            self.closed_sub = self.bus.signal_subscribe(
                PORTAL_BUS, "org.freedesktop.portal.Session", "Closed", self.session, None,
                Gio.DBusSignalFlags.NONE, lambda *_: (log("portal session closed"), self._release_local()))
            # Keyboard (1) + pointer (2).
            self._request(RD, "SelectDevices", [GLib.Variant("o", self.session)],
                          {"types": GLib.Variant("u", 3)}, 30)
            # One monitor (1), cursor drawn into the image (2), persist_mode 0 = ask each session.
            self._request(SC, "SelectSources", [GLib.Variant("o", self.session)], {
                "types": GLib.Variant("u", 1), "multiple": GLib.Variant("b", False),
                "cursor_mode": GLib.Variant("u", 2), "persist_mode": GLib.Variant("u", 0)}, 30)
            # Shows GNOME's dialog; waits up to 60 s for approval.
            res = self._request(RD, "Start", [GLib.Variant("o", self.session), GLib.Variant("s", "")], {}, 60)
            streams = res.get("streams") or []
            if not streams:
                raise PortalError("the portal returned no monitor stream")
            self.node_id, props = streams[0]
            if props.get("size"):
                self.width, self.height = int(props["size"][0]), int(props["size"][1])
            self.serial = props.get("pipewire-serial")
            devices = res.get("devices", 0)
            fd_reply, fd_list = self.bus.call_with_unix_fd_list_sync(
                PORTAL_BUS, PORTAL_PATH, SC, "OpenPipeWireRemote",
                GLib.Variant("(oa{sv})", (self.session, {})), GLib.VariantType.new("(h)"),
                Gio.DBusCallFlags.NONE, 30000, None, None)
            self.pw_fd = fd_list.get(fd_reply.unpack()[0])  # returns a duplicate that we own
            self._start_pipeline()
        except Exception:
            self.stop()
            raise
        mode = "read_only (input blocked)" if self.read_only else "read+write"
        log(f"session started: node {self.node_id}, serial {self.serial}, {self.width}x{self.height}, {mode}")
        return (f"Session started ({mode}). Monitor resolution: {self.width}x{self.height}. "
                f"Granted devices: {devices} (1=keyboard, 2=pointer, 3=both). "
                "Persistent PipeWire capture stream is running. "
                "Mouse coordinates are monitor pixels, origin top-left.")

    def stop(self):
        had = self.session is not None
        if had and self.bus is not None:
            try:
                self.bus.call_sync(PORTAL_BUS, self.session, "org.freedesktop.portal.Session", "Close",
                                   None, None, Gio.DBusCallFlags.NONE, 5000, None)
            except GLib.Error as e:
                log("Session.Close:", e.message)
        self._release_local()
        return "Session stopped." if had else "No active session."

    def set_read_only(self, read_only):
        self.read_only = bool(read_only)
        return ("Read-only mode ENABLED: screenshots and ui_tree work; all mouse/keyboard input is blocked."
                if self.read_only else
                "Read-only mode DISABLED: mouse and keyboard input are allowed.")

    # ---- fast in-memory screenshot with optional region crop ----

    def screenshot(self, max_width=960, quality=65, region=None):
        self._require_active()
        max_width = max(64, int(max_width))
        quality = min(100, max(1, int(quality)))

        frame = self._latest_frame()
        rgb, w, h, ts = frame
        if self.width is None or self.height is None:
            self.width, self.height = w, h

        img = self._frame_image(frame)
        img, crop_box = self._crop_region(img, region)

        if img.width > max_width:
            scaled_h = max(1, round(img.height * max_width / img.width))
            img = img.resize((max_width, scaled_h), Image.Resampling.LANCZOS)

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality)
        age_ms = max(0, int((time.monotonic() - ts) * 1000))
        return buf.getvalue(), img.width, img.height, crop_box, age_ms

    def _latest_frame(self):
        """Return the newest in-memory PipeWire frame: (rgb_bytes, width, height, monotonic_ts)."""
        self._poll_pipeline_bus()
        if self.pipeline is None or self._frame_error is not None:
            # Attempt one clean pipeline restart if the stream dropped while session is still active.
            log("restarting PipeWire pipeline:", self._frame_error or "not running")
            self._start_pipeline()

        deadline = time.monotonic() + 5.0
        with self._frame_cond:
            while self._frame is None and time.monotonic() < deadline:
                self._poll_pipeline_bus()
                if self._frame_error:
                    raise PortalError(f"capture failed: {self._frame_error}")
                self._frame_cond.wait(timeout=0.2)
            frame = self._frame

        if frame is None:
            self._poll_pipeline_bus()
            raise PortalError("capture failed: " + (self._frame_error or "no frame received within 5 s"))
        return frame

    @staticmethod
    def _frame_image(frame):
        rgb, w, h, _ts = frame
        # GStreamer video/x-raw,format=RGB pads rows to 4-byte alignment; pass exact row stride to Pillow.
        stride = len(rgb) // h if h > 0 and len(rgb) >= w * h * 3 else w * 3
        return Image.frombytes("RGB", (w, h), rgb, "raw", "RGB", stride, 1)

    @staticmethod
    def _crop_region(img, region):
        """Crop img to region [x, y, w, h] (monitor pixels). Returns (image, crop_box or None)."""
        if region is None:
            return img, None
        if not isinstance(region, (list, tuple)) or len(region) != 4:
            raise ValueError("region must be [x, y, w, h] in monitor pixels")
        rx, ry, rw, rh = (float(v) for v in region)
        if rw <= 0 or rh <= 0:
            raise ValueError("region width and height must be positive")
        w, h = img.width, img.height
        x1 = max(0, min(w - 1, int(round(rx))))
        y1 = max(0, min(h - 1, int(round(ry))))
        x2 = max(x1 + 1, min(w, int(round(rx + rw))))
        y2 = max(y1 + 1, min(h, int(round(ry + rh))))
        return img.crop((x1, y1, x2, y2)), (x1, y1, x2 - x1, y2 - y1)

    # ---- local reflex: wait until the screen stops changing ----

    def _thumbnail(self, region=None):
        """Tiny 96x54 grayscale view of the latest frame (optionally cropped) for cheap comparisons."""
        img = self._frame_image(self._latest_frame())
        img, _box = self._crop_region(img, region)
        return img.convert("L").resize((96, 54), Image.Resampling.BILINEAR)

    @staticmethod
    def _frame_diff(a, b):
        """Mean absolute pixel difference (0-255) between two grayscale thumbnails."""
        return float(ImageStat.Stat(ImageChops.difference(a, b)).mean[0])

    def wait_for_stable(self, stable_ms=250, timeout=5.0, wait_for_change=False, region=None, threshold=2.0):
        """Poll the in-memory PipeWire frame about every 30 ms until the picture holds still.

        wait_for_change=True first waits until a frame differs from the previous one by at
        least the threshold, then waits for stillness. Returns a dict summary.
        """
        self._require_active()
        stable_ms = max(0.0, min(10000.0, float(stable_ms)))
        timeout = max(0.05, min(60.0, float(timeout)))
        threshold = max(0.0, float(threshold))
        wait_for_change = bool(wait_for_change)
        poll = 0.03

        start = time.monotonic()
        deadline = start + timeout
        prev = self._thumbnail(region)
        frames_checked = 1
        changed = False
        timed_out = False
        waiting_for_change = wait_for_change
        stable_since = start

        while True:
            now = time.monotonic()
            if not waiting_for_change and (now - stable_since) * 1000.0 >= stable_ms:
                break
            if now >= deadline:
                timed_out = True
                break
            time.sleep(min(poll, max(0.0, deadline - now)))
            cur = self._thumbnail(region)
            frames_checked += 1
            diff = self._frame_diff(prev, cur)
            prev = cur
            now = time.monotonic()
            if waiting_for_change:
                if diff >= threshold:
                    changed = True
                    waiting_for_change = False
                    stable_since = now  # stillness is measured from the moment the change appeared
                continue
            if diff >= threshold:
                changed = True
                stable_since = now  # something moved; restart the stillness window

        elapsed_ms = int(round((time.monotonic() - start) * 1000.0))
        return {
            "changed": changed,
            "elapsed_ms": elapsed_ms,
            "frames_checked": frames_checked,
            "timed_out": timed_out,
            "change_seen": (not waiting_for_change) if wait_for_change else None,
        }

    # ---- mouse & keyboard input ----

    def _validate_point(self, x, y):
        x, y = float(x), float(y)
        if self.width and self.height and not (0 <= x < self.width and 0 <= y < self.height):
            raise ValueError(f"({x:g}, {y:g}) is outside the {self.width}x{self.height} monitor")
        return x, y

    def mouse_move(self, x, y, duration=0.22):
        self._require_writable()
        x, y = self._validate_point(x, y)
        duration = max(0.0, min(2.0, float(duration)))
        if self.mouse_x is None and self.width and self.height:
            self.mouse_x, self.mouse_y = self.width / 2.0, self.height / 2.0
        if duration > 0 and self.mouse_x is not None:
            sx, sy = self.mouse_x, self.mouse_y
            dist = ((x - sx) ** 2 + (y - sy) ** 2) ** 0.5
            steps = max(2, min(40, int(dist / 25)))
            step_delay = duration / steps
            for i in range(1, steps + 1):
                t = i / steps
                e = t * t * (3.0 - 2.0 * t)  # smoothstep ease-in-out
                self._notify("NotifyPointerMotionAbsolute", "(oa{sv}udd)",
                             (self.node_id, sx + (x - sx) * e, sy + (y - sy) * e))
                if i < steps:
                    time.sleep(step_delay)
        else:
            self._notify("NotifyPointerMotionAbsolute", "(oa{sv}udd)", (self.node_id, x, y))
        self.mouse_x, self.mouse_y = x, y
        return f"Moved pointer to ({x:g}, {y:g})."

    def mouse_click(self, x, y, button="left", double=False, duration=0.22):
        if button not in BUTTONS:
            raise ValueError("button must be left, right or middle")
        self.mouse_move(x, y, duration=duration)  # duration=0 jumps straight there
        for i in range(2 if double else 1):
            if i:
                time.sleep(0.08)
            self._notify("NotifyPointerButton", "(oa{sv}iu)", (BUTTONS[button], 1))  # press
            self._notify("NotifyPointerButton", "(oa{sv}iu)", (BUTTONS[button], 0))  # release
        return f"{'Double-clicked' if double else 'Clicked'} {button} at ({float(x):g}, {float(y):g})."

    def mouse_drag(self, x1, y1, x2, y2, button="left", duration=0.35):
        if button not in BUTTONS:
            raise ValueError("button must be left, right or middle")
        self._require_writable()
        x1, y1 = self._validate_point(x1, y1)
        x2, y2 = self._validate_point(x2, y2)
        duration = max(0.02, min(3.0, float(duration)))
        # Jump to the stroke start so batched drags do not spend a glide getting there.
        self.mouse_move(x1, y1, duration=0)
        self._notify("NotifyPointerButton", "(oa{sv}iu)", (BUTTONS[button], 1))  # press
        try:
            # Give HTML5 canvases (AutoDraw etc.) a moment to register the press before moving.
            time.sleep(0.015)
            self.mouse_move(x2, y2, duration=duration)
            time.sleep(0.03)
        finally:
            self._notify("NotifyPointerButton", "(oa{sv}iu)", (BUTTONS[button], 0))  # always release
        return f"Dragged {button} from ({x1:g}, {y1:g}) to ({x2:g}, {y2:g})."

    def mouse_scroll(self, dx=0, dy=0):
        # Discrete steps. axis 0 = vertical (positive = down), axis 1 = horizontal (positive = right).
        self._require_writable()
        if int(dy):
            self._notify("NotifyPointerAxisDiscrete", "(oa{sv}ui)", (0, int(dy)))
        if int(dx):
            self._notify("NotifyPointerAxisDiscrete", "(oa{sv}ui)", (1, int(dx)))
        return f"Scrolled dx={int(dx)}, dy={int(dy)}."

    def _keysym(self, keysym, pressed):
        self._notify("NotifyKeyboardKeysym", "(oa{sv}iu)", (keysym, 1 if pressed else 0))

    def type_text(self, text):
        self._require_writable()
        s = str(text)
        for ch in s:
            self._keysym(char_to_keysym(ch), True)
            self._keysym(char_to_keysym(ch), False)
        return f"Typed {len(s)} characters."

    def key_press(self, keys):
        self._require_writable()
        keys = [keys] if isinstance(keys, str) else list(keys)
        if not keys:
            raise ValueError('keys must be a non-empty list, e.g. ["Control_L", "w"]')
        syms = [key_name_to_keysym(k) for k in keys]
        mods, main = syms[:-1], syms[-1]
        for m in mods:
            self._keysym(m, True)
        self._keysym(main, True)
        self._keysym(main, False)
        for m in reversed(mods):
            self._keysym(m, False)
        return "Pressed " + "+".join(keys) + "."

    # ---- clipboard & instant paste ----

    def clipboard_get(self):
        ensure_env()
        if not shutil.which("wl-paste"):
            raise PortalError("wl-paste is not installed; install wl-clipboard to use clipboard tools")
        p = subprocess.run(["wl-paste", "--no-newline"], capture_output=True, text=True, timeout=5)
        if p.returncode != 0:
            err = p.stderr.strip()
            if "Nothing is copied" in err or "No selection" in err:
                return ""
            raise PortalError(f"wl-paste failed: {err or f'exit {p.returncode}'}")
        return p.stdout

    def clipboard_set(self, text):
        ensure_env()
        if not shutil.which("wl-copy"):
            raise PortalError("wl-copy is not installed; install wl-clipboard to use clipboard tools")
        s = str(text)
        # Redirect stdout/stderr to DEVNULL so wl-copy's forked selection daemon does not hold pipes open.
        p = subprocess.run(["wl-copy"], input=s.encode("utf-8"),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        if p.returncode != 0:
            raise PortalError(f"wl-copy failed with exit code {p.returncode}")
        return f"Copied {len(s)} characters to Wayland clipboard."

    def paste_text(self, text):
        self._require_writable()
        s = str(text)
        self.clipboard_set(s)
        time.sleep(0.04)
        self.key_press(["Control_L", "v"])
        return f"Pasted {len(s)} characters via clipboard (Ctrl+V)."

    # ---- GNOME Accessibility Tree (AT-SPI2) ----

    def _collect_ui_nodes(self, max_depth=6, max_nodes=120, app_name=None, node_cap=400, prefer_active=True):
        """Walk the AT-SPI2 tree. Returns (nodes, selected_app_names, error_text_or_None)."""
        ensure_env()
        if Atspi is None:
            return [], [], ("AT-SPI2 Python bindings (gi.repository.Atspi 2.0) are not installed on this system. "
                            "Install at-spi2-core / python3-gobject to enable ui_tree.")
        max_depth = max(1, min(15, int(max_depth)))
        max_nodes = max(1, min(int(node_cap), int(max_nodes)))

        try:
            desktop = Atspi.get_desktop(0)
            app_count = desktop.get_child_count()
        except Exception as e:
            return [], [], (f"Could not read AT-SPI2 desktop tree: {e}. "
                            "Check that GNOME accessibility is enabled: "
                            "gsettings set org.gnome.desktop.interface toolkit-accessibility true")

        apps = []
        for i in range(app_count):
            try:
                app = desktop.get_child_at_index(i)
                if app is None:
                    continue
                name = (app.get_name() or "").strip()
                if app_name and app_name.lower() not in name.lower():
                    continue
                apps.append((name, app))
            except Exception:
                continue

        if not apps:
            return [], [], (f"No matching AT-SPI2 applications found"
                            + (f" for app_name={app_name!r}" if app_name else "")
                            + ". If apps are missing, enable GNOME accessibility with: "
                            "gsettings set org.gnome.desktop.interface toolkit-accessibility true")

        # When no app_name filter is given, prefer the app with an active/focused window.
        # gnome-shell's Main stage is almost always marked focused, so click_ui passes
        # prefer_active=False and searches every registered app instead.
        selected = apps
        if prefer_active and not app_name:
            active_apps = []
            for name, app in apps:
                try:
                    for ci in range(app.get_child_count()):
                        win = app.get_child_at_index(ci)
                        st = win.get_state_set() if win else None
                        if st and (st.contains(Atspi.StateType.ACTIVE) or st.contains(Atspi.StateType.FOCUSED)):
                            active_apps.append((name, app))
                            break
                except Exception:
                    continue
            if active_apps:
                selected = active_apps

        nodes = []
        flag_checks = (
            ("focused", Atspi.StateType.FOCUSED),
            ("active", Atspi.StateType.ACTIVE),
            ("editable", Atspi.StateType.EDITABLE),
            ("selected", Atspi.StateType.SELECTED),
            ("checked", Atspi.StateType.CHECKED),
            ("sensitive", Atspi.StateType.SENSITIVE),
        )

        def walk(obj, depth, app_label):
            if len(nodes) >= max_nodes or depth > max_depth:
                return
            try:
                role = obj.get_role_name() or ""
                name = (obj.get_name() or "").strip()
                st = obj.get_state_set()
                if depth > 0 and st is not None:
                    if not (st.contains(Atspi.StateType.SHOWING) and st.contains(Atspi.StateType.VISIBLE)):
                        return
                states = [label for label, flag in flag_checks if st is not None and st.contains(flag)]
                bbox = center = None
                try:
                    comp = obj.get_component_iface()
                    if comp is not None:
                        ext = comp.get_extents(Atspi.CoordType.SCREEN)
                        if ext.width > 0 and ext.height > 0:
                            bbox = [int(ext.x), int(ext.y), int(ext.width), int(ext.height)]
                            center = [int(ext.x + ext.width // 2), int(ext.y + ext.height // 2)]
                except Exception:
                    pass
                if depth > 0 and (role in INTERACTIVE_ROLES or (name and bbox is not None)):
                    entry = {"app": app_label, "depth": depth, "role": role}
                    if name:
                        entry["name"] = name[:120]
                    if states:
                        entry["states"] = states
                    if bbox is not None:
                        entry["bbox"] = bbox
                        entry["center"] = center
                    nodes.append(entry)
                child_count = obj.get_child_count()
            except Exception:
                return
            for idx in range(min(child_count, 200)):
                if len(nodes) >= max_nodes:
                    return
                try:
                    child = obj.get_child_at_index(idx)
                except Exception:
                    continue
                if child is not None:
                    walk(child, depth + 1, app_label)

        for name, app in selected:
            walk(app, 0, name or "unknown")

        return nodes, [n for n, _ in selected], None

    def ui_tree(self, max_depth=6, max_nodes=120, app_name=None):
        nodes, selected, err = self._collect_ui_nodes(max_depth, max_nodes, app_name)
        if err:
            return err
        header = f"AT-SPI2 UI tree: {len(nodes)} nodes from {len(selected)} app(s) ({', '.join(selected)})."
        note = ""
        if len(nodes) == 0:
            note = ("\nNote: No visible UI nodes were exposed. To expose full app trees (GTK, Chrome, Electron), "
                    "run: gsettings set org.gnome.desktop.interface toolkit-accessibility true")
        return header + note + ("\n" + json.dumps(nodes, ensure_ascii=False) if nodes else "")



    def click_ui(self, query, role=None, app_name=None, button="left", double=False, duration=0.0):
        """Find a named accessible element and click its center. No screenshot needed."""
        self._require_writable()
        query = str(query or "").strip()
        if not query:
            raise ValueError("query must be a non-empty UI name to look for")
        if button not in BUTTONS:
            raise ValueError("button must be left, right or middle")

        nodes, selected, err = self._collect_ui_nodes(
            max_depth=12, max_nodes=600, app_name=app_name, node_cap=600, prefer_active=False)
        if err:
            raise PortalError(err)

        q = query.lower()
        role_q = str(role).strip().lower() if role else None
        candidates = []
        named = []
        for node in nodes:
            name = (node.get("name") or "").strip()
            bbox = node.get("bbox")
            if not name or not bbox or len(bbox) != 4:
                continue
            if not (bbox[2] > 0 and bbox[3] > 0):
                continue
            named.append(node)
            nl = name.lower()
            if nl == q:
                quality = 0  # exact
            elif nl.startswith(q):
                quality = 1
            elif q in nl:
                quality = 2
            else:
                continue
            role_miss = 0
            if role_q and role_q not in (node.get("role") or "").lower():
                role_miss = 1
            cx, cy = node.get("center") or [bbox[0] + bbox[2] // 2, bbox[1] + bbox[3] // 2]
            offscreen = 0
            if self.width and self.height and not (0 <= cx < self.width and 0 <= cy < self.height):
                offscreen = 1
            candidates.append((role_miss, quality, offscreen, len(nl), node, cx, cy))

        if not candidates:
            scored = []
            for node in named:
                ratio = difflib.SequenceMatcher(None, q, node["name"].lower()).ratio()
                scored.append((ratio, node))
            scored.sort(key=lambda t: t[0], reverse=True)
            hints = []
            for _ratio, node in scored[:6]:
                hints.append(f"{node.get('app')}/{node.get('role')}: {node['name']!r}")
            where = f" in app {app_name!r}" if app_name else (f" in {', '.join(selected)}" if selected else "")
            hint = (" Closest named nodes: " + "; ".join(hints)) if hints else " No named on-screen nodes were exposed."
            raise PortalError(f"click_ui found no match for {query!r}{where}.{hint}")

        candidates.sort(key=lambda t: (t[0], t[1], t[2], t[3]))
        _rm, quality, _off, _ln, best, cx, cy = candidates[0]
        cx, cy = self._validate_point(cx, cy)
        clicked = self.mouse_click(cx, cy, button=button, double=bool(double), duration=duration)
        kind = ("exact", "starts-with", "substring")[quality]
        return (f"click_ui matched {kind} {best.get('name')!r} "
                f"(app={best.get('app')}, role={best.get('role')}) at ({cx:g}, {cy:g}). {clicked}")

# ---- MCP tool definitions ----

def schema(props=None, required=None):
    return {"type": "object", "properties": props or {}, "required": required or []}


XY = {
    "x": {"type": "number", "description": "Monitor pixel x (0 = left edge)"},
    "y": {"type": "number", "description": "Monitor pixel y (0 = top edge)"},
}

AFTER_PROPS = {
    "screenshot_after": {"type": "boolean", "default": False,
                         "description": "If true, wait screenshot_delay and append an updated screenshot."},
    "screenshot_delay": {"type": "number", "default": 0.15,
                         "description": "Seconds to wait before screenshot_after (0-5)."},
}

TOOLS = [
    {"name": "start_session",
     "inputSchema": schema({"read_only": {"type": "boolean", "default": False,
                                          "description": "If true, allow screenshots/ui_tree only and block all input."}}),
     "description": "Ask GNOME to share one monitor plus keyboard and pointer, and start the persistent PipeWire "
                    "capture stream. Shows GNOME's share dialog (waits up to 60 s). Call this first."},
    {"name": "stop_session", "inputSchema": schema(),
     "description": "End screen sharing, stop the PipeWire pipeline, and release input control."},
    {"name": "set_read_only",
     "inputSchema": schema({"read_only": {"type": "boolean", "description": "True to lock out all input; false to allow."}},
                           ["read_only"]),
     "description": "Toggle read-only mode. When enabled, screenshots and ui_tree work while all input is blocked."},
    {"name": "screenshot", "inputSchema": schema({
        "max_width": {"type": "integer", "default": 960, "description": "Downscale if wider"},
        "quality": {"type": "integer", "default": 65, "description": "JPEG quality 1-100"},
        "region": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4,
                   "description": "Optional crop [x, y, w, h] in monitor pixels before downscaling."}}),
     "description": "Grab the latest monitor frame from the persistent PipeWire stream as JPEG (~10-30 ms). "
                    "Reports the real monitor resolution; mouse coordinates use monitor pixels."},
    {"name": "mouse_move", "inputSchema": schema(dict(
        XY, duration={"type": "number", "default": 0.22,
                      "description": "Glide duration in seconds (0-2). 0 jumps instantly with no sleep."}),
        ["x", "y"]),
     "description": "Move the pointer to monitor pixel (x, y). duration=0 jumps instantly; otherwise a smooth glide."},
    {"name": "mouse_click", "inputSchema": schema(dict(
        XY, button={"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
        double={"type": "boolean", "default": False},
        duration={"type": "number", "default": 0.22,
                  "description": "Glide duration in seconds (0-2). 0 jumps instantly before clicking."},
        **AFTER_PROPS), ["x", "y"]),
     "description": "Move to (x, y) and click. Pass duration=0 to jump instantly instead of gliding."},
    {"name": "mouse_drag", "inputSchema": schema(dict(
        x1={"type": "number", "description": "Start monitor pixel x"},
        y1={"type": "number", "description": "Start monitor pixel y"},
        x2={"type": "number", "description": "End monitor pixel x"},
        y2={"type": "number", "description": "End monitor pixel y"},
        button={"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
        duration={"type": "number", "default": 0.35, "description": "Drag glide duration in seconds (0.02-3)."},
        **AFTER_PROPS), ["x1", "y1", "x2", "y2"]),
     "description": "Jump to (x1, y1), press button, glide to (x2, y2), and release. "
                    "A short pause after the press keeps canvas strokes from dropping their first pixel."},
    {"name": "mouse_scroll", "inputSchema": schema(dict(
        dx={"type": "integer", "default": 0}, dy={"type": "integer", "default": 0}, **AFTER_PROPS)),
     "description": "Scroll in discrete steps. dy>0 scrolls down, dx>0 scrolls right."},
    {"name": "type_text", "inputSchema": schema(dict(
        text={"type": "string"}, **AFTER_PROPS), ["text"]),
     "description": "Type a string of text via keysyms (Unicode supported). For long text, prefer paste_text."},
    {"name": "paste_text", "inputSchema": schema(dict(
        text={"type": "string"}, **AFTER_PROPS), ["text"]),
     "description": "Copy text to the Wayland clipboard and press Ctrl+V for instant pasting."},
    {"name": "key_press", "inputSchema": schema(dict(
        keys={"type": "array", "items": {"type": "string"}}, **AFTER_PROPS), ["keys"]),
     "description": 'Press a key or chord, modifiers first, e.g. ["Control_L", "w"], ["Return"], ["Alt_L", "Tab"].'},
    {"name": "run_actions", "inputSchema": schema(dict(
        actions={"type": "array", "items": {"type": "object"},
                 "description": "Ordered list of action dicts: mouse_move, mouse_click (duration allowed), mouse_drag, "
                                "mouse_scroll, type_text, paste_text, key_press, wait (seconds 0-10), "
                                "wait_for_stable, click_ui, or screenshot."},
        **AFTER_PROPS), ["actions"]),
     "description": "Execute a batch of actions in a single MCP round-trip for much faster multi-step workflows."},
    {"name": "ui_tree", "inputSchema": schema({
        "max_depth": {"type": "integer", "default": 6, "description": "Maximum tree depth (1-15)."},
        "max_nodes": {"type": "integer", "default": 120, "description": "Maximum nodes returned (1-400)."},
        "app_name": {"type": "string", "description": "Optional case-insensitive substring filter on app name."}}),
     "description": "Inspect the GNOME Accessibility Tree (AT-SPI2) for exact UI roles, names, states, and screen "
                    "bounding boxes + centers."},
    {"name": "wait_for_stable", "inputSchema": schema({
        "stable_ms": {"type": "number", "default": 250,
                      "description": "How long consecutive frames must stay below threshold, in milliseconds."},
        "timeout": {"type": "number", "default": 5.0, "description": "Maximum seconds to wait."},
        "wait_for_change": {"type": "boolean", "default": False,
                            "description": "If true, first wait until the screen changes, then wait for stillness."},
        "region": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4,
                   "description": "Optional crop [x, y, w, h] in monitor pixels to watch."},
        "threshold": {"type": "number", "default": 2.0,
                      "description": "Mean absolute grayscale difference (0-255) that counts as a change."},
        "screenshot_after": {"type": "boolean", "default": False},
        "max_width": {"type": "integer", "default": 960},
        "quality": {"type": "integer", "default": 65}}),
     "description": "Local reflex: watch the in-memory PipeWire stream until the screen (or a region) stops changing, "
                    "then return changed, elapsed_ms, frames_checked, and timed_out. No screenshot round-trip needed."},
    {"name": "click_ui", "inputSchema": schema(dict(
        query={"type": "string", "description": "Accessible name to find, matched case-insensitively."},
        role={"type": "string", "description": "Optional role to prefer, e.g. 'push button' or 'link'."},
        app_name={"type": "string", "description": "Optional case-insensitive app name filter."},
        button={"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
        double={"type": "boolean", "default": False},
        duration={"type": "number", "default": 0.0,
                  "description": "Pointer move duration before the click. 0 jumps instantly."},
        **AFTER_PROPS), ["query"]),
     "description": "Find a named UI element through GNOME AT-SPI2 and click its center. "
                    "Prefers exact name, then starts-with, then substring, and prefers a matching role. "
                    "Blocked in read_only mode. Needs an active session."},
    {"name": "clipboard_get", "inputSchema": schema(),
     "description": "Read the current Wayland clipboard text using wl-paste."},
    {"name": "clipboard_set", "inputSchema": schema({"text": {"type": "string"}}, ["text"]),
     "description": "Write text to the Wayland clipboard using wl-copy."},
]


def _screenshot_blocks(s, max_width=960, quality=65, region=None):
    jpeg, w, h, crop_box, age_ms = s.screenshot(max_width, quality, region)
    parts = [f"Monitor resolution: {s.width}x{s.height} (mouse coordinates use these pixels)."]
    if crop_box is not None:
        cx, cy, cw, ch = crop_box
        parts.append(f"Cropped region: x={cx}, y={cy}, w={cw}, h={ch}.")
    parts.append(f"Returned image: {w}x{h} (frame age {age_ms} ms).")
    return [
        {"type": "text", "text": " ".join(parts)},
        {"type": "image", "data": base64.b64encode(jpeg).decode("ascii"), "mimeType": "image/jpeg"},
    ]


def _maybe_append_screenshot(s, a, blocks):
    if bool(a.get("screenshot_after", False)):
        delay = max(0.0, min(5.0, float(a.get("screenshot_delay", 0.15))))
        if delay > 0:
            time.sleep(delay)
        blocks.extend(_screenshot_blocks(s, a.get("max_width", 960), a.get("quality", 65), a.get("region")))
    return blocks


def _stable_summary(info):
    text = (f"wait_for_stable: changed={str(info['changed']).lower()}, "
            f"elapsed_ms={info['elapsed_ms']}, frames_checked={info['frames_checked']}, "
            f"timed_out={str(info['timed_out']).lower()}")
    if info.get("change_seen") is False:
        text += ", change_seen=false"
    return text


def _run_batch(s, a):
    actions = a.get("actions")
    if not isinstance(actions, list):
        raise ValueError("actions must be a list of action objects")
    if not actions:
        return [{"type": "text", "text": "No actions provided."}]
    summaries = []
    images = []
    for idx, step in enumerate(actions, 1):
        if not isinstance(step, dict) or "action" not in step:
            raise ValueError(f"step {idx}: each action must be an object with an 'action' field")
        act = step["action"]
        if act == "mouse_move":
            msg = s.mouse_move(step["x"], step["y"], step.get("duration", 0.22))
        elif act == "mouse_click":
            msg = s.mouse_click(step["x"], step["y"], step.get("button", "left"), bool(step.get("double", False)),
                                step.get("duration", 0.22))
        elif act == "mouse_drag":
            msg = s.mouse_drag(step["x1"], step["y1"], step["x2"], step["y2"],
                               step.get("button", "left"), step.get("duration", 0.35))
        elif act == "mouse_scroll":
            msg = s.mouse_scroll(step.get("dx", 0), step.get("dy", 0))
        elif act == "type_text":
            msg = s.type_text(step["text"])
        elif act == "paste_text":
            msg = s.paste_text(step["text"])
        elif act == "key_press":
            msg = s.key_press(step["keys"])
        elif act == "wait":
            secs = max(0.0, min(10.0, float(step.get("seconds", 0.5))))
            time.sleep(secs)
            msg = f"Waited {secs:g}s."
        elif act == "screenshot":
            shot = _screenshot_blocks(s, step.get("max_width", 960), step.get("quality", 65), step.get("region"))
            msg = shot[0]["text"]
            images.append(shot[1])
        elif act == "wait_for_stable":
            info = s.wait_for_stable(step.get("stable_ms", 250), step.get("timeout", 5.0),
                                     bool(step.get("wait_for_change", False)), step.get("region"),
                                     step.get("threshold", 2.0))
            msg = _stable_summary(info)
            if bool(step.get("screenshot_after", False)):
                shot = _screenshot_blocks(s, step.get("max_width", 960), step.get("quality", 65))
                images.append(shot[1])
        elif act == "click_ui":
            msg = s.click_ui(step["query"], step.get("role"), step.get("app_name"),
                             step.get("button", "left"), bool(step.get("double", False)),
                             step.get("duration", 0.0))
            if bool(step.get("screenshot_after", False)):
                delay = max(0.0, min(5.0, float(step.get("screenshot_delay", 0.15))))
                if delay > 0:
                    time.sleep(delay)
                shot = _screenshot_blocks(s, step.get("max_width", 960), step.get("quality", 65))
                images.append(shot[1])
        else:
            raise ValueError(f"step {idx}: unknown action {act!r}")
        summaries.append(f"{idx}. {msg}")

    if bool(a.get("screenshot_after", False)):
        delay = max(0.0, min(5.0, float(a.get("screenshot_delay", 0.15))))
        if delay > 0:
            time.sleep(delay)
        shot = _screenshot_blocks(s)
        summaries.append(f"Final screenshot: {shot[0]['text']}")
        images.append(shot[1])

    return [{"type": "text", "text": "\n".join(summaries)}] + images


def call_tool(s, name, a):
    """Run one tool and return the MCP content list."""
    if name == "start_session":
        return [{"type": "text", "text": s.start(bool(a.get("read_only", False)))}]
    if name == "stop_session":
        return [{"type": "text", "text": s.stop()}]
    if name == "set_read_only":
        return [{"type": "text", "text": s.set_read_only(bool(a["read_only"]))}]
    if name == "screenshot":
        return _screenshot_blocks(s, a.get("max_width", 960), a.get("quality", 65), a.get("region"))
    if name == "mouse_move":
        return [{"type": "text", "text": s.mouse_move(a["x"], a["y"], a.get("duration", 0.22))}]
    if name == "mouse_click":
        text = s.mouse_click(a["x"], a["y"], a.get("button", "left"), bool(a.get("double", False)),
                             a.get("duration", 0.22))
        return _maybe_append_screenshot(s, a, [{"type": "text", "text": text}])
    if name == "mouse_drag":
        text = s.mouse_drag(a["x1"], a["y1"], a["x2"], a["y2"],
                            a.get("button", "left"), a.get("duration", 0.35))
        return _maybe_append_screenshot(s, a, [{"type": "text", "text": text}])
    if name == "mouse_scroll":
        text = s.mouse_scroll(a.get("dx", 0), a.get("dy", 0))
        return _maybe_append_screenshot(s, a, [{"type": "text", "text": text}])
    if name == "type_text":
        text = s.type_text(a["text"])
        return _maybe_append_screenshot(s, a, [{"type": "text", "text": text}])
    if name == "paste_text":
        text = s.paste_text(a["text"])
        return _maybe_append_screenshot(s, a, [{"type": "text", "text": text}])
    if name == "key_press":
        text = s.key_press(a["keys"])
        return _maybe_append_screenshot(s, a, [{"type": "text", "text": text}])
    if name == "run_actions":
        return _run_batch(s, a)
    if name == "ui_tree":
        text = s.ui_tree(a.get("max_depth", 6), a.get("max_nodes", 120), a.get("app_name"))
        return [{"type": "text", "text": text}]
    if name == "wait_for_stable":
        info = s.wait_for_stable(a.get("stable_ms", 250), a.get("timeout", 5.0),
                                 bool(a.get("wait_for_change", False)), a.get("region"),
                                 a.get("threshold", 2.0))
        blocks = [{"type": "text", "text": _stable_summary(info)}]
        if bool(a.get("screenshot_after", False)):
            blocks.extend(_screenshot_blocks(s, a.get("max_width", 960), a.get("quality", 65), a.get("region")))
        return blocks
    if name == "click_ui":
        text = s.click_ui(a["query"], a.get("role"), a.get("app_name"),
                          a.get("button", "left"), bool(a.get("double", False)), a.get("duration", 0.0))
        return _maybe_append_screenshot(s, a, [{"type": "text", "text": text}])
    if name == "clipboard_get":
        return [{"type": "text", "text": s.clipboard_get()}]
    if name == "clipboard_set":
        return [{"type": "text", "text": s.clipboard_set(a["text"])}]
    raise KeyError(name)


def main():
    ensure_env()
    Gst.init(None)
    session = ScreenSession()

    def send(msg):
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()

    def error(mid, code, message):
        send({"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}})

    try:
        for line in sys.stdin:
            if not line.strip():
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                error(None, -32700, "Parse error")
                continue
            mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
            if mid is None:
                continue  # notification (e.g. notifications/initialized): no reply
            if method == "initialize":
                wanted = params.get("protocolVersion")
                result = {"protocolVersion": wanted if isinstance(wanted, str) else "2025-06-18",
                          "capabilities": {"tools": {"listChanged": False}},
                          "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION}}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                name = params.get("name")
                arguments = params.get("arguments") or {}
                try:
                    content = call_tool(session, name, arguments)
                    audit_log(name, arguments, status="ok")
                    result = {"content": content, "isError": False}
                except KeyError as e:
                    audit_log(str(name), arguments, status="unknown_tool", error_msg=str(e))
                    error(mid, -32602, f"Unknown tool: {e}")
                    continue
                except Exception as e:  # tool failure: tell the client, keep serving
                    log(f"{name} failed: {e}")
                    audit_log(str(name), arguments, status="error", error_msg=str(e))
                    result = {"content": [{"type": "text", "text": f"Error: {e}"}], "isError": True}
            else:
                error(mid, -32601, f"Method not found: {method}")
                continue
            send({"jsonrpc": "2.0", "id": mid, "result": result})
    finally:
        session.stop()  # stdin closed: stop sharing so the top-bar indicator goes away


if __name__ == "__main__":
    main()
