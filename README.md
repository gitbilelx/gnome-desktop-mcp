# gnome-desktop-mcp

A local [MCP](https://modelcontextprotocol.io/) server that lets AI agents see and control your GNOME Wayland desktop.

- Capture a monitor and control the mouse and keyboard.
- Find and click app buttons and fields through accessibility (AT-SPI2).
- Read and write the clipboard, or run several actions in one call.

## Quick install (no Python needed)

1. Download `gnome-desktop-mcp-x86_64` from the [latest release](https://github.com/gitbilelx/gnome-desktop-mcp/releases/latest).
2. Make it executable: `chmod +x gnome-desktop-mcp-x86_64`
3. Point your MCP client at it:

```json
{"mcpServers": {"gnome-desktop": {"command": "/path/to/gnome-desktop-mcp-x86_64", "args": []}}}
```

The binary bundles Python and its Python packages, but still uses the GStreamer and PipeWire libraries that GNOME desktops already ship (plus `xdg-desktop-portal-gnome`). The clipboard tools also need `wl-clipboard` (`wl-copy` / `wl-paste`). Built for x86_64 on Ubuntu 22.04, so it runs on most current GNOME distros.

## How it stays safe

- **You approve each session.** Screen capture and input start only after you approve GNOME's share dialog. GNOME shows an indicator while sharing; stop anytime from there or with `stop_session`.
- **Runs locally.** No root, no network, no telemetry.
- **Read-only mode** blocks mouse and keyboard input. The client can turn it off, so it's a guardrail, not a security boundary.
- **Audit log** records every tool call, but not the contents of typed, pasted, or clipboard text.

Connect only clients you trust. `ui_tree`, `clipboard_get`, and `clipboard_set` also work without a sharing session and in read-only mode.

## Install

Requires GNOME on Wayland, Python 3.9+, PipeWire, and xdg-desktop-portal-gnome.

**Fedora**

```bash
sudo dnf install python3 python3-gobject gstreamer1 gstreamer1-plugins-base pipewire-gstreamer python3-pillow wl-clipboard at-spi2-core xdg-desktop-portal-gnome
```

**Ubuntu / Debian**

```bash
sudo apt install python3 python3-gi gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 gstreamer1.0-plugins-base gstreamer1.0-pipewire python3-pil wl-clipboard at-spi2-core gir1.2-atspi-2.0 xdg-desktop-portal-gnome
```

**Arch Linux**

```bash
sudo pacman -S --needed python python-gobject gstreamer gst-plugins-base gst-plugin-pipewire python-pillow wl-clipboard at-spi2-core xdg-desktop-portal-gnome
```

Then download the server (it runs directly, with no Python packages to install):

```bash
git clone https://github.com/gitbilelx/gnome-desktop-mcp
```

## Connect it

Add this to your MCP client, replacing the path with the absolute path on your computer. Run the client within your GNOME session.

```json
{"mcpServers": {"gnome-desktop": {"command": "python3", "args": ["/path/to/gnome-desktop-mcp/gnome_desktop_mcp.py"]}}}
```

- **Claude Desktop:** `~/.config/Claude/claude_desktop_config.json` (restart Claude Desktop afterwards)
- **Cursor:** `~/.cursor/mcp.json`
- **VS Code:** `.vscode/mcp.json`, with the top-level key changed from `mcpServers` to `servers`

Claude Code:

```bash
claude mcp add --transport stdio --scope user gnome-desktop -- /usr/bin/python3 /path/to/gnome-desktop-mcp/gnome_desktop_mcp.py
```

Ask your client to call `start_session` and approve GNOME's share dialog. Mouse coordinates are monitor pixels from the top-left. If `ui_tree` finds nothing, run `gsettings set org.gnome.desktop.interface toolkit-accessibility true` and reopen your apps.

## Tools

| Tool | What it does |
|---|---|
| `start_session` | Start sharing after you approve GNOME's dialog (`read_only` optional) |
| `stop_session` | Stop sharing and release control |
| `set_read_only` | Turn read-only mode on or off |
| `screenshot` | Capture the shared monitor or a region |
| `mouse_move` | Move the pointer |
| `mouse_click` | Click or double-click |
| `mouse_drag` | Drag between two points |
| `mouse_scroll` | Scroll up, down, left, or right |
| `type_text` | Type text |
| `paste_text` | Paste text through the clipboard |
| `key_press` | Press a key or keyboard shortcut |
| `run_actions` | Run several actions in one call |
| `ui_tree` | List app controls and their positions |
| `click_ui` | Click a control by name |
| `wait_for_stable` | Wait until the screen stops changing |
| `clipboard_get` | Read clipboard text |
| `clipboard_set` | Write clipboard text |

Set `GNOME_DESKTOP_MCP_AUDIT_LOG` to change the audit log location (default: `~/.local/state/gnome-desktop-mcp/audit.log`, or under `$XDG_STATE_HOME`).

## License

MIT — see [LICENSE](LICENSE).
