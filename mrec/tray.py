"""Windows 系统托盘：常驻后台，双击打开控制台，右键打开或退出。"""

from __future__ import annotations

import ctypes
import json
import os
import sys
import time
import webbrowser
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

IS_WINDOWS = sys.platform == "win32"

WM_TRAY = 0x8001
WM_CLOSE = 0x0010
WM_DESTROY = 0x0002
WM_NULL = 0x0000
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_CONTEXTMENU = 0x007B

ID_OPEN = 1
ID_EXIT = 2
ID_IMPORT = 3
ID_AUTO_SCREENSHOT_OFF = 4
ID_AUTO_SCREENSHOT_ON = 5
TRAY_UID = 1
TRAY_TIP = "mrec 会议记录器 · 双击打开控制台"

MF_STRING = 0x0000
MF_GRAYED = 0x0001
MF_SEPARATOR = 0x0800

MENU_LABEL_AUTO_SCREENSHOT_OFF = "停止自动截图"
MENU_LABEL_AUTO_SCREENSHOT_ON = "开启自动截图"


def icon_path() -> Path:
    return Path(__file__).resolve().parent / "assets" / "mrec.ico"


def open_browser(url: str) -> None:
    webbrowser.open(url, new=2)


def choose_video_file() -> str | None:
    """弹出系统文件对话框选择要导入的视频；取消时返回 None。"""
    try:
        import tkinter as tk
        from tkinter import filedialog
    except ImportError:
        return None
    root = tk.Tk()
    root.withdraw()
    try:
        root.attributes("-topmost", True)
    except Exception:
        pass
    try:
        path = filedialog.askopenfilename(
            title="选择要导入的视频",
            filetypes=[
                ("视频文件", "*.mp4 *.mkv *.mov *.avi *.webm *.flv *.m4v *.wmv *.ts *.mpg *.mpeg"),
                ("所有文件", "*.*"),
            ],
        )
    finally:
        root.destroy()
    return path or None


def request_import(url: str, path: str, *, timeout: float = 15.0) -> dict[str, Any]:
    """调用本机服务的 /api/import 开始导入。"""
    payload = json.dumps({"path": path}, ensure_ascii=False).encode("utf-8")
    request = Request(
        f"{url.rstrip('/')}/api/import",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(request, timeout=timeout) as response:
        data = json.load(response)
    return data if isinstance(data, dict) else {}


def request_state(url: str, *, timeout: float = 1.0) -> dict[str, Any]:
    """读取本机服务 /api/state 的实时状态。"""
    with urlopen(f"{url.rstrip('/')}/api/state", timeout=timeout) as response:
        data = json.load(response)
    if not isinstance(data, dict):
        raise ValueError("状态响应格式不正确")
    return data


def request_auto_screenshot(url: str, enabled: bool, *, timeout: float = 5.0) -> dict[str, Any]:
    """调用本机服务切换当前录制的自动截图开关。"""
    payload = json.dumps({"enabled": bool(enabled)}).encode("utf-8")
    request = Request(
        f"{url.rstrip('/')}/api/record/auto-screenshot",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(request, timeout=timeout) as response:
        data = json.load(response)
    return data if isinstance(data, dict) else {}


def is_mrec_running(url: str, *, timeout: float = 0.6) -> bool:
    """通过本地健康接口判断同一个 mrec 是否已经在常驻运行。"""
    try:
        data = request_state(url, timeout=timeout)
    except (OSError, ValueError):
        return False
    return {"status", "elapsed_ms"} <= data.keys()


def auto_screenshot_menu_enabled(state: dict[str, Any] | None) -> tuple[bool, bool]:
    """返回 (停止自动截图可用, 开启自动截图可用)。"""
    if not isinstance(state, dict):
        return False, False
    status = str(state.get("status") or "")
    if not state.get("active_session_id") or status not in {"recording", "paused"}:
        return False, False
    enabled = state.get("auto_screenshot")
    if enabled is True:
        return True, False
    if enabled is False:
        return False, True
    return False, False


def build_menu_entries(state: dict[str, Any] | None) -> list[tuple[int, int, str | None]]:
    """根据 /api/state 生成托盘右键菜单条目：(Win32 flags, 命令 ID, 文案)。"""
    off_enabled, on_enabled = auto_screenshot_menu_enabled(state)
    return [
        (MF_STRING, ID_OPEN, "打开 mrec 控制台"),
        (MF_STRING, ID_IMPORT, "导入已有视频…"),
        (MF_SEPARATOR, 0, None),
        (
            MF_STRING | (0 if off_enabled else MF_GRAYED),
            ID_AUTO_SCREENSHOT_OFF,
            MENU_LABEL_AUTO_SCREENSHOT_OFF,
        ),
        (
            MF_STRING | (0 if on_enabled else MF_GRAYED),
            ID_AUTO_SCREENSHOT_ON,
            MENU_LABEL_AUTO_SCREENSHOT_ON,
        ),
        (MF_SEPARATOR, 0, None),
        (MF_STRING, ID_EXIT, "退出 mrec"),
    ]


if IS_WINDOWS:
    from ctypes import wintypes

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _LRESULT = ctypes.c_ssize_t
    _WNDPROC = ctypes.WINFUNCTYPE(
        _LRESULT,
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    )

    class _WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", _WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class _NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hWnd", wintypes.HWND),
            ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT),
            ("uCallbackMessage", wintypes.UINT),
            ("hIcon", wintypes.HICON),
            ("szTip", wintypes.WCHAR * 128),
            ("dwState", wintypes.DWORD),
            ("dwStateMask", wintypes.DWORD),
            ("szInfo", wintypes.WCHAR * 256),
            ("uVersion", wintypes.UINT),
            ("szInfoTitle", wintypes.WCHAR * 64),
            ("dwInfoFlags", wintypes.DWORD),
            ("guidItem", _GUID),
            ("hBalloonIcon", wintypes.HICON),
        ]

    _user32.DefWindowProcW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    _user32.DefWindowProcW.restype = _LRESULT
    _user32.LoadImageW.argtypes = [
        wintypes.HINSTANCE,
        wintypes.LPCWSTR,
        wintypes.UINT,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    _user32.LoadImageW.restype = wintypes.HANDLE
    _user32.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
    _user32.LoadIconW.restype = wintypes.HICON
    _user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
    _user32.LoadCursorW.restype = wintypes.HANDLE
    _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    _user32.GetSystemMetrics.restype = ctypes.c_int
    _user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
    _user32.RegisterClassExW.restype = wintypes.ATOM
    _user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    _user32.UnregisterClassW.restype = wintypes.BOOL
    _user32.CreateWindowExW.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        ctypes.c_void_p,
    ]
    _user32.CreateWindowExW.restype = wintypes.HWND
    _user32.DestroyWindow.argtypes = [wintypes.HWND]
    _user32.DestroyWindow.restype = wintypes.BOOL
    _user32.GetMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG),
        wintypes.HWND,
        wintypes.UINT,
        wintypes.UINT,
    ]
    _user32.GetMessageW.restype = ctypes.c_int
    _user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    _user32.TranslateMessage.restype = wintypes.BOOL
    _user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    _user32.DispatchMessageW.restype = _LRESULT
    _user32.PostQuitMessage.argtypes = [ctypes.c_int]
    _user32.PostQuitMessage.restype = None
    _user32.PostMessageW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    _user32.PostMessageW.restype = wintypes.BOOL
    _user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    _user32.GetCursorPos.restype = wintypes.BOOL
    _user32.CreatePopupMenu.argtypes = []
    _user32.CreatePopupMenu.restype = wintypes.HMENU
    _user32.AppendMenuW.argtypes = [
        wintypes.HMENU,
        wintypes.UINT,
        ctypes.c_size_t,
        wintypes.LPCWSTR,
    ]
    _user32.AppendMenuW.restype = wintypes.BOOL
    _user32.TrackPopupMenu.argtypes = [
        wintypes.HMENU,
        wintypes.UINT,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        ctypes.c_void_p,
    ]
    _user32.TrackPopupMenu.restype = ctypes.c_size_t
    _user32.DestroyMenu.argtypes = [wintypes.HMENU]
    _user32.DestroyMenu.restype = wintypes.BOOL
    _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _user32.SetForegroundWindow.restype = wintypes.BOOL
    _user32.DestroyIcon.argtypes = [wintypes.HICON]
    _user32.DestroyIcon.restype = wintypes.BOOL
    _user32.MessageBoxW.argtypes = [
        wintypes.HWND,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.UINT,
    ]
    _user32.MessageBoxW.restype = ctypes.c_int
    _shell32.Shell_NotifyIconW.argtypes = [
        wintypes.DWORD,
        ctypes.POINTER(_NOTIFYICONDATAW),
    ]
    _shell32.Shell_NotifyIconW.restype = wintypes.BOOL
    _kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    _kernel32.GetModuleHandleW.restype = wintypes.HMODULE


def show_error_dialog(message: str) -> None:
    if IS_WINDOWS:
        _user32.MessageBoxW(None, message, "mrec", 0x00000010)


class TrayApplication:
    """隐藏消息窗口 + 系统托盘图标；退出时回调 on_exit。"""

    def __init__(
        self,
        url: str,
        *,
        on_exit: Callable[[], None] | None = None,
        browser_open: Callable[[str], Any] | None = None,
        icon_file: str | Path | None = None,
    ) -> None:
        self.url = url
        self._on_exit = on_exit
        self._browser_open = browser_open or open_browser
        self._icon_file = Path(icon_file) if icon_file is not None else icon_path()
        self._exit_requested = False
        self._menu_open = False
        self._hwnd: Any = None
        self._hinstance: Any = None
        self._class_name = ""
        self._icon: Any = None
        self._owns_icon = False
        self._nid: Any = None
        self._icon_added = False
        self._wndproc: Any = None

    def activate(self) -> None:
        """打开浏览器里的 mrec 控制台。"""
        self._browser_open(self.url)

    def request_exit(self) -> None:
        """退出托盘并通知宿主停止本地服务（可重复调用）。"""
        if self._exit_requested:
            return
        self._exit_requested = True
        if self._hwnd:
            _user32.PostMessageW(self._hwnd, WM_CLOSE, 0, 0)
        if self._on_exit is not None:
            self._on_exit()

    def _run_menu_command(self, command: int) -> None:
        if command == ID_OPEN:
            self.activate()
        elif command == ID_IMPORT:
            self.import_video()
        elif command == ID_AUTO_SCREENSHOT_OFF:
            self.set_auto_screenshot(False)
        elif command == ID_AUTO_SCREENSHOT_ON:
            self.set_auto_screenshot(True)
        elif command == ID_EXIT:
            self.request_exit()

    def _menu_entries(self) -> list[tuple[int, int, str | None]]:
        try:
            state = request_state(self.url)
        except Exception:
            state = None
        return build_menu_entries(state)

    def set_auto_screenshot(self, enabled: bool) -> None:
        """切换自动截图；失败时用错误对话框提示。"""
        try:
            request_auto_screenshot(self.url, bool(enabled))
        except Exception as exc:
            show_error_dialog(f"切换自动截图失败：{exc}")

    def import_video(self) -> None:
        """选择视频文件并开始导入，完成后打开对应会话页面。"""
        path = choose_video_file()
        if not path:
            return
        try:
            result = request_import(self.url, path)
        except Exception as exc:
            show_error_dialog(f"导入视频失败：{exc}")
            return
        session_id = str(result.get("session_id") or "")
        target = f"{self.url.rstrip('/')}/#/session/{session_id}" if session_id else self.url
        self._browser_open(target)

    def _load_icon(self) -> Any:
        if self._icon_file.is_file():
            width = _user32.GetSystemMetrics(49)  # SM_CXSMICON
            height = _user32.GetSystemMetrics(50)  # SM_CYSMICON
            handle = _user32.LoadImageW(
                None,
                str(self._icon_file),
                1,  # IMAGE_ICON
                width,
                height,
                0x00000010,  # LR_LOADFROMFILE
            )
            if handle:
                self._owns_icon = True
                return handle
        return _user32.LoadIconW(None, ctypes.c_void_p(32512))  # IDI_APPLICATION

    def _remove_icon(self) -> None:
        if self._icon_added and self._nid is not None:
            _shell32.Shell_NotifyIconW(2, ctypes.byref(self._nid))  # NIM_DELETE
            self._icon_added = False

    def _show_menu(self, hwnd: Any) -> None:
        if self._menu_open:
            return
        self._menu_open = True
        menu = _user32.CreatePopupMenu()
        try:
            if not menu:
                return
            for flags, item_id, label in self._menu_entries():
                _user32.AppendMenuW(menu, flags, item_id, label)
            point = wintypes.POINT()
            _user32.GetCursorPos(ctypes.byref(point))
            _user32.SetForegroundWindow(hwnd)
            command = _user32.TrackPopupMenu(
                menu,
                0x0002 | 0x0100 | 0x0080,  # TPM_RIGHTBUTTON | TPM_RETURNCMD | TPM_NONOTIFY
                point.x,
                point.y,
                0,
                hwnd,
                None,
            )
            _user32.PostMessageW(hwnd, WM_NULL, 0, 0)
            if command:
                self._run_menu_command(int(command))
        finally:
            _user32.DestroyMenu(menu)
            self._menu_open = False

    def _wnd_proc(self, hwnd: Any, msg: int, wparam: Any, lparam: Any) -> int:
        try:
            if msg == WM_TRAY:
                event = int(lparam) & 0xFFFF
                if event == WM_LBUTTONDBLCLK:
                    self.activate()
                elif event in (WM_RBUTTONUP, WM_CONTEXTMENU):
                    self._show_menu(hwnd)
                return 0
            if msg == WM_CLOSE:
                self._remove_icon()
                _user32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                _user32.PostQuitMessage(0)
                return 0
            return int(_user32.DefWindowProcW(hwnd, msg, wparam, lparam))
        except Exception:
            return 0

    def run(self) -> None:
        if not IS_WINDOWS:
            raise RuntimeError("mrec 托盘模式仅支持 Windows")
        self._hinstance = _kernel32.GetModuleHandleW(None)
        self._wndproc = _WNDPROC(self._wnd_proc)
        self._class_name = f"mrecTrayWindow_{os.getpid()}"
        icon = self._load_icon()
        cursor = _user32.LoadCursorW(None, ctypes.c_void_p(32512))
        window_class = _WNDCLASSEXW()
        window_class.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        window_class.lpfnWndProc = self._wndproc
        window_class.hInstance = self._hinstance
        window_class.hIcon = icon
        window_class.hCursor = cursor
        window_class.lpszClassName = self._class_name
        window_class.hIconSm = icon
        atom = _user32.RegisterClassExW(ctypes.byref(window_class))
        if not atom:
            error = ctypes.get_last_error()
            if self._owns_icon and icon:
                _user32.DestroyIcon(icon)
            raise OSError(f"注册托盘窗口类失败（Win32 错误 {error}）")
        hwnd = _user32.CreateWindowExW(
            0,
            self._class_name,
            "mrecTrayWindow",
            0,
            0,
            0,
            0,
            0,
            None,
            None,
            self._hinstance,
            None,
        )
        if not hwnd:
            error = ctypes.get_last_error()
            _user32.UnregisterClassW(self._class_name, self._hinstance)
            if self._owns_icon and icon:
                _user32.DestroyIcon(icon)
            raise OSError(f"创建托盘窗口失败（Win32 错误 {error}）")
        self._hwnd = hwnd
        self._icon = icon
        nid = _NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = TRAY_UID
        nid.uFlags = 0x1 | 0x2 | 0x4  # NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAY
        nid.hIcon = icon
        nid.szTip = TRAY_TIP
        self._nid = nid
        for attempt in range(6):
            if _shell32.Shell_NotifyIconW(0, ctypes.byref(nid)):  # NIM_ADD
                self._icon_added = True
                break
            if attempt < 5:
                time.sleep(0.2)
        if not self._icon_added:
            error = ctypes.get_last_error()
            self._cleanup()
            raise OSError(f"添加系统托盘图标失败（Win32 错误 {error}）")
        try:
            message = wintypes.MSG()
            while True:
                result = _user32.GetMessageW(ctypes.byref(message), None, 0, 0)
                if result == 0:
                    break
                if result == -1:
                    error = ctypes.get_last_error()
                    raise OSError(f"读取托盘消息失败（Win32 错误 {error}）")
                _user32.TranslateMessage(ctypes.byref(message))
                _user32.DispatchMessageW(ctypes.byref(message))
        finally:
            self._cleanup()

    def _cleanup(self) -> None:
        self._remove_icon()
        hwnd = self._hwnd
        self._hwnd = None
        if hwnd:
            _user32.DestroyWindow(hwnd)
        if self._class_name and self._hinstance:
            _user32.UnregisterClassW(self._class_name, self._hinstance)
        if self._owns_icon and self._icon:
            _user32.DestroyIcon(self._icon)
        self._icon = None
        self._nid = None
