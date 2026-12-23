"""Win32 全局快捷键（RegisterHotKey），后台线程消息循环。"""

from __future__ import annotations

import ctypes
import sys
import threading
from typing import Callable

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
PM_NOREMOVE = 0x0000

_SPECIAL_KEYS = {
    "space": 0x20,
    "enter": 0x0D,
    "return": 0x0D,
    "esc": 0x1B,
    "escape": 0x1B,
    "tab": 0x09,
    "backspace": 0x08,
    "delete": 0x2E,
    "del": 0x2E,
    "insert": 0x2D,
    "ins": 0x2D,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "printscreen": 0x2C,
    "pause": 0x13,
}


class HotkeyError(RuntimeError):
    pass


def parse_hotkey(spec: str) -> tuple[int, int]:
    """把 ``ctrl+alt+r`` 解析为 (modifiers, virtual-key)。"""
    if not isinstance(spec, str) or not spec.strip():
        raise HotkeyError("快捷键不能为空")
    tokens = [token.strip().lower() for token in spec.split("+") if token.strip()]
    if not tokens:
        raise HotkeyError(f"无效快捷键：{spec!r}")
    modifiers = 0
    key: str | None = None
    for token in tokens:
        if token in {"ctrl", "control"}:
            modifiers |= MOD_CONTROL
        elif token == "alt":
            modifiers |= MOD_ALT
        elif token == "shift":
            modifiers |= MOD_SHIFT
        elif token in {"win", "super"}:
            modifiers |= MOD_WIN
        else:
            if key is not None:
                raise HotkeyError(f"快捷键只能包含一个主键：{spec!r}")
            key = token
    if key is None:
        raise HotkeyError(f"快捷键缺少主键：{spec!r}")
    if len(key) == 1 and key.isalpha():
        vk = ord(key.upper())
    elif len(key) == 1 and key.isdigit():
        vk = ord(key)
    elif key.startswith("f") and key[1:].isdigit() and 1 <= int(key[1:]) <= 24:
        vk = 0x70 + int(key[1:]) - 1
    elif key in _SPECIAL_KEYS:
        vk = _SPECIAL_KEYS[key]
    else:
        raise HotkeyError(f"不支持的快捷键主键：{key!r}（{spec!r}）")
    return modifiers, vk


class HotkeyWorker(threading.Thread):
    """在独立线程注册并接收 WM_HOTKEY；非 Windows 仅上报错误不崩溃。"""

    def __init__(
        self,
        bindings: dict[str, str],
        callbacks: dict[str, Callable[[], None]],
        on_error: Callable[[str], None] | None = None,
    ):
        super().__init__(name="mrec-hotkeys", daemon=True)
        self.bindings = dict(bindings)
        self.callbacks = dict(callbacks)
        self.on_error = on_error
        self.registered: dict[int, str] = {}
        self.thread_id: int | None = None
        self._ready = threading.Event()

    def _report_error(self, message: str) -> None:
        if self.on_error is not None:
            try:
                self.on_error(message)
            except Exception:
                pass

    def run(self) -> None:  # pragma: no cover - 平台相关
        if sys.platform != "win32":
            self._ready.set()
            self._report_error("全局快捷键仅在 Windows 上可用。")
            return
        try:
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            self.thread_id = int(kernel32.GetCurrentThreadId())
            msg = wintypes.MSG()
            user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_NOREMOVE)
            hotkey_to_action: dict[int, str] = {}
            for index, (action, spec) in enumerate(self.bindings.items(), start=1):
                try:
                    modifiers, vk = parse_hotkey(spec)
                except HotkeyError as exc:
                    self._report_error(str(exc))
                    continue
                if not user32.RegisterHotKey(None, index, modifiers | MOD_NOREPEAT, vk):
                    self._report_error(f"全局快捷键 {spec} 注册失败，可能已被其他程序占用；可在配置页修改。")
                    continue
                self.registered[index] = spec
                hotkey_to_action[index] = action
            self._ready.set()
            while True:
                result = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if result <= 0:
                    break
                if msg.message == WM_HOTKEY:
                    action = hotkey_to_action.get(int(msg.wParam))
                    callback = self.callbacks.get(action) if action else None
                    if callback is not None:
                        try:
                            callback()
                        except Exception as exc:
                            self._report_error(f"快捷键处理失败：{exc}")
        except Exception as exc:
            self._ready.set()
            self._report_error(f"全局快捷键线程异常：{exc}")
        finally:
            if sys.platform == "win32":
                try:
                    for index in list(self.registered):
                        ctypes.windll.user32.UnregisterHotKey(None, index)
                except Exception:
                    pass
            self.registered.clear()

    def stop(self) -> None:
        if sys.platform == "win32" and self.thread_id is not None:
            try:
                ctypes.windll.user32.PostThreadMessageW(self.thread_id, WM_QUIT, 0, 0)
            except Exception:
                pass
        if self.is_alive():
            self.join(timeout=1.5)
