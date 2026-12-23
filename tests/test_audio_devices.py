from __future__ import annotations

import numpy as np
import pytest

from mrec.capture import audio_test, devices
from mrec.capture.devices import DeviceError, list_audio_devices


def _install(monkeypatch, fake):
    """让试录与设备解析都使用同一个假的 soundcard 模块。"""
    monkeypatch.setattr(audio_test, "load_soundcard", lambda: fake)
    monkeypatch.setattr(devices, "load_soundcard", lambda: fake)
    return fake


class _FakeRecorder:
    def __init__(self, channels, level, silent=False):
        self.channels = channels
        self.level = level
        self.silent = silent
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True

    def record(self, numframes):
        if self.silent:
            return np.zeros((0, self.channels), dtype=np.float32)
        return np.full((numframes, self.channels), self.level, dtype=np.float32)


class _FakeDevice:
    def __init__(self, name, level, silent=False):
        self.name = name
        self.level = level
        self.silent = silent
        self.recorders = []

    def recorder(self, samplerate=None, channels=None, blocksize=None):
        recorder = _FakeRecorder(channels or 1, self.level, self.silent)
        self.recorders.append(recorder)
        return recorder


class _FakeSoundcard:
    def __init__(self, level=0.5, silent=False):
        self.level = level
        self.silent = silent
        self.requested = []
        self.device = _FakeDevice("Fake Device", level, silent)

    def get_microphone(self, id=None, include_loopback=False):
        self.requested.append((id, include_loopback))
        if id == "不存在的设备":
            raise RuntimeError("device not found")
        return self.device

    def default_microphone(self):
        return _FakeDevice("Default Mic", self.level, self.silent)

    def default_speaker(self):
        return _FakeDevice("Default Speaker", self.level, self.silent)

    def all_microphones(self, include_loopback=False):
        return [self.device]

    def all_speakers(self):
        return [self.device]


def test_test_audio_device_reports_levels(monkeypatch):
    _install(monkeypatch, _FakeSoundcard(level=0.5))

    result = audio_test.test_audio_device("mic", "Microphone (KT USB Audio)", duration_ms=200, rate=48000)

    assert result["ok"] is True
    assert result["track"] == "mic"
    assert result["device"] == "Microphone (KT USB Audio)"
    assert result["has_signal"] is True
    assert result["peak_db"] == pytest.approx(-6.0, abs=0.2)
    assert result["rms_db"] == pytest.approx(-6.0, abs=0.2)
    assert result["samples"] > 0
    assert "已检测到声音" in result["message"]


def test_test_audio_device_uses_default_when_name_empty(monkeypatch):
    _install(monkeypatch, _FakeSoundcard(level=0.2))

    result = audio_test.test_audio_device("mic", "", duration_ms=200, rate=48000)

    assert result["device"] == "Default Mic"
    assert result["peak_db"] == pytest.approx(-14.0, abs=0.2)


def test_test_audio_device_sys_track_requests_loopback(monkeypatch):
    fake = _install(monkeypatch, _FakeSoundcard(level=0.4))

    result = audio_test.test_audio_device("sys", "Speakers", duration_ms=200, rate=48000)

    assert result["track"] == "sys"
    assert fake.requested == [("Speakers", True)]


def test_test_audio_device_reports_silence(monkeypatch):
    _install(monkeypatch, _FakeSoundcard(level=0.0))

    result = audio_test.test_audio_device("mic", "Microphone", duration_ms=200, rate=48000)

    assert result["ok"] is True
    assert result["has_signal"] is False
    assert "未检测到明显声音" in result["message"]


def test_test_audio_device_rejects_unknown_track(monkeypatch):
    _install(monkeypatch, _FakeSoundcard())
    with pytest.raises(DeviceError):
        audio_test.test_audio_device("speaker", "x")


def test_test_audio_device_reports_missing_device(monkeypatch):
    _install(monkeypatch, _FakeSoundcard())

    with pytest.raises(DeviceError) as excinfo:
        audio_test.test_audio_device("mic", "不存在的设备", duration_ms=200)
    assert "无法打开麦克风" in str(excinfo.value)


def test_test_audio_device_reports_empty_stream(monkeypatch):
    _install(monkeypatch, _FakeSoundcard(silent=True))

    with pytest.raises(DeviceError) as excinfo:
        audio_test.test_audio_device("mic", "Microphone", duration_ms=200)
    assert "没有返回任何音频数据" in str(excinfo.value)


def test_list_audio_devices_includes_ids(monkeypatch):
    fake = _FakeSoundcard()
    _install(monkeypatch, fake)
    fake.device.id = "{0.0.0.00000000}.{fake}"

    result = list_audio_devices()

    assert result["speakers"][0]["name"] == "Fake Device"
    assert result["speakers"][0]["id"] == "{0.0.0.00000000}.{fake}"
    assert result["microphones"][0]["name"] == "Fake Device"
