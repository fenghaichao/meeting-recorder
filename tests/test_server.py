from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from mrec.capture.devices import DeviceError
from mrec.capture.service import RecorderService
from mrec.core import ConfigManager, EventBus, SessionStore
from mrec.server import create_app


class Clock:
    def __init__(self, t0):
        self.t0 = t0
        self.raw = 0
        self.paused_at = None
        self.paused_total = 0

    def now_ms(self):
        current = self.paused_at if self.paused_at is not None else self.raw
        return current - self.paused_total

    def advance(self, ms):
        self.raw += ms

    def pause(self):
        if self.paused_at is None:
            self.paused_at = self.raw

    def resume(self):
        if self.paused_at is not None:
            self.paused_total += self.raw - self.paused_at
            self.paused_at = None


class Audio:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.alive = False

    def start(self):
        self.alive = True
        self.kwargs["on_first_frame"](12)

    def join(self, timeout=None):
        self.alive = False

    def is_alive(self):
        return self.alive


class Screen:
    def __init__(self, **kwargs):
        self.clock = kwargs["clock"]
        self.saver = kwargs["saver"]
        self.alive = False
        self.auto_screenshot = bool(kwargs.get("auto_screenshot", True))
        self.auto_screenshot_calls: list[bool] = []

    def start(self):
        self.alive = True

    def join(self, timeout=None):
        self.alive = False

    def is_alive(self):
        return self.alive

    def set_auto_screenshot(self, enabled: bool) -> None:
        self.auto_screenshot = bool(enabled)
        self.auto_screenshot_calls.append(bool(enabled))

    def manual_capture(self):
        image = Image.new("RGB", (64, 40), (10, 40, 80))
        return self.saver(image, self.clock.now_ms(), "manual", ["manual"], image, 0.0, 123)


class Hotkey:
    def __init__(self, bindings, callbacks, on_error=None):
        self.bindings = bindings
        self.started = False

    def start(self):
        self.started = True

    def stop(self):
        self.started = False


class GoodPipeline:
    def __init__(self, store, config_manager, bus=None):
        self.store = store

    def run(self, sid):
        self.store.write_pipeline_state(sid, {"status": "done", "stages": {}})
        return {"status": "done"}


@pytest.fixture()
def app_env(tmp_path):
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<!doctype html><title>mrec</title>", encoding="utf-8")
    store = SessionStore(tmp_path / "data")
    config = ConfigManager(tmp_path / "config.yaml")
    bus = EventBus()
    clocks = []

    def clock_factory(t0):
        c = Clock(t0)
        clocks.append(c)
        return c

    service = RecorderService(
        store,
        config,
        bus,
        clock_factory=clock_factory,
        audio_factory=Audio,
        screen_factory=Screen,
        hotkey_factory=Hotkey,
        pipeline_factory=GoodPipeline,
        start_hotkeys=False,
    )
    app = create_app(service=service, static_dir=static)
    with TestClient(app) as client:
        yield client, service, store, config, clocks, bus


def test_index_and_state(app_env):
    client, *_ = app_env
    assert client.get("/").status_code == 200
    assert "mrec" in client.get("/").text
    state = client.get("/api/state").json()
    assert state["status"] == "idle"
    assert state["active_session_id"] is None
    assert state["config_ready"] is False  # 未配置 ASR/LLM 密钥
    assert client.get("/api/sessions").json() == {"sessions": []}


def test_recording_lifecycle_api(app_env):
    client, service, store, config, clocks, bus = app_env
    started = client.post("/api/record/start", json={"title": "产品周会"})
    assert started.status_code == 200
    sid = started.json()["id"]
    assert started.json()["title"] == "产品周会"
    assert client.get("/api/state").json()["status"] == "recording"
    assert client.post("/api/record/start", json={}).status_code == 409
    clocks[0].advance(1000)
    assert client.post("/api/record/pause").json()["status"] == "paused"
    assert client.post("/api/record/mark").status_code == 409
    clocks[0].advance(3000)
    assert client.post("/api/record/resume").json()["status"] == "recording"
    clocks[0].advance(500)
    marked = client.post("/api/record/mark")
    assert marked.status_code == 200
    frame = marked.json()
    assert frame["source"] == "manual" and frame["ts"] == 1500
    detail = client.get(f"/api/sessions/{sid}").json()
    assert detail["meta"]["frames_count"] == 1
    assert detail["frames"][0]["id"] == frame["id"]
    assert detail["marks"][0]["frame_id"] == frame["id"]
    assert detail["reports"] == {"html": False, "export_html": False, "md": False, "docx": False, "pdf": False}
    image = client.get(f"/api/sessions/{sid}/frames/{Path(frame['file']).name}")
    assert image.status_code == 200
    assert image.headers["content-type"] == "image/jpeg"
    assert client.get(f"/api/sessions/{sid}/report").status_code == 404
    assert client.post(f"/api/sessions/{sid}/process").status_code == 409
    assert client.delete(f"/api/sessions/{sid}").status_code == 409
    stopped = client.post("/api/record/stop")
    assert stopped.json()["status"] == "stopped"
    assert stopped.json()["duration_ms"] == 1500
    sessions = client.get("/api/sessions").json()["sessions"]
    assert len(sessions) == 1 and sessions[0]["id"] == sid
    processed = client.post(f"/api/sessions/{sid}/process")
    assert processed.status_code == 200 and processed.json()["status"] == "processing"
    service.wait_for_processing(5)
    detail = client.get(f"/api/sessions/{sid}").json()
    assert detail["meta"]["status"] == "done"
    assert client.delete(f"/api/sessions/{sid}").json() == {"ok": True}
    assert client.get(f"/api/sessions/{sid}").status_code == 404
    assert client.get("/api/sessions/no-such-session").status_code == 404


def test_auto_screenshot_toggle_api(app_env):
    client, service, store, config, clocks, bus = app_env
    assert client.get("/api/state").json()["auto_screenshot"] is False
    idle = client.post("/api/record/auto-screenshot", json={"enabled": False})
    assert idle.status_code == 409
    assert "自动截图" in idle.json()["detail"]

    assert client.post("/api/record/start", json={}).status_code == 200
    assert client.get("/api/state").json()["auto_screenshot"] is True
    toggled = client.post("/api/record/auto-screenshot", json={"enabled": False})
    assert toggled.status_code == 200
    assert toggled.json() == {"ok": True, "auto_screenshot": False}
    assert client.get("/api/state").json()["auto_screenshot"] is False
    assert service._active.screen_worker.auto_screenshot is False
    # 幂等重复设置。
    again = client.post("/api/record/auto-screenshot", json={"enabled": False})
    assert again.status_code == 200
    assert again.json() == {"ok": True, "auto_screenshot": False}

    # 暂停中仍可切换。
    assert client.post("/api/record/pause").json()["status"] == "paused"
    assert client.get("/api/state").json()["auto_screenshot"] is False
    assert client.post("/api/record/auto-screenshot", json={"enabled": True}).json() == {
        "ok": True,
        "auto_screenshot": True,
    }
    assert client.get("/api/state").json()["auto_screenshot"] is True
    assert client.post("/api/record/resume").json()["status"] == "recording"
    assert client.get("/api/state").json()["auto_screenshot"] is True

    assert client.post("/api/record/stop").json()["status"] == "stopped"
    assert client.get("/api/state").json()["auto_screenshot"] is False
    assert client.post("/api/record/auto-screenshot", json={"enabled": True}).status_code == 409


def test_start_recording_accepts_auto_screenshot_false(app_env):
    client, service, store, config, clocks, bus = app_env
    started = client.post("/api/record/start", json={"title": "关闭自动截图", "auto_screenshot": False})
    assert started.status_code == 200
    assert client.get("/api/state").json()["auto_screenshot"] is False
    assert service._active.screen_worker.auto_screenshot is False
    assert client.post("/api/record/stop").json()["status"] == "stopped"

    # 下一次录制不传 auto_screenshot 时恢复默认开启。
    assert client.post("/api/record/start", json={}).status_code == 200
    assert client.get("/api/state").json()["auto_screenshot"] is True
    assert client.post("/api/record/auto-screenshot", json={"enabled": False}).status_code == 200
    assert client.get("/api/state").json()["auto_screenshot"] is False


def test_reports_and_media_routes(app_env):
    client, service, store, config, clocks, bus = app_env
    sid = client.post("/api/record/start", json={}).json()["id"]
    service.stop_recording()
    directory = store.session_dir(sid)
    reports = directory / "reports"
    reports.mkdir(exist_ok=True)
    (reports / "report.html").write_text("<h1>纪要</h1>", encoding="utf-8")
    (reports / "export.html").write_text("<h1>离线</h1>", encoding="utf-8")
    (reports / "report.md").write_text("# 纪要", encoding="utf-8")
    (reports / "report.docx").write_bytes(b"PK\x03\x04fake")
    (reports / "report.pdf").write_bytes(b"%PDF-1.4 fake")
    audio = directory / "audio"
    audio.mkdir(exist_ok=True)
    (audio / "sys.wav").write_bytes(b"RIFFfake")
    (audio / "sys.flac").write_bytes(b"fLaCfake")
    html = client.get(f"/api/sessions/{sid}/report")
    assert html.status_code == 200
    assert html.headers["content-type"].startswith("text/html")
    assert html.headers["content-disposition"].startswith("inline")
    assert "纪要" in html.text
    export = client.get(f"/api/sessions/{sid}/export?format=html")
    assert export.status_code == 200
    assert export.headers["content-disposition"].startswith("attachment")
    assert "离线" in export.text
    md = client.get(f"/api/sessions/{sid}/export?format=md")
    assert md.status_code == 200 and md.headers["content-type"].startswith("text/markdown")
    docx = client.get(f"/api/sessions/{sid}/export?format=docx")
    assert docx.status_code == 200 and docx.content.startswith(b"PK")
    pdf = client.get(f"/api/sessions/{sid}/export?format=pdf")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    assert client.get(f"/api/sessions/{sid}/export?format=exe").status_code == 400
    wav = client.get(f"/api/sessions/{sid}/audio/sys.wav")
    assert wav.status_code == 200 and wav.headers["content-type"] == "audio/wav"
    flac = client.get(f"/api/sessions/{sid}/audio/sys.flac")
    assert flac.status_code == 200 and flac.headers["content-type"] == "audio/flac"
    assert client.get(f"/api/sessions/{sid}/audio/..%2Fmeta.json").status_code in {400, 404}
    assert client.get(f"/api/sessions/{sid}/frames/..%2Fmeta.json").status_code in {400, 404}
    assert client.get(f"/api/sessions/{sid}/frames/nope.jpg").status_code == 404


def test_config_api_masks_secret_and_validates(app_env):
    client, service, store, config, clocks, bus = app_env
    initial = client.get("/api/config").json()
    assert initial["ai"]["llm"]["api_key"] == ""
    assert initial["ai"]["llm"]["api_key_set"] is False
    assert initial["server"]["host"] == "127.0.0.1"
    updated = client.put(
        "/api/config",
        json={
            "ai": {"llm": {"api_key": "sk-secret-value", "model": "test-model"}},
            "capture": {"max_gap_s": 30},
            "server": {"port": 8766},
        },
    )
    assert updated.status_code == 200
    body = updated.json()
    assert body["ai"]["llm"]["api_key"] == ""
    assert body["ai"]["llm"]["api_key_set"] is True
    assert body["ai"]["llm"]["model"] == "test-model"
    assert body["capture"]["max_gap_s"] == 30
    assert "sk-secret-value" not in json.dumps(body)
    raw_text = config.path.read_text(encoding="utf-8")
    assert "sk-secret-value" in raw_text  # 本地配置保存，但 API 永不回传
    # 空 api_key 保留已有密钥
    again = client.put("/api/config", json={"ai": {"llm": {"api_key": "", "model": "another"}}}).json()
    assert again["ai"]["llm"]["api_key_set"] is True
    assert again["ai"]["llm"]["model"] == "another"
    bad = client.put("/api/config", json={"server": {"host": "0.0.0.0"}})
    assert bad.status_code == 400
    assert "回环" in bad.json()["detail"]
    bad_range = client.put("/api/config", json={"capture": {"scene_threshold": 2}})
    assert bad_range.status_code == 400
    cleared = client.put(
        "/api/config", json={"ai": {"llm": {"clear_api_key": True}}}
    ).json()
    assert cleared["ai"]["llm"]["api_key_set"] is False
    assert "sk-secret-value" not in config.path.read_text(encoding="utf-8")


def test_config_proxy_api_roundtrip_validation_and_persistence(app_env):
    client, service, store, config, clocks, bus = app_env
    initial = client.get("/api/config").json()
    assert initial["proxy"] == ""

    for blank in ("   ", " \t\n "):
        blank_update = client.put("/api/config", json={"proxy": blank})
        assert blank_update.status_code == 200
        assert blank_update.json()["proxy"] == ""
        assert client.get("/api/config").json()["proxy"] == ""
        assert ConfigManager(config.path).resolved["proxy"] == ""

    updated = client.put("/api/config", json={"proxy": "  http://127.0.0.1:19999  "})
    assert updated.status_code == 200
    assert updated.json()["proxy"] == "http://127.0.0.1:19999"
    assert client.get("/api/config").json()["proxy"] == "http://127.0.0.1:19999"
    assert ConfigManager(config.path).resolved["proxy"] == "http://127.0.0.1:19999"

    https_update = client.put("/api/config", json={"proxy": "https://proxy.example.com:8443"})
    assert https_update.status_code == 200
    assert https_update.json()["proxy"] == "https://proxy.example.com:8443"
    assert ConfigManager(config.path).resolved["proxy"] == "https://proxy.example.com:8443"
    assert "https://proxy.example.com:8443" in config.path.read_text(encoding="utf-8")

    ipv6_update = client.put("/api/config", json={"proxy": "http://[::1]:8080"})
    assert ipv6_update.status_code == 200
    assert ipv6_update.json()["proxy"] == "http://[::1]:8080"
    assert ConfigManager(config.path).resolved["proxy"] == "http://[::1]:8080"

    userinfo_update = client.put(
        "/api/config", json={"proxy": "http://user:pass@proxy.example.com:3128"}
    )
    assert userinfo_update.status_code == 200
    assert userinfo_update.json()["proxy"] == "http://user:pass@proxy.example.com:3128"
    assert ConfigManager(config.path).resolved["proxy"] == "http://user:pass@proxy.example.com:3128"

    assert client.put("/api/config", json={"proxy": "https://proxy.example.com:8443"}).status_code == 200
    valid_text = config.path.read_text(encoding="utf-8")
    for bad in (
        "ftp://127.0.0.1:21",
        "http://",
        "http://:8080",
        "not a url",
        "http://host\x00",
        "http://host\n",
        "http://exa\nmple.com",
        "http://host\t:8080",
        "http://host\x7f",
        "http://127.0.0.1:99999",
        "http://127.0.0.1:abc",
        123,
        None,
    ):
        response = client.put("/api/config", json={"proxy": bad})
        assert response.status_code == 400, bad
        assert "proxy" in response.json()["detail"]
        assert config.path.read_text(encoding="utf-8") == valid_text
        assert ConfigManager(config.path).resolved["proxy"] == "https://proxy.example.com:8443"
    assert client.get("/api/config").json()["proxy"] == "https://proxy.example.com:8443"

    cleared = client.put("/api/config", json={"proxy": ""})
    assert cleared.status_code == 200
    assert cleared.json()["proxy"] == ""
    assert ConfigManager(config.path).resolved["proxy"] == ""


def test_legacy_proxy_environment_endpoint_removed(app_env):
    client, *_ = app_env
    assert client.get("/api/config/proxy").status_code == 404


def test_model_catalog_route(app_env):
    client, *_ = app_env
    response = client.get("/api/model-catalog")
    assert response.status_code == 200
    payload = response.json()
    assert [role["id"] for role in payload["roles"]] == ["asr", "ocr", "vision", "llm"]
    providers = {item["id"]: item for item in payload["providers"]}
    assert "deepseek" in providers and "minimax_cn" in providers
    assert providers["minimax_cn"]["base_url"] == "https://api.minimax.cn/v1"
    assert providers["minimax_cn"]["roles"]["asr"]["lowest_model"] == "asr-1.0"
    assert providers["deepseek"]["roles"]["llm"]["lowest_model"] == "deepseek-flash"


def test_config_connection_test_route(app_env, monkeypatch):
    client, *_ = app_env
    import mrec.ai as ai_pkg

    seen = {}

    def fake_test(role, cfg, *, proxy=""):
        seen["role"] = role
        seen["model"] = cfg["model"]
        seen["proxy"] = proxy
        return {"ok": True, "message": "连接正常", "latency_ms": 12}

    monkeypatch.setattr(ai_pkg, "test_role_connection", fake_test, raising=False)
    result = client.post("/api/config/test", json={"role": "llm"})
    assert result.status_code == 200
    assert result.json() == {"ok": True, "message": "连接正常", "latency_ms": 12}
    assert seen["role"] == "llm"
    assert seen["model"] == "MiniMax-M3.1-Flash"
    assert seen["proxy"] == ""
    assert client.put("/api/config", json={"proxy": "http://127.0.0.1:19999"}).status_code == 200
    result = client.post("/api/config/test", json={"role": "llm"})
    assert result.status_code == 200
    assert seen["proxy"] == "http://127.0.0.1:19999"
    assert client.post("/api/config/test", json={"role": "bad"}).status_code == 400


def test_update_check_route_uses_configured_proxy(app_env, monkeypatch):
    client, _, _, config, _, _ = app_env
    import mrec.update as update_mod

    seen: list[dict[str, str]] = []

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps({"tag_name": "v9.9.9"}).encode("utf-8")

    class FakeOpener:
        def open(self, request, timeout=None):
            return FakeResponse()

    def fake_build_opener(handler):
        seen.append(dict(handler.proxies))
        return FakeOpener()

    monkeypatch.setattr(update_mod, "build_opener", fake_build_opener)
    direct = client.post("/api/update/check")
    assert direct.status_code == 200
    assert direct.json()["ok"] is True
    assert seen == [{}]

    assert client.put("/api/config", json={"proxy": "http://127.0.0.1:19999"}).status_code == 200
    proxied = client.post("/api/update/check")
    assert proxied.status_code == 200
    assert proxied.json()["ok"] is True
    assert seen[-1] == {"http": "http://127.0.0.1:19999", "https": "http://127.0.0.1:19999"}


def test_request_validation_errors_are_chinese(app_env):
    client, *_ = app_env
    result = client.post("/api/record/start", json={"title": "x" * 200})
    assert result.status_code == 422
    assert isinstance(result.json()["detail"], str)
    assert "title" in result.json()["detail"]


def test_audio_devices_route(app_env, monkeypatch):
    client, *_ = app_env
    monkeypatch.setattr(
        "mrec.server.list_audio_devices",
        lambda: {
            "speakers": [{"name": "Speakers", "id": "spk-1", "channels": 2}],
            "microphones": [{"name": "Mic", "id": "mic-1", "channels": 1}],
            "default_speaker": "Speakers",
            "default_microphone": "Mic",
        },
    )
    body = client.get("/api/audio/devices").json()
    assert body["speakers"][0]["name"] == "Speakers"
    assert body["speakers"][0]["id"] == "spk-1"
    assert body["default_microphone"] == "Mic"


def test_audio_devices_route_reports_error(app_env, monkeypatch):
    client, *_ = app_env

    def boom():
        raise DeviceError("无法加载 soundcard 音频库。")

    monkeypatch.setattr("mrec.server.list_audio_devices", boom)
    body = client.get("/api/audio/devices").json()
    assert body["speakers"] == []
    assert "soundcard" in body["error"]


def test_audio_test_route(app_env, monkeypatch):
    client, *_ = app_env
    seen = {}

    def fake_test(track, device, duration_ms=900, rate=48000):
        seen.update(track=track, device=device, duration_ms=duration_ms, rate=rate)
        return {
            "ok": True,
            "track": track,
            "device": device,
            "peak_db": -12.0,
            "message": "设备可用",
        }

    monkeypatch.setattr("mrec.server.test_audio_device", fake_test)
    result = client.post("/api/audio/test", json={"track": "sys", "device": "Speakers"})
    assert result.status_code == 200
    body = result.json()
    assert body["ok"] is True
    assert body["peak_db"] == -12.0
    assert seen["track"] == "sys"
    assert seen["device"] == "Speakers"
    assert seen["rate"] == 48000
    assert client.post("/api/audio/test", json={"track": "speaker"}).status_code == 400


def test_audio_test_route_reports_failure(app_env, monkeypatch):
    client, *_ = app_env

    def boom(track, device, duration_ms=900, rate=48000):
        raise DeviceError("无法打开麦克风「X」。")

    monkeypatch.setattr("mrec.server.test_audio_device", boom)
    body = client.post("/api/audio/test", json={"track": "mic", "device": "X"}).json()
    assert body["ok"] is False
    assert "无法打开麦克风" in body["message"]


def test_audio_test_route_blocks_while_recording(app_env, monkeypatch):
    client, service, *_ = app_env
    monkeypatch.setattr(
        "mrec.server.test_audio_device",
        lambda *args, **kwargs: {"ok": True, "message": "ok"},
    )
    client.post("/api/record/start", json={"title": "进行中的会议"})
    result = client.post("/api/audio/test", json={"track": "mic"})
    assert result.status_code == 409
    assert "录制进行中" in result.json()["detail"]
    client.post("/api/record/stop")


def test_import_api_runs_pipeline_and_serves_mixed_audio(app_env, tmp_path, monkeypatch):
    client, service, store, *_ = app_env

    def fake_import(source, store, *, session_id=None, title=None, options=None, on_progress=None):
        if on_progress is not None:
            on_progress("frames", 20, "替身抽帧")
        directory = store.session_dir(session_id)
        (directory / "audio").mkdir(parents=True, exist_ok=True)
        (directory / "audio" / "mixed.wav").write_bytes(b"RIFF-mixed")
        meta = store.read_meta(session_id)
        meta["status"] = "stopped"
        meta["source"] = "import"
        meta["audio"] = {"mixed": {"file": "audio/mixed.wav", "offset_ms": 0}}
        store.write_meta(session_id, meta)
        return meta

    monkeypatch.setattr("mrec.capture.import_video.import_video", fake_import)
    video = tmp_path / "talk.mp4"
    video.write_bytes(b"fake-video")

    response = client.post(
        "/api/import",
        json={"path": str(video), "title": "导入的会议", "frame_interval_s": 10, "max_frames": 5},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "processing"
    sid = body["session_id"]
    service.wait_for_processing(5)

    detail = client.get(f"/api/sessions/{sid}").json()
    assert detail["meta"]["status"] == "done"
    assert detail["meta"]["source"] == "import"
    audio = client.get(f"/api/sessions/{sid}/audio/mixed.wav")
    assert audio.status_code == 200
    assert audio.content == b"RIFF-mixed"
    assert client.post("/api/import", json={"path": ""}).status_code == 422


def test_update_api_reports_status_and_runs_check(app_env):
    client, *_ = app_env
    initial = client.get("/api/update").json()
    assert initial["ok"] is False
    assert initial["checking"] is False

    client.app.state.update._fetcher = lambda: {
        "ok": True,
        "current": "0.1.0",
        "latest": "0.2.0",
        "tag": "v0.2.0",
        "update_available": True,
        "url": "https://example.invalid/release",
        "published_at": None,
        "notes": "",
        "error": None,
    }
    result = client.post("/api/update/check").json()
    assert result["ok"] is True
    assert result["latest"] == "0.2.0"
    cached = client.get("/api/update").json()
    assert cached["update_available"] is True
    assert cached["checking"] is False


ARCHIVE_SUMMARY = {
    "conclusion": "会议通过了本季度发布计划。",
    "topics": [{"title": "发布范围", "summary": "先做本地版"}],
    "decisions": ["周五完成联调"],
    "todos": [{"task": "补齐测试", "owner": "小王", "due": "周四"}],
    "risks": ["时间较紧"],
    "open_questions": ["是否需要灰度发布？"],
    "keyframes": [{"id": "0001", "reason": "架构图"}],
}


def _tree_files(root):
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _write_archive_materials(directory, *, summary_json=True, summary_md=True):
    files = {
        "audio/sys.wav": b"RIFF-sys",
        "frames/0001_000001.jpg": b"jpeg-1",
        "cache/nested/a.json": b'{"cached": true}',
        "transcript.json": json.dumps({"segments": [{"start_ms": 0, "end_ms": 100, "text": "你好", "speaker": "me"}]}, ensure_ascii=False).encode("utf-8"),
        "frames_ai.json": b'{"frames": []}',
        "frames.jsonl": b'{"ts": 0, "id": "0001"}\n',
        "marks.jsonl": b"",
        "pipeline.json": b'{"status": "done"}',
        "report.html": b"<html>report</html>",
        "export.html": b"<html>export</html>",
    }
    for rel, content in files.items():
        path = directory / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    if summary_json:
        (directory / "summary.json").write_text(json.dumps(ARCHIVE_SUMMARY, ensure_ascii=False), encoding="utf-8")
    if summary_md:
        (directory / "summary.md").write_text("# 会议纪要\n\n## 结论\n\n通过\n", encoding="utf-8")
    return files


def _prepare_archivable(client, service, store, *, title, summary_json=True, summary_md=True):
    started = client.post("/api/record/start", json={"title": title})
    assert started.status_code == 200
    sid = started.json()["id"]
    service.stop_recording()
    directory = store.session_dir(sid)
    _write_archive_materials(directory, summary_json=summary_json, summary_md=summary_md)
    return sid, directory


def test_archive_api_success_detail_and_delete_semantics(app_env):
    client, service, store, *_ = app_env
    sid, directory = _prepare_archivable(client, service, store, title="归档会议")
    before_meta = store.read_meta(sid)
    listed = {item["id"]: item for item in client.get("/api/sessions").json()["sessions"]}
    assert listed[sid]["has_summary"] is True
    assert not listed[sid].get("archived")

    response = client.post(f"/api/sessions/{sid}/archive")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    session = body["session"]
    assert session["id"] == sid
    assert session["archived"] is True
    assert session["archived_at"]
    assert session["status"] == before_meta["status"] == "stopped"
    assert store.read_meta(sid)["archived"] is True
    assert sorted(path.name for path in directory.iterdir()) == ["meta.json", "summary.json", "summary.md"]

    trash_dir = store.trash_session_dir(sid)
    assert (trash_dir / "audio" / "sys.wav").read_bytes() == b"RIFF-sys"
    assert (trash_dir / "frames" / "0001_000001.jpg").read_bytes() == b"jpeg-1"
    assert (trash_dir / "cache" / "nested" / "a.json").is_file()
    assert (trash_dir / "report.html").is_file()
    manifest = json.loads((trash_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["session_id"] == sid
    assert manifest["title"] == "归档会议"
    assert manifest["archived_at"] == session["archived_at"]
    assert manifest["file_count"] == 10
    assert manifest["size_bytes"] == sum(item["size"] for item in manifest["files"])

    sessions = client.get("/api/sessions").json()["sessions"]
    archived_entry = next(item for item in sessions if item["id"] == sid)
    assert archived_entry["archived"] is True
    assert archived_entry["archived_at"] == session["archived_at"]
    assert archived_entry["has_summary"] is True

    detail = client.get(f"/api/sessions/{sid}")
    assert detail.status_code == 200
    payload = detail.json()
    assert payload["meta"]["archived"] is True
    assert payload["meta"]["status"] == "stopped"
    assert payload["summary"] == ARCHIVE_SUMMARY
    assert payload["summary_md"].startswith("# 会议纪要")
    assert payload["reports"] == {"html": False, "export_html": False, "md": False, "docx": False, "pdf": False}
    assert payload["frames"] == []
    assert payload["marks"] == []
    assert payload["pipeline"] == {}
    assert payload["transcript"] is None
    assert payload["frames_ai"] is None

    assert client.get(f"/api/sessions/{sid}/report").status_code == 404
    assert client.get(f"/api/sessions/{sid}/export?format=md").status_code == 404
    assert client.get(f"/api/sessions/{sid}/audio/sys.wav").status_code == 404
    assert client.get(f"/api/sessions/{sid}/frames/0001_000001.jpg").status_code == 404
    assert client.post(f"/api/sessions/{sid}/archive").status_code == 409
    assert client.post(f"/api/sessions/{sid}/process").status_code == 409

    deleted = client.delete(f"/api/sessions/{sid}")
    assert deleted.status_code == 200 and deleted.json() == {"ok": True}
    assert client.get(f"/api/sessions/{sid}").status_code == 404
    entries = client.get("/api/trash").json()["entries"]
    assert len(entries) == 1
    assert entries[0]["session_id"] == sid
    assert entries[0]["title"] == "归档会议"
    assert entries[0]["archived_at"] == session["archived_at"]
    assert entries[0]["session_deleted"] is True and entries[0]["deleted"] is True
    assert entries[0]["archived"] is True
    assert entries[0]["kind"] == "deleted"
    assert isinstance(entries[0]["deleted_at"], str) and entries[0]["deleted_at"]
    assert entries[0]["file_count"] == 13
    assert {"meta.json", "summary.json", "summary.md"} <= {item["path"] for item in entries[0]["files"]}
    merged_manifest = json.loads((store.trash_session_dir(sid) / "manifest.json").read_text(encoding="utf-8"))
    assert merged_manifest["session_deleted"] is True
    assert merged_manifest["archived_at"] == session["archived_at"]
    assert merged_manifest["deleted_at"] == entries[0]["deleted_at"]
    assert merged_manifest["file_count"] == 13
    assert merged_manifest["size_bytes"] == entries[0]["size_bytes"] == sum(
        item["size"] for item in merged_manifest["files"]
    )


def test_archive_api_accepts_markdown_only_summary_and_detail_falls_back(app_env):
    client, service, store, *_ = app_env
    sid, _ = _prepare_archivable(client, service, store, title="Markdown 纪要", summary_json=False)
    response = client.post(f"/api/sessions/{sid}/archive")
    assert response.status_code == 200
    assert response.json()["session"]["archived"] is True
    detail = client.get(f"/api/sessions/{sid}")
    assert detail.status_code == 200
    payload = detail.json()
    assert payload["summary"] is None
    assert payload["summary_md"].startswith("# 会议纪要")
    assert payload["has_summary"] is True
    assert payload["reports"] == {"html": False, "export_html": False, "md": False, "docx": False, "pdf": False}


def test_archive_api_rejects_active_processing_and_no_summary(app_env):
    client, service, store, config, clocks, bus = app_env
    started = client.post("/api/record/start", json={"title": "进行中的会议"})
    sid = started.json()["id"]
    directory = store.session_dir(sid)
    _write_archive_materials(directory)
    before = _tree_files(directory)
    response = client.post(f"/api/sessions/{sid}/archive")
    assert response.status_code == 409
    assert "不能归档" in response.json()["detail"]
    assert _tree_files(directory) == before
    assert not store.read_meta(sid).get("archived")
    assert not store.trash_session_dir(sid).exists()

    assert client.post("/api/record/pause").status_code == 200
    before = _tree_files(directory)
    paused = client.post(f"/api/sessions/{sid}/archive")
    assert paused.status_code == 409
    assert _tree_files(directory) == before
    assert not store.read_meta(sid).get("archived")
    assert not store.trash_session_dir(sid).exists()

    service.stop_recording()
    meta = store.read_meta(sid)
    meta["status"] = "processing"
    store.write_meta(sid, meta)
    before = _tree_files(directory)
    processing = client.post(f"/api/sessions/{sid}/archive")
    assert processing.status_code == 409
    assert _tree_files(directory) == before
    assert not store.read_meta(sid).get("archived")
    assert not store.trash_session_dir(sid).exists()

    meta = store.read_meta(sid)
    meta["status"] = "stopped"
    store.write_meta(sid, meta)
    (directory / "summary.json").unlink()
    (directory / "summary.md").unlink()
    before_missing = _tree_files(directory)
    missing_summary = client.post(f"/api/sessions/{sid}/archive")
    assert missing_summary.status_code == 409
    assert "智能纪要" in missing_summary.json()["detail"]
    assert _tree_files(directory) == before_missing
    assert not store.read_meta(sid).get("archived")
    assert not store.trash_session_dir(sid).exists()

    assert client.post("/api/sessions/no-such-session/archive").status_code == 404


def test_trash_api_list_fields_clear_idempotent_and_sessions_untouched(app_env):
    client, service, store, *_ = app_env
    sid1, _ = _prepare_archivable(client, service, store, title="第一场归档")
    sid2, _ = _prepare_archivable(client, service, store, title="第二场归档")
    for sid in (sid1, sid2):
        assert client.post(f"/api/sessions/{sid}/archive").status_code == 200

    listed = client.get("/api/trash")
    assert listed.status_code == 200
    entries = listed.json()["entries"]
    assert len(entries) == 2
    by_id = {entry["session_id"]: entry for entry in entries}
    for sid, title in ((sid1, "第一场归档"), (sid2, "第二场归档")):
        entry = by_id[sid]
        assert entry["title"] == title
        assert isinstance(entry["archived_at"], str) and entry["archived_at"]
        assert entry["session_deleted"] is False and entry["deleted"] is False
        assert entry["deleted_at"] is None
        assert entry["archived"] is True
        assert entry["kind"] == "archived"
        assert isinstance(entry["file_count"], int) and entry["file_count"] == 10
        assert isinstance(entry["size_bytes"], int) and entry["size_bytes"] > 0
        manifest = json.loads((store.trash_session_dir(sid) / "manifest.json").read_text(encoding="utf-8"))
        assert entry["file_count"] == manifest["file_count"] == len(manifest["files"])
        assert entry["size_bytes"] == manifest["size_bytes"] == sum(item["size"] for item in manifest["files"])

    archived_at_sid1 = by_id[sid1]["archived_at"]
    assert client.delete(f"/api/sessions/{sid1}").status_code == 200
    after_delete = client.get("/api/trash").json()["entries"]
    assert len(after_delete) == 2
    assert {entry["session_id"] for entry in after_delete} == {sid1, sid2}
    merged = next(entry for entry in after_delete if entry["session_id"] == sid1)
    untouched = next(entry for entry in after_delete if entry["session_id"] == sid2)
    assert merged["session_deleted"] is True and merged["deleted"] is True
    assert merged["archived"] is True
    assert merged["archived_at"] == archived_at_sid1
    assert isinstance(merged["deleted_at"], str) and merged["deleted_at"]
    assert merged["kind"] == "deleted"
    assert merged["file_count"] == 13
    assert {"meta.json", "summary.json", "summary.md", "audio/sys.wav"} <= {
        item["path"] for item in merged["files"]
    }
    assert untouched["session_deleted"] is False
    assert untouched["kind"] == "archived"
    assert untouched["file_count"] == 10

    cleared = client.delete("/api/trash")
    assert cleared.status_code == 200
    body = cleared.json()
    assert body["ok"] is True
    assert body["removed"] == 2
    assert list(store.trash_dir.iterdir()) == []
    assert client.get(f"/api/sessions/{sid1}").status_code == 404
    survivor = client.get(f"/api/sessions/{sid2}")
    assert survivor.status_code == 200
    assert survivor.json()["meta"]["archived"] is True
    assert survivor.json()["summary"] == ARCHIVE_SUMMARY
    assert (store.session_dir(sid2) / "summary.md").is_file()

    again = client.delete("/api/trash")
    assert again.status_code == 200
    assert again.json() == {"ok": True, "removed": 0}
    assert client.get("/api/trash").json() == {"entries": []}


def test_delete_moves_to_trash_and_restore_api_roundtrip(app_env):
    client, service, store, *_ = app_env
    sid, directory = _prepare_archivable(client, service, store, title="可还原会话")
    before = _tree_files(directory)
    before_meta = store.read_meta(sid)
    assert client.get(f"/api/sessions/{sid}").status_code == 200

    deleted = client.delete(f"/api/sessions/{sid}")

    assert deleted.status_code == 200 and deleted.json() == {"ok": True}
    assert client.get(f"/api/sessions/{sid}").status_code == 404
    assert all(item["id"] != sid for item in client.get("/api/sessions").json()["sessions"])
    assert not directory.exists()
    entries = client.get("/api/trash").json()["entries"]
    assert len(entries) == 1
    entry = entries[0]
    assert entry["session_id"] == sid
    assert entry["title"] == "可还原会话"
    assert entry["session_deleted"] is True and entry["deleted"] is True
    assert entry["kind"] == "deleted"
    assert isinstance(entry["deleted_at"], str) and entry["deleted_at"]
    assert entry["file_count"] == len(before)
    assert entry["size_bytes"] == sum(len(content) for content in before.values())
    assert sorted(item["path"] for item in entry["files"]) == sorted(before)
    trash_dir = store.trash_session_dir(sid)
    manifest = json.loads((trash_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["session_id"] == sid
    assert manifest["title"] == "可还原会话"
    assert manifest["session_deleted"] is True
    assert manifest["deleted_at"] == entry["deleted_at"]
    assert manifest["archived"] is False
    assert manifest["archived_at"] is None
    assert manifest["file_count"] == len(before)
    assert manifest["size_bytes"] == entry["size_bytes"]
    assert sorted(item["path"] for item in manifest["files"]) == sorted(before)

    restored = client.post(f"/api/trash/{sid}/restore")

    assert restored.status_code == 200
    body = restored.json()
    assert body["ok"] is True
    session = body["session"]
    assert session["id"] == sid
    assert session["title"] == "可还原会话"
    assert "archived" not in session and "archived_at" not in session
    assert session["updated_at"]
    assert {k: v for k, v in session.items() if k != "updated_at"} == {
        k: v for k, v in before_meta.items() if k != "updated_at"
    }
    assert not trash_dir.exists()
    assert client.get("/api/trash").json() == {"entries": []}
    restored_files = _tree_files(directory)
    assert {k: v for k, v in restored_files.items() if k != "meta.json"} == {
        k: v for k, v in before.items() if k != "meta.json"
    }
    detail = client.get(f"/api/sessions/{sid}").json()
    assert detail["meta"]["id"] == sid
    assert detail["summary"] == ARCHIVE_SUMMARY
    assert detail["summary_md"].startswith("# 会议纪要")
    assert detail["reports"]["html"] is True
    assert detail["reports"]["export_html"] is True
    assert detail["frames"] == [{"ts": 0, "id": "0001"}]
    assert detail["transcript"]["segments"][0]["text"] == "你好"
    assert detail["pipeline"] == {"status": "done"}
    report = client.get(f"/api/sessions/{sid}/report")
    assert report.status_code == 200 and "report" in report.text
    assert client.get(f"/api/sessions/{sid}/audio/sys.wav").content == b"RIFF-sys"
    assert client.get(f"/api/sessions/{sid}/frames/0001_000001.jpg").content == b"jpeg-1"
    processed = client.post(f"/api/sessions/{sid}/process")
    assert processed.status_code == 200
    service.wait_for_processing(5)
    assert client.get(f"/api/sessions/{sid}").json()["meta"]["status"] == "done"
    assert client.post(f"/api/trash/{sid}/restore").status_code == 404
    assert client.post("/api/trash/no-such-session/restore").status_code == 404
    assert client.post("/api/trash/bad%20id/restore").status_code == 400


@pytest.mark.parametrize("status", ["recording", "paused", "processing"])
def test_delete_rejects_active_statuses_without_changes(app_env, status):
    client, service, store, *_ = app_env
    sid, directory = _prepare_archivable(client, service, store, title=f"活跃删除-{status}")
    meta = store.read_meta(sid)
    meta["status"] = status
    store.write_meta(sid, meta)
    before = _tree_files(directory)
    trash_before = _tree_files(store.trash_dir)

    response = client.delete(f"/api/sessions/{sid}")

    assert response.status_code == 409
    assert _tree_files(directory) == before
    assert _tree_files(store.trash_dir) == trash_before
    assert store.list_trash() == []
    assert store.read_meta(sid)["status"] == status


def test_archived_delete_merges_single_trash_entry_and_restores_full_session_api(app_env):
    client, service, store, *_ = app_env
    sid, directory = _prepare_archivable(client, service, store, title="归档后删除")
    archived_response = client.post(f"/api/sessions/{sid}/archive")
    assert archived_response.status_code == 200
    archived_at = archived_response.json()["session"]["archived_at"]
    assert sorted(path.name for path in directory.iterdir()) == ["meta.json", "summary.json", "summary.md"]

    deleted = client.delete(f"/api/sessions/{sid}")

    assert deleted.status_code == 200 and deleted.json() == {"ok": True}
    assert client.get(f"/api/sessions/{sid}").status_code == 404
    assert not directory.exists()
    entries = client.get("/api/trash").json()["entries"]
    assert len(entries) == 1
    entry = entries[0]
    expected_paths = {
        "audio/sys.wav",
        "frames/0001_000001.jpg",
        "cache/nested/a.json",
        "transcript.json",
        "frames_ai.json",
        "frames.jsonl",
        "marks.jsonl",
        "pipeline.json",
        "report.html",
        "export.html",
        "meta.json",
        "summary.json",
        "summary.md",
    }
    assert entry["session_id"] == sid
    assert entry["title"] == "归档后删除"
    assert entry["archived_at"] == archived_at
    assert isinstance(entry["deleted_at"], str) and entry["deleted_at"]
    assert entry["session_deleted"] is True and entry["deleted"] is True
    assert entry["archived"] is True
    assert entry["kind"] == "deleted"
    assert {item["path"] for item in entry["files"]} == expected_paths
    assert entry["file_count"] == len(expected_paths)
    trash_dir = store.trash_session_dir(sid)
    manifest = json.loads((trash_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["session_id"] == sid
    assert manifest["archived_at"] == archived_at
    assert manifest["session_deleted"] is True
    assert manifest["deleted_at"] == entry["deleted_at"]
    assert manifest["file_count"] == len(expected_paths)
    assert manifest["size_bytes"] == entry["size_bytes"] == sum(item["size"] for item in manifest["files"])
    for rel in ("meta.json", "summary.json", "summary.md", "audio/sys.wav", "report.html"):
        assert (trash_dir / rel).is_file()
    assert store.read_json(trash_dir / "summary.json") == ARCHIVE_SUMMARY

    restored = client.post(f"/api/trash/{sid}/restore")

    assert restored.status_code == 200
    session = restored.json()["session"]
    assert session["id"] == sid
    assert "archived" not in session and "archived_at" not in session
    assert store.read_meta(sid)["status"] == "stopped"
    assert not trash_dir.exists()
    assert client.get("/api/trash").json() == {"entries": []}
    detail = client.get(f"/api/sessions/{sid}").json()
    assert detail["meta"].get("archived") is not True
    assert "archived_at" not in detail["meta"]
    assert detail["summary"] == ARCHIVE_SUMMARY
    assert detail["summary_md"].startswith("# 会议纪要")
    assert detail["reports"]["html"] is True
    assert detail["transcript"]["segments"][0]["text"] == "你好"
    assert detail["pipeline"] == {"status": "done"}
    assert client.get(f"/api/sessions/{sid}/report").status_code == 200
    assert client.get(f"/api/sessions/{sid}/audio/sys.wav").content == b"RIFF-sys"
    assert client.get(f"/api/sessions/{sid}/frames/0001_000001.jpg").content == b"jpeg-1"
    processed = client.post(f"/api/sessions/{sid}/process")
    assert processed.status_code == 200
    service.wait_for_processing(5)
    assert client.get(f"/api/sessions/{sid}").json()["meta"]["status"] == "done"
    assert client.post(f"/api/trash/{sid}/restore").status_code == 404


def test_archived_session_direct_restore_api(app_env):
    client, service, store, *_ = app_env
    sid, directory = _prepare_archivable(client, service, store, title="归档直接还原")
    archive = client.post(f"/api/sessions/{sid}/archive")
    assert archive.status_code == 200
    assert sorted(path.name for path in directory.iterdir()) == ["meta.json", "summary.json", "summary.md"]
    trash_dir = store.trash_session_dir(sid)
    assert (trash_dir / "audio" / "sys.wav").is_file()
    detail = client.get(f"/api/sessions/{sid}").json()
    assert detail["meta"]["archived"] is True
    assert detail["frames"] == [] and detail["transcript"] is None
    assert client.post(f"/api/sessions/{sid}/process").status_code == 409

    restored = client.post(f"/api/trash/{sid}/restore")

    assert restored.status_code == 200
    session = restored.json()["session"]
    assert session["id"] == sid
    assert "archived" not in session and "archived_at" not in session
    assert not trash_dir.exists()
    assert client.get("/api/trash").json() == {"entries": []}
    detail = client.get(f"/api/sessions/{sid}").json()
    assert detail["meta"].get("archived") is not True
    assert "archived_at" not in detail["meta"]
    assert detail["summary"] == ARCHIVE_SUMMARY
    assert detail["summary_md"].startswith("# 会议纪要")
    assert detail["reports"]["html"] is True
    assert detail["transcript"]["segments"][0]["text"] == "你好"
    assert detail["frames"] == [{"ts": 0, "id": "0001"}]
    assert client.get(f"/api/sessions/{sid}/report").status_code == 200
    assert client.get(f"/api/sessions/{sid}/audio/sys.wav").content == b"RIFF-sys"
    processed = client.post(f"/api/sessions/{sid}/process")
    assert processed.status_code == 200
    service.wait_for_processing(5)
    assert client.get(f"/api/sessions/{sid}").json()["meta"]["status"] == "done"


def test_clear_trash_then_delete_archived_restore_keeps_archived_minutes_only_api(app_env):
    client, service, store, *_ = app_env
    sid, directory = _prepare_archivable(client, service, store, title="清空后删除归档")
    archived = client.post(f"/api/sessions/{sid}/archive").json()["session"]
    archived_at = archived["archived_at"]
    cleared = client.delete("/api/trash")
    assert cleared.status_code == 200 and cleared.json()["removed"] == 1
    assert client.get("/api/trash").json() == {"entries": []}

    deleted = client.delete(f"/api/sessions/{sid}")

    assert deleted.status_code == 200 and deleted.json() == {"ok": True}
    assert client.get(f"/api/sessions/{sid}").status_code == 404
    assert not directory.exists()
    entries = client.get("/api/trash").json()["entries"]
    assert len(entries) == 1
    entry = entries[0]
    assert entry["session_id"] == sid
    assert entry["session_deleted"] is True
    assert entry["archived"] is True
    assert entry["archived_at"] == archived_at
    assert entry["kind"] == "deleted"
    assert entry["file_count"] == 3
    assert {item["path"] for item in entry["files"]} == {"meta.json", "summary.json", "summary.md"}
    trash_dir = store.trash_session_dir(sid)
    manifest = json.loads((trash_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["archived_at"] == archived_at
    assert manifest["session_deleted"] is True
    assert manifest["deleted_at"] == entry["deleted_at"]
    assert manifest["file_count"] == 3

    restored = client.post(f"/api/trash/{sid}/restore")

    assert restored.status_code == 200
    session = restored.json()["session"]
    assert session["id"] == sid
    assert session["archived"] is True
    assert session["archived_at"] == archived_at
    assert sorted(path.name for path in directory.iterdir()) == ["meta.json", "summary.json", "summary.md"]
    assert not trash_dir.exists()
    assert client.get("/api/trash").json() == {"entries": []}
    detail = client.get(f"/api/sessions/{sid}").json()
    assert detail["meta"]["archived"] is True
    assert detail["meta"]["archived_at"] == archived_at
    assert detail["summary"] == ARCHIVE_SUMMARY
    assert detail["summary_md"].startswith("# 会议纪要")
    assert detail["frames"] == []
    assert detail["reports"]["html"] is False
    assert client.get(f"/api/sessions/{sid}/report").status_code == 404
    assert client.post(f"/api/sessions/{sid}/process").status_code == 409
    assert client.post(f"/api/sessions/{sid}/archive").status_code == 409


def test_restore_conflict_rejected_without_changes_api(app_env):
    client, service, store, *_ = app_env
    sid, directory = _prepare_archivable(client, service, store, title="还原冲突")
    assert client.post(f"/api/sessions/{sid}/archive").status_code == 200
    (directory / "audio").mkdir(parents=True, exist_ok=True)
    (directory / "audio" / "sys.wav").write_bytes(b"existing-audio")
    before_session = _tree_files(directory)
    before_trash = _tree_files(store.trash_session_dir(sid))
    meta_before = store.read_meta(sid)

    response = client.post(f"/api/trash/{sid}/restore")

    assert 400 <= response.status_code < 500
    assert "冲突" in response.json()["detail"]
    assert _tree_files(directory) == before_session
    assert _tree_files(store.trash_session_dir(sid)) == before_trash
    assert store.read_meta(sid) == meta_before
    assert len(client.get("/api/trash").json()["entries"]) == 1


def test_restore_failure_rolls_back_via_api(app_env, monkeypatch):
    client, service, store, *_ = app_env
    sid, directory = _prepare_archivable(client, service, store, title="还原失败回滚")
    assert client.delete(f"/api/sessions/{sid}").status_code == 200
    trash_dir = store.trash_session_dir(sid)
    before_trash = _tree_files(trash_dir)
    original_move = SessionStore._move_entry
    calls = {"count": 0}

    def flaky_move(source, destination):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("模拟还原移动失败")
        return original_move(source, destination)

    monkeypatch.setattr(SessionStore, "_move_entry", staticmethod(flaky_move))

    response = client.post(f"/api/trash/{sid}/restore")

    assert 400 <= response.status_code < 500
    assert calls["count"] == 2
    assert not directory.exists()
    assert _tree_files(trash_dir) == before_trash
    entries = client.get("/api/trash").json()["entries"]
    assert len(entries) == 1 and entries[0]["session_id"] == sid


def test_trash_legacy_manifest_compat_and_restore_api(app_env):
    client, service, store, *_ = app_env
    sid, directory = _prepare_archivable(client, service, store, title="旧版归档条目")
    assert client.post(f"/api/sessions/{sid}/archive").status_code == 200
    archived_at = store.read_meta(sid)["archived_at"]
    trash_dir = store.trash_session_dir(sid)
    manifest_path = trash_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    legacy = {key: manifest[key] for key in ("session_id", "title", "archived_at", "file_count", "size_bytes", "files")}
    legacy["file_count"] = 999
    legacy["size_bytes"] = 999999
    manifest_path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")

    entries = client.get("/api/trash").json()["entries"]

    assert len(entries) == 1
    entry = entries[0]
    assert entry["session_id"] == sid
    assert entry["session_deleted"] is False and entry["deleted"] is False
    assert entry["deleted_at"] is None
    assert entry["archived"] is True
    assert entry["kind"] == "archived"
    assert entry["archived_at"] == archived_at
    assert entry["file_count"] == 10
    assert entry["size_bytes"] == sum((trash_dir / item["path"]).stat().st_size for item in entry["files"])

    restored = client.post(f"/api/trash/{sid}/restore")

    assert restored.status_code == 200
    session = restored.json()["session"]
    assert session["id"] == sid
    assert "archived" not in session and "archived_at" not in session
    assert client.get("/api/trash").json() == {"entries": []}
    assert (directory / "audio" / "sys.wav").read_bytes() == b"RIFF-sys"
    assert client.get(f"/api/sessions/{sid}").json()["reports"]["html"] is True


def test_frontend_archive_and_trash_structure():
    static = Path(__file__).resolve().parents[1] / "mrec" / "web" / "static"
    index = (static / "index.html").read_text(encoding="utf-8")
    app = (static / "app.js").read_text(encoding="utf-8")
    assert index.index('data-route="history"') < index.index('data-route="trash"') < index.index('data-route="config"')
    assert 'href="#/trash"' in index
    assert "回收站" in index and ">04<" in index
    for needle in (
        "function canArchiveSession",
        "function confirmArchiveSession",
        "function confirmClearTrash",
        "function restoreTrashEntry",
        "function renderTrash",
        "trash: '回收站'",
        "`/api/sessions/${encodeURIComponent(meta.id)}/archive`",
        "`/api/trash/${encodeURIComponent(id)}/restore`",
        "apiDelete('/api/trash')",
        "apiGet('/api/trash')",
        "confirmLabel: '移入回收站'",
        "移入回收站，可在回收站还原",
        "会话已移入回收站",
        "会话已从回收站还原",
        "已删除",
        "归档移出",
        "restoreBusyId",
        "还原中…",
        "暂存在这里，可随时还原",
        "已归档",
        "仅保留智能纪要",
        "清空回收站",
    ):
        assert needle in app, needle
    assert "state.trash.restoreBusyId" in app
    assert "disabled: restoreBusy || state.trash.clearing" in app
    segment = app[app.index("function renderHistoryList"):app.index("function refreshActionViews")]
    actions = segment[segment.index("class: 'session-row-actions'"):]
    assert actions.index("'打开'") < actions.index("'报告'") < actions.index("processLabel") < actions.index("归档中…") < actions.index("删除中…")
