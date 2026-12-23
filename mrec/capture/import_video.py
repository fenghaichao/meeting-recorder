"""导入已有视频：抽帧、抽混合音轨，写成与实时录制同构的会话目录。

导入的会话与实时录制共用同一套素材约定（``frames.jsonl`` / ``audio/*.wav`` /
``meta.json``），因此后续的转写、逐帧分析、纪要与报告全部走同一条管线。

音轨语义差别：实时录制区分「系统声」与「麦克风」两条轨，而已有视频里两路声音
已经混在一起，无法拆回。因此导入会话只产出一条 ``mixed`` 轨，转写后说话人标记为
``unknown``（报告显示「未知说话人」），而不是谎称是某一方。
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from PIL import Image

from ..ai.media import MediaError, run_ffmpeg
from ..core.clock import epoch_ms_now, iso_now
from ..core.session import SessionStore
from .keyframe import phash, pixel_diff_ratio

ProgressHook = Callable[[str, int, str], None]

_SHOWINFO_TS_RE = re.compile(r"pts_time:(-?\d+(?:\.\d+)?)")


class ImportError(RuntimeError):
    """导入已有视频失败。"""


@dataclass(frozen=True)
class ImportOptions:
    """导入参数。"""

    frame_interval_s: int = 60
    max_frames: int = 30
    keep_source: bool = False
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    timeout_s: float = 3600.0
    audio_sample_rate: int = 16000
    frame_max_width: int = 1920
    jpeg_quality: int = 2


def _creationflags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _tail(text: str | bytes | None, limit: int = 800) -> str:
    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")
    text = (text or "").strip()
    return text[-limit:] if len(text) > limit else text


def _first_float(*values: Any) -> float:
    for value in values:
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number):
            return number
    return 0.0


def _first_int(*values: Any) -> int:
    for value in values:
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number > 0:
            return number
    return 0


def probe_media(path: str | Path, *, ffprobe: str = "ffprobe", timeout: float = 120.0) -> dict[str, Any]:
    """用 FFprobe 读取视频的时长、分辨率与音轨信息。"""

    media_path = Path(path)
    cmd = [
        str(ffprobe),
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(media_path),
    ]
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
        raise ImportError(f"找不到 FFprobe 可执行文件：{ffprobe}") from None
    except subprocess.TimeoutExpired:
        raise ImportError(f"解析视频超时（{timeout}s）：{media_path.name}") from None
    except OSError as exc:
        raise ImportError(f"无法启动 FFprobe：{exc}") from None
    if proc.returncode != 0:
        raise ImportError(f"无法解析视频文件：{_tail(proc.stderr)}")
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise ImportError(f"FFprobe 输出无法解析：{exc}") from None
    if not isinstance(data, dict):
        raise ImportError("FFprobe 输出格式异常")
    streams = [item for item in (data.get("streams") or []) if isinstance(item, dict)]
    video = next((item for item in streams if item.get("codec_type") == "video"), None)
    audio = next((item for item in streams if item.get("codec_type") == "audio"), None)
    if video is None:
        raise ImportError("该文件没有视频画面轨道，无法生成截图时间轴。")
    fmt = data.get("format") if isinstance(data.get("format"), dict) else {}
    duration = _first_float(fmt.get("duration"), video.get("duration"))
    if duration <= 0:
        raise ImportError("无法确定视频时长，文件可能已损坏。")
    return {
        "duration_s": float(duration),
        "has_audio": audio is not None,
        "width": _first_int(video.get("width")),
        "height": _first_int(video.get("height")),
        "codec": str(video.get("codec_name") or ""),
        "size_bytes": media_path.stat().st_size,
    }


def effective_interval(duration_s: float, interval_s: int, max_frames: int) -> int:
    """按视频时长与帧数上限计算实际抽帧间隔（秒）。"""

    interval = max(1, int(interval_s or 1))
    limit = max(1, int(max_frames or 1))
    if duration_s <= 0:
        return interval
    # fps=1/N 在 [0, duration] 上约产生 duration/N + 1 帧，除以 limit-1 才能落在上限内。
    needed = int(math.ceil(duration_s / max(1, limit - 1)))
    return max(interval, needed)


def _extract_frames(
    source: Path,
    frames_dir: Path,
    *,
    interval_s: int,
    options: ImportOptions,
) -> list[tuple[Path, int]]:
    """按间隔抽帧，返回 ``(文件, 时间戳毫秒)`` 列表。"""

    frames_dir.mkdir(parents=True, exist_ok=True)
    filter_expr = (
        f"fps=1/{max(1, int(interval_s))},"
        f"scale='min({max(1, int(options.frame_max_width))},iw)':-2,"
        "showinfo"
    )
    pattern = frames_dir / "%04d.jpg"
    try:
        proc = run_ffmpeg(
            [
                "-i",
                str(source),
                "-an",
                "-vf",
                filter_expr,
                "-fps_mode",
                "passthrough",
                "-q:v",
                str(int(options.jpeg_quality)),
                str(pattern),
            ],
            ffmpeg=options.ffmpeg,
            timeout=options.timeout_s,
        )
    except MediaError as exc:
        raise ImportError(f"抽帧失败：{exc}") from None
    files = sorted(frames_dir.glob("*.jpg"))
    if not files:
        raise ImportError("抽帧失败：没有生成任何画面。")
    timestamps = [float(value) for value in _SHOWINFO_TS_RE.findall(proc.stderr or "")]
    result: list[tuple[Path, int]] = []
    for index, path in enumerate(files):
        if index < len(timestamps):
            seconds = max(0.0, timestamps[index])
        else:
            seconds = float(index) * float(interval_s)
        result.append((path, int(round(seconds * 1000.0))))
    return result


def _extract_audio(source: Path, target: Path, *, options: ImportOptions) -> bool:
    """抽取混合音轨为单声道 WAV；没有音轨时返回 False。"""

    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        run_ffmpeg(
            [
                "-i",
                str(source),
                "-vn",
                "-ac",
                "1",
                "-ar",
                str(int(options.audio_sample_rate)),
                "-c:a",
                "pcm_s16le",
                str(target),
            ],
            ffmpeg=options.ffmpeg,
            timeout=options.timeout_s,
        )
    except MediaError:
        _remove(target)
        return False
    if not target.is_file() or target.stat().st_size <= 44:
        _remove(target)
        return False
    return True


def _remove(path: Path) -> None:
    if path.exists():
        try:
            path.unlink()
        except OSError:
            pass


def _frame_stamp(ts_ms: int) -> str:
    total_s = max(0, int(ts_ms) // 1000)
    hours, remainder = divmod(total_s, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours % 24:02d}{minutes:02d}{seconds:02d}"


def import_video(
    source: str | Path,
    store: SessionStore,
    *,
    session_id: str | None = None,
    title: str | None = None,
    options: ImportOptions | None = None,
    on_progress: ProgressHook | None = None,
) -> dict[str, Any]:
    """把已有视频导入为 mrec 会话，返回更新后的 ``meta``。

    - ``source``：本机视频文件路径；
    - ``session_id``：指定已有会话（服务层先建好会话再导入），缺省时新建；
    - ``on_progress(stage, progress, message)``：进度回调，用于推送前端状态。
    """

    options = options or ImportOptions()
    source_path = Path(source).expanduser()
    if not source_path.is_file():
        raise ImportError(f"找不到视频文件：{source_path}")

    def report(stage: str, progress: int, message: str) -> None:
        if on_progress is not None:
            on_progress(stage, int(progress), message)

    report("probe", 2, "正在解析视频信息…")
    media = probe_media(source_path, ffprobe=options.ffprobe, timeout=min(options.timeout_s, 120.0))
    duration_s = float(media["duration_s"])

    if session_id is None:
        created = store.create_session(epoch_ms_now(), title)
        session_id = str(created["id"])
    directory = store.session_dir(session_id)

    interval = effective_interval(duration_s, options.frame_interval_s, options.max_frames)
    expected = max(1, int(math.ceil(duration_s / interval)))
    report("frames", 8, f"正在按每 {interval} 秒抽取画面（约 {expected} 帧）…")
    extracted = _extract_frames(source_path, directory / "frames", interval_s=interval, options=options)
    if len(extracted) > max(1, int(options.max_frames)):
        for path, _ts in extracted[max(1, int(options.max_frames)) :]:
            _remove(path)
        extracted = extracted[: max(1, int(options.max_frames))]

    frames_dir = directory / "frames"
    records: list[dict[str, Any]] = []
    previous_image: Image.Image | None = None
    for index, (path, ts_ms) in enumerate(extracted, start=1):
        try:
            with Image.open(path) as image:
                image.load()
                width, height = image.size
                frame_hash = phash(image)
                diff = pixel_diff_ratio(previous_image, image) if previous_image is not None else 0.0
                previous_image = image.convert("RGB").copy()
        except Exception as exc:  # 单帧损坏不应静默通过
            raise ImportError(f"读取抽帧结果失败：{path.name}（{exc}）") from None
        stamp = _frame_stamp(ts_ms)
        filename = f"{index:04d}_{stamp}.jpg"
        final_path = frames_dir / filename
        if path != final_path:
            path.replace(final_path)
        record = {
            "id": f"{index:04d}",
            "ts": int(ts_ms),
            "file": f"frames/{filename}",
            "source": "import",
            "reasons": ["import"],
            "phash": f"{int(frame_hash):016x}",
            "diff": round(float(diff), 5),
            "width": int(width),
            "height": int(height),
        }
        records.append(record)
        store.append_jsonl(session_id, "frames.jsonl", record)
        if index % 5 == 0 or index == len(extracted):
            report("frames", 8 + int(22 * index / max(1, len(extracted))), f"已抽取 {index}/{len(extracted)} 帧")

    report("audio", 34, "正在抽取音轨…")
    audio_ok = _extract_audio(source_path, directory / "audio" / "mixed.wav", options=options)
    if not audio_ok:
        report("audio", 36, "该视频没有可用音轨，仅生成截图时间轴。")

    meta = store.read_meta(session_id)
    default_title = source_path.stem.strip() or "导入的视频"
    meta["title"] = (title or "").strip() or default_title
    meta["status"] = "stopped"
    meta["source"] = "import"
    meta["source_name"] = source_path.name
    meta["source_path"] = str(source_path)
    meta["duration_ms"] = int(round(duration_s * 1000.0))
    meta["frames_count"] = len(records)
    meta["ended_at"] = iso_now()
    meta["error"] = None
    meta["audio"] = (
        {
            "mixed": {
                "file": "audio/mixed.wav",
                "format": "wav",
                "rate": int(options.audio_sample_rate),
                "channels": 1,
                "offset_ms": 0,
            }
        }
        if audio_ok
        else {}
    )
    meta["import"] = {
        "frame_interval_s": int(interval),
        "max_frames": int(options.max_frames),
        "duration_s": round(duration_s, 3),
        "has_audio": bool(audio_ok),
        "source_size_bytes": int(media["size_bytes"]),
    }
    store.write_meta(session_id, meta)

    if options.keep_source:
        source_copy = directory / "source" / source_path.name
        source_copy.parent.mkdir(parents=True, exist_ok=True)
        try:
            source_copy.write_bytes(source_path.read_bytes())
        except OSError:
            pass

    report("import", 40, f"导入完成：{len(records)} 帧，{'含音轨' if audio_ok else '无音轨'}")
    return meta
