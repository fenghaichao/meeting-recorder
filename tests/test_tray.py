from __future__ import annotations

import json
import time

from PIL import Image

from mrec import tray
from mrec.__main__ import _run_tray, build_parser


class _Response:
    def __init__(self, payload: dict) -> None:
        self._data = json.dumps(payload).encode()

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *args) -> None:
        return None

    def read(self) -> bytes:
        return self._data


def test_tray_parser_flag():
    assert build_parser().parse_args(["--tray", "--no-hotkeys"]).tray is True
    assert build_parser().parse_args([]).tray is False


def test_icon_asset_has_expected_sizes():
    path = tray.icon_path()
    assert path.is_file()
    with Image.open(path) as image:
        assert image.format == "ICO"
        assert {(16, 16), (32, 32), (48, 48), (256, 256)} <= set(image.ico.sizes())


def test_activate_opens_console_url():
    opened: list[str] = []
    application = tray.TrayApplication("http://127.0.0.1:8765", browser_open=opened.append)
    application.activate()
    assert opened == ["http://127.0.0.1:8765"]


def test_open_menu_command_opens_browser():
    opened: list[str] = []
    application = tray.TrayApplication("http://127.0.0.1:8765", browser_open=opened.append)
    application._run_menu_command(tray.ID_OPEN)
    assert opened == ["http://127.0.0.1:8765"]


def test_exit_menu_command_stops_once():
    calls: list[str] = []
    application = tray.TrayApplication("http://127.0.0.1:8765", on_exit=lambda: calls.append("exit"))
    application._run_menu_command(tray.ID_EXIT)
    application._run_menu_command(tray.ID_EXIT)
    application.request_exit()
    assert calls == ["exit"]


def test_tray_message_dispatches_double_click_and_right_click(monkeypatch):
    opened: list[str] = []
    menus: list[object] = []
    application = tray.TrayApplication("http://127.0.0.1:8765", browser_open=opened.append)
    monkeypatch.setattr(application, "_show_menu", menus.append)
    assert application._wnd_proc(None, tray.WM_TRAY, 0, tray.WM_LBUTTONDBLCLK) == 0
    assert application._wnd_proc(None, tray.WM_TRAY, 0, tray.WM_RBUTTONUP) == 0
    assert opened == ["http://127.0.0.1:8765"]
    assert len(menus) == 1


def test_is_mrec_running_checks_state_shape(monkeypatch):
    monkeypatch.setattr(tray, "urlopen", lambda *args, **kwargs: _Response({"status": "recording", "elapsed_ms": 10}))
    assert tray.is_mrec_running("http://127.0.0.1:8765") is True
    monkeypatch.setattr(tray, "urlopen", lambda *args, **kwargs: _Response({"unrelated": True}))
    assert tray.is_mrec_running("http://127.0.0.1:8765") is False

    def _fail(*args, **kwargs):
        raise OSError("not running")

    monkeypatch.setattr(tray, "urlopen", _fail)
    assert tray.is_mrec_running("http://127.0.0.1:8765") is False


def test_auto_screenshot_menu_entries_labels_ids_and_grayed_flags():
    ids = {
        tray.ID_OPEN,
        tray.ID_EXIT,
        tray.ID_IMPORT,
        tray.ID_AUTO_SCREENSHOT_OFF,
        tray.ID_AUTO_SCREENSHOT_ON,
    }
    assert len(ids) == 5

    entries = tray.build_menu_entries({"status": "idle", "active_session_id": None, "auto_screenshot": False})
    by_id = {item_id: (flags, label) for flags, item_id, label in entries}
    assert by_id[tray.ID_AUTO_SCREENSHOT_OFF][1] == "停止自动截图"
    assert by_id[tray.ID_AUTO_SCREENSHOT_ON][1] == "开启自动截图"
    assert by_id[tray.ID_AUTO_SCREENSHOT_OFF][0] & tray.MF_GRAYED
    assert by_id[tray.ID_AUTO_SCREENSHOT_ON][0] & tray.MF_GRAYED
    labels = [label for _, _, label in entries if label]
    assert "打开 mrec 控制台" in labels
    assert "导入已有视频…" in labels
    assert "退出 mrec" in labels

    entries = tray.build_menu_entries({"status": "recording", "active_session_id": "s1", "auto_screenshot": True})
    by_id = {item_id: (flags, label) for flags, item_id, label in entries}
    assert not (by_id[tray.ID_AUTO_SCREENSHOT_OFF][0] & tray.MF_GRAYED)
    assert by_id[tray.ID_AUTO_SCREENSHOT_ON][0] & tray.MF_GRAYED

    entries = tray.build_menu_entries({"status": "paused", "active_session_id": "s1", "auto_screenshot": False})
    by_id = {item_id: (flags, label) for flags, item_id, label in entries}
    assert by_id[tray.ID_AUTO_SCREENSHOT_OFF][0] & tray.MF_GRAYED
    assert not (by_id[tray.ID_AUTO_SCREENSHOT_ON][0] & tray.MF_GRAYED)

    for state in (
        {"status": "processing", "active_session_id": "s1", "auto_screenshot": True},
        {"status": "stopped", "active_session_id": None, "auto_screenshot": False},
        {"status": "recording", "active_session_id": None, "auto_screenshot": True},
        {"status": "idle", "active_session_id": "s1", "auto_screenshot": True},
        None,
    ):
        assert tray.auto_screenshot_menu_enabled(state) == (False, False)


def test_tray_menu_reads_live_state_on_each_open(monkeypatch):
    states = iter(
        [
            {"status": "recording", "active_session_id": "s1", "auto_screenshot": True},
            {"status": "recording", "active_session_id": "s1", "auto_screenshot": False},
        ]
    )
    calls: list[str] = []

    def fake_request_state(url: str):
        calls.append(url)
        return next(states)

    monkeypatch.setattr(tray, "request_state", fake_request_state)
    application = tray.TrayApplication("http://127.0.0.1:8765")
    first = {item_id: flags for flags, item_id, _ in application._menu_entries()}
    second = {item_id: flags for flags, item_id, _ in application._menu_entries()}
    assert calls == ["http://127.0.0.1:8765", "http://127.0.0.1:8765"]
    assert not (first[tray.ID_AUTO_SCREENSHOT_OFF] & tray.MF_GRAYED)
    assert first[tray.ID_AUTO_SCREENSHOT_ON] & tray.MF_GRAYED
    assert second[tray.ID_AUTO_SCREENSHOT_OFF] & tray.MF_GRAYED
    assert not (second[tray.ID_AUTO_SCREENSHOT_ON] & tray.MF_GRAYED)


def test_tray_menu_grayed_when_state_unreachable(monkeypatch):
    def _fail(url: str):
        raise OSError("service down")

    monkeypatch.setattr(tray, "request_state", _fail)
    application = tray.TrayApplication("http://127.0.0.1:8765")
    flags = {item_id: flag for flag, item_id, _ in application._menu_entries()}
    assert flags[tray.ID_AUTO_SCREENSHOT_OFF] & tray.MF_GRAYED
    assert flags[tray.ID_AUTO_SCREENSHOT_ON] & tray.MF_GRAYED


def test_auto_screenshot_menu_commands_call_api(monkeypatch):
    calls: list[tuple[str, bool]] = []

    def fake_request_auto_screenshot(url: str, enabled: bool):
        calls.append((url, enabled))
        return {"ok": True, "auto_screenshot": bool(enabled)}

    monkeypatch.setattr(tray, "request_auto_screenshot", fake_request_auto_screenshot)
    application = tray.TrayApplication("http://127.0.0.1:8765")
    application._run_menu_command(tray.ID_AUTO_SCREENSHOT_OFF)
    application._run_menu_command(tray.ID_AUTO_SCREENSHOT_ON)
    assert calls == [("http://127.0.0.1:8765", False), ("http://127.0.0.1:8765", True)]


def test_auto_screenshot_menu_command_reports_failure(monkeypatch):
    errors: list[str] = []

    def _fail(url: str, enabled: bool):
        raise OSError("connection refused")

    monkeypatch.setattr(tray, "request_auto_screenshot", _fail)
    monkeypatch.setattr(tray, "show_error_dialog", errors.append)
    application = tray.TrayApplication("http://127.0.0.1:8765")
    application._run_menu_command(tray.ID_AUTO_SCREENSHOT_ON)
    assert errors and "切换自动截图失败" in errors[0]


def test_request_state_and_auto_screenshot_http_helpers(monkeypatch):
    captured: dict[str, object] = {}

    class FakeResponse:
        def __init__(self, payload: dict) -> None:
            self._payload = payload

        def __enter__(self) -> FakeResponse:
            return self

        def __exit__(self, *args) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(self._payload).encode()

    def fake_urlopen(request, timeout=None):
        if isinstance(request, str):
            captured.setdefault("state_requests", []).append((request, timeout))
            return FakeResponse({"status": "recording", "active_session_id": "s1", "auto_screenshot": True})
        captured["url"] = request.full_url
        captured["method"] = request.get_method()
        captured["data"] = json.loads(request.data.decode("utf-8"))
        captured["headers"] = dict(request.header_items())
        return FakeResponse({"ok": True, "auto_screenshot": False})

    monkeypatch.setattr(tray, "urlopen", fake_urlopen)
    state = tray.request_state("http://127.0.0.1:8765/")
    assert state["auto_screenshot"] is True
    assert captured["state_requests"] == [("http://127.0.0.1:8765/api/state", 1.0)]

    result = tray.request_auto_screenshot("http://127.0.0.1:8765/", False)
    assert result == {"ok": True, "auto_screenshot": False}
    assert captured["url"] == "http://127.0.0.1:8765/api/record/auto-screenshot"
    assert captured["method"] == "POST"
    assert captured["data"] == {"enabled": False}
    headers = {key.lower(): value for key, value in captured["headers"].items()}
    assert headers.get("content-type") == "application/json"


def test_tray_exit_stops_background_server(monkeypatch):
    import mrec.__main__ as main_module

    events: list[str] = []

    class FakeServer:
        def __init__(self, config) -> None:
            self.started = False
            self.should_exit = False
            self.force_exit = False

        def run(self) -> None:
            self.started = True
            while not self.should_exit:
                time.sleep(0.005)
            events.append("server-stopped")

    class FakeTray:
        def __init__(self, url: str, *, on_exit) -> None:
            self.url = url
            self.on_exit = on_exit

        def run(self) -> None:
            events.append("tray-open")
            self.on_exit()

    monkeypatch.setattr(tray, "is_mrec_running", lambda url: False)
    monkeypatch.setattr(tray, "TrayApplication", FakeTray)
    monkeypatch.setattr(main_module.uvicorn, "Server", FakeServer)
    assert _run_tray(object(), "127.0.0.1", 8765, "http://127.0.0.1:8765", open_at_start=False) == 0
    assert events == ["tray-open", "server-stopped"]


def test_second_tray_launch_opens_existing_console(monkeypatch):
    opened: list[str] = []
    monkeypatch.setattr(tray, "is_mrec_running", lambda url: True)
    monkeypatch.setattr(tray, "open_browser", opened.append)
    assert _run_tray(object(), "127.0.0.1", 8765, "http://127.0.0.1:8765", open_at_start=False) == 0
    assert opened == ["http://127.0.0.1:8765"]
