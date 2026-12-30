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

    def start(self):
        self.alive = True

    def join(self, timeout=None):
        self.alive = False

    def is_alive(self):
        return self.alive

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
