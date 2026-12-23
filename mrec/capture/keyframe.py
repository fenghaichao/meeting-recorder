"""关键帧判定：像素差、pHash、最大间隔与手动触发。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
from PIL import Image


def _as_image(image: Image.Image | np.ndarray) -> Image.Image:
    if isinstance(image, Image.Image):
        return image
    array = np.asarray(image)
    if array.dtype != np.uint8:
        array = np.clip(array, 0, 255).astype(np.uint8)
    return Image.fromarray(array)


def phash(image: Image.Image | np.ndarray, hash_size: int = 8, highfreq_factor: int = 4) -> int:
    """纯 numpy DCT 的感知哈希，返回 64 位整数。"""
    n = hash_size * highfreq_factor
    gray = _as_image(image).convert("L").resize((n, n), Image.Resampling.LANCZOS)
    pixels = np.asarray(gray, dtype=np.float64)
    k = np.arange(n, dtype=np.float64)
    dct_matrix = np.cos(np.pi * (2.0 * k[None, :] + 1.0) * k[:, None] / (2.0 * n)) * np.sqrt(1.0 / n)
    dct_matrix[0, :] *= np.sqrt(1.0 / 2.0)
    coeffs = dct_matrix @ pixels @ dct_matrix.T
    low = coeffs[:hash_size, :hash_size]
    flat = low.flatten()
    median = float(np.median(flat[1:]))
    bits = 0
    for index, value in enumerate(flat):
        if value > median:
            bits |= 1 << index
    return bits


def hamming_distance(a: int, b: int) -> int:
    return int(a ^ b).bit_count()


def pixel_diff_ratio(a: Image.Image | np.ndarray, b: Image.Image | np.ndarray, tolerance: int = 24) -> float:
    """返回差异超过 tolerance 的像素比例（0–1），比较灰度图。"""
    left = _as_image(a).convert("L")
    right = _as_image(b).convert("L")
    if left.size != right.size:
        right = right.resize(left.size, Image.Resampling.BILINEAR)
    left_arr = np.asarray(left, dtype=np.int16)
    right_arr = np.asarray(right, dtype=np.int16)
    if left_arr.size == 0:
        return 0.0
    return float(np.count_nonzero(np.abs(left_arr - right_arr) > tolerance) / left_arr.size)


def probe_thumbnail(image: Image.Image, width: int = 480) -> Image.Image:
    """生成判定用缩略图；保持宽高比，RGB。"""
    rgb = image.convert("RGB")
    width = max(1, int(width))
    if rgb.width == 0 or rgb.height == 0:
        raise ValueError("抓取到的屏幕图像为空")
    if rgb.width != width:
        height = max(1, int(round(rgb.height * width / rgb.width)))
        rgb = rgb.resize((width, height), Image.Resampling.BILINEAR)
    return rgb


@dataclass(frozen=True)
class KeyframeConfig:
    scene_threshold: float = 0.15
    phash_threshold: int = 5
    max_gap_s: int = 60
    settle_ms: int = 800
    probe_width: int = 480
    probe_interval_ms: int = 1000
    frame_format: str = "jpeg"
    jpeg_quality: int = 92


class KeyframeDecider:
    """有状态判定器：始终与“上一张已保留帧”的探针图比较。"""

    def __init__(self, config: KeyframeConfig | None = None):
        self.config = config or KeyframeConfig()
        self.last_kept_at_ms: int | None = None
        self.last_phash: int | None = None
        self.last_probe: Image.Image | None = None
        self.last_diff: float | None = None

    def evaluate(self, probe: Image.Image, now_ms: int) -> list[str]:
        if self.last_kept_at_ms is None or self.last_probe is None or self.last_phash is None:
            return ["first"]
        reasons: list[str] = []
        diff = pixel_diff_ratio(self.last_probe, probe)
        if diff >= self.config.scene_threshold:
            reasons.append("scene")
        if hamming_distance(self.last_phash, phash(probe)) > self.config.phash_threshold:
            reasons.append("phash")
        if now_ms - self.last_kept_at_ms >= self.config.max_gap_s * 1000:
            reasons.append("max_gap")
        return reasons

    def mark_saved(self, probe: Image.Image, now_ms: int) -> None:
        self.last_kept_at_ms = int(now_ms)
        self.last_probe = probe.convert("RGB").copy()
        self.last_phash = phash(probe)
        self.last_diff = 0.0

    def snapshot(self) -> dict[str, Any]:
        return {
            "last_kept_at_ms": self.last_kept_at_ms,
            "last_phash": self.last_phash,
        }
