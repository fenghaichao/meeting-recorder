"""FFmpeg/FFprobe 辅助：转码、时长探测、静音检测、切片规划与无损切片。"""

from __future__ import annotations

import math
import os
import re
import subprocess
import wave
from pathlib import Path
from typing import Sequence


class MediaError(RuntimeError):
    """音频处理工具执行失败。"""


def _creationflags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _stderr_tail(stderr: str | bytes | None, limit: int = 1200) -> str:
    if isinstance(stderr, bytes):
        text = stderr.decode("utf-8", errors="replace")
    else:
        text = stderr or ""
    text = text.strip()
    if len(text) > limit:
        text = text[-limit:]
    return text


def run_ffmpeg(
    args: Sequence[str | Path],
    *,
    ffmpeg: str = "ffmpeg",
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """执行 FFmpeg 命令；失败时抛出带 stderr 摘要的 ``MediaError``。"""

    cmd = [str(ffmpeg), "-hide_banner", "-nostdin", "-y", *[str(arg) for arg in args]]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=_creationflags(),
        )
    except FileNotFoundError:
        raise MediaError(f"找不到 FFmpeg 可执行文件：{ffmpeg}") from None
    except subprocess.TimeoutExpired as exc:
        raise MediaError(f"FFmpeg 执行超时（{timeout}s）：{_stderr_tail(exc.stderr)}") from None
    except OSError as exc:
        raise MediaError(f"无法启动 FFmpeg（{ffmpeg}）：{exc}") from None
    if proc.returncode != 0:
        detail = _stderr_tail(proc.stderr)
        raise MediaError(f"FFmpeg 执行失败（退出码 {proc.returncode}）：{detail}")
    return proc


def _cleanup_partial(path: Path, existed_before: bool) -> None:
    if not existed_before and path.exists():
        try:
            path.unlink()
        except OSError:
            pass


def to_flac(
    src: str | Path,
    dst: str | Path,
    *,
    ffmpeg: str = "ffmpeg",
    timeout: float | None = None,
) -> Path:
    """把音频转为完整 FLAC 文件，并验证输出存在且非空。"""

    src_path = Path(src)
    dst_path = Path(dst)
    if not src_path.is_file():
        raise MediaError(f"源音频不存在：{src_path}")
    if src_path.resolve() == dst_path.resolve():
        raise MediaError(f"转码输入与输出不能是同一文件：{src_path}")
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    existed_before = dst_path.exists()
    try:
        run_ffmpeg(
            ["-i", str(src_path), "-vn", "-c:a", "flac", str(dst_path)],
            ffmpeg=ffmpeg,
            timeout=timeout,
        )
    except Exception:
        _cleanup_partial(dst_path, existed_before)
        raise
    if not dst_path.is_file() or dst_path.stat().st_size <= 0:
        _cleanup_partial(dst_path, existed_before)
        raise MediaError(f"FLAC 转码输出缺失或为空：{dst_path}")
    return dst_path


def _wav_duration_s(path: Path) -> float:
    try:
        with wave.open(str(path), "rb") as handle:
            frames = handle.getnframes()
            rate = handle.getframerate()
    except (wave.Error, EOFError, OSError) as exc:
        raise MediaError(f"无法探测音频时长（FFprobe 不可用且 WAV 解析失败）：{path}（{exc}）") from None
    if rate <= 0:
        raise MediaError(f"WAV 采样率无效：{path}")
    return frames / float(rate)


def probe_duration_s(
    path: str | Path,
    *,
    ffprobe: str = "ffprobe",
    timeout: float = 30.0,
) -> float:
    """返回音频时长（秒）；优先 FFprobe，不可用时回退标准库 WAV 解析。"""

    audio_path = Path(path)
    if not audio_path.is_file():
        raise MediaError(f"音频文件不存在：{audio_path}")
    try:
        proc = subprocess.run(
            [
                str(ffprobe),
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(audio_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=_creationflags(),
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        proc = None
    if proc is not None and proc.returncode == 0:
        raw = (proc.stdout or "").strip().splitlines()
        if raw:
            try:
                duration = float(raw[-1].strip())
            except ValueError:
                duration = math.nan
            if math.isfinite(duration) and duration >= 0:
                return duration
    return _wav_duration_s(audio_path)


_SILENCE_RE = re.compile(r"silence_(start|end):\s*(-?\d+(?:\.\d+)?)")


def detect_silences(
    path: str | Path,
    noise_db: float = -35,
    min_duration: float = 0.4,
    *,
    ffmpeg: str = "ffmpeg",
    timeout: float | None = None,
) -> list[tuple[float, float]]:
    """调用 FFmpeg silencedetect 并返回静音区间 ``(start_s, end_s)``。"""

    audio_path = Path(path)
    if not audio_path.is_file():
        raise MediaError(f"音频文件不存在：{audio_path}")
    filter_expr = f"silencedetect=noise={float(noise_db):g}dB:d={float(min_duration):g}"
    proc = run_ffmpeg(
        ["-i", str(audio_path), "-vn", "-af", filter_expr, "-f", "null", "-"],
        ffmpeg=ffmpeg,
        timeout=timeout,
    )
    silences: list[tuple[float, float]] = []
    pending_start: float | None = None
    for match in _SILENCE_RE.finditer(proc.stderr or ""):
        kind, raw_value = match.group(1), match.group(2)
        try:
            value = float(raw_value)
        except ValueError:
            continue
        if not math.isfinite(value):
            continue
        if kind == "start":
            pending_start = max(0.0, value)
        elif pending_start is not None:
            end = value
            if end >= pending_start:
                silences.append((pending_start, end))
            pending_start = None
    silences.sort(key=lambda item: item[0])
    return silences


def plan_chunks(
    duration_s: float,
    silences: Sequence[Sequence[float]] | None,
    target_minutes: float = 8,
    min_seconds: float = 20,
) -> list[tuple[float, float]]:
    """规划完整覆盖音频的切片，优先在目标时长附近的静音中点切分。

    - 返回的区间首尾相接、无空隙、无重叠，从 0 覆盖到 ``duration_s``；
    - 过短的尾段不会单独成片，而是并入前一片；
    - 没有合适静音时退化为按目标时长切分；单段短音频保持为一片。
    """

    try:
        duration = float(duration_s)
        target = float(target_minutes) * 60.0
        min_s = float(min_seconds)
    except (TypeError, ValueError):
        raise ValueError("duration_s、target_minutes、min_seconds 必须是数字") from None
    if not math.isfinite(duration) or duration < 0:
        raise ValueError("duration_s 必须是非负有限数字")
    if not math.isfinite(target) or target <= 0:
        raise ValueError("target_minutes 必须大于 0")
    if not math.isfinite(min_s) or min_s < 0:
        raise ValueError("min_seconds 不能为负数")
    if duration <= 0:
        return []
    if duration <= target:
        return [(0.0, duration)]

    midpoints: list[float] = []
    for item in silences or []:
        try:
            start, end = float(item[0]), float(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        if not (math.isfinite(start) and math.isfinite(end)):
            continue
        start = max(0.0, min(duration, start))
        end = max(0.0, min(duration, end))
        if end < start:
            start, end = end, start
        if end - start <= 0:
            continue
        midpoint = (start + end) / 2.0
        if 0.0 < midpoint < duration:
            midpoints.append(midpoint)
    midpoints.sort()

    # 只在目标附近寻找静音，避免被很远的静音拉走切点。
    tolerance = min(target * 0.5, 180.0)
    eps = 1e-9
    chunks: list[tuple[float, float]] = []
    start = 0.0
    while duration - start > target + eps:
        target_end = start + target
        remaining = duration - target_end
        if remaining < min_s - eps:
            # 单独切出会留下过短尾段，直接把剩余部分并入当前片。
            break
        candidates = [
            midpoint
            for midpoint in midpoints
            if midpoint > start + min_s - eps
            and midpoint <= duration - min_s + eps
            and abs(midpoint - target_end) <= tolerance + eps
        ]
        cut = min(candidates, key=lambda midpoint: abs(midpoint - target_end)) if candidates else target_end
        if cut <= start + eps or duration - cut < min_s - eps:
            if target_end > start + eps and duration - target_end >= min_s - eps:
                cut = target_end
            else:
                break
        chunks.append((start, cut))
        start = cut

    if start < duration - eps:
        chunks.append((start, duration))
    if not chunks:
        chunks = [(0.0, duration)]
    elif len(chunks) >= 2 and chunks[-1][1] - chunks[-1][0] < min_s - eps:
        previous = chunks[-2]
        last = chunks[-1]
        chunks[-2:] = [(previous[0], last[1])]
    # 数值上保证完整覆盖。
    chunks[0] = (0.0, chunks[0][1])
    chunks[-1] = (chunks[-1][0], duration)
    return chunks


def slice_to_flac(
    src: str | Path,
    start_s: float,
    end_s: float,
    dst: str | Path,
    *,
    ffmpeg: str = "ffmpeg",
    timeout: float | None = None,
) -> Path:
    """把 ``[start_s, end_s)`` 无损切片为带完整 FLAC 文件头的独立文件。"""

    src_path = Path(src)
    dst_path = Path(dst)
    if not src_path.is_file():
        raise MediaError(f"源音频不存在：{src_path}")
    try:
        start = float(start_s)
        end = float(end_s)
    except (TypeError, ValueError):
        raise MediaError("切片起止时间必须是数字") from None
    if not (math.isfinite(start) and math.isfinite(end)) or start < 0 or end <= start:
        raise MediaError(f"切片区间无效：{start_s!r} – {end_s!r}")
    if src_path.resolve() == dst_path.resolve():
        raise MediaError(f"切片输入与输出不能是同一文件：{src_path}")
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    existed_before = dst_path.exists()
    duration = end - start
    try:
        run_ffmpeg(
            [
                "-ss",
                f"{start:.6f}",
                "-i",
                str(src_path),
                "-t",
                f"{duration:.6f}",
                "-vn",
                "-c:a",
                "flac",
                str(dst_path),
            ],
            ffmpeg=ffmpeg,
            timeout=timeout,
        )
    except Exception:
        _cleanup_partial(dst_path, existed_before)
        raise
    if not dst_path.is_file() or dst_path.stat().st_size <= 0:
        _cleanup_partial(dst_path, existed_before)
        raise MediaError(f"切片输出缺失或为空：{dst_path}")
    try:
        with open(dst_path, "rb") as handle:
            header = handle.read(4)
    except OSError as exc:
        raise MediaError(f"无法读取切片输出：{dst_path}（{exc}）") from None
    if header != b"fLaC":
        _cleanup_partial(dst_path, existed_before)
        raise MediaError(f"切片输出缺少 FLAC 文件头：{dst_path}")
    return dst_path
