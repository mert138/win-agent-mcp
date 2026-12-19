from __future__ import annotations

import asyncio
import atexit
import contextlib
import ctypes
from ctypes import wintypes
import json
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
import tkinter as tk
from typing import Any, Literal

# COM'u MTA (0) modunda başlat; comtypes/pywinauto import edilmeden ÖNCE ayarlanmalı.
sys.coinit_flags = 0

import comtypes
from mcp.server.mcpserver import MCPServer
from PIL import Image, ImageChops, ImageGrab, ImageStat
import pyautogui
from pywinauto import uia_defines as uia_defs
from pywinauto.controls.uiawrapper import UIAWrapper
from pywinauto.uia_element_info import UIAElementInfo
import win32api
import win32con
import win32gui


# ── DPI Farkındalığı (Windows 11 125%/150% ölçekleme uyumu) ──
def _enable_dpi_awareness() -> None:
    try:
        # Per-Monitor DPI Aware v2 (-4)
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


_enable_dpi_awareness()

mcp = MCPServer("win-agent")
DEFAULT_SCREENSHOT_PATH = Path(tempfile.gettempdir()) / "win-agent-mcp" / "screen.png"


# ── COM Yardımcıları (Thread başına bir kez MTA başlat, singleton pointer ölmesin) ──
_com_tls = threading.local()


@contextlib.contextmanager
def _ensure_com():
    if not getattr(_com_tls, "initialized", False):
        try:
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        except OSError:
            # Bu thread'de COM zaten farklı bir modda başlatılmış olabilir.
            pass
        _com_tls.initialized = True
    yield


# ── Ekran Metrikleri ──
def _get_virtual_screen_bounds() -> tuple[int, int, int, int]:
    user32 = ctypes.windll.user32
    vx = int(user32.GetSystemMetrics(win32con.SM_XVIRTUALSCREEN))
    vy = int(user32.GetSystemMetrics(win32con.SM_YVIRTUALSCREEN))
    vw = int(user32.GetSystemMetrics(win32con.SM_CXVIRTUALSCREEN))
    vh = int(user32.GetSystemMetrics(win32con.SM_CYVIRTUALSCREEN))
    if vw <= 0 or vh <= 0:
        w, h = pyautogui.size()
        return 0, 0, int(w), int(h)
    return vx, vy, vw, vh


# ── Overlay (Şeffaf, Topmost, Tıklamayı Geçiren, Beyaz Ekran Sorunsuz) ──
_TRANSPARENT_HEX = "#010203"
_TRANSPARENT_COLORREF = 0x00030201  # Win32 COLORREF = 0x00BBGGRR
_GA_ROOT = 2
_LWA_COLORKEY = 0x00000001


class OverlayManager:
    """Sanal imleç ve tıklama dalgalanması overlay yöneticisi.

    - Beyaz ekran sorununu önlemek için `withdraw/deiconify` yerine
      `ShowWindow(SW_HIDE)` / `ShowWindow(SW_SHOWNOACTIVATE)` kullanır.
    - Her gösterimde `WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW`
      ve `LWA_COLORKEY` özniteliklerini garanti altına alır.
    - `threading.Event` senkronizasyonu ile ekran görüntüsü / fark ölçümü
      öncesinde overlay'in gerçekten gizlendiğini doğrular.
    """

    def __init__(self) -> None:
        self._root: tk.Tk | None = None
        self._canvas: tk.Canvas | None = None
        self._hwnd: int | None = None
        self._ready = threading.Event()
        self._queue: queue.Queue[tuple[Any, ...]] = queue.Queue()
        self._vx = 0
        self._vy = 0
        self._cursor_x = 0.0
        self._cursor_y = 0.0
        self._anim_after_id: str | None = None
        self._clear_after_id: str | None = None
        self._thread = threading.Thread(target=self._run, daemon=True, name="win-agent-overlay")

    def start(self) -> None:
        if not self._thread.is_alive():
            self._thread.start()

    def wait_ready(self, timeout: float = 2.0) -> bool:
        return self._ready.wait(timeout=timeout)

    def _apply_window_styles(self) -> None:
        if not self._hwnd:
            return
        try:
            ex_style = win32gui.GetWindowLong(self._hwnd, win32con.GWL_EXSTYLE)
            required = (
                win32con.WS_EX_LAYERED
                | win32con.WS_EX_TRANSPARENT
                | win32con.WS_EX_NOACTIVATE
                | win32con.WS_EX_TOOLWINDOW
            )
            if (ex_style & required) != required:
                win32gui.SetWindowLong(self._hwnd, win32con.GWL_EXSTYLE, ex_style | required)
            ctypes.windll.user32.SetLayeredWindowAttributes(
                self._hwnd, _TRANSPARENT_COLORREF, 255, _LWA_COLORKEY
            )
            win32gui.SetWindowPos(
                self._hwnd,
                win32con.HWND_TOPMOST,
                self._vx,
                self._vy,
                0,
                0,
                win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE | win32con.SWP_NOMOVE,
            )
        except Exception as e:
            print(f"[overlay] style error: {e}", file=sys.stderr)

    def _run(self) -> None:
        root: tk.Tk | None = None
        try:
            vx, vy, vw, vh = _get_virtual_screen_bounds()
            self._vx, self._vy = vx, vy
            self._cursor_x = vx + vw / 2
            self._cursor_y = vy + vh / 2

            root = tk.Tk()
            root.overrideredirect(True)
            root.attributes("-topmost", True)
            root.attributes("-transparentcolor", _TRANSPARENT_HEX)
            root.configure(bg=_TRANSPARENT_HEX)
            root.geometry(f"{vw}x{vh}+{vx}+{vy}")

            canvas = tk.Canvas(
                root,
                bg=_TRANSPARENT_HEX,
                highlightthickness=0,
                bd=0,
                width=vw,
                height=vh,
            )
            canvas.pack(fill="both", expand=True)
            root.update_idletasks()

            hwnd = ctypes.windll.user32.GetAncestor(root.winfo_id(), _GA_ROOT)
            self._root = root
            self._canvas = canvas
            self._hwnd = int(hwnd) if hwnd else None
            self._apply_window_styles()

            self._ready.set()
            root.after(16, self._drain_queue)
            root.mainloop()
        except Exception as e:
            print(f"[overlay] fatal init error: {e}", file=sys.stderr)
            self._ready.set()
        finally:
            self._canvas = None
            self._hwnd = None
            self._root = None
            if root is not None:
                try:
                    root.destroy()
                except Exception:
                    pass
                root = None

    def _cancel_timers(self) -> None:
        if not self._root:
            return
        if self._anim_after_id is not None:
            try:
                self._root.after_cancel(self._anim_after_id)
            except Exception:
                pass
            self._anim_after_id = None
        if self._clear_after_id is not None:
            try:
                self._root.after_cancel(self._clear_after_id)
            except Exception:
                pass
            self._clear_after_id = None

    def _draw_cursor(self, x: float, y: float, color: str = "#FF2D2D") -> None:
        if not self._canvas:
            return
        cx, cy = x - self._vx, y - self._vy
        self._canvas.delete("all")
        # Dış halka + dolu merkez nokta (her arka planda net görünür)
        self._canvas.create_oval(
            cx - 7, cy - 7, cx + 7, cy + 7,
            outline="#FFFFFF", width=1, tags="cursor"
        )
        self._canvas.create_oval(
            cx - 4, cy - 4, cx + 4, cy + 4,
            fill=color, outline=color, tags="cursor"
        )

    def _draw_ripple(self, x: float, y: float, step: int, total: int, color: str) -> None:
        if not self._root or not self._canvas:
            return
        cx, cy = x - self._vx, y - self._vy
        self._canvas.delete("ripple")
        progress = step / total
        r1 = 6 + 22 * progress
        r2 = 4 + 12 * progress
        self._canvas.create_oval(
            cx - r1, cy - r1, cx + r1, cy + r1,
            outline=color, width=2, tags="ripple"
        )
        self._canvas.create_oval(
            cx - r2, cy - r2, cx + r2, cy + r2,
            outline=color, width=1, tags="ripple"
        )
        if step < total:
            self._anim_after_id = self._root.after(
                22, lambda: self._draw_ripple(x, y, step + 1, total, color)
            )
        else:
            self._anim_after_id = None
            self._clear_after_id = self._root.after(220, self._clear_canvas)

    def _animate_step(
        self,
        sx: float,
        sy: float,
        tx: float,
        ty: float,
        step: int,
        total_steps: int,
        done_event: threading.Event | None,
    ) -> None:
        if not self._root or not self._canvas:
            if done_event:
                done_event.set()
            return
        if step > total_steps:
            self._cursor_x, self._cursor_y = tx, ty
            self._draw_cursor(tx, ty)
            self._anim_after_id = None
            self._draw_ripple(tx, ty, 1, 6, "#FF2D2D")
            if done_event:
                done_event.set()
            return
        t = step / total_steps
        eased = 1 - (1 - t) ** 3
        self._cursor_x = sx + (tx - sx) * eased
        self._cursor_y = sy + (ty - sy) * eased
        self._draw_cursor(self._cursor_x, self._cursor_y)
        self._anim_after_id = self._root.after(
            16,
            lambda: self._animate_step(sx, sy, tx, ty, step + 1, total_steps, done_event),
        )

    def _clear_canvas(self) -> None:
        self._clear_after_id = None
        if self._canvas:
            self._canvas.delete("all")

    def _drain_queue(self) -> None:
        if not self._root:
            return
        try:
            while True:
                cmd = self._queue.get_nowait()
                op = cmd[0]
                if op == "animate":
                    _, tx, ty, total_steps, done_evt = cmd
                    self._cancel_timers()
                    if self._hwnd:
                        win32gui.ShowWindow(self._hwnd, win32con.SW_SHOWNOACTIVATE)
                        self._apply_window_styles()
                    self._animate_step(
                        self._cursor_x, self._cursor_y, tx, ty, 1, total_steps, done_evt
                    )
                elif op == "hide":
                    _, done_evt = cmd
                    self._cancel_timers()
                    if self._canvas:
                        self._canvas.delete("all")
                    if self._hwnd:
                        win32gui.ShowWindow(self._hwnd, win32con.SW_HIDE)
                    self._root.update_idletasks()
                    done_evt.set()
                elif op == "show":
                    _, done_evt = cmd
                    if self._hwnd:
                        win32gui.ShowWindow(self._hwnd, win32con.SW_SHOWNOACTIVATE)
                        self._apply_window_styles()
                    self._root.update_idletasks()
                    done_evt.set()
                elif op == "pulse":
                    _, tx, ty, color = cmd
                    self._cancel_timers()
                    if self._hwnd:
                        win32gui.ShowWindow(self._hwnd, win32con.SW_SHOWNOACTIVATE)
                        self._apply_window_styles()
                    self._draw_cursor(tx, ty, color=color)
                    self._draw_ripple(tx, ty, 1, 8, color)
                elif op == "quit":
                    _, done_evt = cmd
                    self._cancel_timers()
                    done_evt.set()
                    self._root.quit()
                    return
        except queue.Empty:
            pass
        if self._root:
            self._root.after(16, self._drain_queue)

    def animate_to(self, tx: int, ty: int, total_steps: int = 16, wait: bool = False) -> None:
        if not self.wait_ready(timeout=1.5) or not self._root:
            return
        evt = threading.Event() if wait else None
        self._queue.put(("animate", float(tx), float(ty), total_steps, evt))
        if evt:
            evt.wait(timeout=1.5)

    def hide_sync(self, timeout: float = 1.0) -> None:
        if not self._ready.is_set() or not self._root:
            return
        evt = threading.Event()
        self._queue.put(("hide", evt))
        evt.wait(timeout=timeout)
        # DWM kompozitörünün pencereyi ekrandan temizlemesi için kısa bekleme
        time.sleep(0.03)

    def show_sync(self, timeout: float = 1.0) -> None:
        if not self._ready.is_set() or not self._root:
            return
        evt = threading.Event()
        self._queue.put(("show", evt))
        evt.wait(timeout=timeout)

    def pulse_result(self, tx: int, ty: int, ok: bool) -> None:
        if not self._ready.is_set() or not self._root:
            return
        color = "#00E676" if ok else "#FF9100"
        self._queue.put(("pulse", float(tx), float(ty), color))

    @contextlib.contextmanager
    def hidden(self):
        self.hide_sync()
        try:
            yield
        finally:
            self.show_sync()

    def close(self) -> None:
        if not self._root:
            return
        evt = threading.Event()
        self._queue.put(("quit", evt))
        evt.wait(timeout=1.0)
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=1.5)


_overlay = OverlayManager()
_overlay.start()
atexit.register(_overlay.close)


# ── Ekran Görüntüsü ve Piksel Farkı Doğrulama (Sadece Pillow, NumPy gereksiz) ──
def _capture_screen() -> Image.Image:
    try:
        return ImageGrab.grab(all_screens=False).convert("RGB")
    except Exception:
        return pyautogui.screenshot().convert("RGB")


def _compute_screen_diff(
    before: Image.Image,
    after: Image.Image,
    x: int,
    y: int,
    region_radius: int = 90,
    pixel_threshold: int = 12,
) -> dict[str, Any]:
    if before.size != after.size:
        return {
            "changed": True,
            "local_changed_pct": 100.0,
            "global_changed_pct": 100.0,
            "bbox": None,
            "reason": "size_changed",
        }

    w, h = before.size

    # 1) Tıklama noktası çevresinde yerel piksel farkı
    left = max(0, x - region_radius)
    top = max(0, y - region_radius)
    right = min(w, x + region_radius)
    bottom = min(h, y + region_radius)

    local_changed_pct = 0.0
    if right > left and bottom > top:
        b_crop = before.crop((left, top, right, bottom))
        a_crop = after.crop((left, top, right, bottom))
        l_diff = ImageChops.difference(b_crop, a_crop).convert("L")
        l_mask = l_diff.point(lambda p: 255 if p > pixel_threshold else 0)
        local_changed_pct = round(ImageStat.Stat(l_mask).mean[0] / 255.0 * 100.0, 2)

    # 2) Küçültülmüş tam ekran farkı (menü/diyalog başka yerde açılırsa yakalamak için)
    tw, th = 160, 90
    b_small = before.resize((tw, th), Image.Resampling.BILINEAR)
    a_small = after.resize((tw, th), Image.Resampling.BILINEAR)
    g_diff = ImageChops.difference(b_small, a_small).convert("L")
    g_mask = g_diff.point(lambda p: 255 if p > pixel_threshold else 0)
    global_changed_pct = round(ImageStat.Stat(g_mask).mean[0] / 255.0 * 100.0, 2)

    bbox_small = g_mask.getbbox()
    bbox = None
    if bbox_small is not None:
        sx, sy = w / tw, h / th
        bbox = [
            int(bbox_small[0] * sx),
            int(bbox_small[1] * sy),
            int(bbox_small[2] * sx),
            int(bbox_small[3] * sy),
        ]

    changed = (local_changed_pct >= 0.4) or (global_changed_pct >= 0.15)
    return {
        "changed": changed,
        "local_changed_pct": local_changed_pct,
        "global_changed_pct": global_changed_pct,
        "bbox": bbox,
    }


# ── UIA Yardımcıları ──
def _safe_control_state(ctrl: UIAWrapper | None) -> dict[str, Any]:
    if ctrl is None:
        return {}
    state: dict[str, Any] = {}
    try:
        ei = ctrl.element_info
        state["control_type"] = ei.control_type
        state["name"] = ei.name
    except Exception:
        pass
    try:
        state["toggle_state"] = ctrl.iface_toggle.CurrentToggleState
    except Exception:
        pass
    try:
        state["is_selected"] = bool(ctrl.iface_selection_item.CurrentIsSelected)
    except Exception:
        pass
    try:
        state["expand_state"] = ctrl.iface_expand_collapse.CurrentExpandCollapseState
    except Exception:
        pass
    try:
        state["value"] = ctrl.iface_value.CurrentValue
    except Exception:
        pass
    try:
        state["has_focus"] = bool(ctrl.has_keyboard_focus())
    except Exception:
        pass
    return state


def _supported_patterns(ctrl: UIAWrapper) -> list[str]:
    found: list[str] = []
    for name in ("Invoke", "Toggle", "SelectionItem", "ExpandCollapse", "LegacyIAccessible"):
        try:
            iface = uia_defs.get_elem_interface(ctrl.element_info.element, name)
            if name == "LegacyIAccessible":
                action = getattr(iface, "CurrentDefaultAction", None)
                if action:
                    found.append(f"LegacyIAccessible({action})")
            elif name == "ExpandCollapse":
                es = getattr(iface, "CurrentExpandCollapseState", 3)
                if es != 3:  # 3 = LeafNode
                    found.append("ExpandCollapse")
            else:
                found.append(name)
        except Exception:
            continue
    return found


def _get_element_chain_at_point(
    x: int,
    y: int,
    max_depth: int = 6,
) -> tuple[list[UIAWrapper], str | None]:
    """`ElementFromPoint` ile en derin UIA kontrolünü O(1) sürede bulur ve
    yukarı doğru ata kontrollerini (`max_depth`) toplar."""
    chain: list[UIAWrapper] = []
    seen_ids: set[tuple[int, ...]] = set()
    try:
        deepest_info = UIAElementInfo.from_point(x, y)
        elem = deepest_info.element
        walker = uia_defs.IUIA().iuia.ControlViewWalker
        for _ in range(max_depth):
            if elem is None:
                break
            try:
                rid = tuple(elem.GetRuntimeId())
            except Exception:
                rid = (id(elem),)
            if rid in seen_ids:
                break
            seen_ids.add(rid)
            try:
                chain.append(UIAWrapper(UIAElementInfo(elem)))
            except Exception:
                pass
            try:
                elem = walker.GetParentElement(elem)
            except Exception:
                break
        return chain, None
    except Exception as e:
        return chain, _format_exc(e)


def _window_snapshot(x: int, y: int) -> dict[str, Any]:
    snap: dict[str, Any] = {
        "hwnd_at_point": None,
        "top_hwnd": None,
        "top_title": "",
        "foreground_hwnd": None,
        "foreground_title": "",
    }
    try:
        hwnd = win32gui.WindowFromPoint((x, y))
        snap["hwnd_at_point"] = hwnd
        if hwnd:
            top_hwnd = win32gui.GetAncestor(hwnd, _GA_ROOT) or hwnd
            snap["top_hwnd"] = top_hwnd
            snap["top_title"] = win32gui.GetWindowText(top_hwnd)
    except Exception:
        pass
    try:
        fg = win32gui.GetForegroundWindow()
        snap["foreground_hwnd"] = fg
        if fg:
            snap["foreground_title"] = win32gui.GetWindowText(fg)
    except Exception:
        pass
    return snap


def _verify_action(
    x: int,
    y: int,
    img_before: Image.Image | None,
    win_before: dict[str, Any],
    ctrl: UIAWrapper | None = None,
    state_before: dict[str, Any] | None = None,
    settle_sec: float = 0.2,
    extra_wait_sec: float = 0.18,
) -> dict[str, Any]:
    time.sleep(settle_sec)

    def _check_once() -> tuple[bool, dict[str, Any]]:
        win_after = _window_snapshot(x, y)
        title_changed = win_after["top_title"] != win_before["top_title"]
        fg_changed = win_after["foreground_hwnd"] != win_before["foreground_hwnd"]
        state_changes: list[str] = []

        if ctrl is not None and state_before:
            state_after = _safe_control_state(ctrl)
            for key in ("toggle_state", "is_selected", "expand_state", "value", "name", "has_focus"):
                if key in state_before and key in state_after and state_before[key] != state_after[key]:
                    state_changes.append(f"{key}:{state_before[key]}->{state_after[key]}")

        diff: dict[str, Any] = {"changed": False, "local_changed_pct": 0.0, "global_changed_pct": 0.0, "bbox": None}
        if img_before is not None:
            img_after = _capture_screen()
            diff = _compute_screen_diff(img_before, img_after, x, y)

        verified = bool(diff["changed"] or title_changed or fg_changed or state_changes)
        info = {
            "verified": verified,
            "diff": diff,
            "title_changed": title_changed,
            "foreground_changed": fg_changed,
            "window_after": win_after["top_title"],
            "state_changes": state_changes,
        }
        return verified, info

    verified, info = _check_once()
    if not verified and extra_wait_sec > 0:
        time.sleep(extra_wait_sec)
        verified, info = _check_once()
    return info


def _format_exc(e: Exception) -> str:
    msg = str(e).strip()
    return f"{type(e).__name__}({msg})" if msg else type(e).__name__


# ── Katman 1: UI Automation Pattern Zinciri (Fare = 0 hareket) ──
def _try_uia_patterns(
    x: int,
    y: int,
    img_before: Image.Image | None,
    win_before: dict[str, Any],
) -> tuple[dict[str, Any] | None, list[str]]:
    errors: list[str] = []
    chain, chain_err = _get_element_chain_at_point(x, y, max_depth=6)
    if chain_err:
        errors.append(f"uia_chain:{chain_err}")
    if not chain:
        errors.append("uia:no_element_at_point")
        return None, errors

    def _try_one(
        ctrl: UIAWrapper,
        pattern_name: str,
        action_fn,
        depth: int,
        require_change_to_stop: bool = False,
    ) -> dict[str, Any] | None:
        ct = ctrl.element_info.control_type or "Unknown"
        cname = ctrl.element_info.name or ""
        state_before = _safe_control_state(ctrl)
        try:
            action_fn()
        except uia_defs.NoPatternInterfaceError:
            return None
        except Exception as e:
            errors.append(f"{pattern_name}[d{depth},{ct}]:{_format_exc(e)}")
            return None

        check = _verify_action(
            x, y, img_before, win_before, ctrl=ctrl, state_before=state_before,
            settle_sec=0.18, extra_wait_sec=0.16,
        )
        if check["verified"] or not require_change_to_stop:
            return {
                "method": f"uia_{pattern_name.lower()}",
                "control_type": ct,
                "control_name": cname,
                "depth": depth,
                **check,
            }
        errors.append(f"{pattern_name}[d{depth},{ct}]:no_change")
        return None

    for depth, ctrl in enumerate(chain):
        # 1) InvokePattern — iface_invoke bir property'dir, metot DEĞİL!
        res = _try_one(
            ctrl,
            "Invoke",
            lambda c=ctrl: c.iface_invoke.Invoke(),
            depth,
            require_change_to_stop=True,
        )
        if res:
            return res, errors

        # 2) TogglePattern (CheckBox, switch vb.)
        res = _try_one(
            ctrl,
            "Toggle",
            lambda c=ctrl: c.iface_toggle.Toggle(),
            depth,
            require_change_to_stop=True,
        )
        if res:
            return res, errors

        # 3) SelectionItemPattern (TabItem, ListItem, RadioButton, TreeItem)
        res = _try_one(
            ctrl,
            "SelectionItem",
            lambda c=ctrl: c.iface_selection_item.Select(),
            depth,
            require_change_to_stop=True,
        )
        if res:
            return res, errors

        # 4) ExpandCollapsePattern (ComboBox, MenuItem, TreeItem, Accordion)
        try:
            ec = ctrl.iface_expand_collapse
            ec_state = ec.CurrentExpandCollapseState
            if ec_state in (0, 2):  # Collapsed / PartiallyExpanded
                res = _try_one(ctrl, "ExpandCollapse", lambda e=ec: e.Expand(), depth, require_change_to_stop=True)
                if res:
                    return res, errors
            elif ec_state == 1:  # Expanded
                res = _try_one(ctrl, "ExpandCollapse", lambda e=ec: e.Collapse(), depth, require_change_to_stop=True)
                if res:
                    return res, errors
        except uia_defs.NoPatternInterfaceError:
            pass
        except Exception as e:
            errors.append(f"ExpandCollapse[d{depth}]:{_format_exc(e)}")

        # 5) LegacyIAccessiblePattern.DoDefaultAction()
        try:
            legacy = uia_defs.get_elem_interface(ctrl.element_info.element, "LegacyIAccessible")
            default_action = getattr(legacy, "CurrentDefaultAction", "")
            if default_action:
                res = _try_one(
                    ctrl,
                    "LegacyDefaultAction",
                    lambda l=legacy: l.DoDefaultAction(),
                    depth,
                    require_change_to_stop=True,
                )
                if res:
                    return res, errors
        except uia_defs.NoPatternInterfaceError:
            pass
        except Exception as e:
            errors.append(f"LegacyDefaultAction[d{depth}]:{_format_exc(e)}")

    return None, errors


# ── Katman 2: Hedefli Child-HWND PostMessage (Fare = 0 hareket) ──
def _postmessage_click(
    x: int,
    y: int,
    button: Literal["left", "right"] = "left",
    double: bool = False,
) -> tuple[bool, int | None, str]:
    hwnd = win32gui.WindowFromPoint((x, y))
    if not hwnd:
        return False, None, "no_hwnd_at_point"
    try:
        cx, cy = win32gui.ScreenToClient(hwnd, (x, y))
        lparam = win32api.MAKELONG(cx & 0xFFFF, cy & 0xFFFF)
        win32api.PostMessage(hwnd, win32con.WM_MOUSEMOVE, 0, lparam)
        time.sleep(0.015)

        if button == "right":
            down_msg, up_msg, wparam = win32con.WM_RBUTTONDOWN, win32con.WM_RBUTTONUP, win32con.MK_RBUTTON
            dbl_msg = win32con.WM_RBUTTONDBLCLK
        else:
            down_msg, up_msg, wparam = win32con.WM_LBUTTONDOWN, win32con.WM_LBUTTONUP, win32con.MK_LBUTTON
            dbl_msg = win32con.WM_LBUTTONDBLCLK

        win32api.PostMessage(hwnd, down_msg, wparam, lparam)
        time.sleep(0.025)
        win32api.PostMessage(hwnd, up_msg, 0, lparam)

        if double:
            time.sleep(0.04)
            win32api.PostMessage(hwnd, dbl_msg, wparam, lparam)
            time.sleep(0.025)
            win32api.PostMessage(hwnd, up_msg, 0, lparam)

        return True, hwnd, f"hwnd={hwnd}, client=({cx},{cy})"
    except Exception as e:
        return False, hwnd, _format_exc(e)


# ── Katman 3: SendInput + Anında İmleç Geri Döndürme (İsteğe bağlı fallback) ──
_INPUT_MOUSE = 0
_MOUSEEVENTF_MOVE = 0x0001
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_RIGHTDOWN = 0x0008
_MOUSEEVENTF_RIGHTUP = 0x0010
_MOUSEEVENTF_VIRTUALDESK = 0x4000
_MOUSEEVENTF_ABSOLUTE = 0x8000

_ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("union", _INPUT_UNION)]


def _send_mouse_input(flags: int, dx: int = 0, dy: int = 0) -> None:
    inp = _INPUT(
        type=_INPUT_MOUSE,
        union=_INPUT_UNION(mi=_MOUSEINPUT(dx=dx, dy=dy, mouseData=0, dwFlags=flags, time=0, dwExtraInfo=0)),
    )
    ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def _sendinput_click_restore(
    x: int,
    y: int,
    button: Literal["left", "right"] = "left",
    double: bool = False,
    restore: bool = True,
) -> float:
    vx, vy, vw, vh = _get_virtual_screen_bounds()
    norm_x = int((x - vx) * 65535 / max(1, vw - 1))
    norm_y = int((y - vy) * 65535 / max(1, vh - 1))

    orig_x, orig_y = win32api.GetCursorPos()
    t0 = time.perf_counter()
    try:
        _send_mouse_input(_MOUSEEVENTF_MOVE | _MOUSEEVENTF_ABSOLUTE | _MOUSEEVENTF_VIRTUALDESK, norm_x, norm_y)
        down_flag = _MOUSEEVENTF_RIGHTDOWN if button == "right" else _MOUSEEVENTF_LEFTDOWN
        up_flag = _MOUSEEVENTF_RIGHTUP if button == "right" else _MOUSEEVENTF_LEFTUP
        clicks = 2 if double else 1
        for i in range(clicks):
            _send_mouse_input(down_flag)
            time.sleep(0.01)
            _send_mouse_input(up_flag)
            if i + 1 < clicks:
                time.sleep(0.035)
    finally:
        if restore:
            time.sleep(0.01)
            win32api.SetCursorPos((orig_x, orig_y))
    return round((time.perf_counter() - t0) * 1000.0, 1)


# ── Birleşik Tıklama Orkestratörü ──
def _perform_click(
    x: int,
    y: int,
    button: Literal["left", "right"] = "left",
    double: bool = False,
    allow_mouse_fallback: bool = False,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "x": x,
        "y": y,
        "button": button,
        "double": double,
        "method": None,
        "mouse_moved": False,
        "verified": False,
        "diff": None,
        "window_before": "",
        "window_after": "",
        "state_changes": [],
        "errors": [],
    }

    with _ensure_com(), _overlay.hidden():
        win_before = _window_snapshot(x, y)
        result["window_before"] = win_before["top_title"]
        img_before = _capture_screen()

        # Katman 1: UIA Pattern zinciri (yalnızca sol tek tık için en doğru yöntem)
        if button == "left" and not double:
            uia_res, uia_errors = _try_uia_patterns(x, y, img_before, win_before)
            result["errors"].extend(uia_errors)
            if uia_res is not None:
                result.update(uia_res)
                return result

        # Katman 2: Hedefli child-HWND PostMessage (fare hareket etmez)
        pm_ok, pm_hwnd, pm_detail = _postmessage_click(x, y, button=button, double=double)
        if pm_ok:
            check = _verify_action(x, y, img_before, win_before, settle_sec=0.2, extra_wait_sec=0.18)
            if check["verified"]:
                result["method"] = "postmessage"
                result["hwnd"] = pm_hwnd
                result.update(check)
                return result
            result["errors"].append(f"postmessage({pm_detail}):no_change")
        else:
            result["errors"].append(f"postmessage_fail:{pm_detail}")

        # Katman 3: İsteğe bağlı SendInput + anında imleç geri döndürme
        if allow_mouse_fallback:
            hijack_ms = _sendinput_click_restore(x, y, button=button, double=double, restore=True)
            check = _verify_action(x, y, img_before, win_before, settle_sec=0.2, extra_wait_sec=0.2)
            result["method"] = "sendinput_restore"
            result["mouse_moved"] = True
            result["hijack_ms"] = hijack_ms
            result.update(check)
            return result

        result["method"] = "none"
        result["suggestion"] = (
            "Fareyi hareket ettirmeden tıklama doğrulanamadı. "
            "Uygulama (ör. Electron/Canvas/UWP) gerçek girdi gerektiriyor olabilir; "
            "allow_mouse_fallback=True ile SendInput + anında geri döndürme deneyebilirsiniz."
        )
        return result


# ── Klavye Yardımcıları ──
def _get_focused_wrapper() -> tuple[UIAWrapper | None, str | None]:
    try:
        iuia = uia_defs.IUIA().iuia
        elem = iuia.GetFocusedElement()
        if elem is None:
            return None, "no_focused_element"
        return UIAWrapper(UIAElementInfo(elem)), None
    except Exception as e:
        return None, _format_exc(e)


def _escape_send_keys(text: str) -> str:
    special = {"{", "}", "+", "^", "%", "~", "(", ")"}
    return "".join(f"{{{ch}}}" if ch in special else ch for ch in text)


def _type_text_impl(text: str, literal: bool = True) -> str:
    with _ensure_com():
        focused, err = _get_focused_wrapper()
        if focused is None:
            return f"no focused control ({err})" if err else "no focused control"
        try:
            payload = _escape_send_keys(text) if literal else text
            focused.type_keys(payload, with_spaces=True, pause=0.02)
            return f"typed:{len(text)}"
        except Exception as e:
            return f"type_error:{_format_exc(e)}"


def _press_key_impl(key: str) -> str:
    with _ensure_com():
        focused, err = _get_focused_wrapper()
        if focused is None:
            return f"no focused control ({err})" if err else "no focused control"
        try:
            normalized = key if (key.startswith("{") and key.endswith("}")) else f"{{{key}}}"
            focused.type_keys(normalized, pause=0.05)
            return f"key:{key}"
        except Exception as e:
            return f"key_error:{_format_exc(e)}"


# ── MCP Araçları ──
@mcp.tool()
async def screenshot() -> str:
    """Overlay'i gizleyip temiz ekran görüntüsü al ve proje klasörüne kaydet."""
    def _shot() -> str:
        with _overlay.hidden():
            img = _capture_screen()
        DEFAULT_SCREENSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
        img.save(DEFAULT_SCREENSHOT_PATH)
        vx, vy, vw, vh = _get_virtual_screen_bounds()
        return json.dumps(
            {
                "path": str(DEFAULT_SCREENSHOT_PATH),
                "size": list(img.size),
                "virtual_screen": {"x": vx, "y": vy, "w": vw, "h": vh},
            },
            ensure_ascii=False,
        )

    return await asyncio.to_thread(_shot)


@mcp.tool()
async def inspect_point(x: int, y: int) -> str:
    """Verilen (x, y) noktasındaki HWND ve UI Automation kontrollerini/pattern'lerini incele."""
    def _inspect() -> str:
        with _ensure_com(), _overlay.hidden():
            win = _window_snapshot(x, y)
            hwnd = win.get("hwnd_at_point")
            hwnd_class = ""
            if hwnd:
                try:
                    hwnd_class = win32gui.GetClassName(hwnd)
                except Exception:
                    pass
            chain, chain_err = _get_element_chain_at_point(x, y, max_depth=6)
            elements = []
            for depth, ctrl in enumerate(chain):
                ei = ctrl.element_info
                rect = None
                try:
                    r = ctrl.rectangle()
                    rect = [r.left, r.top, r.right, r.bottom]
                except Exception:
                    pass
                elements.append(
                    {
                        "depth": depth,
                        "control_type": ei.control_type,
                        "name": ei.name,
                        "rect": rect,
                        "patterns": _supported_patterns(ctrl),
                    }
                )
            return json.dumps(
                {
                    "x": x,
                    "y": y,
                    "hwnd": hwnd,
                    "hwnd_class": hwnd_class,
                    "top_title": win.get("top_title"),
                    "uia_error": chain_err,
                    "elements": elements,
                },
                ensure_ascii=False,
            )

    return await asyncio.to_thread(_inspect)


@mcp.tool()
async def click(
    x: int,
    y: int,
    button: Literal["left", "right"] = "left",
    double: bool = False,
    allow_mouse_fallback: bool = False,
) -> str:
    """(x, y) koordinatına görsel geri bildirim ve sonuç doğrulama ile tıkla.

    Varsayılan olarak fareyi HİÇ hareket ettirmez:
    1. UI Automation pattern'leri (Invoke, Toggle, SelectionItem, ExpandCollapse, LegacyIAccessible)
    2. Hedefli child-HWND PostMessage
    3. Sadece allow_mouse_fallback=True ise: SendInput + anında eski konuma döndürme
    """
    _overlay.wait_ready(timeout=1.5)
    _overlay.animate_to(x, y, total_steps=16, wait=True)
    await asyncio.sleep(0.12)

    res = await asyncio.to_thread(_perform_click, x, y, button, double, allow_mouse_fallback)
    _overlay.pulse_result(x, y, ok=bool(res.get("verified")))

    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
async def type_text(text: str, literal: bool = True) -> str:
    """Odaktaki kontrole metin yaz. literal=True özel tuş karakterlerini otomatik kaçışlar."""
    return await asyncio.to_thread(_type_text_impl, text, literal)


@mcp.tool()
async def press_key(key: str) -> str:
    """Odaktaki kontrolde tuşa bas (ör. ENTER, TAB, ESC, BACKSPACE)."""
    return await asyncio.to_thread(_press_key_impl, key)


def main() -> None:
    try:
        mcp.run()
    finally:
        _overlay.close()


if __name__ == "__main__":
    main()
