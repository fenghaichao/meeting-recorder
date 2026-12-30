"""Markdown 报告渲染（report.md）。"""

from __future__ import annotations

import re

from .layout import layout_text_lines
from .model import (
    EMPTY_SUMMARY_NOTE,
    Frame,
    KeyframeEntry,
    MarkEvent,
    ReportDocument,
    Summary,
    format_created_at,
    format_duration,
    frame_type_label,
    precision_label,
    source_label,
    speaker_label,
    status_info,
)


def _md_inline(text: str) -> str:
    """行内 Markdown 转义：避免用户文本变成 HTML 或 Markdown 语法。"""
    value = str(text).replace("\r\n", "\n").replace("\r", "\n")
    value = (
        value.replace("\\", "\\\\")
        .replace("`", "\\`")
        .replace("*", "\\*")
        .replace("_", "\\_")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
    return value


def _md_block(text: str) -> str:
    """多行段落：转义并保护行首的 Markdown 块级标记，保留换行。"""
    escaped = _md_inline(text)
    lines: list[str] = []
    for line in escaped.split("\n"):
        line = re.sub(
            r"^(\s*)([#>+\-]|\d+\.)(\s)",
            lambda match: match.group(1) + "\\" + match.group(2) + match.group(3),
            line,
        )
        lines.append(line)
    return "  \n".join(lines)


def _md_heading(text: str) -> str:
    return _md_inline(text).replace("\n", " ").strip()


def _md_cell(text: str) -> str:
    return _md_inline(text).replace("|", "\\|").replace("\n", "<br>").strip()


def _keyframes_md(keyframes: list[KeyframeEntry]) -> list[str]:
    if not keyframes:
        return ["_暂无关键帧。_"]
    lines: list[str] = []
    for keyframe in keyframes:
        time_part = f"`{keyframe.time_label}` " if keyframe.time_label else ""
        manual = "（手动标记）" if keyframe.is_manual else ""
        label = _md_inline(keyframe.label).replace("\n", " ").strip()
        lines.append(f"- {time_part}{label}{manual}".rstrip())
    return lines


def _summary_md(summary: Summary, keyframes: list[KeyframeEntry]) -> list[str]:
    lines: list[str] = []
    if summary.raw_markdown:
        lines.append(summary.raw_markdown.strip())
        lines.append("")
    elif not summary.structured:
        lines.append(f"> {EMPTY_SUMMARY_NOTE}")
        lines.append("")
    else:
        if summary.overview:
            lines += ["### 概述", "", _md_block(summary.overview), ""]
        if summary.conclusion:
            lines += ["### 结论", "", _md_block(summary.conclusion), ""]
        if summary.topics:
            lines += ["### 议题", ""]
            for index, topic in enumerate(summary.topics, start=1):
                if topic.title:
                    lines += [f"#### {index}. {_md_heading(topic.title)}", ""]
                else:
                    lines += [f"#### {index}.", ""]
                if topic.summary:
                    lines += [_md_block(topic.summary), ""]
        if summary.decisions:
            lines += ["### 决议", ""]
            for decision in summary.decisions:
                text = _md_block(decision).replace("\n", "\n  ")
                lines.append(f"- {text}")
            lines.append("")
        if summary.todos:
            lines += [
                "### 待办",
                "",
                "| 待办事项 | 负责人 | 截止时间 |",
                "| --- | --- | --- |",
            ]
            for todo in summary.todos:
                lines.append(
                    f"| {_md_cell(todo.task or '—')} | {_md_cell(todo.owner or '—')} | {_md_cell(todo.due or '—')} |"
                )
            lines.append("")
        if summary.risks:
            lines += ["### 风险", ""]
            for risk in summary.risks:
                text = _md_block(risk).replace("\n", "\n  ")
                lines.append(f"- {text}")
            lines.append("")
        if summary.open_questions:
            lines += ["### 未决问题", ""]
            for index, question in enumerate(summary.open_questions, start=1):
                text = _md_block(question).replace("\n", "\n   ")
                lines.append(f"{index}. {text}")
            lines.append("")

    lines += ["### 关键帧索引", ""]
    lines += _keyframes_md(keyframes)
    lines.append("")
    return lines


def _frame_md(frame: Frame, *, heading: bool = False) -> list[str]:
    bits = [format_duration(frame.ts), source_label(frame.source)]
    if frame.frame_type:
        bits.append(frame_type_label(frame.frame_type))
    title = " · ".join(bit for bit in bits if bit)
    lines: list[str] = []
    if heading:
        lines += [f"### 画面 · {_md_heading(title)}", ""]
    else:
        lines += [f"**画面 · {_md_heading(title)}**", ""]
    if frame.is_manual:
        lines += ["**手动标记**", ""]
    if frame.reasons:
        reasons = "；".join(_md_inline(reason).replace("\n", " ") for reason in frame.reasons)
        lines += [f"触发原因：{reasons}", ""]
    if frame.exists and frame.web_path:
        lines += [f"![画面 {format_duration(frame.ts)}]({frame.web_path})", ""]
    else:
        lines += ["_（截图不可用）_", ""]
    if frame.ocr_text:
        lines += ["**OCR**", "", _md_block(frame.ocr_text), ""]
    if frame.ocr_items and frame.ocr_size:
        layout_lines = layout_text_lines(frame.ocr_items)
        if layout_lines:
            layout_text = "\n".join(layout_lines)
            runs = [len(run) for run in re.findall(r"`+", layout_text)]
            fence = "`" * max([3] + [run + 1 for run in runs])
            lines += ["**文字版式**", "", fence, layout_text, fence, ""]
    if frame.vlm_description:
        lines += ["**画面描述**", "", _md_block(frame.vlm_description), ""]
    return lines


def _mark_md(mark: MarkEvent, *, heading: bool = False) -> list[str]:
    title = f"手动标记 · {format_duration(mark.ts)}"
    lines = [f"### {title}" if heading else f"**{title}**", ""]
    lines += [_md_block(mark.label), ""]
    return lines


def _timeline_md(document: ReportDocument) -> list[str]:
    lines: list[str] = ["## 时间轴", ""]
    if not document.entries:
        lines += ["_暂无逐字稿与截图。_", ""]
        return lines
    for entry in document.entries:
        if entry.kind == "segment" and entry.segment is not None:
            segment = entry.segment
            lines += [
                f"### [{format_duration(segment.start_ms)} – {format_duration(segment.end_ms)}] {speaker_label(segment.speaker)}",
                "",
            ]
            if segment.text:
                lines += [_md_block(segment.text), ""]
            elif not segment.items:
                lines += ["_（此段没有转写文本）_", ""]
            for item in segment.items:
                if isinstance(item, Frame):
                    lines += _frame_md(item)
                else:
                    lines += _mark_md(item)
        elif entry.kind == "frame" and entry.frame is not None:
            lines += _frame_md(entry.frame, heading=True)
        elif entry.kind == "mark" and entry.mark is not None:
            lines += _mark_md(entry.mark, heading=True)
    return lines


def render_markdown(document: ReportDocument) -> str:
    status_label, _ = status_info(document.status)
    lines: list[str] = [f"# {_md_heading(document.title)}", ""]
    meta_bits: list[str] = []
    if document.created_at:
        meta_bits.append(f"会议时间：{format_created_at(document.created_at)}")
    meta_bits.append(f"时长：{format_duration(document.duration_ms)}")
    meta_bits.append(f"状态：{status_label}")
    lines += ["> " + " ｜ ".join(meta_bits), ""]
    lines.append(f"- 会话 ID：`{_md_inline(document.session_id)}`")
    precision = precision_label(document.transcript_precision)
    lines.append(f"- 逐字稿：{len(document.segments)} 段" + (f"（{precision}）" if precision else ""))
    lines.append(f"- 画面：{len(document.frames)} 张")
    lines.append(f"- 手动标记：{document.manual_count} 处")
    lines.append("")
    if document.error:
        lines += [f"> **处理提示**：{_md_block(document.error)}", ""]

    lines += ["## 智能纪要", ""]
    lines += _summary_md(document.summary, document.keyframes)
    lines += _timeline_md(document)
    lines += ["---", "", "_本报告由本地会议记录器离线生成。_", ""]
    return "\n".join(lines)
