"""音频设备试录：短暂打开设备并测量电平，供配置页「测试」按钮使用。

试录使用与正式录制一致的采样率与声道数，因此结果能反映真实采集路径
能否打开设备、能否持续输出数据，以及当前是否有声音。
"""

from __future__ import annotations

import math
from typing import Any

from .com import ensure_com_initialized
from .devices import (
    DeviceError,
    load_soundcard,
    open_loopback,
    open_microphone,
    resolve_microphone_name,
    resolve_speaker_name,
)

TRACK_LABELS = {"sys": "系统声", "mic": "麦克风"}
DEFAULT_DURATION_MS = 900
MIN_DURATION_MS = 200
MAX_DURATION_MS = 5000
# 峰值高于该阈值视为检测到声音（低于此基本只剩底噪）。
SIGNAL_FLOOR_DB = -45.0


def _to_db(value: float) -> float:
    if value <= 0:
        return -120.0
    return max(-120.0, 20.0 * math.log10(value))


def test_audio_device(
    track: str,
    device_name: str = "",
    *,
    duration_ms: int = DEFAULT_DURATION_MS,
    rate: int = 48000,
) -> dict[str, Any]:
    """打开指定音频设备并录制一小段，返回电平指标。

    ``track`` 为 ``sys``（系统声回环）或 ``mic``（麦克风）；``device_name``
    留空表示使用系统默认设备。设备不可用时抛出 :class:`DeviceError`。
    """
    key = str(track or "").strip().lower()
    if key not in TRACK_LABELS:
        raise DeviceError("音轨只能是 sys（系统声）或 mic（麦克风）。")
    label = TRACK_LABELS[key]
    loopback = key == "sys"
    channels = 2 if loopback else 1
    requested = str(device_name or "").strip()
    millis = max(MIN_DURATION_MS, min(MAX_DURATION_MS, int(duration_ms)))

    sc = load_soundcard()
    try:
        if requested:
            resolved = requested
        elif loopback:
            resolved = resolve_speaker_name("")
        else:
            resolved = resolve_microphone_name("")
        device = open_loopback(resolved, sc) if loopback else open_microphone(resolved, sc)
    except DeviceError:
        raise
    except Exception as exc:
        raise DeviceError(f"{label}设备无法打开：{exc}") from exc

    import numpy as np

    blocksize = max(160, min(4800, int(rate * 0.02)))
    blocks = max(1, int(round(millis / 1000.0 * rate / blocksize)))
    peak = 0.0
    sum_squares = 0.0
    total = 0
    # 试录线程自己持有 COM 公寓，避免设备枚举落到未初始化 COM 的线程上。
    ensure_com_initialized()
    try:
        with device.recorder(samplerate=rate, channels=channels, blocksize=blocksize) as recorder:
            for _ in range(blocks):
                data = recorder.record(numframes=blocksize)
                if data is None:
                    continue
                array = np.asarray(data, dtype=np.float32)
                if array.ndim == 1:
                    array = array.reshape(-1, 1)
                if array.size == 0:
                    continue
                array = array.astype(np.float64)
                peak = max(peak, float(np.max(np.abs(array))))
                sum_squares += float(np.sum(np.square(array)))
                total += int(array.size)
    except DeviceError:
        raise
    except Exception as exc:
        raise DeviceError(f"{label}设备「{resolved}」打开成功但读取失败：{exc}") from exc

    if total == 0:
        raise DeviceError(f"{label}设备「{resolved}」没有返回任何音频数据，请检查设备是否被静音或独占。")

    peak_db = _to_db(peak)
    rms_db = _to_db(math.sqrt(sum_squares / total))
    has_signal = peak_db >= SIGNAL_FLOOR_DB
    if has_signal:
        message = f"设备可用：峰值 {peak_db:.1f} dBFS，均方根 {rms_db:.1f} dBFS，已检测到声音。"
    else:
        message = (
            f"设备已打开并持续输出数据，但 {millis / 1000.0:.1f} 秒内未检测到明显声音"
            f"（峰值 {peak_db:.1f} dBFS）。请确认正在播放声音或对着麦克风说话。"
        )
    return {
        "ok": True,
        "track": key,
        "device": resolved,
        "duration_ms": millis,
        "samples": total,
        "peak_db": round(peak_db, 1),
        "rms_db": round(rms_db, 1),
        "has_signal": has_signal,
        "message": message,
    }
