"""全屏抓取、关键帧稳定等待与手动截图。"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageGrab

from ..core.clock import SessionClock
from .keyframe import KeyframeConfig, KeyframeDecider, phash, pixel_diff_ratio, probe_thumbnail


class ScreenCaptureError(RuntimeError):
    pass


def grab_screen() -> Image.Image:
    try:
        image = ImageGrab.grab(all_screens=False)
    except Exception as exc:
        raise ScreenCaptureError(f"全屏抓取失败：{exc}。请确认桌面会话未锁定且显示器可用。") from exc
    if image is None or image.width == 0 or image.height == 0:
        raise ScreenCaptureError("全屏抓取返回了空图像。")
    return image.convert("RGB")


def save_image_atomic(image: Image.Image, path: str | Path, fmt: str = "jpeg", quality: int = 92) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fmt = "png" if str(fmt).lower() == "png" else "jpeg"
    suffix = f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    tmp = target.with_name(suffix)
    try:
        save_image = image.convert("RGB")
        if fmt == "png":
            save_image.save(tmp, format="PNG")
        else:
            save_image.save(tmp, format="JPEG", quality=int(quality), optimize=True)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


FrameSaver = Callable[[Image.Image, int, str, list[str], Image.Image, float, int], dict[str, Any]]


class ScreenWorker(threading.Thread):
    """周期探针；自动命中后等待稳定期再抓全分辨率，手动标记立即抓取。"""

    def __init__(
        self,
        *,
        clock: SessionClock,
        running_event: threading.Event,
        stop_event: threading.Event,
        config: KeyframeConfig,
        saver: FrameSaver,
        capture: Callable[[], Image.Image] = grab_screen,
        on_error: Callable[[str], None] | None = None,
    ):
        super().__init__(name="mrec-screen", daemon=True)
        self.clock = clock
        self.running_event = running_event
        self.stop_event = stop_event
        self.config = config
        self.saver = saver
        self.capture = capture
        self.on_error = on_error
        self.decider = KeyframeDecider(config)
        self._capture_lock = threading.RLock()
        self.error: str | None = None
        self.probe_count = 0
        self.auto_saved_count = 0

    def _report_error(self, message: str) -> None:
        self.error = message
        if self.on_error is not None:
            try:
                self.on_error(message)
            except Exception:
                pass

    def _wait_while_running(self, duration_s: float) -> bool:
        """等待 duration_s；暂停或停止则返回 False。"""
        deadline = time.monotonic() + duration_s
        while time.monotonic() < deadline:
            if self.stop_event.is_set() or not self.running_event.is_set():
                return False
            time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))
        return not self.stop_event.is_set() and self.running_event.is_set()

    def run(self) -> None:
        interval_s = self.config.probe_interval_ms / 1000.0
        next_probe = time.monotonic()
        while not self.stop_event.is_set():
            if not self.running_event.is_set():
                self.stop_event.wait(0.03)
                next_probe = time.monotonic()
                continue
            now_mono = time.monotonic()
            if now_mono < next_probe:
                if not self._wait_while_running(min(0.05, next_probe - now_mono)):
                    continue
                continue
            next_probe = now_mono + interval_s
            try:
                with self._capture_lock:
                    full_image = self.capture()
                probe = probe_thumbnail(full_image, self.config.probe_width)
                self.probe_count += 1
                now_ms = self.clock.now_ms()
                reasons = self.decider.evaluate(probe, now_ms)
                if not reasons:
                    continue
                if self.config.settle_ms > 0:
                    if not self._wait_while_running(self.config.settle_ms / 1000.0):
                        continue
                with self._capture_lock:
                    if self.stop_event.is_set() or not self.running_event.is_set():
                        continue
                    settled = self.capture()
                    settled_probe = probe_thumbnail(settled, self.config.probe_width)
                    ts = self.clock.now_ms()
                    diff = pixel_diff_ratio(probe, settled_probe)
                    frame_hash = phash(settled_probe)
                    self.saver(settled, ts, "auto", reasons, settled_probe, diff, frame_hash)
                    self.decider.mark_saved(settled_probe, ts)
                    self.auto_saved_count += 1
            except Exception as exc:
                if self.stop_event.is_set():
                    break
                self._report_error(f"屏幕采集异常：{exc}")
                self._wait_while_running(max(0.2, min(2.0, interval_s)))

    def manual_capture(self) -> dict[str, Any]:
        if self.stop_event.is_set() or not self.running_event.is_set():
            raise ScreenCaptureError("当前没有正在进行的录制，无法手动截图。")
        with self._capture_lock:
            if self.stop_event.is_set() or not self.running_event.is_set():
                raise ScreenCaptureError("录制已暂停或结束，无法手动截图。")
            image = self.capture()
            probe = probe_thumbnail(image, self.config.probe_width)
            ts = self.clock.now_ms()
            if self.decider.last_probe is not None:
                diff = pixel_diff_ratio(self.decider.last_probe, probe)
            else:
                diff = 0.0
            frame_hash = phash(probe)
            record = self.saver(image, ts, "manual", ["manual"], probe, diff, frame_hash)
            self.decider.mark_saved(probe, ts)
            return record
