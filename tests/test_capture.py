from __future__ import annotations

import threading
import time
import wave

import numpy as np
import pytest
from PIL import Image, ImageDraw

from mrec.capture.audio import AudioTrackRecorder
from mrec.capture.hotkey import MOD_ALT, MOD_CONTROL, HotkeyError, parse_hotkey
from mrec.capture.keyframe import (
    KeyframeConfig,
    KeyframeDecider,
    hamming_distance,
    phash,
    pixel_diff_ratio,
    probe_thumbnail,
)
from mrec.capture.screen import ScreenWorker
from mrec.capture.service import RecorderService, ServiceError
from mrec.core import ConfigManager, EventBus, SessionStore


class FakeClock:
    def __init__(self, t0):
        self.t0 = t0
        self.raw = 0
        self._paused_at = None
        self._paused_total = 0

    def advance(self, ms):
        self.raw += ms

    def now_ms(self):
        current = self._paused_at if self._paused_at is not None else self.raw
        return current - self._paused_total

    def pause(self):
        if self._paused_at is None:
            self._paused_at = self.raw

    def resume(self):
        if self._paused_at is not None:
            self._paused_total += self.raw - self._paused_at
            self._paused_at = None


class FakeAudio:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.track = kwargs["track"]
        self.frames_written = 0
        self.alive = False
        self.offset = 31 if self.track == "sys" else 47

    def start(self):
        self.alive = True
        self.kwargs["on_first_frame"](self.offset)

    def join(self, timeout=None):
        self.alive = False

    def is_alive(self):
        return self.alive


class FakeScreen:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.clock = kwargs["clock"]
        self.saver = kwargs["saver"]
        self.alive = False
        self.capture_calls = 0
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
        self.capture_calls += 1
        image = Image.new("RGB", (320, 200), (30, 80, 120))
        probe = probe_thumbnail(image, 160)
        return self.saver(image, self.clock.now_ms(), "manual", ["manual"], probe, 0.0, phash(probe))


class FakeHotkey:
    def __init__(self, bindings, callbacks, on_error=None):
        self.bindings = bindings
        self.callbacks = callbacks
        self.on_error = on_error
        self.started = False
        self.stopped = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True


def make_service(tmp_path, monkeypatch, *, audio_cls=FakeAudio, pipeline_factory=None, start_hotkeys=False):
    store = SessionStore(tmp_path / "data")
    config = ConfigManager(tmp_path / "config.yaml")
    bus = EventBus()
    clocks: list[FakeClock] = []

    def clock_factory(t0):
        clock = FakeClock(t0)
        clocks.append(clock)
        return clock

    service = RecorderService(
        store,
        config,
        bus,
        clock_factory=clock_factory,
        audio_factory=audio_cls,
        screen_factory=FakeScreen,
        hotkey_factory=FakeHotkey,
        pipeline_factory=pipeline_factory,
        start_hotkeys=start_hotkeys,
    )
    return service, store, config, bus, clocks


def test_service_start_pause_resume_stop(tmp_path, monkeypatch):
    service, store, _, bus, clocks = make_service(tmp_path, monkeypatch)
    sub = bus.subscribe()
    assert service.state()["status"] == "idle"
    meta = service.start_recording(title="周会")
    sid = meta["id"]
    assert service.state()["status"] == "recording"
    assert service.state()["active_session_id"] == sid
    clock = clocks[0]
    clock.advance(1200)
    paused = service.pause_recording()
    assert paused["status"] == "paused"
    clock.advance(5000)
    assert service.state()["elapsed_ms"] == 1200
    with pytest.raises(ServiceError):
        service.mark()
    resumed = service.resume_recording()
    assert resumed["status"] == "recording"
    clock.advance(800)
    assert service.state()["elapsed_ms"] == 2000
    stopped = service.stop_recording()
    assert stopped["status"] == "stopped"
    assert stopped["duration_ms"] == 2000
    assert stopped["ended_at"]
    assert service.state()["status"] == "stopped"
    assert service.state()["active_session_id"] is None
    stored = store.read_meta(sid)
    assert stored["status"] == "stopped"
    assert stored["audio"]["sys"]["offset_ms"] == 31
    assert stored["audio"]["mic"]["offset_ms"] == 47
    types = []
    while not sub.empty():
        types.append(sub.get_nowait()["type"])
    assert "session.started" in types and "session.paused" in types and "session.resumed" in types and "session.stopped" in types


def test_service_auto_screenshot_state_and_toggle(tmp_path, monkeypatch):
    service, store, _, bus, _ = make_service(tmp_path, monkeypatch)
    sub = bus.subscribe()
    assert service.state()["auto_screenshot"] is False
    with pytest.raises(ServiceError, match="当前没有正在进行的录制，无法切换自动截图"):
        service.set_auto_screenshot(False)

    service.start_recording(title="默认开启")
    assert service.state()["auto_screenshot"] is True
    worker = service._active.screen_worker
    assert worker.auto_screenshot is True
    while not sub.empty():
        sub.get_nowait()

    assert service.set_auto_screenshot(False) is False
    assert service.state()["auto_screenshot"] is False
    assert worker.auto_screenshot is False
    events = []
    while not sub.empty():
        events.append(sub.get_nowait())
    state_events = [event for event in events if event["type"] == "state"]
    assert state_events and state_events[-1]["data"]["auto_screenshot"] is False

    # 重复设置同一状态为幂等成功，不重复发布 state。
    assert service.set_auto_screenshot(False) is False
    assert sub.empty()

    # 暂停中可切换，暂停/恢复不重置开关状态。
    service.pause_recording()
    assert service.state()["auto_screenshot"] is False
    assert service.set_auto_screenshot(True) is True
    assert service.state()["auto_screenshot"] is True
    service.resume_recording()
    assert service.state()["auto_screenshot"] is True
    assert worker.auto_screenshot is True

    # 停止后无活跃会话返回 false 且不可切换；下一场录制重新默认开启。
    service.stop_recording()
    assert service.state()["auto_screenshot"] is False
    with pytest.raises(ServiceError):
        service.set_auto_screenshot(True)
    service.start_recording()
    assert service.state()["auto_screenshot"] is True
    assert service._active.screen_worker.auto_screenshot is True
    service.stop_recording()


def test_service_start_auto_screenshot_false_then_next_default_true(tmp_path, monkeypatch):
    service, store, _, _, _ = make_service(tmp_path, monkeypatch)
    service.start_recording(auto_screenshot=False)
    assert service.state()["auto_screenshot"] is False
    worker = service._active.screen_worker
    assert worker.kwargs["auto_screenshot"] is False
    assert worker.auto_screenshot is False
    service.stop_recording()
    assert service.state()["auto_screenshot"] is False
    service.start_recording()
    assert service.state()["auto_screenshot"] is True
    assert service._active.screen_worker.auto_screenshot is True
    service.stop_recording()


def test_service_hotkeys_auto_screenshot_actions(tmp_path, monkeypatch):
    service, store, _, bus, _ = make_service(tmp_path, monkeypatch, start_hotkeys=True)
    worker = service._hotkey_worker
    expected = {"start", "mark", "pause", "stop", "auto_screenshot_off", "auto_screenshot_on"}
    assert worker.started is True
    assert set(worker.bindings) >= expected
    assert set(worker.callbacks) == expected
    assert worker.bindings["auto_screenshot_off"] == "ctrl+alt+z"
    assert worker.bindings["auto_screenshot_on"] == "ctrl+alt+x"

    sub = bus.subscribe()
    # 无活跃录制时两项自动截图快捷键静默 no-op。
    worker.callbacks["auto_screenshot_off"]()
    worker.callbacks["auto_screenshot_on"]()
    assert service.state()["status"] == "idle"
    while not sub.empty():
        sub.get_nowait()

    worker.callbacks["start"]()
    assert service.state()["status"] == "recording"
    assert service.state()["auto_screenshot"] is True
    worker.callbacks["auto_screenshot_off"]()
    assert service.state()["auto_screenshot"] is False
    worker.callbacks["auto_screenshot_off"]()
    assert service.state()["auto_screenshot"] is False
    worker.callbacks["auto_screenshot_on"]()
    assert service.state()["auto_screenshot"] is True
    worker.callbacks["auto_screenshot_on"]()
    assert service.state()["auto_screenshot"] is True

    # 原有开始/暂停恢复/标记/停止快捷键继续工作。
    worker.callbacks["pause"]()
    assert service.state()["status"] == "paused"
    worker.callbacks["pause"]()
    assert service.state()["status"] == "recording"
    worker.callbacks["mark"]()
    sid = service.state()["active_session_id"]
    assert store.read_jsonl(sid, "frames.jsonl")
    worker.callbacks["stop"]()
    assert service.state()["status"] == "stopped"
    while not sub.empty():
        sub.get_nowait()
    worker.callbacks["auto_screenshot_off"]()
    worker.callbacks["auto_screenshot_on"]()
    remaining = []
    while not sub.empty():
        remaining.append(sub.get_nowait())
    assert [event for event in remaining if event["type"] == "error"] == []

    old = service._hotkey_worker
    service.restart_hotkeys()
    new = service._hotkey_worker
    assert new is not old and old.stopped is True and new.started is True
    assert set(new.callbacks) == expected


def test_service_manual_mark_and_files(tmp_path, monkeypatch):
    service, store, _, bus, clocks = make_service(tmp_path, monkeypatch)
    sub = bus.subscribe()
    meta = service.start_recording()
    sid = meta["id"]
    clocks[0].advance(1500)
    record = service.mark()
    assert record["source"] == "manual"
    assert record["ts"] == 1500
    assert record["file"].startswith("frames/")
    path = tmp_path / "data" / "sessions" / sid / record["file"]
    assert path.exists()
    with Image.open(path) as image:
        assert image.size == (320, 200)
    assert store.read_jsonl(sid, "frames.jsonl") == [record]
    marks = store.read_jsonl(sid, "marks.jsonl")
    assert len(marks) == 1 and marks[0]["frame_id"] == record["id"]
    stored = store.read_meta(sid)
    assert stored["frames_count"] == 1 and stored["marks_count"] == 1
    detail = service.get_session_detail(sid)
    assert detail["frames"][0]["id"] == record["id"]
    assert detail["reports"]["html"] is False
    types = []
    while not sub.empty():
        types.append(sub.get_nowait()["type"])
    assert "frame" in types and "mark" in types
    service.stop_recording()
    service.delete_session(sid)
    with pytest.raises(Exception):
        store.read_meta(sid)


def test_service_invalid_transitions_and_delete(tmp_path, monkeypatch):
    service, store, _, _, clocks = make_service(tmp_path, monkeypatch)
    with pytest.raises(ServiceError):
        service.pause_recording()
    with pytest.raises(ServiceError):
        service.resume_recording()
    with pytest.raises(ServiceError):
        service.stop_recording()
    with pytest.raises(ServiceError):
        service.mark()
    sid = service.start_recording()["id"]
    with pytest.raises(ServiceError):
        service.start_recording()
    with pytest.raises(ServiceError):
        service.delete_session(sid)
    service.stop_recording()
    service.delete_session(sid)
    with pytest.raises(Exception):
        store.read_meta(sid)
    assert service.state()["status"] == "idle"


def test_service_audio_error_is_reported(tmp_path, monkeypatch):
    class BadAudio(FakeAudio):
        def start(self):
            self.alive = True
            self.kwargs["on_error"]("系统声设备不可用")

    service, store, _, bus, _ = make_service(tmp_path, monkeypatch, audio_cls=BadAudio)
    sub = bus.subscribe()
    sid = service.start_recording()["id"]
    meta = store.read_meta(sid)
    assert "系统声设备不可用" in meta["error"]
    assert meta["track_errors"]["sys"] == "系统声设备不可用"
    types = []
    while not sub.empty():
        event = sub.get_nowait()
        types.append((event["type"], event["data"].get("track")))
    assert ("track", "sys") in types and ("error", None) in types
    service.stop_recording()


def test_service_processing_success_and_failure(tmp_path, monkeypatch):
    class GoodPipeline:
        def __init__(self, store, config_manager, bus=None):
            self.store = store
            self.bus = bus

        def run(self, sid):
            self.store.write_pipeline_state(sid, {"status": "done", "stages": {"asr": {"status": "done"}}})
            return {"status": "done", "files": {"html": "report.html"}}

    service, store, _, bus, _ = make_service(tmp_path, monkeypatch, pipeline_factory=GoodPipeline)
    sid = service.start_recording()["id"]
    with pytest.raises(ServiceError):
        service.start_processing(sid)
    service.stop_recording()
    result = service.start_processing(sid)
    assert result["status"] == "processing"
    service.wait_for_processing(5)
    meta = store.read_meta(sid)
    assert meta["status"] == "done"
    assert store.pipeline_state(sid)["status"] == "done"

    class BadPipeline:
        def __init__(self, store, config_manager, bus=None):
            self.store = store

        def run(self, sid):
            raise RuntimeError("模型未配置")

    service2, store2, _, _, _ = make_service(tmp_path / "two", monkeypatch, pipeline_factory=BadPipeline)
    sid2 = service2.start_recording()["id"]
    service2.stop_recording()
    service2.start_processing(sid2)
    service2.wait_for_processing(5)
    meta2 = store2.read_meta(sid2)
    assert meta2["status"] == "failed"
    assert "模型未配置" in meta2["error"]
    assert store2.pipeline_state(sid2)["status"] == "failed"


def test_service_recovers_orphans_on_init(tmp_path, monkeypatch):
    store = SessionStore(tmp_path / "data")
    orphan = store.create_session(1_700_000_000_000)["id"]
    config = ConfigManager(tmp_path / "config.yaml")
    RecorderService(store, config, start_hotkeys=False)
    assert store.read_meta(orphan)["status"] == "interrupted"


def test_hotkey_parse():
    assert parse_hotkey("ctrl+alt+r") == (MOD_CONTROL | MOD_ALT, ord("R"))
    assert parse_hotkey("Shift+F9")[1] == 0x78
    with pytest.raises(HotkeyError):
        parse_hotkey("ctrl+alt")
    with pytest.raises(HotkeyError):
        parse_hotkey("hyper+x")
    with pytest.raises(HotkeyError):
        parse_hotkey("ctrl+a+b")


def _slide(seed: int = 0, accent: tuple[int, int, int] = (20, 120, 90)) -> Image.Image:
    image = Image.new("RGB", (640, 360), (245, 242, 232))
    draw = ImageDraw.Draw(image)
    draw.rectangle((40, 40, 600, 90), fill=accent)
    for row in range(8):
        y = 120 + row * 25 + (seed % 3)
        draw.rectangle((50, y, 220 + ((row + seed) * 17) % 300, y + 8), fill=(60, 60, 60))
    if seed % 2:
        draw.ellipse((380, 180, 580, 330), fill=(210, 130, 70))
    return image


def test_phash_and_pixel_diff():
    a = _slide(1)
    b = _slide(1)
    c = _slide(2, accent=(150, 40, 60))
    assert phash(a) == phash(b)
    assert hamming_distance(phash(a), phash(c)) > 0
    assert pixel_diff_ratio(a, b) == 0.0
    assert pixel_diff_ratio(a, c) > 0.1
    thumb = probe_thumbnail(Image.new("RGB", (1920, 1080), "white"), 480)
    assert thumb.size == (480, 270)


def test_keyframe_decider_first_scene_max_gap():
    decider = KeyframeDecider(KeyframeConfig(scene_threshold=0.15, phash_threshold=5, max_gap_s=60))
    a = probe_thumbnail(_slide(1), 240)
    b = probe_thumbnail(_slide(2, accent=(150, 40, 60)), 240)
    assert decider.evaluate(a, 0) == ["first"]
    decider.mark_saved(a, 0)
    assert decider.evaluate(a, 500) == []
    assert decider.evaluate(a, 60_000) == ["max_gap"]
    reasons = decider.evaluate(b, 1000)
    assert "scene" in reasons


def test_manual_capture_skips_settle_and_pause_stops_auto(tmp_path):
    saved = []
    lock = threading.Lock()

    def saver(image, ts, source, reasons, probe, diff, frame_hash):
        record = {"ts": ts, "source": source, "reasons": reasons}
        with lock:
            saved.append(record)
        return record

    running = threading.Event()
    stop = threading.Event()
    running.set()
    clock = FakeClock(0)
    cfg = KeyframeConfig(probe_interval_ms=10, settle_ms=500, max_gap_s=60)
    worker = ScreenWorker(clock=clock, running_event=running, stop_event=stop, config=cfg, saver=saver, capture=lambda: Image.new("RGB", (320, 200), (250, 250, 250)))
    worker.start()
    time.sleep(0.06)
    clock.advance(100)
    start = time.monotonic()
    record = worker.manual_capture()
    elapsed = time.monotonic() - start
    assert record["source"] == "manual"
    assert elapsed < 0.3
    running.clear()
    time.sleep(0.05)
    count = len(saved)
    clock.advance(70_000)
    time.sleep(0.08)
    assert len(saved) == count
    stop.set()
    worker.join(2)
    assert not worker.is_alive()


def _wait_until(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def test_screen_worker_auto_screenshot_off_stops_probe_and_keeps_manual():
    saved: list[dict] = []
    lock = threading.Lock()

    def saver(image, ts, source, reasons, probe, diff, frame_hash):
        record = {"ts": ts, "source": source, "reasons": list(reasons)}
        with lock:
            saved.append(record)
        return record

    running = threading.Event()
    stop = threading.Event()
    running.set()
    clock = FakeClock(0)
    capture_calls = 0

    def capture():
        nonlocal capture_calls
        capture_calls += 1
        return Image.new("RGB", (320, 200), (250, 250, 250))

    cfg = KeyframeConfig(probe_interval_ms=10, settle_ms=0, max_gap_s=60)
    worker = ScreenWorker(clock=clock, running_event=running, stop_event=stop, config=cfg, saver=saver, capture=capture)
    worker.start()
    try:
        assert _wait_until(lambda: worker.auto_saved_count >= 1)
        assert worker.probe_count >= 1
        worker.set_auto_screenshot(False)
        time.sleep(0.05)
        probes_at_off = worker.probe_count
        calls_at_off = capture_calls
        auto_saved_at_off = worker.auto_saved_count
        clock.advance(120_000)
        time.sleep(0.08)
        assert worker.probe_count == probes_at_off
        assert capture_calls == calls_at_off
        assert worker.auto_saved_count == auto_saved_at_off
        assert worker.is_alive()

        record = worker.manual_capture()
        assert record["source"] == "manual"
        assert record["reasons"] == ["manual"]
        assert capture_calls == calls_at_off + 1
        with lock:
            assert any(item["source"] == "manual" for item in saved)
        time.sleep(0.05)
        assert worker.probe_count == probes_at_off
        assert worker.is_alive()
    finally:
        stop.set()
        worker.join(2)
    assert not worker.is_alive()


def test_screen_worker_reenable_rebaselines_and_resumes_scene_and_max_gap():
    saved: list[dict] = []
    lock = threading.Lock()

    def saver(image, ts, source, reasons, probe, diff, frame_hash):
        record = {"ts": ts, "source": source, "reasons": list(reasons)}
        with lock:
            saved.append(record)
        return record

    running = threading.Event()
    stop = threading.Event()
    running.set()
    clock = FakeClock(0)
    current = [Image.new("RGB", (320, 200), (245, 242, 232))]

    def capture():
        return current[0].copy()

    cfg = KeyframeConfig(probe_interval_ms=10, settle_ms=0, max_gap_s=60, scene_threshold=0.15, phash_threshold=5)
    worker = ScreenWorker(
        clock=clock,
        running_event=running,
        stop_event=stop,
        config=cfg,
        saver=saver,
        capture=capture,
        auto_screenshot=True,
    )
    worker.start()
    try:
        assert _wait_until(lambda: worker.auto_saved_count == 1)
        with lock:
            assert saved[0]["reasons"] == ["first"]

        worker.set_auto_screenshot(False)
        time.sleep(0.05)
        probes_at_off = worker.probe_count
        clock.advance(70_000)
        time.sleep(0.08)
        assert worker.auto_saved_count == 1
        assert worker.probe_count == probes_at_off

        # 关闭期间累计的时间超过 max_gap，重新开启后不得立刻误存一帧。
        worker.set_auto_screenshot(True)
        assert _wait_until(lambda: worker.decider.last_kept_at_ms == 70_000)
        probes_after_enable = worker.probe_count
        assert _wait_until(lambda: worker.probe_count >= probes_after_enable + 2)
        assert worker.auto_saved_count == 1

        # 开启后画面变化恢复 scene 判定。
        current[0] = Image.new("RGB", (320, 200), (20, 120, 90))
        assert _wait_until(lambda: worker.auto_saved_count >= 2)
        with lock:
            latest = saved[-1]
        assert latest["source"] == "auto"
        assert "scene" in latest["reasons"]

        # 画面稳定后，开启期间重新计时的 max_gap 触发留帧。
        last_ts = latest["ts"]
        clock.advance(last_ts + 60_000 - clock.now_ms())
        assert _wait_until(lambda: worker.auto_saved_count >= 3)
        with lock:
            latest = saved[-1]
        assert "max_gap" in latest["reasons"]
    finally:
        stop.set()
        worker.join(2)
    assert not worker.is_alive()


class _FakeRecorder:
    def __init__(self, channels):
        self.channels = channels
        self.closed = False
        self.rate = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True

    def record(self, numframes):
        time.sleep(0.005)
        return np.full((numframes, self.channels), 0.1, dtype=np.float32)


class _FakeDevice:
    def __init__(self):
        self.recorders = []

    def recorder(self, **kwargs):
        rec = _FakeRecorder(kwargs["channels"])
        rec.rate = kwargs["samplerate"]
        self.recorders.append(rec)
        return rec


class _FakeSC:
    def __init__(self):
        self.device = _FakeDevice()

    def get_microphone(self, id=None, include_loopback=False):
        return self.device


def test_audio_worker_writes_wav_and_respects_pause(tmp_path):
    sc = _FakeSC()
    running = threading.Event()
    stop = threading.Event()
    running.set()
    offsets = []
    errors = []
    clock = FakeClock(0)
    path = tmp_path / "mic.wav"
    worker = AudioTrackRecorder(
        track="mic",
        path=path,
        rate=48000,
        channels=1,
        loopback=False,
        device_name="fake",
        clock=clock,
        running_event=running,
        stop_event=stop,
        on_first_frame=offsets.append,
        on_error=errors.append,
        soundcard_module=sc,
    )
    worker.start()
    deadline = time.monotonic() + 2
    while worker.frames_written == 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert worker.frames_written > 0
    assert offsets and offsets[0] == 0
    running.clear()
    time.sleep(0.08)
    paused_frames = worker.frames_written
    time.sleep(0.08)
    assert worker.frames_written == paused_frames
    running.set()
    time.sleep(0.08)
    assert worker.frames_written > paused_frames
    stop.set()
    worker.join(3)
    assert not worker.is_alive()
    assert errors == []
    with wave.open(str(path), "rb") as wav:
        assert wav.getnchannels() == 1
        assert wav.getsampwidth() == 2
        assert wav.getframerate() == 48000
        assert wav.getnframes() == worker.frames_written
