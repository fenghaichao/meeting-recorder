"""纪要解析、帧分类、Markdown 渲染与纪要生成入口。"""

from __future__ import annotations

import json
import math
import re
from typing import Any, Mapping, Sequence

from .client import AIError
from .prompts import build_summary_messages

_SUMMARY_LIST_KEYS = ("topics", "decisions", "todos", "risks", "open_questions", "keyframes")
_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.DOTALL)


def extract_json_object(text: str) -> dict[str, Any]:
    """从 LLM 文本中提取 JSON 对象；容忍代码块围栏和前后说明文字。"""

    if not isinstance(text, str):
        raise ValueError("JSON 文本必须是字符串")
    stripped = text.lstrip("\ufeff").strip()
    if not stripped:
        raise ValueError("JSON 文本为空")
    candidates: list[str] = [stripped]
    candidates.extend(match.group(1).strip() for match in _FENCE_RE.finditer(stripped))
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end > start:
        candidates.append(stripped[start : end + 1])
    for candidate in candidates:
        if not candidate:
            continue
        for variant in (candidate, re.sub(r",\s*([}\]])", r"\1", candidate)):
            try:
                data = json.loads(variant)
            except (ValueError, TypeError):
                continue
            if isinstance(data, dict):
                return data
    raise ValueError("无法从文本中解析 JSON 对象")


def _normalize_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return list(value)
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, str):
        return [value] if value.strip() else []
    return [value]


def parse_summary(text: str) -> dict[str, Any]:
    """解析纪要 JSON 并补齐所有标准字段。

    返回键固定为 ``conclusion, topics, decisions, todos, risks,
    open_questions, keyframes``；``conclusion`` 永远是字符串，其余永远是列表。
    """

    data = extract_json_object(text)
    conclusion = data.get("conclusion", "")
    if conclusion is None:
        conclusion = ""
    elif not isinstance(conclusion, str):
        conclusion = str(conclusion)
    result: dict[str, Any] = {"conclusion": conclusion.strip()}
    for key in _SUMMARY_LIST_KEYS:
        value = data.get(key)
        if value is None and key == "keyframes":
            value = data.get("key_frames")
        result[key] = _normalize_list(value)
    return result


def _image_area(image_size: Any) -> float | None:
    if image_size is None:
        return None
    width = height = None
    if isinstance(image_size, Mapping):
        width = image_size.get("width", image_size.get("w"))
        height = image_size.get("height", image_size.get("h"))
    elif isinstance(image_size, (tuple, list)) and len(image_size) >= 2:
        width, height = image_size[0], image_size[1]
    else:
        width = getattr(image_size, "width", None)
        height = getattr(image_size, "height", None)
    try:
        width_f, height_f = float(width), float(height)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(width_f) and math.isfinite(height_f)) or width_f <= 0 or height_f <= 0:
        return None
    return width_f * height_f


def classify_frame(ocr_text: str | None, image_size: Any = None) -> str:
    """纯启发式帧分类：文字稀疏/密度低判为 ``chart``，否则 ``text``。"""

    text = (ocr_text or "").strip()
    if not text:
        return "chart"
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    compact = re.sub(r"\s+", "", text)
    chars = len(compact)
    if chars < 24:
        return "chart"
    if len(lines) <= 2 and chars < 50:
        return "chart"
    area = _image_area(image_size)
    if area is not None:
        density = chars / area
        if density < 5.0e-5 and chars < 180:
            return "chart"
        if density < 1.0e-4 and chars < 80:
            return "chart"
    if chars < 40:
        return "chart"
    return "text"


def _format_timestamp_ms(ms: int | float) -> str:
    try:
        total_s = max(0, int(float(ms) // 1000))
    except (TypeError, ValueError):
        total_s = 0
    hours, remainder = divmod(total_s, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def format_transcript(segments: Sequence[Mapping[str, Any]] | None) -> str:
    """把规范化逐字稿渲染为 ``[HH:MM:SS] speaker: text`` 行。"""

    lines: list[str] = []
    for segment in segments or []:
        if not isinstance(segment, Mapping):
            continue
        text = str(segment.get("text") or "").strip()
        if not text:
            continue
        text = re.sub(r"\s*\n\s*", " ", text)
        speaker = str(segment.get("speaker") or "unknown")
        spk_match = re.fullmatch(r"spk(\d+)", speaker.strip(), re.IGNORECASE)
        if spk_match:
            speaker = f"说话人 {int(spk_match.group(1)) + 1}"
        timestamp = _format_timestamp_ms(segment.get("start_ms", 0))
        lines.append(f"[{timestamp}] {speaker}: {text}")
    return "\n".join(lines)


def format_frames(frames: Sequence[Mapping[str, Any]] | None) -> str:
    """把帧 OCR/VLM 结果渲染为纪要索引文本。"""

    lines: list[str] = []
    for frame in frames or []:
        if not isinstance(frame, Mapping):
            continue
        frame_id = str(frame.get("id") or "?")
        ts = frame.get("ts", 0)
        try:
            ts_int = int(ts)
        except (TypeError, ValueError):
            ts_int = 0
        ocr = str(frame.get("ocr_text") or "").strip() or "（无）"
        vlm = str(frame.get("vlm_description") or "").strip() or "（无）"
        ocr = re.sub(r"\s*\n\s*", " ", ocr)
        vlm = re.sub(r"\s*\n\s*", " ", vlm)
        lines.append(f"[{frame_id} @ {ts_int}] OCR: {ocr}；VLM: {vlm}")
    return "\n".join(lines)


def summarize(
    client: Any,
    *,
    transcript_segments: Sequence[Mapping[str, Any]] | None = None,
    frames: Sequence[Mapping[str, Any]] | None = None,
    transcript_text: str | None = None,
    frames_text: str | None = None,
    title: str = "",
    temperature: float | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    """构造提示词、调用 LLM 并解析为标准化纪要字典。"""

    if transcript_text is None:
        transcript_text = format_transcript(transcript_segments)
    if frames_text is None:
        frames_text = format_frames(frames)
    messages = build_summary_messages(
        transcript_text=transcript_text,
        frames_text=frames_text,
        title=title,
    )
    response = client.chat(messages, temperature=temperature, max_tokens=max_tokens)
    if not isinstance(response, dict) or not isinstance(response.get("text"), str):
        raise AIError("LLM 响应格式异常：缺少 text 字段", retryable=False)
    return parse_summary(response["text"])


def _json_fallback(item: Any) -> str:
    return json.dumps(item, ensure_ascii=False, sort_keys=True)


def _format_markdown_item(item: Any, key: str) -> str:
    if isinstance(item, str):
        return item.strip() or "（无）"
    if isinstance(item, Mapping):
        if key == "todos":
            primary = ""
            for field in ("task", "content", "title", "text", "item"):
                value = item.get(field)
                if isinstance(value, str) and value.strip():
                    primary = value.strip()
                    break
            if not primary:
                return _json_fallback(item)
            suffixes: list[str] = []
            owner = item.get("owner", item.get("assignee"))
            if isinstance(owner, str) and owner.strip():
                suffixes.append(f"负责人：{owner.strip()}")
            due = item.get("due", item.get("deadline"))
            if isinstance(due, str) and due.strip():
                suffixes.append(f"截止：{due.strip()}")
            status = item.get("status")
            if isinstance(status, str) and status.strip():
                suffixes.append(f"状态：{status.strip()}")
            return primary + (f"（{'；'.join(suffixes)}）" if suffixes else "")
        if key == "keyframes":
            frame_id = item.get("id", item.get("frame_id", item.get("frame")))
            reason = item.get("reason", item.get("description", item.get("text")))
            if frame_id is None and not isinstance(reason, str):
                return _json_fallback(item)
            if frame_id is None:
                return str(reason).strip()
            if isinstance(reason, str) and reason.strip():
                return f"帧 {frame_id}：{reason.strip()}"
            return f"帧 {frame_id}"
        return _json_fallback(item)
    if item is None:
        return "（无）"
    if isinstance(item, bool):
        return "是" if item else "否"
    return str(item)


def _markdown_list(items: Sequence[Any], key: str) -> str:
    if not items:
        return "（无）"
    rendered: list[str] = []
    for item in items:
        text = _format_markdown_item(item, key)
        rendered.append("- " + text.replace("\r\n", "\n").replace("\n", "\n  "))
    return "\n".join(rendered)


def markdown_from_summary(summary: Mapping[str, Any]) -> str:
    """把标准化纪要字典确定性地渲染为 Markdown。"""

    conclusion = summary.get("conclusion", "")
    if not isinstance(conclusion, str):
        conclusion = str(conclusion) if conclusion is not None else ""
    conclusion_text = conclusion.strip() or "（无）"
    sections = [
        ("核心议题", "topics"),
        ("决议", "decisions"),
        ("待办", "todos"),
        ("风险与分歧", "risks"),
        ("未决问题", "open_questions"),
        ("关键帧", "keyframes"),
    ]
    parts: list[str] = ["# 会议纪要", "", "## 结论", "", conclusion_text, ""]
    for title, key in sections:
        value = summary.get(key)
        items = value if isinstance(value, list) else _normalize_list(value)
        parts.extend([f"## {title}", "", _markdown_list(items, key), ""])
    return "\n".join(parts).rstrip() + "\n"
