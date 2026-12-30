"""报告数据模型：从会话目录读取产物并归一化为报告所需的只读结构。

报告层只消费会话目录里的文件，不启动后端、不访问网络。所有读取都尽量宽容：
缺失或损坏的可选产物降级为空数据，只有 ``meta.json`` 缺失才会让构建失败。
"""

from __future__ import annotations

import html
import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from mrec.core.clock import format_duration, iso_from_epoch_ms, iso_now
from mrec.core.session import SessionStore

# 只把常见位图格式当作截图；SVG 等可携带脚本的格式一律视为不可用。
IMAGE_MIME: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}

DEFAULT_TITLE = "未命名会议"
EMPTY_SUMMARY_NOTE = "暂无纪要。完成 AI 管线后，会议结论、议题、决议与待办会显示在这里。"


# ---------------------------------------------------------------------------
# 文本与时间小工具
# ---------------------------------------------------------------------------


def esc(value: Any) -> str:
    """HTML 转义（含属性引号）。"""
    return html.escape("" if value is None else str(value), quote=True)


def _norm_key(key: Any) -> str:
    return re.sub(r"[\s_\-]+", "", str(key)).lower()


def _lookup(record: dict[str, Any], keys: tuple[str, ...]) -> Any:
    """按候选键名取值，兼容大小写、下划线、连字符和空值。"""
    for key in keys:
        if key in record:
            value = record[key]
            if value is None:
                continue
            if isinstance(value, str) and not value.strip():
                continue
            return value
    normalized: dict[str, Any] = {}
    for key, value in record.items():
        normalized.setdefault(_norm_key(key), value)
    for key in keys:
        value = normalized.get(_norm_key(key))
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return value
    return None


def _first_text(record: dict[str, Any], keys: tuple[str, ...]) -> str:
    return _as_text(_lookup(record, keys))


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, tuple)):
        parts = [_as_text(item) for item in value]
        return "\n".join(part for part in parts if part)
    if isinstance(value, dict):
        for key in ("text", "content", "summary", "value", "label", "title", "name"):
            if key in value:
                text = _as_text(value[key])
                if text:
                    return text
        try:
            return json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def _to_int(value: Any, default: int = 0) -> int:
    parsed = _to_optional_int(value)
    return default if parsed is None else parsed


def _to_optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if value != value:  # NaN
            return None
        try:
            return int(value)
        except (OverflowError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return int(float(text))
        except ValueError:
            match = re.fullmatch(r"(?:(\d+):)?(\d{1,2}):(\d{2})(?:\.(\d+))?", text)
            if match:
                hours = int(match.group(1) or 0)
                minutes = int(match.group(2))
                seconds = int(match.group(3))
                millis = int((match.group(4) or "0").ljust(3, "0")[:3])
                return ((hours * 60 + minutes) * 60 + seconds) * 1000 + millis
            return None
    return None


def format_created_at(raw: str) -> str:
    """把 ISO 时间显示为紧凑的本地时间；无法解析时原样返回。"""
    if not raw:
        return ""
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return parsed.strftime("%Y-%m-%d %H:%M")
    except (ValueError, TypeError):
        return raw


STATUS_LABELS: dict[str, str] = {
    "recording": "录制中",
    "paused": "已暂停",
    "processing": "处理中",
    "done": "已完成",
    "stopped": "已停止",
    "failed": "处理失败",
    "interrupted": "已中断",
}


def status_info(status: str) -> tuple[str, str]:
    """返回（中文状态，用于 CSS 类的安全 slug）。"""
    key = (status or "").strip().lower()
    if key in STATUS_LABELS:
        return STATUS_LABELS[key], key
    return (status or "未知"), "unknown"


_SPK_SPEAKER_RE = re.compile(r"spk(\d+)")
SPEAKER_PALETTE_SIZE = 6


def speaker_diarize_index(speaker: str) -> int | None:
    """把 ``spk<n>`` 映射到循环色板下标；不是说话人分离标签时返回 None。"""
    match = _SPK_SPEAKER_RE.fullmatch((speaker or "").strip())
    if not match:
        return None
    return int(match.group(1)) % SPEAKER_PALETTE_SIZE


def speaker_class(speaker: str) -> str:
    palette = speaker_diarize_index(speaker)
    if palette is not None:
        return f"speaker-diarize-{palette}"
    return {"me": "speaker-me", "other": "speaker-other"}.get(speaker, "speaker-unknown")


def speaker_label(speaker: str) -> str:
    match = re.fullmatch(r"spk(\d+)", (speaker or "").strip(), re.IGNORECASE)
    if match:
        return f"说话人 {int(match.group(1)) + 1}"
    return {"me": "我", "other": "对方"}.get(speaker, "未知说话人")


FRAME_TYPE_LABELS: dict[str, str] = {
    "chart": "图表",
    "slide": "幻灯片",
    "code": "代码",
    "document": "文档",
    "doc": "文档",
    "table": "表格",
    "screenshot": "截图",
    "web": "网页",
    "video": "视频",
    "terminal": "终端",
    "other": "其他",
}


def frame_type_label(frame_type: str) -> str:
    raw = (frame_type or "").strip()
    if not raw:
        return ""
    return FRAME_TYPE_LABELS.get(raw.lower(), raw)


def source_label(source: str) -> str:
    key = (source or "").strip().lower()
    if key == "manual":
        return "手动标记"
    if key == "auto":
        return "自动抓取"
    return source or "自动抓取"


def precision_label(precision: str) -> str:
    key = (precision or "").strip().lower()
    return {
        "segment": "段落级时间戳",
        "word": "词级时间戳",
        "sentence": "句子级时间戳",
        "none": "无时间戳",
    }.get(key, precision or "")


# ---------------------------------------------------------------------------
# 摘要归一化
# ---------------------------------------------------------------------------


@dataclass
class Topic:
    title: str
    summary: str = ""


@dataclass
class TodoItem:
    task: str
    owner: str = ""
    due: str = ""


@dataclass
class KeyframeRef:
    ts: int | None = None
    frame_id: str = ""
    reason: str = ""


@dataclass
class Summary:
    present: bool = False
    raw_markdown: str = ""
    overview: str = ""
    conclusion: str = ""
    topics: list[Topic] = field(default_factory=list)
    decisions: list[str] = field(default_factory=list)
    todos: list[TodoItem] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)
    open_questions: list[str] = field(default_factory=list)
    keyframes: list[KeyframeRef] = field(default_factory=list)

    @property
    def structured(self) -> bool:
        return bool(
            self.overview
            or self.conclusion
            or self.topics
            or self.decisions
            or self.todos
            or self.risks
            or self.open_questions
        )

    @property
    def has_content(self) -> bool:
        return bool(self.raw_markdown or self.structured or self.keyframes)


_GENERIC_ITEM_KEYS: tuple[str, ...] = (
    "text",
    "content",
    "title",
    "summary",
    "description",
    "label",
    "name",
    "value",
    "说明",
    "内容",
)

_ITEM_MARKERS: set[str] = {
    "title",
    "name",
    "topic",
    "heading",
    "summary",
    "description",
    "content",
    "text",
    "task",
    "todo",
    "action",
    "owner",
    "assignee",
    "due",
    "deadline",
    "decision",
    "question",
    "risk",
    "reason",
    "label",
    "id",
    "ts",
    "time",
    "timestamp",
    "frameid",
    "keypoints",
    "points",
}


def _section_items(value: Any) -> list[Any]:
    """把列表/字符串/映射字段统一成条目列表；映射按 标题 -> 内容 展开。"""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, dict):
        keys = {_norm_key(k) for k in value.keys()}
        if keys & _ITEM_MARKERS:
            return [value]
        return [{"title": str(k), "summary": _as_text(v)} for k, v in value.items()]
    if isinstance(value, str):
        return [value] if value.strip() else []
    return [value]


def _pick(mapping: dict[str, Any], candidates: tuple[str, ...]) -> Any:
    for candidate in candidates:
        value = mapping.get(_norm_key(candidate))
        if value is not None and not (isinstance(value, str) and not value.strip()):
            return value
    return None


def _normalize_topic(item: Any) -> Topic | None:
    if isinstance(item, str):
        text = item.strip()
        return Topic(title="", summary=text) if text else None
    if isinstance(item, dict):
        title = _first_text(item, ("title", "name", "topic", "heading", "subject", "议题", "主题", "标题"))
        summary = _first_text(
            item,
            (
                "summary",
                "description",
                "details",
                "content",
                "text",
                "points",
                "key_points",
                "keypoints",
                "discussion",
                "notes",
                "detail",
                "说明",
                "内容",
                "要点",
                "讨论",
            ),
        )
        if not title and not summary:
            summary = _as_text(item)
        return Topic(title=title, summary=summary) if (title or summary) else None
    text = _as_text(item)
    return Topic(title="", summary=text) if text else None


def _normalize_text_item(item: Any, preferred: tuple[str, ...]) -> str:
    if isinstance(item, str):
        return item.strip()
    if isinstance(item, dict):
        text = _first_text(item, preferred + _GENERIC_ITEM_KEYS)
        if text:
            return text
        return _as_text(item)
    return _as_text(item)


def _normalize_todo(item: Any) -> TodoItem | None:
    if isinstance(item, str):
        text = item.strip()
        return TodoItem(task=text) if text else None
    if isinstance(item, dict):
        task = _first_text(
            item,
            ("task", "todo", "action", "item", "title", "content", "text", "description", "待办", "事项", "任务", "内容"),
        )
        owner = _first_text(item, ("owner", "assignee", "responsible", "who", "person", "负责人", "责任人"))
        due = _first_text(item, ("due", "deadline", "due_date", "date", "when", "截止时间", "截止日期", "期限", "时间"))
        if not task:
            task = _as_text(item)
        return TodoItem(task=task, owner=owner, due=due) if (task or owner or due) else None
    text = _as_text(item)
    return TodoItem(task=text) if text else None


def _normalize_keyframe_ref(item: Any) -> KeyframeRef | None:
    if isinstance(item, str):
        text = item.strip()
        return KeyframeRef(reason=text) if text else None
    if isinstance(item, (int, float)) and not isinstance(item, bool):
        return KeyframeRef(ts=int(item))
    if isinstance(item, dict):
        ts = _to_optional_int(_lookup(item, ("ts", "ts_ms", "time_ms", "timestamp", "time", "start_ms", "at_ms", "时间")))
        frame_id = _first_text(item, ("id", "frame_id", "frameId", "frame", "target_id", "帧", "编号"))
        reason = _first_text(
            item,
            ("reason", "label", "note", "description", "text", "title", "summary", "caption", "说明", "原因", "备注"),
        )
        if ts is None and not frame_id and not reason:
            return None
        return KeyframeRef(ts=ts, frame_id=frame_id, reason=reason)
    return None


def normalize_summary(raw: Any) -> Summary:
    """把 summary.json 的任意合理结构归一化为 Summary。"""
    if isinstance(raw, str):
        text = raw.strip()
        return Summary(present=True, overview=text) if text else Summary(present=True)
    if isinstance(raw, list):
        topics = [topic for topic in (_normalize_topic(item) for item in raw) if topic is not None]
        return Summary(present=True, topics=topics)
    if not isinstance(raw, dict):
        return Summary(present=True) if raw is not None else Summary()

    lookup: dict[str, Any] = {}
    for key, value in raw.items():
        lookup.setdefault(_norm_key(key), value)

    overview = _as_text(
        _pick(lookup, ("overview", "executive_summary", "executivesummary", "brief", "summary", "摘要", "概述", "会议概述"))
    )
    conclusion = _as_text(
        _pick(
            lookup,
            (
                "conclusion",
                "conclusions",
                "key_conclusions",
                "keyconclusions",
                "final_conclusion",
                "核心结论",
                "结论",
                "总结",
                "结论摘要",
            ),
        )
    )
    topics: list[Topic] = []
    for item in _section_items(
        _pick(lookup, ("topics", "agenda", "discussion_points", "discussionpoints", "discussions", "discussion", "议题", "讨论议题", "议题讨论", "主要议题"))
    ):
        topic = _normalize_topic(item)
        if topic is not None:
            topics.append(topic)

    decisions: list[str] = []
    for item in _section_items(_pick(lookup, ("decisions", "decision", "resolutions", "决议", "决定", "决策", "已定事项"))):
        text = _normalize_text_item(item, ("decision", "resolution", "text", "content", "title", "summary", "description", "决议", "内容"))
        if text:
            decisions.append(text)

    todos: list[TodoItem] = []
    for item in _section_items(
        _pick(lookup, ("todos", "todo", "action_items", "actionitems", "actions", "action_list", "tasks", "follow_ups", "followups", "待办", "待办事项", "行动项", "下一步"))
    ):
        todo = _normalize_todo(item)
        if todo is not None:
            todos.append(todo)

    risks: list[str] = []
    for item in _section_items(_pick(lookup, ("risks", "risk", "风险", "风险与隐患", "风险提示"))):
        text = _normalize_text_item(item, ("risk", "text", "content", "title", "description", "summary", "说明"))
        if text:
            risks.append(text)

    open_questions: list[str] = []
    for item in _section_items(
        _pick(lookup, ("open_questions", "openquestions", "questions", "open_items", "unresolved", "unresolved_questions", "pending_questions", "未决问题", "待确认问题", "待决问题", "开放问题", "疑问"))
    ):
        text = _normalize_text_item(item, ("question", "text", "content", "title", "description", "summary", "问题", "说明"))
        if text:
            open_questions.append(text)

    keyframes: list[KeyframeRef] = []
    for item in _section_items(
        _pick(lookup, ("keyframes", "key_frames", "keyframe_index", "keyframes_index", "关键帧", "关键帧索引", "moments", "highlights"))
    ):
        ref = _normalize_keyframe_ref(item)
        if ref is not None and (ref.ts is not None or ref.frame_id or ref.reason):
            keyframes.append(ref)

    summary = Summary(
        present=True,
        overview=overview,
        conclusion=conclusion,
        topics=topics,
        decisions=decisions,
        todos=todos,
        risks=risks,
        open_questions=open_questions,
        keyframes=keyframes,
    )

    # 完全不认识的键：若都是标量/字符串列表，仍尽量展示出来而不是丢数据。
    if not summary.has_content and raw:
        lines: list[str] = []
        for key, value in raw.items():
            if isinstance(value, str) and value.strip():
                lines.append(f"{key}：{value.strip()}")
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                lines.append(f"{key}：{value}")
            elif isinstance(value, list) and value and all(isinstance(item, str) and item.strip() for item in value):
                lines.append(f"{key}：{'；'.join(item.strip() for item in value)}")
        if lines:
            summary.overview = "\n".join(lines)
    return summary


def _load_summary(store: SessionStore, directory: Path) -> Summary:
    raw = store.read_json(directory / "summary.json", None)
    md_text = ""
    md_path = directory / "summary.md"
    if md_path.is_file():
        try:
            md_text = md_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            md_text = ""
    if raw is not None:
        summary = normalize_summary(raw)
        if summary.has_content:
            return summary
        if md_text:
            return Summary(present=True, raw_markdown=md_text)
        return summary
    if md_text:
        return Summary(present=True, raw_markdown=md_text)
    return Summary()


# ---------------------------------------------------------------------------
# 时间轴数据
# ---------------------------------------------------------------------------


@dataclass
class OcrBlock:
    text: str
    x: float
    y: float
    w: float
    h: float
    score: float | None = None


MAX_OCR_ITEMS = 2000


def _parse_ocr_size(raw: Any) -> tuple[float, float] | None:
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        return None
    values: list[float] = []
    for value in raw:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        number = float(value)
        if not math.isfinite(number) or number <= 0:
            return None
        values.append(number)
    return (values[0], values[1])


def _parse_ocr_items(raw: Any, size: tuple[float, float] | None) -> list[OcrBlock]:
    if size is None or not isinstance(raw, list):
        return []
    blocks: list[OcrBlock] = []
    for entry in raw:
        if len(blocks) >= MAX_OCR_ITEMS:
            break
        if not isinstance(entry, dict):
            continue
        text = entry.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        box = entry.get("box")
        if isinstance(box, (list, tuple)) and len(box) == 4:
            coords = list(box)
        elif all(key in entry for key in ("x", "y", "w", "h")):
            coords = [entry.get("x"), entry.get("y"), entry.get("w"), entry.get("h")]
        else:
            continue
        values: list[float] = []
        for value in coords:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                values = []
                break
            number = float(value)
            if not math.isfinite(number):
                values = []
                break
            values.append(number)
        if len(values) != 4:
            continue
        x, y, w, h = values
        if x < 0 or y < 0 or w <= 0 or h <= 0:
            continue
        score_raw = entry.get("score")
        score: float | None = None
        if (
            not isinstance(score_raw, bool)
            and isinstance(score_raw, (int, float))
            and math.isfinite(float(score_raw))
        ):
            score = float(score_raw)
        blocks.append(OcrBlock(text=text.strip(), x=x, y=y, w=w, h=h, score=score))
    return blocks


@dataclass
class Frame:
    index: int
    id: str
    ts: int
    raw_file: str
    web_path: str
    disk_path: Path | None
    exists: bool
    source: str
    is_manual: bool
    reasons: list[str]
    ocr_text: str
    vlm_description: str
    frame_type: str
    ocr_items: list[OcrBlock] = field(default_factory=list)
    ocr_size: tuple[float, float] | None = None

    @property
    def dom_id(self) -> str:
        return f"tl-frame-{self.index}"


@dataclass
class MarkEvent:
    index: int
    id: str
    ts: int
    label: str

    @property
    def dom_id(self) -> str:
        return f"tl-mark-{self.index}"


@dataclass
class Segment:
    index: int
    start_ms: int
    end_ms: int
    speaker: str
    text: str
    items: list[Frame | MarkEvent] = field(default_factory=list)

    @property
    def dom_id(self) -> str:
        return f"tl-seg-{self.index}"


@dataclass
class TimelineEntry:
    kind: str  # segment | frame | mark
    ts: int
    seq: int = 0
    segment: Segment | None = None
    frame: Frame | None = None
    mark: MarkEvent | None = None


@dataclass
class KeyframeEntry:
    index: int
    target_id: str
    ts: int | None
    label: str
    time_label: str
    is_manual: bool
    source: str


@dataclass
class ReportDocument:
    session_id: str
    title: str
    status: str
    created_at: str
    duration_ms: int
    error: str
    transcript_precision: str
    meta: dict[str, Any]
    segments: list[Segment]
    frames: list[Frame]
    marks: list[MarkEvent]
    entries: list[TimelineEntry]
    summary: Summary
    keyframes: list[KeyframeEntry]
    manual_count: int
    generated_at: str


# ---------------------------------------------------------------------------
# 逐字稿读取
# ---------------------------------------------------------------------------


def _normalize_speaker(raw: str) -> str:
    key = (raw or "").strip().lower()
    match = _SPK_SPEAKER_RE.fullmatch(key)
    if match:
        return f"spk{match.group(1)}"
    if key in {"me", "self", "mic", "microphone", "local", "我", "自己", "本机"}:
        return "me"
    if key in {"other", "others", "them", "remote", "system", "sys", "loopback", "对方", "他人", "系统", "远程"}:
        return "other"
    return "unknown"


def _load_transcript(store: SessionStore, directory: Path) -> tuple[list[Segment], str]:
    raw = store.read_json(directory / "transcript.json", None)
    precision = ""
    raw_segments: list[Any] = []
    if isinstance(raw, dict):
        precision = _as_text(raw.get("precision"))
        for key in ("segments", "utterances", "items", "results", "transcript"):
            value = raw.get(key)
            if isinstance(value, list):
                raw_segments = value
                break
    elif isinstance(raw, list):
        raw_segments = raw

    collected: list[tuple[int, int, int | None, str, str]] = []
    for position, item in enumerate(raw_segments):
        if not isinstance(item, dict):
            continue
        start = max(0, _to_int(_lookup(item, ("start_ms", "startMs", "start", "begin_ms", "from_ms", "ts")), 0))
        end = _to_optional_int(_lookup(item, ("end_ms", "endMs", "end", "to_ms")))
        text = _first_text(item, ("text", "content", "transcript", "utterance", "sentence"))
        speaker = _normalize_speaker(_first_text(item, ("speaker", "role", "channel", "track", "speaker_id", "speakerId")))
        collected.append((start, position, end, speaker, text))

    collected.sort(key=lambda row: (row[0], row[1]))
    segments: list[Segment] = []
    for position, (start, _original, end_opt, speaker, text) in enumerate(collected):
        if end_opt is None or end_opt < start:
            next_start = collected[position + 1][0] if position + 1 < len(collected) else None
            end = next_start if next_start is not None and next_start > start else start
        else:
            end = end_opt
        segments.append(
            Segment(index=len(segments) + 1, start_ms=start, end_ms=end, speaker=speaker, text=text)
        )
    return segments, precision


# ---------------------------------------------------------------------------
# 截图、标记与安全路径
# ---------------------------------------------------------------------------


def normalize_frame_file(raw_file: Any, frames_dir: Path) -> tuple[str, Path | None]:
    """把记录里的 file 归一化为 frames/<相对路径> 与安全的磁盘路径。

    接受 ``frames/xxx.jpg``、``frames\\xxx.jpg``、``xxx.jpg`` 及 frames 下的子路径；
    拒绝绝对路径、盘符、``..``、ADS 冒号等任何越界形式，返回空值交给调用方降级。
    """
    if not isinstance(raw_file, str):
        return "", None
    text = raw_file.strip().replace("\\", "/")
    if not text or "\x00" in text:
        return "", None
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        return "", None
    while text.startswith("./"):
        text = text[2:]
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        return "", None
    if parts[0].lower() == "frames":
        parts = parts[1:]
    if not parts or any(":" in part for part in parts):
        return "", None

    base = frames_dir.resolve()
    try:
        candidate = base.joinpath(*parts).resolve()
        candidate.relative_to(base)
    except (OSError, ValueError):
        return "", None

    web_path = "frames/" + "/".join(quote(part, safe="") for part in parts)
    return web_path, candidate


def _is_manual_record(record: dict[str, Any]) -> bool:
    source = _first_text(record, ("source",)).lower()
    if source in {"manual", "mark", "hotkey"}:
        return True
    manual = _lookup(record, ("manual", "is_manual", "isManual"))
    if isinstance(manual, bool):
        return manual
    return False


def _extract_frame_records(raw: Any) -> list[dict[str, Any]]:
    candidates: list[Any] = []
    if isinstance(raw, list):
        candidates = raw
    elif isinstance(raw, dict):
        for key in ("frames", "records", "items", "results"):
            value = raw.get(key)
            if isinstance(value, list):
                candidates = value
                break
        else:
            if _lookup(raw, ("file", "ts", "id")) is not None:
                candidates = [raw]
    return [item for item in candidates if isinstance(item, dict)]


def _file_match_key(record: dict[str, Any]) -> str:
    raw = _first_text(record, ("file", "image", "screenshot", "path"))
    if not raw:
        return ""
    text = raw.strip().replace("\\", "/").lower()
    while text.startswith("./"):
        text = text[2:]
    if text.startswith("frames/"):
        text = text[len("frames/") :]
    return text


def _find_fact_index(ai_record: dict[str, Any], facts: list[dict[str, Any]], used: set[int]) -> int | None:
    ai_id = _first_text(ai_record, ("id", "frame_id"))
    ai_file = _file_match_key(ai_record)
    for index, fact in enumerate(facts):
        if index in used:
            continue
        fact_id = _first_text(fact, ("id", "frame_id"))
        if ai_id and fact_id == ai_id:
            return index
        # File matching is only a fallback for records without a conflicting
        # id: several AI records may share one image file (e.g. the same
        # whiteboard captured repeatedly), and a fact with a *different* id is
        # a distinct frame that must remain visible on the timeline.
        if ai_file and _file_match_key(fact) == ai_file and not (ai_id and fact_id and ai_id != fact_id):
            return index
    return None


def _mark_label(record: dict[str, Any]) -> str:
    label = _first_text(record, ("label", "note", "text", "reason", "title", "content", "message", "说明", "备注"))
    if label:
        return label
    kind = _first_text(record, ("kind", "type"))
    if kind and kind.lower() not in {"mark", "manual", "hotkey", "marker"}:
        return kind
    return "手动标记"


def _load_frames(
    store: SessionStore, directory: Path, session_id: str
) -> tuple[list[Frame], list[MarkEvent]]:
    frames_dir = (directory / "frames").resolve()
    facts = store.read_jsonl(session_id, "frames.jsonl")
    ai_records = _extract_frame_records(store.read_json(directory / "frames_ai.json", None))

    records: list[dict[str, Any]] = []
    used: set[int] = set()
    for ai_record in ai_records:
        fact_index = _find_fact_index(ai_record, facts, used)
        merged: dict[str, Any] = dict(facts[fact_index]) if fact_index is not None else {}
        if fact_index is not None:
            used.add(fact_index)
        for key, value in ai_record.items():
            if value is None:
                continue
            if isinstance(value, str) and not value.strip() and key in merged:
                continue
            merged[key] = value
        records.append(merged)

    # frames_ai 里没有的帧事实（例如 AI 管线之后新增的手动截图）仍然保留；
    # 若 frames_ai 完全缺失，则 records 就是 frames.jsonl 的全部记录。
    for index, fact in enumerate(facts):
        if index in used:
            continue
        records.append(dict(fact))

    # marks.jsonl：有 file 的转为手动截图；没有 file 的是纯手动标记事件。
    marks: list[MarkEvent] = []
    seen_mark_keys: set[tuple[str, int, str]] = set()
    raw_marks = store.read_jsonl(session_id, "marks.jsonl")
    for mark_record in raw_marks:
        ts = max(0, _to_int(_lookup(mark_record, ("ts", "ts_ms", "timestamp", "time")), 0))
        mark_id = _first_text(mark_record, ("id", "mark_id", "markId"))
        raw_file = _first_text(mark_record, ("file", "image", "screenshot", "path"))
        if raw_file:
            duplicate = False
            for existing in records:
                if not _is_manual_record(existing):
                    continue
                if mark_id and _first_text(existing, ("id", "frame_id")) == mark_id:
                    duplicate = True
                    break
                if _file_match_key(existing) and _file_match_key(existing) == _file_match_key(mark_record):
                    duplicate = True
                    break
                if _to_int(_lookup(existing, ("ts", "timestamp", "time")), 0) == ts:
                    duplicate = True
                    break
            if duplicate:
                continue
            record = dict(mark_record)
            record["source"] = "manual"
            record.setdefault("ts", ts)
            records.append(record)
            continue

        duplicate = False
        for existing in records:
            if not _is_manual_record(existing):
                continue
            if mark_id and _first_text(existing, ("id", "frame_id")) == mark_id:
                duplicate = True
                break
            if _to_int(_lookup(existing, ("ts", "timestamp", "time")), 0) == ts:
                duplicate = True
                break
        if duplicate:
            continue
        label = _mark_label(mark_record)
        dedupe_key = (mark_id, ts, label)
        if dedupe_key in seen_mark_keys:
            continue
        seen_mark_keys.add(dedupe_key)
        marks.append(
            MarkEvent(index=len(marks) + 1, id=mark_id or f"mark-{len(marks) + 1}", ts=ts, label=label)
        )

    frames: list[Frame] = []
    for index, record in enumerate(records, start=1):
        raw_file = _first_text(record, ("file", "image", "screenshot", "path"))
        web_path, disk_path = normalize_frame_file(raw_file, frames_dir)
        exists = False
        if disk_path is not None:
            suffix = disk_path.suffix.lower()
            try:
                exists = suffix in IMAGE_MIME and disk_path.is_file()
            except OSError:
                exists = False

        source_raw = _first_text(record, ("source",))
        is_manual = _is_manual_record(record)
        source = "manual" if is_manual else (source_raw.lower() or "auto")

        reasons_raw = _lookup(record, ("reasons", "reason", "triggers", "trigger"))
        if isinstance(reasons_raw, (list, tuple)):
            reasons = [_as_text(item) for item in reasons_raw]
        elif reasons_raw is None:
            reasons = []
        else:
            reasons = [_as_text(reasons_raw)]
        reasons = [reason for reason in reasons if reason]

        ocr_size = _parse_ocr_size(_lookup(record, ("ocr_size", "ocrSize")))
        ocr_items = _parse_ocr_items(_lookup(record, ("ocr_items", "ocrItems")), ocr_size)
        frames.append(
            Frame(
                index=index,
                id=_first_text(record, ("id", "frame_id")) or f"frame-{index}",
                ts=max(0, _to_int(_lookup(record, ("ts", "ts_ms", "timestamp", "time", "start_ms")), 0)),
                raw_file=raw_file,
                web_path=web_path,
                disk_path=disk_path,
                exists=exists,
                source=source,
                is_manual=is_manual,
                reasons=reasons,
                ocr_text=_first_text(record, ("ocr_text", "ocr", "ocr_result", "ocrText")),
                vlm_description=_first_text(record, ("vlm_description", "vlm", "vlm_text", "vision_description", "description")),
                frame_type=_first_text(record, ("frame_type", "frameType", "type", "category")),
                ocr_items=ocr_items,
                ocr_size=ocr_size,
            )
        )
    return frames, marks


# ---------------------------------------------------------------------------
# 时间轴拓扑与关键帧索引
# ---------------------------------------------------------------------------


def _assemble_timeline(
    segments: list[Segment], frames: list[Frame], marks: list[MarkEvent]
) -> list[TimelineEntry]:
    entries: list[TimelineEntry] = []

    def active_segment(ts: int) -> Segment | None:
        for segment in segments:
            if segment.start_ms <= ts < segment.end_ms:
                return segment
        return None

    for frame in frames:
        owner = active_segment(frame.ts)
        if owner is not None:
            owner.items.append(frame)
        else:
            entries.append(TimelineEntry(kind="frame", ts=frame.ts, frame=frame))
    for mark in marks:
        owner = active_segment(mark.ts)
        if owner is not None:
            owner.items.append(mark)
        else:
            entries.append(TimelineEntry(kind="mark", ts=mark.ts, mark=mark))

    for segment in segments:
        segment.items.sort(key=lambda item: (item.ts, 0 if isinstance(item, Frame) else 1, item.index))
        entries.append(TimelineEntry(kind="segment", ts=segment.start_ms, segment=segment))

    for seq, entry in enumerate(entries):
        entry.seq = seq
    priority = {"segment": 0, "frame": 1, "mark": 2}
    entries.sort(key=lambda entry: (entry.ts, priority.get(entry.kind, 9), entry.seq))
    return entries


def _build_keyframes(
    summary: Summary, segments: list[Segment], frames: list[Frame], marks: list[MarkEvent]
) -> list[KeyframeEntry]:
    result: list[KeyframeEntry] = []
    seen: set[str] = set()

    frame_by_id = {frame.id: frame for frame in frames if frame.id}
    mark_by_id = {mark.id: mark for mark in marks if mark.id}
    frames_by_ts = sorted(frames, key=lambda frame: (frame.ts, frame.index))
    marks_by_ts = sorted(marks, key=lambda mark: (mark.ts, mark.index))

    def add(target_id: str, ts: int | None, label: str, manual: bool, source: str) -> None:
        key = target_id or f"ts:{ts}:{label}"
        if key in seen:
            return
        seen.add(key)
        result.append(
            KeyframeEntry(
                index=len(result) + 1,
                target_id=target_id,
                ts=ts,
                label=label or "关键帧",
                time_label=format_duration(ts) if ts is not None else "",
                is_manual=manual,
                source=source,
            )
        )

    for ref in summary.keyframes:
        target_id = ""
        ts = ref.ts
        label = ref.reason
        manual = False
        resolved: Frame | MarkEvent | None = None

        if ref.frame_id:
            if ref.frame_id in frame_by_id:
                resolved = frame_by_id[ref.frame_id]
            elif ref.frame_id in mark_by_id:
                resolved = mark_by_id[ref.frame_id]

        if resolved is not None:
            target_id = resolved.dom_id
            ts = resolved.ts
            manual = resolved.is_manual if isinstance(resolved, Frame) else True
        elif ts is not None:
            candidates: list[Frame | MarkEvent] = [frame for frame in frames_by_ts if frame.ts == ts]
            if not candidates:
                candidates = [mark for mark in marks_by_ts if mark.ts == ts]
            if not candidates:
                pool: list[tuple[int, int, int, Frame | MarkEvent]] = []
                for frame in frames_by_ts:
                    pool.append((abs(frame.ts - ts), 0, frame.ts, frame))
                for mark in marks_by_ts:
                    pool.append((abs(mark.ts - ts), 1, mark.ts, mark))
                if pool:
                    best = min(pool, key=lambda row: (row[0], row[1], row[2]))
                    if best[0] <= 1200:
                        candidates = [best[3]]
            if candidates:
                resolved = candidates[0]
                target_id = resolved.dom_id
                ts = resolved.ts
                manual = resolved.is_manual if isinstance(resolved, Frame) else True
            else:
                segment = next((seg for seg in segments if seg.start_ms <= ts < seg.end_ms), None)
                if segment is not None:
                    target_id = segment.dom_id
                    ts = segment.start_ms

        if not label:
            if isinstance(resolved, Frame):
                label = resolved.reasons[0] if resolved.reasons else ("手动标记" if resolved.is_manual else "关键帧")
            elif isinstance(resolved, MarkEvent):
                label = resolved.label or "手动标记"
            else:
                label = "关键帧"
        if isinstance(resolved, Frame) and resolved.is_manual and not manual:
            manual = True
        add(target_id, ts, label, manual, "summary")

    # 手动截图与手动标记始终进入关键帧索引。
    manual_items: list[Frame | MarkEvent] = [frame for frame in frames if frame.is_manual] + list(marks)
    manual_items.sort(key=lambda item: (item.ts, 0 if isinstance(item, Frame) else 1, item.index))
    for item in manual_items:
        if item.dom_id in seen:
            continue
        if isinstance(item, Frame):
            label = item.reasons[0] if item.reasons else "手动标记"
            add(item.dom_id, item.ts, label, True, "manual")
        else:
            add(item.dom_id, item.ts, item.label or "手动标记", True, "manual")

    return result


# ---------------------------------------------------------------------------
# 顶层入口
# ---------------------------------------------------------------------------


def load_report_document(store: SessionStore, session_id: str) -> ReportDocument:
    """读取一个会话目录并组装报告文档模型；meta.json 缺失时抛出 SessionStore 异常。"""
    meta = store.read_meta(session_id)
    directory = store.session_dir(session_id)

    segments, precision = _load_transcript(store, directory)
    frames, marks = _load_frames(store, directory, session_id)
    summary = _load_summary(store, directory)
    entries = _assemble_timeline(segments, frames, marks)
    keyframes = _build_keyframes(summary, segments, frames, marks)

    computed_end = max(
        [0]
        + [segment.end_ms for segment in segments]
        + [frame.ts for frame in frames]
        + [mark.ts for mark in marks]
    )
    duration_ms = max(_to_int(meta.get("duration_ms"), 0), computed_end)

    created_at = _as_text(meta.get("created_at"))
    if not created_at:
        t0 = _to_optional_int(meta.get("t0_epoch_ms"))
        if t0 is not None:
            created_at = iso_from_epoch_ms(t0)

    title = _as_text(meta.get("title")) or DEFAULT_TITLE
    status = _as_text(meta.get("status")) or "unknown"
    error = _as_text(meta.get("error"))
    manual_count = sum(1 for frame in frames if frame.is_manual) + len(marks)

    return ReportDocument(
        session_id=_as_text(meta.get("id")) or session_id,
        title=title,
        status=status,
        created_at=created_at,
        duration_ms=duration_ms,
        error=error,
        transcript_precision=precision,
        meta=dict(meta),
        segments=segments,
        frames=frames,
        marks=marks,
        entries=entries,
        summary=summary,
        keyframes=keyframes,
        manual_count=manual_count,
        generated_at=iso_now(),
    )
