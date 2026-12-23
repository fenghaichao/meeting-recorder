from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

import mrec.capture.import_video as import_mod
from mrec.capture.import_video import (
    ImportError,
    ImportOptions,
    effective_interval,
    import_video,
    probe_media,
)
from mrec.capture.service import RecorderService, ServiceError
from mrec.core import ConfigManager, EventBus, SessionStore

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
requires_ffmpeg = pytest.mark.skipif(not FFMPEG or not FFPROBE, reason="需要本机 ffmpeg/ffprobe")


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------
def test_effective_interval_respects_min_interval_and_frame_cap() -> None:
    # 短会议：用户间隔优先。
    assert effective_interval(60.0, 60, 30) == 60
    assert effective_interval(0.0, 5, 30) == 5
    # 1 小时视频、最多 30 帧：ceil(3600 / 29) = 125 秒。
    assert effective_interval(3600.0, 60, 30) == 125
    # 间隔 1 秒但帧数有限时，仍按上限放宽。
    assert effective_interval(100.0, 1, 10) == 12
    # 上限为 0/1 时至少保底 1 帧间隔。
    assert effective_interval(10.0, 1, 1) == 10
    assert effective_interval(10.0, 1, 0) == 10


def test_probe_media_rejects_non_video_input(tmp_path: Path) -> None:
    if not FFPROBE:
        pytest.skip("需要本机 ffprobe")
    fake = tmp_path / "notes.txt"
    fake.write_text("这不是视频", encoding="utf-8")
    with pytest.raises(ImportError):
        probe_media(fake, ffprobe=FFPROBE)


def test_import_video_missing_source(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "data")
    with pytest.raises(ImportError):
        import_video(tmp_path / "no-such-video.mp4", store)


# ---------------------------------------------------------------------------
# 真实 ffmpeg 集成
# ---------------------------------------------------------------------------
def _make_video(path: Path, *, seconds: int = 4, with_audio: bool = True) -> Path:
    cmd = [
        str(FFMPEG),
        "-y",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=size=320x180:rate=10:duration={seconds}",
    ]
    if with_audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=44100:duration={seconds}"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p"]
    if with_audio:
        cmd += ["-c:a", "aac", "-shortest"]
    cmd.append(str(path))
    subprocess.run(cmd, check=True, capture_output=True)
    return path


@requires_ffmpeg
def test_import_video_builds_frames_and_mixed_audio(tmp_path: Path) -> None:
    video = _make_video(tmp_path / "meeting.mp4", seconds=4)
    store = SessionStore(tmp_path / "data")
    progress: list[tuple[str, int, str]] = []

    meta = import_video(
        video,
        store,
        title="导入的周会",
        options=ImportOptions(frame_interval_s=1, max_frames=10, ffmpeg=FFMPEG, ffprobe=FFPROBE),
        on_progress=lambda stage, pct, message: progress.append((stage, pct, message)),
    )

    sid = str(meta["id"])
    assert meta["source"] == "import"
    assert meta["status"] == "stopped"
    assert meta["title"] == "导入的周会"
    assert meta["source_name"] == "meeting.mp4"
    assert meta["duration_ms"] >= 3000
    assert meta["import"]["has_audio"] is True
    directory = store.session_dir(sid)
    records = store.read_jsonl(sid, "frames.jsonl")
    assert 3 <= len(records) <= 5
    assert [row["ts"] for row in records] == sorted(row["ts"] for row in records)
    for row in records:
        assert row["source"] == "import"
        assert row["reasons"] == ["import"]
        assert len(row["phash"]) == 16
        assert (directory / row["file"]).is_file()
        assert row["width"] == 320 and row["height"] == 180
    assert meta["frames_count"] == len(records)
    assert meta["audio"]["mixed"]["file"] == "audio/mixed.wav"
    assert meta["audio"]["mixed"]["rate"] == 16000
    assert (directory / "audio/mixed.wav").stat().st_size > 44
    assert progress and progress[-1][0] == "import"
    assert any(stage == "frames" for stage, _, _ in progress)


@requires_ffmpeg
def test_import_video_without_audio_keeps_video_only(tmp_path: Path) -> None:
    video = _make_video(tmp_path / "silent.mp4", seconds=2, with_audio=False)
    store = SessionStore(tmp_path / "data")
    meta = import_video(video, store, options=ImportOptions(frame_interval_s=1, ffmpeg=FFMPEG, ffprobe=FFPROBE))
    assert meta["audio"] == {}
    assert meta["import"]["has_audio"] is False
    assert meta["title"] == "silent"
    assert store.read_jsonl(str(meta["id"]), "frames.jsonl")


@requires_ffmpeg
def test_import_video_honours_max_frames(tmp_path: Path) -> None:
    video = _make_video(tmp_path / "long.mp4", seconds=6)
    store = SessionStore(tmp_path / "data")
    meta = import_video(
        video,
        store,
        options=ImportOptions(frame_interval_s=1, max_frames=3, ffmpeg=FFMPEG, ffprobe=FFPROBE),
    )
    records = store.read_jsonl(str(meta["id"]), "frames.jsonl")
    assert 1 <= len(records) <= 3


# ---------------------------------------------------------------------------
# 服务编排（用替身导入，不依赖 ffmpeg）
# ---------------------------------------------------------------------------
class _Clock:
    def __init__(self, t0: int):
        self.t0 = t0
        self.raw = 0

    def now_ms(self) -> int:
        return self.raw

    def pause(self) -> None:
        pass

    def resume(self) -> None:
        pass


class _Audio:
    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def start(self) -> None:
        self.kwargs["on_first_frame"](0)

    def join(self, timeout=None) -> None:
        pass

    def is_alive(self) -> bool:
        return False


class _Screen:
    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def start(self) -> None:
        pass

    def join(self, timeout=None) -> None:
        pass

    def is_alive(self) -> bool:
        return False


class _Hotkey:
    def __init__(self, bindings, callbacks, on_error=None):
        pass

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass


class _Pipeline:
    def __init__(self, store, config_manager, bus=None):
        self.store = store

    def run(self, sid: str):
        self.store.write_pipeline_state(sid, {"status": "done", "stages": {}})
        return {"status": "done", "files": {}}


def _make_service(tmp_path: Path) -> tuple[RecorderService, SessionStore]:
    store = SessionStore(tmp_path / "data")
    config = ConfigManager(tmp_path / "config.yaml")
    service = RecorderService(
        store,
        config,
        EventBus(),
        clock_factory=_Clock,
        audio_factory=_Audio,
        screen_factory=_Screen,
        hotkey_factory=_Hotkey,
        pipeline_factory=_Pipeline,
        start_hotkeys=False,
    )
    return service, store


def test_service_import_runs_pipeline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_import(source, store, *, session_id=None, title=None, options=None, on_progress=None):
        captured["source"] = Path(source)
        captured["title"] = title
        captured["options"] = options
        if on_progress is not None:
            on_progress("frames", 15, "替身抽帧")
        meta = store.read_meta(session_id)
        meta["status"] = "stopped"
        meta["source"] = "import"
        meta["audio"] = {"mixed": {"file": "audio/mixed.wav", "offset_ms": 0}}
        store.write_meta(session_id, meta)
        return meta

    monkeypatch.setattr(import_mod, "import_video", fake_import)
    source = tmp_path / "talk.mp4"
    source.write_bytes(b"fake-video")
    service, store = _make_service(tmp_path)

    result = service.start_import(str(source), title="导入测试", frame_interval_s=5, max_frames=7)
    assert result["status"] == "processing"
    service.wait_for_processing(5)

    meta = store.read_meta(result["session_id"])
    assert meta["status"] == "done"
    assert meta["source"] == "import"
    assert captured["source"] == source
    assert captured["title"] == "导入测试"
    assert captured["options"].frame_interval_s == 5
    assert captured["options"].max_frames == 7


def test_service_import_rejects_while_recording(tmp_path: Path) -> None:
    service, _ = _make_service(tmp_path)
    source = tmp_path / "talk.mp4"
    source.write_bytes(b"fake-video")
    service.start_recording()
    try:
        with pytest.raises(ServiceError):
            service.start_import(str(source))
    finally:
        service.stop_recording()


def test_service_import_rejects_missing_file(tmp_path: Path) -> None:
    service, _ = _make_service(tmp_path)
    with pytest.raises(ServiceError):
        service.start_import(str(tmp_path / "missing.mp4"))
