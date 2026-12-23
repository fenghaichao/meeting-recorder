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
