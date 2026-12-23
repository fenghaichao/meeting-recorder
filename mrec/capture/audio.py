"""双轨音频采集：系统声 WASAPI loopback 与麦克风，各写独立 WAV。"""

from __future__ import annotations

import threading
import wave
from pathlib import Path
from typing import Any, Callable

from ..core.clock import SessionClock
from .com import ensure_com_initialized
from .devices import DeviceError, open_loopback, open_microphone, resolve_microphone_name, resolve_speaker_name


class AudioCaptureError(RuntimeError):
    pass


class AudioTrackRecorder(threading.Thread):
    """一条音轨的采集线程。

    ``running_event`` 置位表示正在录制；清除表示暂停（关闭 recorder，不写样本）。
    ``stop_event`` 置位后退出并关闭 WAV。首帧真实到达时刻通过回调上报。
    """

    def __init__(
        self,
        *,
        track: str,
        path: str | Path,
        rate: int,
        channels: int,
        loopback: bool,
        device_name: str,
        clock: SessionClock,
        running_event: threading.Event,
        stop_event: threading.Event,
        on_first_frame: Callable[[int], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        soundcard_module: Any = None,
    ):
        super().__init__(name=f"mrec-audio-{track}", daemon=True)
        self.track = track
        self.path = Path(path)
        self.rate = int(rate)
        self.channels = int(channels)
        self.loopback = bool(loopback)
        self.device_name = device_name
        self.clock = clock
        self.running_event = running_event
        self.stop_event = stop_event
        self.on_first_frame = on_first_frame
        self.on_error = on_error
        self._soundcard_module = soundcard_module
        self.offset_ms: int | None = None
        self.frames_written = 0
        self.error: str | None = None
        self._blocksize = max(160, min(4800, int(self.rate * 0.02)))
        self._reported_first = False

    def _resolve_device(self) -> Any:
        if self._soundcard_module is not None:
            sc = self._soundcard_module
            name = self.device_name.strip()
            if not name:
                name = "fake-default"
            if self.loopback:
                try:
                    return sc.get_microphone(id=str(name), include_loopback=True)
                except Exception as exc:
                    raise DeviceError(f"无法打开系统声回环设备「{name}」：{exc}") from exc
            try:
                return sc.get_microphone(id=str(name), include_loopback=False)
            except Exception as exc:
                raise DeviceError(f"无法打开麦克风「{name}」：{exc}") from exc
        if self.loopback:
            name = resolve_speaker_name(self.device_name)
            return open_loopback(name)
        name = resolve_microphone_name(self.device_name)
        return open_microphone(name)

    def _report_error(self, message: str) -> None:
        self.error = message
        if self.on_error is not None:
            try:
                self.on_error(message)
            except Exception:
                pass

    def run(self) -> None:
        import numpy as np

        # 采集线程自己初始化 COM 公寓：soundcard 的设备枚举依赖线程级 COM，
        # 而这个线程与首次导入 soundcard 的线程并不是同一个。
        ensure_com_initialized()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        wav_file = None
        recorder = None
        try:
            wav_file = wave.open(str(self.path), "wb")
            wav_file.setnchannels(self.channels)
            wav_file.setsampwidth(2)
            wav_file.setframerate(self.rate)
            while not self.stop_event.is_set():
                if not self.running_event.is_set():
                    if recorder is not None:
                        try:
                            recorder.__exit__(None, None, None)
                        except Exception:
                            pass
                        recorder = None
                    self.stop_event.wait(0.02)
                    continue
                if recorder is None:
                    device = self._resolve_device()
                    recorder = device.recorder(samplerate=self.rate, channels=self.channels, blocksize=self._blocksize)
                    recorder.__enter__()
                try:
                    data = recorder.record(numframes=self._blocksize)
                except Exception as exc:
                    if self.stop_event.is_set() or not self.running_event.is_set():
                        continue
                    raise AudioCaptureError(f"{'系统声' if self.loopback else '麦克风'}采集读取失败：{exc}") from exc
                if self.stop_event.is_set():
                    break
                if not self.running_event.is_set():
                    # 暂停瞬间读到的一块数据丢弃，保证暂停期间不落任何新样本。
                    continue
                if data is None or len(data) == 0:
                    continue
                if not self._reported_first:
                    self._reported_first = True
                    self.offset_ms = int(self.clock.now_ms())
                    if self.on_first_frame is not None:
                        self.on_first_frame(self.offset_ms)
                samples = np.asarray(data, dtype=np.float32)
                if samples.ndim == 1:
                    samples = samples.reshape(-1, self.channels)
                pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
                wav_file.writeframesraw(pcm)
                self.frames_written += len(samples)
        except Exception as exc:
            message = str(exc) if isinstance(exc, (AudioCaptureError, DeviceError)) else f"音频采集异常：{exc}"
            self._report_error(message)
        finally:
            if recorder is not None:
                try:
                    recorder.__exit__(None, None, None)
                except Exception:
                    pass
            if wav_file is not None:
                try:
                    wav_file.close()
                except Exception:
                    pass
            if not self.stop_event.is_set() and self.error is None:
                self._report_error("音频采集意外结束")
            elif self.frames_written == 0 and self.error is None:
                label = "系统声" if self.loopback else "麦克风"
                self._report_error(
                    f"{label}轨未采集到任何音频数据。请检查默认设备、设备是否被占用，"
                    "并在会议开始前试录确认。"
                )

    def stop(self, timeout: float = 5.0) -> None:
        self.stop_event.set()
        self.join(timeout=timeout)
