<img width="1000" height="420" alt="image_cead0f71" src="https://github.com/user-attachments/assets/7f565c0b-4067-472c-ae68-11f258274412" />
[![PyPI version](https://shields.io)](https://pypi.org)
[![Python 3.11+](https://shields.io)](https://python.org)
[![License: MIT](https://shields.io)](https://opensource.org)
# win-agent-mcp

Windows 11 desktop control **MCP (Model Context Protocol)** server built with `mcp` v2 (`MCPServer`).

Unlike blind coordinate-click MCP servers, `win-agent-mcp` combines three things:

1. **Visible feedback:** A transparent, click-through, topmost virtual cursor overlay animates to the target with an ease-out curve and ripple effect, then flashes **green** (verified) or **orange** (unverified).
2. **Mouse-free first clicking:** Tries UI Automation patterns (`Invoke`, `Toggle`, `SelectionItem`, `ExpandCollapse`, `LegacyIAccessible.DoDefaultAction`) and targeted child-HWND `PostMessage` before ever touching the real mouse. Physical input (`SendInput` + instant cursor restore) is strictly opt-in via `allow_mouse_fallback=True`.
3. **Result verification:** Hides the overlay cleanly around every capture and checks before/after pixel diffs (`local_changed_pct`, `global_changed_pct`, `bbox`), window title/focus changes, and UI Automation state changes.

> **Platform:** Windows 11 (Python 3.11+). Uses Win32, UI Automation, and `tkinter`.

---

## Install

### Option 1: From PyPI (Recommended)

Run directly with `uvx` (no manual cloning required):

```bash
claude mcp add win-agent -- uvx win-agent-mcp
```

Or install globally with `pip`:

```bash
pip install win-agent-mcp
claude mcp add win-agent -- win-agent-mcp
```

### Option 2: Claude Desktop / Cursor (`mcp_config.json`)

Add this to your MCP client configuration file:

```json
{
  "mcpServers": {
    "win-agent": {
      "command": "uvx",
      "args": ["win-agent-mcp"]
    }
  }
}
```

### Option 3: Local clone (Development)

```bash
git clone https://github.com
cd win-agent-mcp
uv sync
claude mcp add win-agent -- uv --directory "\$PWD" run win-agent-mcp
```
---

## Tools

| Tool | Description |
| --- | --- |
| `screenshot()` | Hides the overlay, captures the screen to a temporary `screen.png`, and returns its path, size, and virtual screen bounds. |
| `inspect_point(x, y)` | Inspects the child HWND class and UI Automation element hierarchy + supported zero-mouse patterns at `(x, y)`. |
| `click(x, y, button="left", double=False, allow_mouse_fallback=False)` | Animates the virtual cursor, attempts mouse-free UIA/PostMessage clicking (or opt-in `SendInput` + instant cursor restore), and returns verification metrics as JSON. |
| `type_text(text, literal=True)` | Types into the currently focused UI element (`literal=True` escapes special `pywinauto` key characters). |
| `press_key(key)` | Presses a key (e.g. `ENTER`, `TAB`, `ESC`, `BACKSPACE`) on the focused element. |

---

## How Click Fallback Works

1. **UIA pattern chain (zero mouse movement):** Queries `UIAElementInfo.from_point(x, y)` directly and walks up to 6 ancestor elements trying `Invoke`, `Toggle`, `SelectionItem`, `ExpandCollapse`, and `LegacyIAccessible.DoDefaultAction`.
2. **Targeted child-HWND `PostMessage` (zero mouse movement):** Uses `WindowFromPoint((x, y))` while the overlay is hidden and posts `WM_MOUSEMOVE` + button down/up messages.
3. **Opt-in `SendInput` + restore:** Only runs when `allow_mouse_fallback=True`. Moves the real cursor, clicks, and immediately restores the original cursor position.

---

## Limitations

- Electron, Chromium, Canvas, games, and some UWP apps intentionally ignore `PostMessage` and expose incomplete UIA patterns; these may require `allow_mouse_fallback=True`.
- Windows UIPI blocks input to elevated (Administrator) windows unless the MCP server runs with the same privilege level.
- Keyboard shortcuts (`hotkey`), `scroll`, `drag`, window management (`list_windows` / `focus_window`), and standalone `.exe` packaging are planned next.

---

## License

MIT
