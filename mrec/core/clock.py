"""会话时间基准：epoch 毫秒用于展示，单调时钟用于相对时间。"""

from __future__ import annotations

import time
from datetime import datetime


def epoch_ms_now() -> int:
    return int(time.time() * 1000)


def iso_from_epoch_ms(epoch_ms: int) -> str:
    return datetime.fromtimestamp(epoch_ms / 1000).astimezone().isoformat(timespec="milliseconds")


def iso_now() -> str:
    return iso_from_epoch_ms(epoch_ms_now())


class SessionClock:
    """以构造时刻为 t0 的单调时钟；不受系统校时影响。"""

    def __init__(self, t0_epoch_ms: int | None = None):
        self.t0_epoch_ms = epoch_ms_now() if t0_epoch_ms is None else int(t0_epoch_ms)
        self._mono_start = time.monotonic()

    def now_ms(self) -> int:
        return max(0, int(round((time.monotonic() - self._mono_start) * 1000)))

    def epoch_ms(self, rel_ms: int | float) -> int:
        return self.t0_epoch_ms + int(rel_ms)

    def iso(self, rel_ms: int | float) -> str:
        return iso_from_epoch_ms(self.epoch_ms(rel_ms))


class PausableSessionClock(SessionClock):
    """会话时钟，暂停期间时间轴停止推进，恢复后从原位置继续。"""

    def __init__(self, t0_epoch_ms: int | None = None):
        super().__init__(t0_epoch_ms)
        self._paused_at_ms: int | None = None
        self._paused_total_ms = 0

    def _raw_ms(self) -> int:
        return super().now_ms()

    @property
    def paused(self) -> bool:
        return self._paused_at_ms is not None

    def pause(self) -> None:
        if self._paused_at_ms is None:
            self._paused_at_ms = self._raw_ms()

    def resume(self) -> None:
        if self._paused_at_ms is not None:
            self._paused_total_ms += self._raw_ms() - self._paused_at_ms
            self._paused_at_ms = None

    def now_ms(self) -> int:
        raw = self._raw_ms()
        if self._paused_at_ms is not None:
            raw = self._paused_at_ms
        return max(0, raw - self._paused_total_ms)


def format_duration(ms: int | float) -> str:
    total_s = max(0, int(ms // 1000))
    hours, remainder = divmod(total_s, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"
