"""离线 HTML 报告渲染：report.html（相对图片）与 export.html（内嵌 base64）。"""

from __future__ import annotations

import base64
import json
import re
from typing import Any

from .model import (
    EMPTY_SUMMARY_NOTE,
    IMAGE_MIME,
    Frame,
    KeyframeEntry,
    MarkEvent,
    ReportDocument,
    Segment,
    TodoItem,
    esc,
    format_created_at,
    format_duration,
    frame_type_label,
    precision_label,
    source_label,
    speaker_class,
    speaker_label,
    status_info,
)

# ---------------------------------------------------------------------------
# 安全 JSON 与轻量 Markdown 渲染
# ---------------------------------------------------------------------------


def _safe_json(value: Any) -> str:
    """嵌入 <script type="application/json"> 的安全 JSON（转义 < > & 与行分隔符）。"""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return (
        text.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_CODE_RE = re.compile(r"`([^`]+)`")


def _md_inline(text: str) -> str:
    rendered = esc(text)
    rendered = _BOLD_RE.sub(r"<strong>\1</strong>", rendered)
    rendered = _CODE_RE.sub(r"<code>\1</code>", rendered)
    return rendered


def render_markdown_fragment(markdown: str) -> str:
    """把 summary.md 渲染为安全的 HTML 片段（只支持标题/列表/粗体/行内代码/代码块）。"""
    lines = markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    paragraph: list[str] = []
    list_type = ""
    list_items: list[str] = []
    code_lines: list[str] = []
    in_code = False

    def flush_paragraph() -> None:
        nonlocal paragraph
        if paragraph:
            out.append('<p class="searchable">' + "<br>".join(_md_inline(line) for line in paragraph) + "</p>")
            paragraph = []

    def flush_list() -> None:
        nonlocal list_type, list_items
        if list_items:
            tag = "ol" if list_type == "ol" else "ul"
            out.append(
                f'<{tag} class="clean-list">'
                + "".join(f'<li class="searchable">{item}</li>' for item in list_items)
                + f"</{tag}>"
            )
            list_type = ""
            list_items = []

    def flush_code() -> None:
        nonlocal code_lines
        out.append('<pre class="code-block searchable"><code>' + esc("\n".join(code_lines)) + "</code></pre>")
        code_lines = []

    for raw_line in lines:
        stripped = raw_line.strip()
        if stripped.startswith("```"):
            if in_code:
                in_code = False
                flush_code()
            else:
                flush_paragraph()
                flush_list()
                in_code = True
                code_lines = []
            continue
        if in_code:
            code_lines.append(raw_line)
            continue
        if not stripped:
            flush_paragraph()
            flush_list()
            continue
        heading = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if heading:
            flush_paragraph()
            flush_list()
            level = min(6, len(heading.group(1)) + 2)
            out.append(f'<h{level} class="searchable">{_md_inline(heading.group(2))}</h{level}>')
            continue
        bullet = re.match(r"^[-*+]\s+(.*)$", stripped)
        numbered = re.match(r"^\d+[.)]\s+(.*)$", stripped)
        if bullet or numbered:
            flush_paragraph()
            current_type = "ol" if numbered else "ul"
            if list_type and list_type != current_type:
                flush_list()
            list_type = current_type
            content = bullet.group(1) if bullet else numbered.group(1)
            list_items.append(_md_inline(content))
            continue
        if list_items:
            list_items[-1] = list_items[-1] + "<br>" + _md_inline(stripped)
            continue
        paragraph.append(stripped)
    flush_paragraph()
    flush_list()
    if in_code or code_lines:
        flush_code()
    return "\n".join(out)


# ---------------------------------------------------------------------------
# HTML 片段
# ---------------------------------------------------------------------------


def _image_src(frame: Frame, inline_images: bool) -> str:
    if not frame.exists or frame.disk_path is None:
        return ""
    if not inline_images:
        return frame.web_path
    mime = IMAGE_MIME.get(frame.disk_path.suffix.lower(), "image/jpeg")
    try:
        data = frame.disk_path.read_bytes()
    except OSError:
        return ""
    if not data:
        return ""
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def _frame_caption_text(frame: Frame) -> str:
    bits = [format_duration(frame.ts), source_label(frame.source)]
    if frame.frame_type:
        bits.append(frame_type_label(frame.frame_type))
    bits.extend(frame.reasons)
    return " · ".join(bit for bit in bits if bit)


def _fmt_dim(value: float) -> str:
    return f"{float(value):.3f}".rstrip("0").rstrip(".")


def _render_ocr_layout(frame: Frame) -> str:
    """按原图坐标渲染文字画布；无有效 items/size 时返回空字符串。"""
    size = frame.ocr_size
    if not frame.ocr_items or size is None or size[0] <= 0 or size[1] <= 0:
        return ""
    width, height = float(size[0]), float(size[1])
    blocks: list[str] = []
    for block in frame.ocr_items:
        left = block.x / width * 100.0
        top = block.y / height * 100.0
        width_pct = block.w / width * 100.0
        height_pct = block.h / height * 100.0
        # 文字块高度按画布宽度换算为 cqw，随容器宽度等比缩放。
        font_cqw = 0.78 * (block.h / width) * 100.0
        text = block.text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ").strip()
        blocks.append(
            '<span class="ocr-block searchable" '
            f'style="left:{left:.3f}%;top:{top:.3f}%;width:{width_pct:.3f}%;height:{height_pct:.3f}%;'
            f'font-size:10px;font-size:max(8px,{font_cqw:.3f}cqw)" '
            f'title="{esc(block.text)}">{esc(text)}</span>'
        )
    body = "\n".join(f"    {line}" for line in blocks)
    return (
        '<details class="ocr-layout">\n'
        '  <summary class="ocr-layout-head"><span>按原图布局</span>'
        f'<span class="ocr-layout-meta">{len(frame.ocr_items)} 个文字块</span></summary>\n'
        '  <div class="ocr-layout-canvas" role="group" aria-label="按原图布局的 OCR 文字" '
        f'style="aspect-ratio:{_fmt_dim(width)} / {_fmt_dim(height)};">\n'
        f"{body}\n"
        "  </div>\n"
        "</details>"
    )


def _render_frame_card(frame: Frame, inline_images: bool) -> str:
    caption = _frame_caption_text(frame)
    src = _image_src(frame, inline_images)
    if src:
        media = (
            f'<button type="button" class="frame-open" data-lightbox data-caption="{esc(caption)}" '
            f'aria-label="放大查看 {esc(caption)}">'
            f'<img class="frame-img" src="{esc(src)}" alt="{esc(caption)}" loading="lazy" decoding="async">'
            "</button>"
        )
    else:
        media = (
            '<div class="frame-missing" role="img" aria-label="截图不可用">'
            '<span class="missing-title">截图不可用</span>'
            '<span class="missing-hint">文件缺失或格式不受支持</span>'
            "</div>"
        )

    badges: list[str] = []
    if frame.is_manual:
        badges.append('<span class="badge badge-manual">手动标记</span>')
    if frame.frame_type:
        badges.append(f'<span class="badge badge-type">{esc(frame_type_label(frame.frame_type))}</span>')
    badges.append(f'<span class="badge badge-source">{esc(source_label(frame.source))}</span>')

    reasons_html = ""
    if frame.reasons:
        reason_badges = "".join(f'<span class="badge badge-reason">{esc(reason)}</span>' for reason in frame.reasons)
        reasons_html = f'<div class="frame-reasons searchable" aria-label="触发原因">{reason_badges}</div>'

    ocr_html = ""
    if frame.ocr_text:
        ocr_html = (
            '<details class="frame-text ocr">'
            '<summary class="frame-label">OCR</summary>'
            f'<p class="ocr-text searchable">{esc(frame.ocr_text)}</p>'
            "</details>"
        )
    vlm_html = ""
    if frame.vlm_description:
        vlm_html = (
            '<div class="frame-text vlm">'
            '<span class="frame-label">画面描述</span>'
            f'<p class="vlm-text searchable">{esc(frame.vlm_description)}</p>'
            "</div>"
        )

    classes = "frame-card is-manual" if frame.is_manual else "frame-card"
    layout_html = _render_ocr_layout(frame)
    layout_line = f"  {layout_html}\n" if layout_html else ""
    return (
        f'<figure class="{classes}" id="{frame.dom_id}" data-ts="{frame.ts}" data-frame-id="{esc(frame.id)}">\n'
        f"  {media}\n"
        f"{layout_line}"
        f'  <figcaption class="frame-caption"><span class="frame-time">{esc(format_duration(frame.ts))}</span>'
        f'{"".join(badges)}</figcaption>\n'
        f"  {reasons_html}\n"
        f"  {ocr_html}\n"
        f"  {vlm_html}\n"
        "</figure>"
    )


def _render_mark_card(mark: MarkEvent) -> str:
    return (
        f'<div class="mark-card is-manual" id="{mark.dom_id}" data-ts="{mark.ts}">\n'
        f'  <span class="mark-time">{esc(format_duration(mark.ts))}</span>\n'
        '  <span class="badge badge-manual">手动标记</span>\n'
        f'  <span class="mark-label searchable">{esc(mark.label)}</span>\n'
        "</div>"
    )


def _render_body_item(item: Frame | MarkEvent, inline_images: bool) -> str:
    if isinstance(item, Frame):
        return _render_frame_card(item, inline_images)
    return _render_mark_card(item)


def _render_segment_entry(segment: Segment, inline_images: bool) -> str:
    frame_count = sum(1 for item in segment.items if isinstance(item, Frame))
    mark_count = sum(1 for item in segment.items if isinstance(item, MarkEvent))
    meta_bits: list[str] = []
    if frame_count:
        meta_bits.append(f"{frame_count} 张画面")
    if mark_count:
        meta_bits.append(f"{mark_count} 处标记")
    meta_html = f'<span class="seg-meta">{" · ".join(meta_bits)}</span>' if meta_bits else ""
    body_items = "\n".join(_render_body_item(item, inline_images) for item in segment.items)
    if segment.text:
        text_html = f'<p class="seg-text searchable">{esc(segment.text)}</p>'
    elif body_items:
        text_html = ""
    else:
        text_html = '<p class="seg-text seg-empty">（此段没有转写文本）</p>'

    return (
        f'<article class="tl-entry tl-segment" id="{segment.dom_id}" data-ts="{segment.start_ms}" data-search-unit>\n'
        '  <span class="rail-dot" aria-hidden="true"></span>\n'
        '  <div class="seg-card">\n'
        '    <details class="segment" open>\n'
        '      <summary class="seg-head">\n'
        f'        <span class="seg-time">{esc(format_duration(segment.start_ms))} – {esc(format_duration(segment.end_ms))}</span>\n'
        f'        <span class="speaker {speaker_class(segment.speaker)}">{esc(speaker_label(segment.speaker))}</span>\n'
        f"        {meta_html}\n"
        '        <span class="chevron" aria-hidden="true"></span>\n'
        "      </summary>\n"
        '      <div class="seg-body">\n'
        f"        {text_html}\n"
        f"{body_items}\n"
        "      </div>\n"
        "    </details>\n"
        "  </div>\n"
        "</article>"
    )


def _render_standalone_frame(frame: Frame, inline_images: bool) -> str:
    manual_cls = " is-manual" if frame.is_manual else ""
    return (
        f'<article class="tl-entry tl-standalone{manual_cls}" id="tl-gap-frame-{frame.index}" '
        f'data-ts="{frame.ts}" data-search-unit>\n'
        f'  <span class="rail-dot{manual_cls}" aria-hidden="true"></span>\n'
        f'  <div class="gap-card">\n{_render_frame_card(frame, inline_images)}\n  </div>\n'
        "</article>"
    )


def _render_standalone_mark(mark: MarkEvent) -> str:
    return (
        f'<article class="tl-entry tl-standalone is-manual" id="tl-gap-mark-{mark.index}" '
        f'data-ts="{mark.ts}" data-search-unit>\n'
        '  <span class="rail-dot is-manual" aria-hidden="true"></span>\n'
        '  <div class="gap-card">\n'
        f"{_render_mark_card(mark)}\n"
        "  </div>\n"
        "</article>"
    )


def _render_timeline(document: ReportDocument, inline_images: bool) -> str:
    parts: list[str] = [
        '<main class="timeline-col" id="timeline">',
        '<div class="col-head"><span class="kicker">Timeline</span><h2>会议时间轴</h2></div>',
    ]
    if not document.entries:
        parts.append(
            '<div class="empty-state"><strong>暂无时间轴内容</strong>'
            "这场会议还没有逐字稿、截图或手动标记。完成 AI 管线后，内容会按时间顺序出现在这里。</div>"
        )
    else:
        parts.append('<div class="timeline">')
        for entry in document.entries:
            if entry.kind == "segment" and entry.segment is not None:
                parts.append(_render_segment_entry(entry.segment, inline_images))
            elif entry.kind == "frame" and entry.frame is not None:
                parts.append(_render_standalone_frame(entry.frame, inline_images))
            elif entry.kind == "mark" and entry.mark is not None:
                parts.append(_render_standalone_mark(entry.mark))
        parts.append("</div>")
    parts.append("</main>")
    return "\n".join(parts)


def _render_keyframe_item(keyframe: KeyframeEntry) -> str:
    inner = (
        f'<span class="kf-num">{keyframe.index:02d}</span>'
        f'<span class="kf-time">{esc(keyframe.time_label)}</span>'
        f'<span class="kf-reason searchable">{esc(keyframe.label)}</span>'
    )
    if keyframe.is_manual:
        inner += '<span class="kf-badge">手动</span>'
    if keyframe.target_id:
        target = esc(keyframe.target_id)
        return (
            f'<li class="kf-item"><a class="kf-link" href="#{target}" data-target="{target}">'
            f"{inner}</a></li>"
        )
    if keyframe.ts is not None:
        return (
            f'<li class="kf-item"><button type="button" class="kf-link" data-jump-ts="{keyframe.ts}">'
            f"{inner}</button></li>"
        )
    return f'<li class="kf-item"><span class="kf-link is-static">{inner}</span></li>'


def _render_keyframes(keyframes: list[KeyframeEntry]) -> str:
    if not keyframes:
        return '<p class="empty-note">暂无关键帧。手动标记与纪要提到的关键画面会自动汇总在这里。</p>'
    return '<ol class="kf-list">' + "".join(_render_keyframe_item(item) for item in keyframes) + "</ol>"


def _section(number: int, title: str, inner: str, extra_class: str = "") -> str:
    classes = "minute-block" + (f" {extra_class}" if extra_class else "")
    return (
        f'<section class="{classes}" data-search-unit>'
        f'<div class="sec-head"><span class="sec-num">{number:02d}</span>'
        f'<h3 class="sec-title">{esc(title)}</h3></div>'
        f"{inner}</section>"
    )


def _render_todos(todos: list[TodoItem]) -> str:
    rows: list[str] = []
    for todo in todos:
        rows.append(
            "<tr>"
            f'<td class="todo-task searchable">{esc(todo.task or "—")}</td>'
            f'<td class="todo-owner searchable">{esc(todo.owner or "—")}</td>'
            f'<td class="todo-due searchable">{esc(todo.due or "—")}</td>'
            "</tr>"
        )
    return (
        '<table class="todo-table"><colgroup><col class="col-task"><col class="col-owner"><col class="col-due"></colgroup>'
        "<thead><tr><th>待办事项</th><th>负责人</th><th>截止时间</th></tr></thead>"
        f'<tbody>{"".join(rows)}</tbody></table>'
    )


def _render_minutes(document: ReportDocument) -> str:
    summary = document.summary
    parts: list[str] = [
        '<aside class="minutes" aria-label="智能纪要">',
        '<div class="col-head"><span class="kicker">Minutes</span><h2>智能纪要</h2></div>',
    ]
    number = 0
    if summary.raw_markdown:
        parts.append(
            '<section class="minute-block markdown-body" data-search-unit>'
            f"{render_markdown_fragment(summary.raw_markdown)}"
            "</section>"
        )
    elif not summary.structured:
        parts.append(
            '<div class="empty-state"><strong>暂无纪要</strong>'
            f"{esc(EMPTY_SUMMARY_NOTE)}</div>"
        )
    else:
        if summary.overview:
            number += 1
            parts.append(_section(number, "概述", f'<p class="prose searchable">{esc(summary.overview)}</p>'))
        if summary.conclusion:
            number += 1
            parts.append(
                _section(number, "结论", f'<p class="prose searchable">{esc(summary.conclusion)}</p>', "conclusion")
            )
        if summary.topics:
            number += 1
            items: list[str] = []
            for topic in summary.topics:
                inner = ""
                if topic.title:
                    inner += f'<h4 class="searchable">{esc(topic.title)}</h4>'
                if topic.summary:
                    inner += f'<p class="searchable">{esc(topic.summary)}</p>'
                items.append(f'<li class="topic">{inner}</li>')
            parts.append(_section(number, "议题", '<ol class="topic-list">' + "".join(items) + "</ol>"))
        if summary.decisions:
            number += 1
            items = "".join(f'<li class="searchable">{esc(item)}</li>' for item in summary.decisions)
            parts.append(_section(number, "决议", f'<ul class="clean-list">{items}</ul>'))
        if summary.todos:
            number += 1
            parts.append(_section(number, "待办", _render_todos(summary.todos)))
        if summary.risks:
            number += 1
            items = "".join(f'<li class="searchable">{esc(item)}</li>' for item in summary.risks)
            parts.append(_section(number, "风险", f'<ul class="clean-list risk-list">{items}</ul>', "risks"))
        if summary.open_questions:
            number += 1
            items = "".join(f'<li class="searchable">{esc(item)}</li>' for item in summary.open_questions)
            parts.append(_section(number, "未决问题", f'<ol class="clean-list">{items}</ol>'))

    number += 1
    parts.append(_section(number, "关键帧索引", _render_keyframes(document.keyframes), "keyframes"))
    parts.append("</aside>")
    return "\n".join(parts)


def _chip(label: str, value: str) -> str:
    return (
        f'<span class="meta-chip"><span class="meta-label">{esc(label)}</span>'
        f'<span class="meta-value">{esc(value)}</span></span>'
    )


def _render_masthead(document: ReportDocument) -> str:
    status_label, status_slug = status_info(document.status)
    parts: list[str] = [
        '<header class="masthead">',
        '<div class="masthead-top">'
        '<span class="kicker">Meeting Notes · 会议记录</span>'
        f'<span class="generated">生成于 {esc(format_created_at(document.generated_at))}</span>'
        "</div>",
        f'<h1 class="report-title">{esc(document.title)}</h1>',
        '<div class="meta-row">',
    ]
    if document.created_at:
        parts.append(
            '<span class="meta-chip"><span class="meta-label">会议时间</span>'
            f'<time datetime="{esc(document.created_at)}">{esc(format_created_at(document.created_at))}</time></span>'
        )
    parts.append(_chip("时长", format_duration(document.duration_ms)))
    parts.append(
        f'<span class="meta-chip status-chip status-{status_slug}"><span class="meta-label">状态</span>'
        f'<span class="meta-value">{esc(status_label)}</span></span>'
    )
    transcript_value = f"{len(document.segments)} 段"
    precision = precision_label(document.transcript_precision)
    if precision:
        transcript_value += f" · {precision}"
    parts.append(_chip("逐字稿", transcript_value))
    parts.append(_chip("画面", f"{len(document.frames)} 张"))
    parts.append(_chip("手动标记", f"{document.manual_count} 处"))
    parts.append("</div>")
    if document.error:
        parts.append(
            f'<div class="error-banner" role="note"><strong>处理提示</strong><span>{esc(document.error)}</span></div>'
        )
    parts.append("</header>")
    return "\n".join(parts)


def _render_toolbar() -> str:
    return "\n".join(
        [
            '<nav class="toolbar no-print" aria-label="报告工具">',
            '<div class="search-wrap" role="search">',
            '<div class="search-field">',
            '<span class="search-icon" aria-hidden="true"></span>',
            '<label class="sr-only" for="search-input">全文搜索</label>',
            '<input id="search-input" type="search" placeholder="搜索逐字稿、OCR、画面描述与纪要…" autocomplete="off" spellcheck="false">',
            "</div>",
            '<button type="button" id="search-clear" class="search-clear" aria-label="清空搜索" hidden>清除</button>',
            '<span id="search-count" class="search-count" aria-live="polite">全文检索</span>',
            "</div>",
            '<div class="toolbar-actions">',
            '<button type="button" id="expand-all" class="btn btn-quiet">展开全部</button>',
            '<button type="button" id="collapse-all" class="btn btn-quiet">折叠全部</button>',
            '<span class="toolbar-divider" aria-hidden="true"></span>',
            '<a class="btn" href="report.md" download>Markdown</a>',
            '<a class="btn" href="report.docx" download>Word</a>',
            '<a class="btn" href="report.pdf" download>PDF</a>',
            '<a class="btn btn-primary" href="export.html">单文件 HTML</a>',
            "</div>",
            "</nav>",
        ]
    )


def _render_lightbox() -> str:
    return (
        '<dialog id="lightbox" class="lightbox" aria-label="截图预览">\n'
        '  <div class="lightbox-inner">\n'
        '    <button type="button" id="lightbox-close" class="lightbox-close" aria-label="关闭预览">× <span>关闭</span></button>\n'
        '    <img id="lightbox-img" class="lightbox-img" alt="放大的会议截图">\n'
        '    <p id="lightbox-caption" class="lightbox-caption"></p>\n'
        "  </div>\n"
        "</dialog>"
    )


def _report_data(document: ReportDocument) -> dict[str, Any]:
    timeline: list[dict[str, Any]] = []
    for entry in document.entries:
        item_id = ""
        if entry.kind == "segment" and entry.segment is not None:
            item_id = entry.segment.dom_id
        elif entry.kind == "frame" and entry.frame is not None:
            item_id = entry.frame.dom_id
        elif entry.kind == "mark" and entry.mark is not None:
            item_id = entry.mark.dom_id
        timeline.append({"kind": entry.kind, "ts": entry.ts, "id": item_id})
    return {
        "version": 1,
        "session_id": document.session_id,
        "title": document.title,
        "generated_at": document.generated_at,
        "counts": {
            "segments": len(document.segments),
            "frames": len(document.frames),
            "marks": len(document.marks),
            "manual": document.manual_count,
            "keyframes": len(document.keyframes),
        },
        "search_scope": ["transcript", "ocr", "vlm", "summary"],
        "timeline": timeline,
        "keyframes": [
            {
                "target": keyframe.target_id,
                "ts": keyframe.ts,
                "label": keyframe.label,
                "manual": keyframe.is_manual,
            }
            for keyframe in document.keyframes
        ],
    }


def render_report_html(document: ReportDocument, *, inline_images: bool = False) -> str:
    """生成完整离线 HTML；inline_images=True 时输出单文件导出 HTML。"""
    title = esc(document.title)
    has_layout = any(frame.ocr_items and frame.ocr_size for frame in document.frames)
    style = CSS + LAYOUT_CSS if has_layout else CSS
    body: list[str] = [
        _render_masthead(document),
        _render_toolbar(),
        '<div id="search-empty" class="search-empty" role="status" hidden>'
        "没有找到匹配内容，试试更短的关键词或清空搜索。</div>",
        '<div class="layout">',
        _render_timeline(document, inline_images),
        _render_minutes(document),
        "</div>",
        '<footer class="colophon">本报告由本地会议记录器离线生成 · 不加载任何外部资源</footer>',
        _render_lightbox(),
    ]
    return "\n".join(
        [
            "<!DOCTYPE html>",
            '<html lang="zh-CN">',
            "<head>",
            '<meta charset="utf-8">',
            '<meta name="viewport" content="width=device-width, initial-scale=1">',
            f"<title>{title} · 会议报告</title>",
            "<style>",
            style,
            "</style>",
            "</head>",
            "<body>",
            '<a class="skip-link" href="#timeline">跳到时间轴</a>',
            '<div class="container">',
            *body,
            "</div>",
            f'<script type="application/json" id="report-data">{_safe_json(_report_data(document))}</script>',
            "<script>",
            JS,
            "</script>",
            "</body>",
            "</html>",
            "",
        ]
    )


# ---------------------------------------------------------------------------
# 样式：暖纸色编辑排版，无任何外部字体或图片引用
# ---------------------------------------------------------------------------

CSS = r"""
:root {
  --paper: #f3eee4;
  --paper-deep: #e9e1d2;
  --card: #fffdf8;
  --card-soft: #faf6ee;
  --ink: #1d2421;
  --ink-soft: #3c433e;
  --muted: #6c6a60;
  --line: #d9d0c0;
  --line-soft: #e8e0d2;
  --accent: #b3402e;
  --accent-deep: #8c2e20;
  --teal: #2f5d57;
  --gold: #b8863b;
  --serif: "Songti SC", "STSong", "SimSun", "Noto Serif CJK SC", Georgia, "Times New Roman", serif;
  --sans: "Segoe UI", "Microsoft YaHei", "PingFang SC", "Hiragino Sans GB", "Noto Sans CJK SC", Arial, sans-serif;
  --mono: "Cascadia Mono", "Consolas", "SFMono-Regular", Menlo, "Microsoft YaHei", monospace;
}
* { box-sizing: border-box; }
html { scroll-behavior: smooth; -webkit-text-size-adjust: 100%; }
body {
  margin: 0;
  color: var(--ink);
  font-family: var(--sans);
  font-size: 15px;
  line-height: 1.65;
  background-color: var(--paper);
  background-image:
    radial-gradient(circle at 10% 4%, rgba(255, 253, 248, .9), rgba(255, 253, 248, 0) 38%),
    radial-gradient(circle at 92% 0%, rgba(184, 134, 59, .10), rgba(184, 134, 59, 0) 34%),
    linear-gradient(180deg, rgba(255, 255, 255, .22), rgba(255, 255, 255, 0) 260px);
  background-attachment: fixed;
  overflow-wrap: break-word;
}
::selection { background: #f2d38f; color: #1f1a10; }
a { color: var(--accent-deep); }
button { font-family: inherit; }
.sr-only {
  position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px;
  overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0;
}
.skip-link {
  position: fixed; left: 16px; top: -60px; z-index: 100;
  padding: 8px 14px; background: var(--ink); color: var(--card);
  border-radius: 8px; text-decoration: none; font-size: 13px;
}
.skip-link:focus { top: 12px; }
.container {
  width: 100%; max-width: 1360px; margin: 0 auto;
  padding: 30px 30px 56px;
}

/* ---------- 报头 ---------- */
.masthead { padding: 6px 0 24px; border-bottom: 2px solid var(--ink); }
.masthead-top {
  display: flex; align-items: baseline; justify-content: space-between; gap: 16px;
  flex-wrap: wrap; margin-bottom: 14px;
}
.kicker {
  font-size: 10.5px; font-weight: 700; letter-spacing: .22em;
  text-transform: uppercase; color: var(--accent);
}
.generated { font-size: 11.5px; color: var(--muted); letter-spacing: .03em; }
.report-title {
  margin: 0 0 18px;
  font-family: var(--serif);
  font-size: clamp(30px, 4.6vw, 54px);
  line-height: 1.16;
  font-weight: 700;
  letter-spacing: .005em;
  overflow-wrap: anywhere;
  text-wrap: balance;
}
.meta-row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.meta-chip {
  display: inline-flex; align-items: baseline; gap: 7px;
  padding: 5px 12px; border: 1px solid var(--line); border-radius: 999px;
  background: rgba(255, 253, 248, .72);
  font-size: 12px; line-height: 1.45; color: var(--ink-soft);
}
.meta-label {
  font-size: 9.5px; font-weight: 700; letter-spacing: .14em;
  text-transform: uppercase; color: var(--muted); white-space: nowrap;
}
.meta-value, .meta-chip time { font-weight: 600; color: var(--ink); }
.status-chip.status-done .meta-value { color: var(--teal); }
.status-chip.status-failed .meta-value,
.status-chip.status-interrupted .meta-value { color: var(--accent-deep); }
.status-chip.status-processing .meta-value,
.status-chip.status-recording .meta-value { color: #8a5a1c; }
.error-banner {
  display: flex; gap: 10px; align-items: baseline; flex-wrap: wrap;
  margin-top: 14px; padding: 10px 14px;
  border: 1px solid rgba(179, 64, 46, .35); border-left: 4px solid var(--accent);
  border-radius: 10px; background: rgba(179, 64, 46, .06);
  font-size: 13px; color: #6d2a1f;
}
.error-banner strong { font-size: 11px; letter-spacing: .12em; }

/* ---------- 工具栏 ---------- */
.toolbar {
  position: sticky; top: 0; z-index: 30;
  display: flex; align-items: center; gap: 12px 16px; flex-wrap: wrap;
  margin: 0 -30px 28px; padding: 12px 30px;
  background: rgba(243, 238, 228, .92);
  border-bottom: 1px solid var(--line);
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
}
.search-wrap { display: flex; align-items: center; gap: 8px; flex: 1 1 300px; min-width: 0; }
.search-field { position: relative; flex: 1 1 auto; min-width: 0; }
.search-field input {
  width: 100%; height: 38px; padding: 8px 12px 8px 36px;
  font: inherit; font-size: 13.5px; color: var(--ink);
  background: var(--card); border: 1px solid var(--line); border-radius: 10px;
  outline: none; transition: border-color .18s, box-shadow .18s;
  -webkit-appearance: none; appearance: none;
}
.search-field input::placeholder { color: #8b877c; }
.search-field input:focus { border-color: var(--accent); box-shadow: 0 0 0 3px rgba(179, 64, 46, .13); }
.search-icon {
  position: absolute; left: 14px; top: 50%; width: 10px; height: 10px;
  border: 1.7px solid var(--muted); border-radius: 50%;
  transform: translateY(-62%); pointer-events: none;
}
.search-icon::after {
  content: ""; position: absolute; right: -5px; bottom: -4px;
  width: 6px; height: 1.7px; border-radius: 1px;
  background: var(--muted); transform: rotate(45deg);
}
.search-clear {
  flex: none; height: 32px; padding: 0 11px; font-size: 12px;
  color: var(--ink-soft); background: transparent; border: 1px solid var(--line);
  border-radius: 999px; cursor: pointer; transition: border-color .18s, color .18s;
}
.search-clear:hover { border-color: var(--accent); color: var(--accent-deep); }
.search-count { flex: none; font-size: 11.5px; color: var(--muted); white-space: nowrap; letter-spacing: .02em; }
.toolbar-actions { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.toolbar-divider { width: 1px; height: 20px; background: var(--line); margin: 0 4px; }
.btn {
  display: inline-flex; align-items: center; justify-content: center;
  height: 32px; padding: 0 12px;
  font-size: 12px; font-weight: 600; line-height: 1; letter-spacing: .01em;
  color: var(--ink); background: transparent;
  border: 1px solid var(--ink); border-radius: 999px;
  text-decoration: none; cursor: pointer; white-space: nowrap;
  transition: background .18s, color .18s, border-color .18s, transform .18s;
}
.btn:hover { background: var(--ink); color: var(--card); }
.btn:active { transform: translateY(1px); }
.btn:focus-visible, .search-clear:focus-visible, .kf-link:focus-visible, .frame-open:focus-visible, .lightbox-close:focus-visible {
  outline: 2px solid var(--accent); outline-offset: 2px;
}
.btn-quiet { border-color: var(--line); color: var(--ink-soft); }
.btn-quiet:hover { background: var(--paper-deep); color: var(--ink); border-color: #c7bba8; }
.btn-primary { background: var(--ink); color: var(--card); border-color: var(--ink); }
.btn-primary:hover { background: var(--accent-deep); border-color: var(--accent-deep); color: #fff8f1; }
.search-empty {
  margin: -8px 0 24px; padding: 16px 18px;
  border: 1px dashed #c8bcaa; border-radius: 12px;
  background: rgba(255, 253, 248, .65); color: var(--ink-soft); font-size: 13.5px;
}

/* ---------- 双栏布局 ---------- */
.layout {
  display: grid;
  grid-template-columns: minmax(0, 1.62fr) minmax(320px, .98fr);
  gap: clamp(24px, 3.4vw, 48px);
  align-items: start;
}
.col-head { padding-bottom: 10px; margin-bottom: 20px; border-bottom: 2px solid var(--ink); }
.col-head .kicker { display: block; margin-bottom: 5px; }
.col-head h2 { margin: 0; font-family: var(--serif); font-size: 25px; line-height: 1.25; font-weight: 700; letter-spacing: .01em; }

/* ---------- 左栏：时间轴 ---------- */
.timeline { position: relative; padding-left: 30px; }
.timeline::before {
  content: ""; position: absolute; left: 7px; top: 10px; bottom: 14px; width: 2px;
  background: linear-gradient(to bottom, #cbbfa9, #ded5c4 70%, rgba(222, 213, 196, 0));
  border-radius: 2px;
}
.tl-entry { position: relative; margin-bottom: 22px; scroll-margin-top: 92px; }
.rail-dot {
  position: absolute; left: -29px; top: 17px;
  width: 14px; height: 14px; border-radius: 50%;
  background: var(--card); border: 2px solid var(--ink);
  box-shadow: 0 0 0 3px var(--paper);
}
.tl-standalone .rail-dot { top: 16px; border-color: var(--gold); background: #fff8ec; }
.rail-dot.is-manual { border-color: var(--accent); background: var(--accent); box-shadow: 0 0 0 3px var(--paper), 0 0 0 5px rgba(179, 64, 46, .16); }
.seg-card {
  background: var(--card); border: 1px solid var(--line); border-radius: 14px;
  box-shadow: 0 1px 0 rgba(29, 36, 33, .04), 0 10px 28px -24px rgba(29, 36, 33, .35);
  overflow: hidden;
}
.segment > summary {
  list-style: none; cursor: pointer; display: flex; align-items: center; gap: 10px;
  padding: 13px 16px; user-select: none; -webkit-user-select: none;
}
.segment > summary::-webkit-details-marker { display: none; }
.segment > summary::marker { content: ""; }
.segment > summary:hover { background: rgba(233, 225, 210, .32); }
.segment[open] > summary { border-bottom: 1px dashed var(--line); }
.seg-time { font-family: var(--mono); font-size: 12px; font-weight: 600; color: var(--ink); white-space: nowrap; letter-spacing: -.01em; }
.seg-meta { font-size: 11.5px; color: var(--muted); white-space: nowrap; }
.chevron {
  margin-left: auto; flex: none; width: 8px; height: 8px;
  border-right: 1.8px solid var(--muted); border-bottom: 1.8px solid var(--muted);
  transform: rotate(-45deg); transition: transform .2s ease; margin-top: -4px;
}
.segment[open] .chevron { transform: rotate(45deg); margin-top: 3px; }
.speaker {
  display: inline-flex; align-items: center; gap: 5px; flex: none;
  padding: 3px 9px; border-radius: 999px;
  font-size: 11.5px; font-weight: 700; line-height: 1.4; letter-spacing: .02em;
  white-space: nowrap;
}
.speaker::before { content: ""; width: 5px; height: 5px; border-radius: 50%; background: currentColor; opacity: .8; }
.speaker-me { color: #234b46; background: rgba(47, 93, 87, .12); }
.speaker-other { color: #77521d; background: rgba(184, 134, 59, .17); }
.speaker-unknown { color: #5b5a52; background: rgba(108, 106, 96, .12); }
.speaker-diarize-0 { color: #234b46; background: rgba(47, 93, 87, .12); }
.speaker-diarize-1 { color: #77521d; background: rgba(184, 134, 59, .17); }
.speaker-diarize-2 { color: #34486e; background: rgba(74, 102, 160, .14); }
.speaker-diarize-3 { color: #6b3559; background: rgba(148, 78, 124, .14); }
.speaker-diarize-4 { color: #3c5a2c; background: rgba(88, 128, 66, .14); }
.speaker-diarize-5 { color: #7a382c; background: rgba(168, 78, 58, .14); }
.seg-body { padding: 16px 18px 18px; }
.seg-text {
  margin: 0 0 14px; font-size: 15.5px; line-height: 1.86; color: var(--ink);
  white-space: pre-wrap; overflow-wrap: anywhere;
}
.seg-body > :last-child { margin-bottom: 0; }
.seg-empty, .empty-note { color: var(--muted); font-size: 13px; font-style: italic; margin: 0; line-height: 1.7; }

/* ---------- 画面卡片 ---------- */
.frame-card {
  margin: 16px 0 0; padding: 11px;
  background: var(--card-soft); border: 1px solid var(--line-soft); border-radius: 12px;
  scroll-margin-top: 92px;
}
.frame-card.is-manual {
  border-color: rgba(179, 64, 46, .28); border-left: 4px solid var(--accent);
  background: linear-gradient(90deg, rgba(179, 64, 46, .065), var(--card-soft) 42%);
}
.frame-open {
  display: block; width: 100%; padding: 0; border: 0; border-radius: 8px;
  overflow: hidden; background: #e7dfd0; cursor: zoom-in;
}
.frame-img {
  display: block; width: 100%; max-height: 440px; object-fit: contain;
  background: #e9e2d4; transition: transform .4s ease, filter .4s ease;
}
.frame-open:hover .frame-img { transform: scale(1.015); filter: saturate(1.04); }
.frame-missing {
  display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 3px;
  min-height: 118px; padding: 18px; border: 1px dashed #cbbfae; border-radius: 8px;
  color: var(--muted); background: repeating-linear-gradient(135deg, rgba(29, 36, 33, .025) 0 8px, rgba(29, 36, 33, 0) 8px 16px);
}
.missing-title { font-size: 13px; font-weight: 600; color: var(--ink-soft); }
.missing-hint { font-size: 11.5px; }
.frame-caption { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-top: 10px; }
.frame-time { font-family: var(--mono); font-size: 12px; font-weight: 700; color: var(--ink); margin-right: 2px; }
.badge {
  display: inline-block; padding: 2px 7px; border: 1px solid var(--line); border-radius: 4px;
  background: var(--card); color: var(--muted);
  font-size: 10.5px; font-weight: 600; line-height: 1.5; letter-spacing: .03em;
  white-space: nowrap; overflow-wrap: anywhere;
}
.badge-manual { background: var(--accent); border-color: var(--accent); color: #fff8f1; }
.badge-type { border-color: #c9bba5; color: var(--ink-soft); }
.badge-reason { border-style: dashed; font-weight: 500; white-space: normal; }
.frame-reasons { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 8px; }
.frame-text {
  margin-top: 9px; padding: 9px 11px 10px; background: var(--card);
  border: 1px solid var(--line-soft); border-radius: 8px;
}
.frame-text.ocr { border-left: 3px solid var(--gold); }
.frame-text.vlm { border-left: 3px solid var(--teal); }
.frame-label {
  display: block; margin-bottom: 3px; font-size: 9.5px; font-weight: 700;
  letter-spacing: .16em; text-transform: uppercase; color: var(--muted);
}
.frame-text.ocr > summary {
  list-style: none; cursor: pointer; display: flex; align-items: center; gap: 6px;
  margin: 0; padding: 0; user-select: none; -webkit-user-select: none;
}
.frame-text.ocr > summary::-webkit-details-marker { display: none; }
.frame-text.ocr > summary::marker { content: ""; }
.frame-text.ocr > summary::before {
  content: ""; flex: none; width: 6px; height: 6px;
  border-right: 1.5px solid var(--muted); border-bottom: 1.5px solid var(--muted);
  transform: rotate(-45deg); transition: transform .2s ease;
}
.frame-text.ocr[open] > summary { margin-bottom: 6px; }
.frame-text.ocr[open] > summary::before { transform: rotate(45deg); }
.frame-text.ocr > summary:hover { color: var(--ink-soft); }
.frame-text p { margin: 0; font-size: 13.5px; line-height: 1.72; color: var(--ink-soft); white-space: pre-wrap; overflow-wrap: anywhere; }
.ocr-text { font-feature-settings: "tnum"; }
.gap-card { min-width: 0; }
.tl-standalone .frame-card { margin-top: 0; }
.mark-card {
  display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
  padding: 12px 15px; border: 1px solid rgba(179, 64, 46, .3); border-left: 4px solid var(--accent);
  border-radius: 12px; background: linear-gradient(90deg, rgba(179, 64, 46, .075), var(--card) 55%);
  scroll-margin-top: 92px;
}
.mark-time { font-family: var(--mono); font-size: 12px; font-weight: 700; color: var(--accent-deep); }
.mark-label { font-size: 14px; font-weight: 600; color: var(--ink); overflow-wrap: anywhere; }
.frame-card + .frame-card, .mark-card + .frame-card, .frame-card + .mark-card, .mark-card + .mark-card { margin-top: 14px; }

/* ---------- 右栏：智能纪要 ---------- */
.minutes { position: sticky; top: 82px; max-height: calc(100vh - 104px); overflow-y: auto; padding-right: 4px; scrollbar-width: thin; scrollbar-color: #cbbfae transparent; }
.minutes::-webkit-scrollbar { width: 6px; }
.minutes::-webkit-scrollbar-thumb { background: #cbbfae; border-radius: 999px; }
.minute-block {
  margin-bottom: 14px; padding: 17px 18px 16px;
  background: var(--card); border: 1px solid var(--line); border-radius: 14px;
  box-shadow: 0 1px 0 rgba(29, 36, 33, .04), 0 10px 28px -24px rgba(29, 36, 33, .32);
  scroll-margin-top: 92px;
}
.minute-block.conclusion { border-left: 4px solid var(--accent); background: linear-gradient(90deg, rgba(179, 64, 46, .045), var(--card) 40%); }
.minute-block.risks { border-left: 4px solid var(--gold); }
.minute-block.keyframes { background: linear-gradient(180deg, var(--card), #fbf7ef); }
.sec-head { display: flex; align-items: baseline; gap: 9px; margin-bottom: 10px; }
.sec-num { font-family: var(--mono); font-size: 10.5px; font-weight: 700; color: var(--accent); letter-spacing: .06em; flex: none; }
.sec-title { margin: 0; font-family: var(--serif); font-size: 19px; line-height: 1.3; font-weight: 700; letter-spacing: .01em; }
.prose { margin: 0; font-size: 14px; line-height: 1.82; color: var(--ink-soft); white-space: pre-wrap; overflow-wrap: anywhere; }
.clean-list { margin: 0; padding-left: 1.2em; }
.clean-list li { margin: 5px 0; font-size: 13.8px; line-height: 1.75; color: var(--ink-soft); overflow-wrap: anywhere; }
.clean-list li::marker { color: var(--accent); font-weight: 600; }
.risk-list li::marker { color: var(--gold); }
.topic-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 9px; counter-reset: topic; }
.topic {
  position: relative; padding: 11px 12px 11px 14px;
  border: 1px solid var(--line-soft); border-radius: 10px; background: var(--card-soft);
}
.topic h4 { margin: 0 0 5px; font-size: 14px; font-weight: 700; line-height: 1.55; color: var(--ink); overflow-wrap: anywhere; }
.topic p { margin: 0; font-size: 13.4px; line-height: 1.76; color: var(--ink-soft); white-space: pre-wrap; overflow-wrap: anywhere; }
.todo-table { width: 100%; border-collapse: collapse; table-layout: fixed; font-size: 13.3px; }
.todo-table .col-task { width: 50%; }
.todo-table .col-owner { width: 23%; }
.todo-table .col-due { width: 27%; }
.todo-table th {
  padding: 5px 6px 7px; text-align: left; border-bottom: 1px solid var(--line);
  font-size: 10px; font-weight: 700; letter-spacing: .1em; color: var(--muted); white-space: nowrap;
}
.todo-table td { padding: 8px 6px; vertical-align: top; border-bottom: 1px dashed var(--line-soft); line-height: 1.65; overflow-wrap: anywhere; }
.todo-table tbody tr:last-child td { border-bottom: 0; padding-bottom: 2px; }
.todo-owner { color: var(--ink-soft); }
.todo-due { color: var(--accent-deep); font-family: var(--mono); font-size: 12px; }
.kf-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 6px; }
.kf-item { margin: 0; }
.kf-link {
  display: flex; align-items: center; gap: 9px; width: 100%;
  padding: 8px 10px; border: 1px solid var(--line-soft); border-radius: 9px;
  background: var(--card-soft); color: var(--ink);
  font: inherit; text-align: left; text-decoration: none; cursor: pointer;
  transition: border-color .18s, background .18s, transform .18s;
}
a.kf-link:hover, button.kf-link:hover { border-color: var(--accent); background: #fff7ec; transform: translateX(2px); }
.kf-link.is-static { cursor: default; }
.kf-num { flex: none; width: 20px; font-family: var(--mono); font-size: 10.5px; font-weight: 700; color: var(--accent); }
.kf-time { flex: none; font-family: var(--mono); font-size: 11.5px; font-weight: 600; color: var(--ink); }
.kf-reason { flex: 1 1 auto; min-width: 0; font-size: 12.8px; line-height: 1.5; overflow-wrap: anywhere; }
.kf-badge { flex: none; padding: 1px 5px; border: 1px solid rgba(179, 64, 46, .35); border-radius: 4px; font-size: 9.5px; font-weight: 700; color: var(--accent-deep); }

/* ---------- Markdown 回退正文 ---------- */
.markdown-body > :first-child { margin-top: 0; }
.markdown-body > :last-child { margin-bottom: 0; }
.markdown-body h3, .markdown-body h4, .markdown-body h5, .markdown-body h6 {
  margin: 15px 0 7px; font-family: var(--serif); line-height: 1.4; color: var(--ink);
}
.markdown-body h3 { font-size: 20px; }
.markdown-body h4 { font-size: 17px; }
.markdown-body h5 { font-size: 15px; }
.markdown-body h6 { font-size: 14px; }
.markdown-body p { margin: 7px 0; font-size: 13.8px; line-height: 1.8; color: var(--ink-soft); white-space: pre-wrap; overflow-wrap: anywhere; }
.markdown-body .clean-list { margin: 7px 0; }
.markdown-body strong { color: var(--ink); font-weight: 700; }
.markdown-body code { padding: 1px 4px; border-radius: 4px; background: rgba(29, 36, 33, .06); font-family: var(--mono); font-size: .9em; }
.markdown-body .code-block { margin: 9px 0; padding: 11px 12px; overflow-x: auto; border-radius: 8px; background: #242b27; color: #f0eadc; }
.markdown-body .code-block code { padding: 0; background: transparent; color: inherit; font-size: 12px; line-height: 1.65; white-space: pre; }

/* ---------- 空状态、页脚、灯箱 ---------- */
.empty-state {
  padding: 20px 18px; border: 1px dashed #c8bcaa; border-radius: 12px;
  background: rgba(255, 253, 248, .62); color: var(--ink-soft); font-size: 13.5px; line-height: 1.8;
}
.empty-state strong { display: block; margin-bottom: 4px; font-family: var(--serif); font-size: 17px; color: var(--ink); }
.colophon { margin-top: 36px; padding-top: 16px; border-top: 1px solid var(--line); text-align: center; font-size: 11.5px; color: var(--muted); letter-spacing: .04em; }
.lightbox {
  max-width: 94vw; max-height: 94vh; padding: 0; border: 0; background: transparent;
  color: #f3eee4; overflow: visible;
}
.lightbox::backdrop { background: rgba(15, 18, 16, .84); backdrop-filter: blur(4px); -webkit-backdrop-filter: blur(4px); }
.lightbox-inner {
  position: relative; display: flex; flex-direction: column; gap: 10px;
  max-width: 94vw; max-height: 94vh; padding: 12px;
  background: #141815; border-radius: 14px; box-shadow: 0 30px 90px rgba(0, 0, 0, .5);
}
.lightbox-img {
  display: block; max-width: calc(94vw - 24px); max-height: calc(94vh - 96px);
  object-fit: contain; border-radius: 8px; background: #1d221e;
}
.lightbox-caption { margin: 0; padding: 0 4px 2px; font-size: 12.5px; line-height: 1.6; color: #d9d1c1; overflow-wrap: anywhere; }
.lightbox-close {
  position: absolute; top: -14px; right: -10px; z-index: 2;
  display: inline-flex; align-items: center; gap: 4px; height: 32px; padding: 0 11px;
  font-size: 12px; font-weight: 600; color: #1d2421; background: #f3eee4;
  border: 1px solid #cfc4b2; border-radius: 999px; cursor: pointer;
  box-shadow: 0 6px 18px rgba(0, 0, 0, .25);
}
.lightbox-close:hover { background: #fff; }

/* ---------- 搜索与跳转反馈 ---------- */
mark.hl { padding: 0 1px; border-radius: 2px; background: #ffe08a; color: #2a2213; }
.is-filtered-out { display: none !important; }
.is-flash { animation: flash-ring 2.3s ease-out; }
@keyframes flash-ring {
  0% { box-shadow: 0 0 0 0 rgba(179, 64, 46, .55); background-color: #fff1dc; }
  28% { box-shadow: 0 0 0 6px rgba(179, 64, 46, .2); background-color: #fff1dc; }
  100% { box-shadow: 0 0 0 0 rgba(179, 64, 46, 0); }
}

/* ---------- 响应式 ---------- */
@media (max-width: 1060px) {
  .layout { grid-template-columns: minmax(0, 1fr); }
  .minutes { position: static; order: -1; max-height: none; overflow: visible; padding-right: 0; }
  .minutes .col-head { margin-bottom: 16px; }
}
@media (max-width: 720px) {
  .container { padding: 20px 15px 44px; }
  .toolbar { position: static; margin: 0 -15px 22px; padding: 12px 15px; }
  .masthead { padding-bottom: 18px; }
  .report-title { font-size: clamp(27px, 8vw, 38px); margin-bottom: 14px; }
  .meta-chip { padding: 4px 10px; font-size: 11.5px; }
  .timeline { padding-left: 24px; }
  .timeline::before { left: 5px; }
  .rail-dot { left: -24px; width: 12px; height: 12px; top: 17px; }
  .segment > summary { gap: 7px; padding: 11px 12px; flex-wrap: wrap; }
  .seg-time { font-size: 11px; }
  .seg-body { padding: 13px 12px 14px; }
  .seg-text { font-size: 15px; line-height: 1.82; }
  .frame-card { padding: 8px; }
  .minute-block { padding: 15px 14px 14px; }
  .todo-table { font-size: 12.5px; }
  .todo-table th { font-size: 9px; letter-spacing: .04em; }
  .todo-table td { padding: 7px 4px; }
  .lightbox-close { top: -12px; right: -4px; }
  .lightbox-close span { display: none; }
  .search-count { display: none; }
}

/* ---------- 打印 ---------- */
@media print {
  :root { --paper: #ffffff; --card: #ffffff; --card-soft: #faf8f3; --ink: #111111; --ink-soft: #222222; }
  @page { margin: 14mm; }
  body { background: #fff !important; background-image: none !important; font-size: 10.5pt; line-height: 1.6; }
  .container { max-width: none; padding: 0; }
  .toolbar, .search-empty, .no-print, .lightbox, .skip-link { display: none !important; }
  .layout { display: block; }
  .minutes { position: static; max-height: none; overflow: visible; padding: 0; margin-bottom: 26px; }
  .col-head { margin-bottom: 12px; }
  .report-title { font-size: 26pt; margin-bottom: 10px; }
  .masthead { padding-bottom: 14px; margin-bottom: 16px; }
  .minute-block, .seg-card, .frame-card, .mark-card, .tl-entry { break-inside: avoid; page-break-inside: avoid; box-shadow: none; }
  .minute-block { margin-bottom: 10px; padding: 11px 13px; }
  .tl-entry { margin-bottom: 14px; }
  .segment > summary { padding: 9px 12px; }
  .chevron { display: none; }
  .seg-body { padding: 10px 12px 12px; }
  .frame-img { max-height: 78mm; }
  .frame-open { cursor: default; }
  a { color: inherit; text-decoration: none; }
  .kf-link { padding: 4px 0; border: 0; background: transparent; }
  .minutes { border: 0; }
  .colophon { margin-top: 18px; }
  details > summary { list-style: none; }
  details > summary::-webkit-details-marker { display: none; }
  details > summary ~ * { display: block; }
}
@media (prefers-reduced-motion: reduce) {
  html { scroll-behavior: auto; }
  *, *::before, *::after { animation-duration: .01ms !important; transition-duration: .01ms !important; }
}
"""

LAYOUT_CSS = r"""
/* ---------- 按原图布局的 OCR 文字画布 ---------- */
.ocr-layout {
  margin-top: 9px; background: var(--card);
  border: 1px solid var(--line-soft); border-radius: 8px; overflow: hidden;
}
.ocr-layout > summary {
  list-style: none; cursor: pointer; display: flex; align-items: center; gap: 8px;
  padding: 7px 11px; font-size: 10.5px; font-weight: 700; letter-spacing: .08em;
  color: var(--muted); user-select: none; -webkit-user-select: none;
}
.ocr-layout > summary::-webkit-details-marker { display: none; }
.ocr-layout > summary::marker { content: ""; }
.ocr-layout > summary:hover { background: rgba(233, 225, 210, .32); }
.ocr-layout-head::before {
  content: ""; flex: none; width: 6px; height: 6px;
  border-right: 1.5px solid var(--muted); border-bottom: 1.5px solid var(--muted);
  transform: rotate(-45deg); transition: transform .2s ease;
}
.ocr-layout[open] > .ocr-layout-head::before { transform: rotate(45deg); }
.ocr-layout-meta {
  margin-left: auto; font-size: 10px; font-weight: 500; letter-spacing: 0; color: var(--muted);
}
.ocr-layout-canvas {
  position: relative; width: 100%; container-type: inline-size;
  background: var(--card); border-top: 1px dashed var(--line-soft); overflow: hidden;
}
.ocr-block {
  position: absolute; display: flex; align-items: center;
  overflow: hidden; white-space: nowrap; line-height: 1;
  color: var(--ink); font-family: var(--sans); font-size: 10px;
  letter-spacing: -.01em;
}
.ocr-block mark.hl { background: #f2d38f; color: #1f1a10; }
@media print {
  .ocr-layout { break-inside: avoid; page-break-inside: avoid; }
}
"""


# ---------------------------------------------------------------------------
# 交互脚本：灯箱、全文检索/高亮/过滤、逐字稿折叠、关键帧跳转、打印展开
# ---------------------------------------------------------------------------

JS = r"""
(function () {
  'use strict';

  var reportData = {};
  var dataNode = document.getElementById('report-data');
  if (dataNode) {
    try { reportData = JSON.parse(dataNode.textContent || '{}'); } catch (err) { reportData = {}; }
  }
  if (reportData && reportData.session_id) {
    document.documentElement.setAttribute('data-report-session', String(reportData.session_id));
  }

  var reduceMotion = false;
  try {
    reduceMotion = !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  } catch (err) { reduceMotion = false; }

  /* ---------- 截图灯箱 ---------- */
  var lightbox = document.getElementById('lightbox');
  var lightboxImg = document.getElementById('lightbox-img');
  var lightboxCaption = document.getElementById('lightbox-caption');
  var lightboxClose = document.getElementById('lightbox-close');
  var lastLightboxTrigger = null;

  function openLightbox(trigger) {
    if (!lightbox || !lightboxImg) return;
    var img = trigger.querySelector('img');
    if (!img) return;
    var src = img.currentSrc || img.src || img.getAttribute('src');
    if (!src) return;
    lastLightboxTrigger = trigger;
    lightboxImg.src = src;
    lightboxImg.alt = img.alt || '会议截图';
    if (lightboxCaption) {
      lightboxCaption.textContent = trigger.getAttribute('data-caption') || img.alt || '';
    }
    if (typeof lightbox.showModal === 'function') {
      if (!lightbox.open) lightbox.showModal();
    } else {
      lightbox.setAttribute('open', '');
    }
    if (lightboxClose) {
      try { lightboxClose.focus(); } catch (err) {}
    }
  }

  function closeLightbox() {
    if (!lightbox) return;
    if (typeof lightbox.close === 'function') {
      if (lightbox.open) lightbox.close();
    } else {
      lightbox.removeAttribute('open');
    }
  }

  document.addEventListener('click', function (event) {
    var target = event.target;
    if (!target || !target.closest) return;
    var opener = target.closest('[data-lightbox]');
    if (opener) {
      event.preventDefault();
      openLightbox(opener);
      return;
    }
    if (lightbox && target === lightbox) closeLightbox();
  });

  if (lightbox) {
    lightbox.addEventListener('click', function (event) {
      if (event.target === lightbox) closeLightbox();
    });
    lightbox.addEventListener('close', function () {
      if (lightboxImg) lightboxImg.removeAttribute('src');
      if (lastLightboxTrigger && typeof lastLightboxTrigger.focus === 'function') {
        try { lastLightboxTrigger.focus(); } catch (err) {}
      }
      lastLightboxTrigger = null;
    });
  }
  if (lightboxClose) lightboxClose.addEventListener('click', closeLightbox);

  /* ---------- 关键帧跳转与闪烁高亮 ---------- */
  var flashEl = null;
  var flashTimer = null;

  function openAncestors(el) {
    var node = el.parentElement;
    while (node) {
      if (node.tagName === 'DETAILS') node.open = true;
      node = node.parentElement;
    }
  }

  function findJumpTarget(targetId, ts) {
    var el = targetId ? document.getElementById(targetId) : null;
    if (el) return el;
    if (ts === null || typeof ts === 'undefined' || isNaN(ts)) return null;
    var entries = Array.prototype.slice.call(document.querySelectorAll('.tl-entry[data-ts]'));
    var best = null;
    var bestDist = Infinity;
    entries.forEach(function (entry) {
      var value = Number(entry.getAttribute('data-ts'));
      if (isNaN(value)) return;
      var dist = Math.abs(value - ts);
      if (dist < bestDist) { bestDist = dist; best = entry; }
    });
    return best;
  }

  function jumpTo(targetId, ts) {
    var el = findJumpTarget(targetId, ts);
    if (!el) return false;
    openAncestors(el);
    try {
      el.scrollIntoView({ behavior: reduceMotion ? 'auto' : 'smooth', block: 'center' });
    } catch (err) {
      el.scrollIntoView();
    }
    if (flashEl) flashEl.classList.remove('is-flash');
    if (flashTimer) clearTimeout(flashTimer);
    void el.offsetWidth;
    el.classList.add('is-flash');
    flashEl = el;
    flashTimer = setTimeout(function () {
      el.classList.remove('is-flash');
      if (flashEl === el) flashEl = null;
    }, 2400);
    return true;
  }

  document.addEventListener('click', function (event) {
    var target = event.target;
    if (!target || !target.closest) return;
    var link = target.closest('.kf-link[data-target], .kf-link[data-jump-ts]');
    if (!link) return;
    event.preventDefault();
    var targetId = link.getAttribute('data-target');
    var tsRaw = link.getAttribute('data-jump-ts');
    var ts = tsRaw === null ? null : Number(tsRaw);
    jumpTo(targetId, ts);
  });

  /* ---------- 逐字稿展开 / 折叠 ---------- */
  var expandAll = document.getElementById('expand-all');
  var collapseAll = document.getElementById('collapse-all');
  if (expandAll) {
    expandAll.addEventListener('click', function () {
      Array.prototype.forEach.call(document.querySelectorAll('details.segment'), function (detail) {
        detail.open = true;
      });
    });
  }
  if (collapseAll) {
    collapseAll.addEventListener('click', function () {
      Array.prototype.forEach.call(document.querySelectorAll('details.segment'), function (detail) {
        detail.open = false;
      });
    });
  }

  /* ---------- 全文检索：过滤 + 高亮 ---------- */
  var searchInput = document.getElementById('search-input');
  var searchClear = document.getElementById('search-clear');
  var searchCount = document.getElementById('search-count');
  var searchEmpty = document.getElementById('search-empty');
  var units = Array.prototype.slice.call(document.querySelectorAll('[data-search-unit]'));
  var searchTimer = null;

  function escapeRegExp(text) {
    return text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  }

  function clearHighlights() {
    Array.prototype.forEach.call(document.querySelectorAll('mark.hl'), function (mark) {
      var parent = mark.parentNode;
      if (!parent) return;
      parent.replaceChild(document.createTextNode(mark.textContent || ''), mark);
      parent.normalize();
    });
  }

  function highlightIn(unit, terms) {
    var regex = new RegExp('(' + terms.map(escapeRegExp).join('|') + ')', 'gi');
    var blocks = Array.prototype.slice.call(unit.querySelectorAll('.searchable'));
    blocks.forEach(function (block) {
      var walker = document.createTreeWalker(block, NodeFilter.SHOW_TEXT, null, false);
      var textNodes = [];
      var node;
      while ((node = walker.nextNode())) {
        if (node.nodeValue && node.nodeValue.trim()) textNodes.push(node);
      }
      textNodes.forEach(function (textNode) {
        var text = textNode.nodeValue;
        regex.lastIndex = 0;
        if (!regex.test(text)) return;
        regex.lastIndex = 0;
        var fragment = document.createDocumentFragment();
        var lastIndex = 0;
        var match;
        while ((match = regex.exec(text)) !== null) {
          if (match[0].length === 0) { regex.lastIndex += 1; continue; }
          if (match.index > lastIndex) {
            fragment.appendChild(document.createTextNode(text.slice(lastIndex, match.index)));
          }
          var mark = document.createElement('mark');
          mark.className = 'hl';
          mark.textContent = match[0];
          fragment.appendChild(mark);
          lastIndex = match.index + match[0].length;
        }
        if (lastIndex < text.length) {
          fragment.appendChild(document.createTextNode(text.slice(lastIndex)));
        }
        if (textNode.parentNode) textNode.parentNode.replaceChild(fragment, textNode);
      });
    });
  }

  function runSearch() {
    if (!searchInput) return;
    var query = String(searchInput.value || '').trim();
    clearHighlights();
    units.forEach(function (unit) {
      unit.classList.remove('is-filtered-out');
      unit.classList.remove('is-search-hit');
    });
    if (searchClear) searchClear.hidden = query.length === 0;
    if (!query) {
      if (searchCount) searchCount.textContent = '全文检索';
      if (searchEmpty) searchEmpty.hidden = true;
      return;
    }
    var seen = {};
    var terms = [];
    query.toLowerCase().split(/\s+/).forEach(function (term) {
      if (term && !seen[term]) { seen[term] = true; terms.push(term); }
    });
    var hits = 0;
    units.forEach(function (unit) {
      var text = (unit.textContent || '').toLowerCase();
      var matched = terms.every(function (term) { return text.indexOf(term) !== -1; });
      if (matched) {
        hits += 1;
        unit.classList.add('is-search-hit');
        Array.prototype.forEach.call(unit.querySelectorAll('details'), function (detail) {
          detail.open = true;
        });
        highlightIn(unit, terms);
      } else {
        unit.classList.add('is-filtered-out');
      }
    });
    if (searchCount) {
      searchCount.textContent = hits > 0 ? ('找到 ' + hits + ' 条结果') : '没有匹配结果';
    }
    if (searchEmpty) searchEmpty.hidden = hits > 0;
  }

  function scheduleSearch() {
    if (searchTimer) clearTimeout(searchTimer);
    searchTimer = setTimeout(runSearch, 70);
  }

  if (searchInput) {
    searchInput.addEventListener('input', scheduleSearch);
    searchInput.addEventListener('search', scheduleSearch);
    searchInput.addEventListener('keydown', function (event) {
      if (event.key === 'Enter') {
        event.preventDefault();
        if (searchTimer) clearTimeout(searchTimer);
        runSearch();
      }
    });
  }
  if (searchClear) {
    searchClear.addEventListener('click', function () {
      if (!searchInput) return;
      searchInput.value = '';
      if (searchTimer) clearTimeout(searchTimer);
      runSearch();
      searchInput.focus();
    });
  }

  /* ---------- 键盘：Esc 关闭/清空，Ctrl+K 或 / 聚焦搜索 ---------- */
  document.addEventListener('keydown', function (event) {
    if (event.key === 'Escape') {
      if (lightbox && lightbox.open) { closeLightbox(); return; }
      if (searchInput && searchInput.value) {
        searchInput.value = '';
        if (searchTimer) clearTimeout(searchTimer);
        runSearch();
        return;
      }
    }
    var key = String(event.key || '').toLowerCase();
    var target = event.target;
    var tag = target && target.tagName ? target.tagName.toLowerCase() : '';
    var typing = tag === 'input' || tag === 'textarea' || !!(target && target.isContentEditable);
    if (key === 'k' && (event.ctrlKey || event.metaKey)) {
      if (searchInput) {
        event.preventDefault();
        searchInput.focus();
        searchInput.select();
      }
    } else if (key === '/' && !typing && searchInput) {
      event.preventDefault();
      searchInput.focus();
      searchInput.select();
    }
  });

  /* ---------- 打印时自动展开全部逐字稿，打印后恢复 ---------- */
  var printOpened = [];
  window.addEventListener('beforeprint', function () {
    printOpened = [];
    Array.prototype.forEach.call(document.querySelectorAll('details.segment'), function (detail) {
      if (!detail.open) { detail.open = true; printOpened.push(detail); }
    });
  });
  window.addEventListener('afterprint', function () {
    printOpened.forEach(function (detail) { detail.open = false; });
    printOpened = [];
  });
})();
"""
