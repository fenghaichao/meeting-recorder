"""会后 AI 管线：转码、ASR、OCR、按需 VLM、纪要、报告与缓存续跑。"""

from __future__ import annotations

import base64
import inspect
import json
import math
import re
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from mrec.core.clock import iso_now
from mrec.core.config import ConfigManager
from mrec.core.session import SessionStore

from .cache import StageCache
from .client import AIError, OpenAICompatibleClient
from .media import detect_silences, plan_chunks, probe_duration_s, slice_to_flac, to_flac
from .prompts import (
    OCR_PROMPT_VERSION,
    SUMMARY_PROMPT_VERSION,
    VISION_PROMPT_VERSION,
    build_ocr_messages,
    build_summary_messages,
    build_vision_messages,
)
from .summary import (
    classify_frame,
    extract_json_object,
    format_frames,
    format_transcript,
    markdown_from_summary,
    parse_summary,
)

_TRACKS: tuple[tuple[str, str], ...] = (("sys", "other"), ("mic", "me"))
_TRACK_SPEAKERS: dict[str, str] = {"sys": "other", "mic": "me"}
_STAGE_ORDER = ("prepare", "audio", "asr", "ocr", "vision", "summary", "report", "cleanup")
_REQUIRED_ROLE_FIELDS = ("base_url", "api_key", "model")
_SAFE_FRAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_SPK_SPEAKER_RE = re.compile(r"spk(\d+)", re.IGNORECASE)
MAX_OCR_ITEMS = 2000


def _resolve_tracks(meta_audio: Any) -> list[tuple[str, str]]:
    """按会话声明的音轨确定转写轨列表与说话人标记。

    实时录制声明 ``sys``（系统声）与 ``mic``（麦克风）；导入已有视频时两路声音
    已经混在一起，只有 ``mixed`` 一条轨，说话人标为 ``unknown``（报告显示
    「未知说话人」），避免谎称是某一方。
    """

    if isinstance(meta_audio, Mapping) and meta_audio:
        tracks: list[tuple[str, str]] = []
        for key in meta_audio:
            name = str(key).strip()
            if not name:
                continue
            tracks.append((name, _TRACK_SPEAKERS.get(name, "unknown")))
        if tracks:
            return tracks
    return list(_TRACKS)


def _call_with_supported_kwargs(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """调用可替换的媒体/客户端函数，仅传递其签名接受的额外关键字参数。

    这样测试或插件注入的简化替身（例如只接受 ``(src, dst)`` 的假
    ``to_flac``）也能工作，同时真实函数仍可收到 ``ffmpeg``/``role_name``。
    """

    try:
        signature = inspect.signature(func)
    except (TypeError, ValueError):
        return func(*args, **kwargs)
    parameters = signature.parameters
    if not any(param.kind == inspect.Parameter.VAR_KEYWORD for param in parameters.values()):
        kwargs = {key: value for key, value in kwargs.items() if key in parameters}
    return func(*args, **kwargs)


def _role_missing_fields(role: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(role, Mapping):
        return list(_REQUIRED_ROLE_FIELDS)
    missing: list[str] = []
    for field in _REQUIRED_ROLE_FIELDS:
        value = role.get(field)
        if not isinstance(value, str) or not value.strip():
            missing.append(field)
    return missing


def _require_role_config(role_name: str, role: Mapping[str, Any] | None) -> Mapping[str, Any]:
    missing = _role_missing_fields(role)
    if missing:
        raise AIError(
            f"AI 角色「{role_name}」缺少 {'、'.join(missing)} 配置，请检查 ai.{role_name}",
            retryable=False,
        )
    assert isinstance(role, Mapping)
    return role


def _role_is_configured(role: Mapping[str, Any] | None) -> bool:
    return not _role_missing_fields(role)


def _redact_secrets(text: str, ai_cfg: Mapping[str, Any] | None) -> str:
    if not text or not isinstance(ai_cfg, Mapping):
        return text
    for role in ai_cfg.values():
        if isinstance(role, Mapping):
            key = role.get("api_key")
            if isinstance(key, str) and key:
                text = text.replace(key, "***")
    return text


def _safe_frame_id(frame_id: str) -> str:
    safe = _SAFE_FRAME_RE.sub("_", frame_id).strip("._")
    return safe or "frame"


def _image_mime(path: Path) -> str:
    return {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".gif": "image/gif",
    }.get(path.suffix.lower(), "image/jpeg")


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _clean_ocr_size(raw: Any) -> list[Any] | None:
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        return None
    cleaned: list[Any] = []
    for value in raw:
        number = _finite_float(value)
        if number is None or number <= 0:
            return None
        cleaned.append(value if isinstance(value, int) else number)
    return cleaned


def _clean_ocr_items(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    items: list[dict[str, Any]] = []
    for entry in raw:
        if len(items) >= MAX_OCR_ITEMS:
            break
        if not isinstance(entry, Mapping):
            continue
        text = entry.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        box = entry.get("box")
        if not isinstance(box, (list, tuple)) or len(box) != 4:
            continue
        coords: list[float] = []
        for value in box:
            number = _finite_float(value)
            if number is None:
                coords = []
                break
            coords.append(number)
        if len(coords) != 4:
            continue
        x, y, w, h = coords
        if x < 0 or y < 0 or w <= 0 or h <= 0:
            continue
        item: dict[str, Any] = {"text": text.strip(), "box": coords}
        score = _finite_float(entry.get("score"))
        if score is not None:
            item["score"] = score
        items.append(item)
    return items


def _parse_ocr_result(raw_text: str) -> tuple[str, list[dict[str, Any]], list[Any] | None]:
    """解析 OCR 响应：兼容旧格式 ``{text}``/纯文本，并提取可选的坐标 items 与 size。"""
    if not isinstance(raw_text, str):
        return "", [], None
    try:
        data = extract_json_object(raw_text)
    except ValueError:
        return raw_text.strip(), [], None
    if not isinstance(data, Mapping):
        return raw_text.strip(), [], None
    value = data.get("text")
    text = value.strip() if isinstance(value, str) else raw_text.strip()
    size = _clean_ocr_size(data.get("size"))
    if size is None:
        return text, [], None
    return text, _clean_ocr_items(data.get("items")), size


def _parse_ocr_text(raw_text: str) -> str:
    return _parse_ocr_result(raw_text)[0]


def _parse_vlm_description(raw_text: str) -> str:
    if not isinstance(raw_text, str):
        return ""
    try:
        data = extract_json_object(raw_text)
    except ValueError:
        return raw_text.strip()
    value = data.get("description")
    if isinstance(value, str):
        return value.strip()
    return raw_text.strip()


def normalize_asr_segments(
    raw: Mapping[str, Any] | None,
    *,
    track: str,
    speaker: str,
    offset_ms: int,
    chunk_start_s: float,
    chunk_end_s: float,
) -> list[dict[str, Any]]:
    """把单片刻内秒级时间戳规范化为会话全局毫秒时间戳。"""

    result: list[dict[str, Any]] = []
    raw_segments = raw.get("segments") if isinstance(raw, Mapping) else None
    if isinstance(raw_segments, list):
        for item in raw_segments:
            if not isinstance(item, Mapping):
                continue
            text = item.get("text")
            if not isinstance(text, str) or not text.strip():
                continue
            try:
                local_start = float(item.get("start", 0.0) if item.get("start") is not None else 0.0)
            except (TypeError, ValueError):
                local_start = 0.0
            try:
                local_end_raw = item.get("end", local_start)
                local_end = float(local_end_raw if local_end_raw is not None else local_start)
            except (TypeError, ValueError):
                local_end = local_start
            if not math.isfinite(local_start):
                local_start = 0.0
            if not math.isfinite(local_end) or local_end < local_start:
                local_end = local_start
            start_ms = int(round(offset_ms + (chunk_start_s + local_start) * 1000.0))
            end_ms = int(round(offset_ms + (chunk_start_s + local_end) * 1000.0))
            if end_ms < start_ms:
                end_ms = start_ms
            segment_speaker = speaker
            if track == "mixed":
                raw_speaker = item.get("speaker")
                if isinstance(raw_speaker, str):
                    match = _SPK_SPEAKER_RE.fullmatch(raw_speaker.strip())
                    if match:
                        segment_speaker = f"spk{match.group(1)}"
            result.append(
                {
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "speaker": segment_speaker,
                    "text": text.strip(),
                }
            )
    if not result:
        raw_text = raw.get("text") if isinstance(raw, Mapping) else ""
        if isinstance(raw_text, str) and raw_text.strip():
            start_ms = int(round(offset_ms + chunk_start_s * 1000.0))
            end_ms = int(round(offset_ms + chunk_end_s * 1000.0))
            if end_ms < start_ms:
                end_ms = start_ms
            result.append(
                {
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "speaker": speaker,
                    "text": raw_text.strip(),
                }
            )
    return result


class Pipeline:
    """单会话会后 AI 管线。只写入派生文件、缓存与报告，不修改原始素材。"""

    STAGES = _STAGE_ORDER

    def __init__(
        self,
        store: SessionStore,
        config_manager: ConfigManager | None = None,
        *,
        report_builder_factory: Callable[[SessionStore], Any] | None = None,
        ffmpeg: str = "ffmpeg",
        ffprobe: str = "ffprobe",
        bus: Any = None,
    ):
        self.store = store
        self.config_manager = config_manager if config_manager is not None else ConfigManager()
        self.report_builder_factory = report_builder_factory
        self.ffmpeg = ffmpeg
        self.ffprobe = ffprobe
        self.bus = bus

    # ---------- 状态与事件 ----------
    def _publish(self, state: dict[str, Any]) -> None:
        if self.bus is None:
            return
        data = {
            "session_id": state.get("session_id"),
            "state": state.get("status"),
            "stage": state.get("stage"),
            "progress": state.get("progress", 0),
            "message": state.get("message", ""),
        }
        try:
            publish = getattr(self.bus, "publish", None)
            if callable(publish):
                publish("pipeline", data)
        except Exception:
            # 事件总线只是可选的进度通知，不能影响管线落盘结果。
            pass

    def _write_state(self, session_id: str, state: dict[str, Any], *, emit: bool = True) -> None:
        self.store.write_pipeline_state(session_id, state)
        if emit:
            self._publish(state)

    def _enter_stage(
        self,
        session_id: str,
        state: dict[str, Any],
        stage: str,
        progress: int,
        message: str,
    ) -> None:
        state["status"] = "processing"
        state["stage"] = stage
        state["progress"] = int(progress)
        state["message"] = message
        entry = state["stages"].setdefault(stage, {})
        entry["status"] = "running"
        entry["progress"] = int(progress)
        entry["message"] = message
        self._write_state(session_id, state)

    def _stage_progress(
        self,
        session_id: str,
        state: dict[str, Any],
        stage: str,
        progress: int,
        message: str,
    ) -> None:
        state["stage"] = stage
        state["progress"] = max(int(state.get("progress", 0)), int(progress))
        state["message"] = message
        entry = state["stages"].setdefault(stage, {})
        entry["status"] = "running"
        entry["progress"] = int(progress)
        entry["message"] = message
        self._write_state(session_id, state)

    def _complete_stage(
        self,
        session_id: str,
        state: dict[str, Any],
        stage: str,
        progress: int,
        message: str,
    ) -> None:
        state["stage"] = stage
        state["progress"] = max(int(state.get("progress", 0)), int(progress))
        state["message"] = message
        entry = state["stages"].setdefault(stage, {})
        entry["status"] = "done"
        entry["progress"] = int(progress)
        entry["message"] = message
        self._write_state(session_id, state)

    def _warn(self, session_id: str, state: dict[str, Any], message: str) -> None:
        state["warnings"].append(message)
        self._write_state(session_id, state)

    def _close_client(self, client: Any) -> None:
        close = getattr(client, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass

    def _make_client(self, role_name: str, role_cfg: Mapping[str, Any], *, proxy: str = "") -> Any:
        client = _call_with_supported_kwargs(
            OpenAICompatibleClient,
            role_cfg,
            role_name=role_name,
            proxy=proxy,
        )
        ensure = getattr(client, "ensure_protocol", None)
        if callable(ensure):
            ensure("transcribe" if role_name == "asr" else "chat")
        return client

    def _get_report_builder(self) -> Any:
        if self.report_builder_factory is not None:
            return self.report_builder_factory(self.store)
        try:
            from mrec.report.builder import ReportBuilder
        except Exception as exc:
            raise RuntimeError(f"无法加载报告生成模块：{exc}") from exc
        return ReportBuilder(self.store)

    def _build_report(self, session_id: str, session_dir: Path) -> Path:
        builder = self._get_report_builder()
        build = getattr(builder, "build", None)
        if not callable(build):
            build = getattr(builder, "build_report", None)
        if not callable(build):
            if callable(builder):
                build = builder
            else:
                raise RuntimeError("ReportBuilder 缺少 build(session_id) 方法")
        build(session_id)
        report_path = session_dir / "report.html"
        if not report_path.is_file() or report_path.stat().st_size <= 0:
            raise RuntimeError(f"报告生成失败：未找到非空的 {report_path.name}")
        return report_path

    # ---------- 主流程 ----------
    def run(self, session_id: str) -> dict[str, Any]:
        meta = self.store.read_meta(session_id)
        session_status = str(meta.get("status") or "")
        if session_status in {"recording", "paused"}:
            raise RuntimeError(f"会话仍处于 {session_status} 状态，录制结束后才能启动会后处理")
        session_dir = self.store.session_dir(session_id)
        audio_dir = session_dir / "audio"
        cache_root = session_dir / "cache"
        cache_root.mkdir(parents=True, exist_ok=True)
        cache = StageCache(cache_root)
        state: dict[str, Any] = {
            "session_id": session_id,
            "status": "processing",
            "stage": "prepare",
            "progress": 0,
            "message": "开始会后处理",
            "stages": {
                stage: {"status": "pending", "progress": 0, "message": ""}
                for stage in _STAGE_ORDER
            },
            "warnings": [],
            "errors": [],
            "error": None,
            "started_at": iso_now(),
            "finished_at": None,
            "files": {},
        }
        clients: list[Any] = []
        ai_cfg: dict[str, Any] = {}
        try:
            self._enter_stage(session_id, state, "prepare", 1, "读取配置并校验 AI 角色")
            config = self.config_manager.resolved
            proxy = config.get("proxy") if isinstance(config, Mapping) else ""
            proxy = proxy if isinstance(proxy, str) else ""
            raw_ai = config.get("ai") if isinstance(config, Mapping) else {}
            ai_cfg = dict(raw_ai) if isinstance(raw_ai, Mapping) else {}
            capture_cfg = config.get("capture") if isinstance(config, Mapping) else {}
            keep_wav = bool(capture_cfg.get("keep_wav", False)) if isinstance(capture_cfg, Mapping) else False
            asr_cfg = ai_cfg.get("asr") if isinstance(ai_cfg.get("asr"), Mapping) else {}
            ocr_cfg = ai_cfg.get("ocr") if isinstance(ai_cfg.get("ocr"), Mapping) else {}
            vision_cfg = ai_cfg.get("vision") if isinstance(ai_cfg.get("vision"), Mapping) else {}
            llm_cfg = ai_cfg.get("llm") if isinstance(ai_cfg.get("llm"), Mapping) else {}
            asr_cfg = dict(asr_cfg)
            ocr_cfg = dict(ocr_cfg)
            vision_cfg = dict(vision_cfg)
            llm_cfg = dict(llm_cfg)

            frames_records = self.store.read_jsonl(session_id, "frames.jsonl")
            meta_audio = meta.get("audio") if isinstance(meta.get("audio"), Mapping) else {}
            tracks = _resolve_tracks(meta_audio)

            # 预检：存在音频时必须配置 ASR；LLM 纪要始终必需。先校验再产生任何调用。
            audio_plans: list[dict[str, Any] | None] = []
            for track, speaker in tracks:
                wav = audio_dir / f"{track}.wav"
                flac = audio_dir / f"{track}.flac"
                has_wav = wav.is_file()
                has_flac = flac.is_file() and flac.stat().st_size > 0
                if has_wav or has_flac:
                    audio_plans.append(
                        {
                            "track": track,
                            "speaker": speaker,
                            "wav": wav,
                            "flac": flac,
                            "needs_convert": bool(has_wav and not has_flac),
                        }
                    )
                else:
                    audio_plans.append(None)
            has_audio = any(plan is not None for plan in audio_plans)

            asr_client: Any = None
            if has_audio:
                _require_role_config("asr", asr_cfg)
                asr_client = self._make_client("asr", asr_cfg, proxy=proxy)
                clients.append(asr_client)

            _require_role_config("llm", llm_cfg)
            llm_client = self._make_client("llm", llm_cfg, proxy=proxy)
            clients.append(llm_client)

            ocr_client: Any = None
            if _role_is_configured(ocr_cfg):
                ocr_client = self._make_client("ocr", ocr_cfg, proxy=proxy)
                clients.append(ocr_client)

            vision_client: Any = None
            if _role_is_configured(vision_cfg):
                vision_client = self._make_client("vision", vision_cfg, proxy=proxy)
                clients.append(vision_client)

            # ---------- 音频准备 ----------
            self._complete_stage(session_id, state, "prepare", 4, "配置校验完成")
            self._enter_stage(session_id, state, "audio", 5, "转换音频、探测时长并规划切片")
            chunk_minutes = asr_cfg.get("chunk_minutes", 8) if has_audio else 8
            language = asr_cfg.get("language") or None if has_audio else None
            diarize_mixed = bool(asr_cfg.get("diarize_mixed")) if has_audio else False
            try:
                diarize_max_minutes = int(asr_cfg.get("diarize_max_minutes", 120))
            except (TypeError, ValueError):
                diarize_max_minutes = 120
            track_work: list[dict[str, Any]] = []
            for plan in audio_plans:
                if plan is None:
                    continue
                track = plan["track"]
                wav: Path = plan["wav"]
                flac: Path = plan["flac"]
                if plan["needs_convert"]:
                    _call_with_supported_kwargs(to_flac, wav, flac, ffmpeg=self.ffmpeg)
                if not flac.is_file() or flac.stat().st_size <= 0:
                    raise RuntimeError(f"音频转码失败：{flac} 不存在或为空")
                duration_s = _call_with_supported_kwargs(
                    probe_duration_s,
                    flac,
                    ffprobe=self.ffprobe,
                )
                try:
                    duration_s = float(duration_s)
                except (TypeError, ValueError):
                    raise RuntimeError(f"无法获取音频时长：{flac}") from None
                if not math.isfinite(duration_s) or duration_s < 0:
                    raise RuntimeError(f"音频时长无效：{flac}（{duration_s!r}）")
                single_request = False
                if track == "mixed" and diarize_mixed and duration_s > 0:
                    if duration_s <= diarize_max_minutes * 60:
                        single_request = True
                    else:
                        self._warn(
                            session_id,
                            state,
                            f"mixed 音轨时长 {duration_s:.0f}s 超过 diarize_max_minutes="
                            f"{diarize_max_minutes} 分钟，回退分片转写且不启用说话人分离",
                        )
                if single_request:
                    chunks = [(0.0, float(duration_s))]
                else:
                    silences: Sequence[Sequence[float]] = []
                    if duration_s > 0:
                        detected = _call_with_supported_kwargs(
                            detect_silences,
                            flac,
                            ffmpeg=self.ffmpeg,
                        )
                        silences = detected if detected is not None else []
                    chunks = _call_with_supported_kwargs(
                        plan_chunks,
                        duration_s,
                        silences,
                        target_minutes=chunk_minutes,
                        min_seconds=20,
                    )
                    chunks = [(float(start), float(end)) for start, end in chunks]
                track_meta = meta_audio.get(track) if isinstance(meta_audio.get(track), Mapping) else {}
                try:
                    offset_ms = int(track_meta.get("offset_ms") or 0)
                except (TypeError, ValueError):
                    offset_ms = 0
                duration_ms = int(round(duration_s * 1000.0))
                if duration_s <= 0:
                    self._warn(session_id, state, f"{track} 音轨时长为 0，跳过转写")
                track_work.append(
                    {
                        "track": track,
                        "speaker": plan["speaker"],
                        "flac": flac,
                        "offset_ms": offset_ms,
                        "duration_s": duration_s,
                        "duration_ms": duration_ms,
                        "chunks": chunks,
                        "single_request": single_request,
                        "chunk_records": [],
                        "segments": [],
                    }
                )
            for track, _speaker in tracks:
                if not any(item["track"] == track for item in track_work):
                    self._warn(session_id, state, f"未找到 {track} 音轨音频，跳过 ASR")
            self._complete_stage(session_id, state, "audio", 15, "音频准备完成")

            # ---------- 双轨 ASR ----------
            self._enter_stage(session_id, state, "asr", 15, "开始语音转写")
            total_chunks = sum(len(item["chunks"]) for item in track_work)
            done_chunks = 0
            slice_dir = cache_root / "asr_slices"
            for item in track_work:
                track = item["track"]
                speaker = item["speaker"]
                offset_ms = item["offset_ms"]
                chunks = item["chunks"]
                single_request = bool(item.get("single_request"))
                for index, (start_s, end_s) in enumerate(chunks):
                    if single_request:
                        audio_path = item["flac"]
                        audio_bytes = audio_path.read_bytes()
                        filename = audio_path.name
                    else:
                        audio_path = slice_dir / f"{track}_{index}.flac"
                        _call_with_supported_kwargs(
                            slice_to_flac,
                            item["flac"],
                            start_s,
                            end_s,
                            audio_path,
                            ffmpeg=self.ffmpeg,
                        )
                        if not audio_path.is_file() or audio_path.stat().st_size <= 0:
                            raise RuntimeError(f"音频切片生成失败：{audio_path}")
                        audio_bytes = audio_path.read_bytes()
                        filename = audio_path.name
                    extra = {
                        "track": track,
                        "start_s": float(start_s),
                        "end_s": float(end_s),
                        "language": language,
                        "prompt": None,
                    }
                    transcribe_kwargs: dict[str, Any] = {
                        "filename": filename,
                        "language": language,
                        "prompt": None,
                    }
                    if single_request:
                        extra["spk"] = True
                        transcribe_kwargs["spk"] = True
                    cache_key = cache.key("asr", asr_cfg, audio_bytes, extra=extra)
                    raw = cache.get(cache_key)
                    if not isinstance(raw, dict):
                        raw = _call_with_supported_kwargs(
                            asr_client.transcribe,
                            audio_path,
                            **transcribe_kwargs,
                        )
                        if not isinstance(raw, dict):
                            raise AIError(
                                f"ASR 响应格式异常（音轨 {track} 第 {index + 1} 片）：不是 JSON 对象",
                                retryable=False,
                            )
                        cache.put(cache_key, raw)
                    segments = normalize_asr_segments(
                        raw,
                        track=track,
                        speaker=speaker,
                        offset_ms=offset_ms,
                        chunk_start_s=start_s,
                        chunk_end_s=end_s,
                    )
                    item["segments"].extend(segments)
                    item["chunk_records"].append(
                        {
                            "index": index,
                            "start_s": start_s,
                            "end_s": end_s,
                            "start_ms": int(round(offset_ms + start_s * 1000.0)),
                            "end_ms": int(round(offset_ms + end_s * 1000.0)),
                        }
                    )
                    done_chunks += 1
                    progress = 15 + int(30 * done_chunks / max(1, total_chunks))
                    self._stage_progress(
                        session_id,
                        state,
                        "asr",
                        progress,
                        f"转写 {track} 整段" if single_request else f"转写 {track} 第 {index + 1}/{max(1, len(chunks))} 片",
                    )
            merged_segments: list[dict[str, Any]] = []
            transcript_tracks: list[dict[str, Any]] = []
            for item in track_work:
                merged_segments.extend(item["segments"])
                transcript_tracks.append(
                    {
                        "track": item["track"],
                        "speaker": item["speaker"],
                        "offset_ms": item["offset_ms"],
                        "duration_ms": item["duration_ms"],
                        "chunks": item["chunk_records"],
                    }
                )
            merged_segments.sort(key=lambda segment: segment["start_ms"])
            transcript = {
                "generated_at": iso_now(),
                "precision": "segment",
                "segments": merged_segments,
                "tracks": transcript_tracks,
            }
            self.store.write_json(session_dir / "transcript.json", transcript)
            self._complete_stage(
                session_id,
                state,
                "asr",
                45,
                "语音转写完成" if total_chunks else "无音频切片需要转写",
            )

            # ---------- 逐帧 OCR / 分类 / 按需 VLM ----------
            frame_work: list[dict[str, Any]] = []
            frames_cache_dir = cache_root / "frames_ai"
            frames_cache_dir.mkdir(parents=True, exist_ok=True)
            only_for_setting = str(vision_cfg.get("only_for") or "chart").strip().lower()
            only_for = only_for_setting if vision_client is not None else "none"
            if frames_records and ocr_client is None:
                self._warn(session_id, state, "OCR 角色未配置，跳过截图文字提取")
            if frames_records and vision_client is None and only_for_setting != "none":
                self._warn(session_id, state, "VLM 角色未配置，跳过截图视觉理解")
            self._enter_stage(session_id, state, "ocr", 45, "开始截图 OCR")
            total_frames = len(frames_records)
            for index, record in enumerate(frames_records):
                if not isinstance(record, Mapping):
                    continue
                file_value = str(record.get("file") or "")
                raw_id = record.get("id")
                frame_id = str(raw_id).strip() if raw_id is not None and str(raw_id).strip() else ""
                if not frame_id:
                    frame_id = Path(file_value).stem if file_value else f"frame_{index + 1:04d}"
                try:
                    ts = int(record.get("ts") or 0)
                except (TypeError, ValueError):
                    ts = 0
                source = str(record.get("source") or "")
                reasons_raw = record.get("reasons")
                if reasons_raw is None:
                    reasons_raw = record.get("reason")
                if isinstance(reasons_raw, str):
                    reasons = [reasons_raw] if reasons_raw.strip() else []
                elif isinstance(reasons_raw, (list, tuple)):
                    reasons = list(reasons_raw)
                elif reasons_raw is None:
                    reasons = []
                else:
                    reasons = [reasons_raw]
                width_raw, height_raw = record.get("width"), record.get("height")
                width = int(width_raw) if isinstance(width_raw, (int, float)) and not isinstance(width_raw, bool) and width_raw > 0 else None
                height = int(height_raw) if isinstance(height_raw, (int, float)) and not isinstance(height_raw, bool) and height_raw > 0 else None
                image_size = (width, height) if width and height else None

                image_bytes: bytes | None = None
                image_data_url: str | None = None
                if file_value:
                    rel = Path(file_value)
                    image_path = rel if rel.is_absolute() else session_dir / rel
                    if image_path.is_file():
                        try:
                            data = image_path.read_bytes()
                        except OSError as exc:
                            self._warn(session_id, state, f"无法读取帧图片 {file_value}：{exc}")
                            data = b""
                        if data:
                            image_bytes = data
                            encoded = base64.b64encode(data).decode("ascii")
                            image_data_url = f"data:{_image_mime(image_path)};base64,{encoded}"
                        else:
                            self._warn(session_id, state, f"帧图片为空：{file_value}")
                    else:
                        self._warn(session_id, state, f"帧图片不存在：{file_value}")
                else:
                    self._warn(session_id, state, f"帧 {frame_id} 缺少 file 字段")

                cache_path = frames_cache_dir / f"{_safe_frame_id(frame_id)}.json"
                cached = self.store.read_json(cache_path, default=None)
                if not isinstance(cached, dict):
                    cached = {}

                ocr_key: str | None = None
                if ocr_client is not None and image_bytes is not None:
                    ocr_key = cache.key(
                        "ocr",
                        ocr_cfg,
                        image_bytes,
                        extra={"prompt_version": OCR_PROMPT_VERSION},
                    )
                    if cached.get("ocr_key") == ocr_key and isinstance(cached.get("ocr_text"), str):
                        ocr_text = cached["ocr_text"]
                        ocr_size = _clean_ocr_size(cached.get("ocr_size"))
                        ocr_items = _clean_ocr_items(cached.get("ocr_items")) if ocr_size is not None else []
                    else:
                        messages = build_ocr_messages(image_data_url or "")
                        response = _call_with_supported_kwargs(ocr_client.chat, messages)
                        if not isinstance(response, dict) or not isinstance(response.get("text"), str):
                            raise AIError(
                                f"OCR 响应格式异常（帧 {frame_id}）：缺少 text 字段",
                                retryable=False,
                            )
                        ocr_text, ocr_items, ocr_size = _parse_ocr_result(response["text"])
                else:
                    ocr_text, ocr_items, ocr_size = "", [], None
                frame_type = classify_frame(ocr_text, image_size)

                need_vlm = bool(
                    vision_client is not None
                    and image_bytes is not None
                    and (
                        only_for == "all"
                        or (only_for == "chart" and frame_type == "chart")
                    )
                )
                vlm_key: str | None = None
                vlm_description: str | None = None
                vlm_done = False
                if need_vlm and image_bytes is not None:
                    vlm_key = cache.key(
                        "vision",
                        vision_cfg,
                        image_bytes,
                        extra={
                            "prompt_version": VISION_PROMPT_VERSION,
                            "ocr_text": ocr_text,
                        },
                    )
                    if cached.get("vlm_key") == vlm_key and isinstance(cached.get("vlm_description"), str):
                        vlm_description = cached["vlm_description"]
                        vlm_done = True

                frame_entry: dict[str, Any] = {
                    "id": frame_id,
                    "ts": ts,
                    "file": file_value,
                    "source": source,
                    "reasons": reasons,
                    "ocr_text": ocr_text,
                    "ocr_items": ocr_items,
                    "ocr_size": ocr_size,
                    "vlm_description": vlm_description,
                    "frame_type": frame_type,
                }
                if width is not None:
                    frame_entry["width"] = width
                if height is not None:
                    frame_entry["height"] = height
                cache_entry = {
                    "id": frame_id,
                    "ocr_key": ocr_key,
                    "vlm_key": vlm_key,
                    "ocr_text": ocr_text,
                    "ocr_items": ocr_items,
                    "ocr_size": ocr_size,
                    "vlm_description": vlm_description,
                    "frame_type": frame_type,
                }
                self.store.write_json(cache_path, cache_entry)
                frame_work.append(
                    {
                        "entry": frame_entry,
                        "cache_path": cache_path,
                        "cache_entry": cache_entry,
                        "image_data_url": image_data_url,
                        "need_vlm": need_vlm,
                        "vlm_key": vlm_key,
                        "vlm_done": vlm_done,
                    }
                )
                progress = 45 + int(20 * (index + 1) / max(1, total_frames))
                self._stage_progress(
                    session_id,
                    state,
                    "ocr",
                    progress,
                    f"OCR {index + 1}/{max(1, total_frames)}：{frame_id}",
                )
            self._complete_stage(
                session_id,
                state,
                "ocr",
                65,
                "截图 OCR 完成" if total_frames else "无截图帧，跳过 OCR",
            )

            self._enter_stage(session_id, state, "vision", 65, "按需进行图表视觉理解")
            for index, item in enumerate(frame_work):
                if item["need_vlm"] and not item["vlm_done"] and vision_client is not None:
                    entry = item["entry"]
                    messages = build_vision_messages(
                        item["image_data_url"] or "",
                        entry.get("ocr_text") or "",
                    )
                    response = _call_with_supported_kwargs(vision_client.chat, messages)
                    if not isinstance(response, dict) or not isinstance(response.get("text"), str):
                        raise AIError(
                            f"VLM 响应格式异常（帧 {entry['id']}）：缺少 text 字段",
                            retryable=False,
                        )
                    description = _parse_vlm_description(response["text"])
                    entry["vlm_description"] = description
                    item["cache_entry"]["vlm_description"] = description
                    item["vlm_done"] = True
                    self.store.write_json(item["cache_path"], item["cache_entry"])
                progress = 65 + int(10 * (index + 1) / max(1, len(frame_work)))
                self._stage_progress(
                    session_id,
                    state,
                    "vision",
                    progress,
                    f"视觉理解 {index + 1}/{max(1, len(frame_work))}",
                )
            frames_ai = {"frames": [item["entry"] for item in frame_work]}
            self.store.write_json(session_dir / "frames_ai.json", frames_ai)
            self._complete_stage(
                session_id,
                state,
                "vision",
                75,
                "视觉理解完成" if frame_work else "无截图帧，跳过视觉理解",
            )

            # ---------- 会议纪要 ----------
            self._enter_stage(session_id, state, "summary", 75, "生成会议纪要")
            transcript_text = format_transcript(merged_segments)
            frames_text = format_frames(frames_ai["frames"])
            title = str(meta.get("title") or "")
            summary_messages = build_summary_messages(
                transcript_text=transcript_text,
                frames_text=frames_text,
                title=title,
            )
            summary_input = json.dumps(
                summary_messages,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            summary_key = cache.key(
                "summary",
                llm_cfg,
                summary_input,
                extra={"prompt_version": SUMMARY_PROMPT_VERSION},
            )
            summary: dict[str, Any] | None = None
            cached_summary = cache.get(summary_key)
            if isinstance(cached_summary, dict) and isinstance(cached_summary.get("text"), str):
                try:
                    summary = parse_summary(cached_summary["text"])
                except ValueError:
                    summary = None
            if summary is None:
                response = _call_with_supported_kwargs(
                    llm_client.chat,
                    summary_messages,
                    temperature=llm_cfg.get("temperature"),
                )
                if not isinstance(response, dict) or not isinstance(response.get("text"), str):
                    raise AIError("LLM 响应格式异常：缺少 text 字段", retryable=False)
                try:
                    summary = parse_summary(response["text"])
                except ValueError as exc:
                    raise AIError(f"LLM 纪要 JSON 解析失败：{exc}", retryable=False) from None
                cache.put(summary_key, response)
            self.store.write_json(session_dir / "summary.json", summary)
            summary_markdown = markdown_from_summary(summary)
            self.store.atomic_write_bytes(session_dir / "summary.md", summary_markdown.encode("utf-8"))
            self._complete_stage(session_id, state, "summary", 90, "会议纪要生成完成")

            # ---------- HTML 报告 ----------
            self._enter_stage(session_id, state, "report", 90, "生成 HTML 报告")
            report_path = self._build_report(session_id, session_dir)
            self._complete_stage(session_id, state, "report", 97, "HTML 报告生成完成")

            # ---------- 清理 WAV（仅在所有步骤成功且报告存在后） ----------
            self._enter_stage(session_id, state, "cleanup", 97, "清理临时 WAV" if not keep_wav else "保留原始 WAV")
            if not keep_wav:
                for track, _speaker in tracks:
                    wav_path = audio_dir / f"{track}.wav"
                    if wav_path.exists():
                        try:
                            wav_path.unlink()
                        except OSError as exc:
                            self._warn(session_id, state, f"删除 {track}.wav 失败：{exc}")

            files = {
                "transcript": str(session_dir / "transcript.json"),
                "frames_ai": str(session_dir / "frames_ai.json"),
                "summary": str(session_dir / "summary.md"),
                "summary_md": str(session_dir / "summary.md"),
                "summary_json": str(session_dir / "summary.json"),
                "report": str(report_path),
            }
            state["files"] = dict(files)
            state["error"] = None
            self._complete_stage(
                session_id,
                state,
                "cleanup",
                100,
                "会后处理完成",
            )
            state["status"] = "done"
            state["finished_at"] = iso_now()
            self._write_state(session_id, state)
            return {"status": "done", "files": files, "warnings": list(state["warnings"])}
        except Exception as exc:
            raw_message = str(exc) or exc.__class__.__name__
            error_message = _redact_secrets(raw_message, ai_cfg)
            if error_message != raw_message:
                # 不让原始异常消息把密钥带出管线（例如上游替身或第三方异常未脱敏）。
                try:
                    exc.args = (error_message,)
                except Exception:
                    pass
            state["status"] = "failed"
            state["error"] = error_message
            if not state["errors"] or state["errors"][-1] != error_message:
                state["errors"].append(error_message)
            state["message"] = f"处理失败：{error_message}"
            current_stage = str(state.get("stage") or "prepare")
            if current_stage not in state["stages"]:
                state["stages"][current_stage] = {"status": "failed", "progress": state.get("progress", 0), "message": error_message}
            else:
                state["stages"][current_stage]["status"] = "failed"
                state["stages"][current_stage]["message"] = error_message
            state["finished_at"] = iso_now()
            try:
                self._write_state(session_id, state)
            except Exception:
                pass
            raise
        finally:
            for client in clients:
                self._close_client(client)
