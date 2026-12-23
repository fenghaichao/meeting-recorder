"""音频设备枚举的 COM 回归测试。

Windows 的 WASAPI 设备枚举依赖线程级 COM 公寓：首次导入 soundcard 的线程一旦
退出，进程就失去唯一的 MTA 公寓，其它线程的设备枚举会以
``CO_E_NOTINITIALIZED`` (0x800401f0) 失败。下面几组测试锁住修复后的行为。
"""

from __future__ import annotations

import sys
import threading
import types

import pytest

from mrec.capture import devices
from mrec.capture.com import ensure_com_initialized


def test_load_soundcard_initializes_com(monkeypatch):
    """取 soundcard 之前必须先初始化当前线程的 COM。"""
    calls: list[dict] = []
    monkeypatch.setattr(devices, "ensure_com_initialized", lambda **kwargs: calls.append(kwargs))
    monkeypatch.setitem(sys.modules, "soundcard", types.SimpleNamespace())

    devices.load_soundcard()

    assert calls, "load_soundcard 应该先初始化 COM"


def test_list_audio_devices_retries_after_com_failure(monkeypatch):
    """COM 公寓失效时应重建并重试，而不是直接返回空列表。"""

    class _FlakySoundcard:
        def __init__(self) -> None:
            self.calls = 0

        def _maybe_fail(self) -> None:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("Error 0x800401f0")

        def all_speakers(self):
            self._maybe_fail()
            return []

        def all_microphones(self, include_loopback=False):
            self._maybe_fail()
            return []

        def default_speaker(self):
            self._maybe_fail()
            return None

        def default_microphone(self):
            self._maybe_fail()
            return None

    fake = _FlakySoundcard()
    monkeypatch.setattr(devices, "load_soundcard", lambda: fake)

    result = devices.list_audio_devices()

    assert "speaker_error" not in result
    assert "microphone_error" not in result
    assert fake.calls >= 2, "第一次失败后应该重试"


def test_list_audio_devices_reports_com_failure(monkeypatch):
    """重试仍失败时要给出可读的中文说明，而不是裸 HRESULT。"""

    class _BrokenSoundcard:
        def all_speakers(self):
            raise RuntimeError("Error 0x800401f0")

        def all_microphones(self, include_loopback=False):
            raise RuntimeError("Error 0x800401f0")

        def default_speaker(self):
            raise RuntimeError("Error 0x800401f0")

        def default_microphone(self):
            raise RuntimeError("Error 0x800401f0")

    monkeypatch.setattr(devices, "load_soundcard", lambda: _BrokenSoundcard())

    result = devices.list_audio_devices()

    assert "0x800401f0" in result["speaker_error"]
    assert "COM" in result["speaker_error"]
    assert "0x800401f0" in result["microphone_error"]


def test_ensure_com_initialized_is_idempotent():
    """重复调用不应抛异常，也不应重复初始化。"""
    first = ensure_com_initialized()
    second = ensure_com_initialized()
    assert isinstance(first, bool)
    assert isinstance(second, bool)


@pytest.mark.skipif(sys.platform != "win32", reason="需要 Windows 音频设备")
def test_enumeration_works_from_worker_thread():
    """回归：工作线程（不是导入 soundcard 的线程）同样要能枚举设备。"""
    baseline = devices.list_audio_devices()
    if not baseline["speakers"] and not baseline["microphones"]:
        pytest.skip("本机没有可用音频设备")

    captured: dict[str, dict] = {}

    def worker() -> None:
        captured["value"] = devices.list_audio_devices()

    thread = threading.Thread(target=worker, name="mrec-device-test")
    thread.start()
    thread.join()

    value = captured["value"]
    assert not value.get("speaker_error"), value.get("speaker_error")
    assert not value.get("microphone_error"), value.get("microphone_error")
    assert len(value["speakers"]) == len(baseline["speakers"])
    assert len(value["microphones"]) == len(baseline["microphones"])
