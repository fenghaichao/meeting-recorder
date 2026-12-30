"""PDF 报告渲染（report.pdf）；reportlab 为可选依赖，在调用时才导入。"""

from __future__ import annotations

import io
import os
import re
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from .layout import layout_text_lines
from .model import (
    EMPTY_SUMMARY_NOTE,
    Frame,
    MarkEvent,
    ReportDocument,
    format_created_at,
    format_duration,
    frame_type_label,
    precision_label,
    source_label,
    speaker_diarize_index,
    speaker_label,
    status_info,
)


def _esc(text: Any) -> str:
    value = "" if text is None else str(text)
    value = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", value)
    return xml_escape(value)


def _inline_markdown(text: str) -> str:
    """转义后再把 **粗体** / `行内代码` 转成 reportlab 安全标记。"""
    escaped = _esc(text)
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped)
    escaped = re.sub(r"`([^`]+)`", r'<font color="#8A5A1C">\1</font>', escaped)
    return escaped.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br/>")


def _register_fonts(config: dict[str, Any] | None) -> tuple[str, str, bool]:
    """返回 (Paragraph 字体族名, canvas 常规字体名, 是否中文字体)。"""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    configured = None
    if isinstance(config, dict):
        report_cfg = config.get("report") if isinstance(config.get("report"), dict) else {}
        configured = report_cfg.get("pdf_font") or report_cfg.get("pdf_font_path") or config.get("pdf_font")

    candidates: list[str] = []
    if configured:
        candidates.append(str(configured))
    candidates += [
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/simhei.ttf",
        "C:/Windows/Fonts/simsun.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    ]
    regular_name = None
    regular_path = None
    for path in candidates:
        if not path or not os.path.isfile(path):
            continue
        try:
            pdfmetrics.registerFont(TTFont("MRecCJK-Regular", path, subfontIndex=0))
            regular_name = "MRecCJK-Regular"
            regular_path = path
            break
        except Exception:
            continue
    if regular_name is None or regular_path is None:
        return "Helvetica", "Helvetica", False

    bold_name = regular_name
    bold_candidates: list[str] = []
    if configured:
        base, ext = os.path.splitext(str(configured))
        bold_candidates += [base + "bd" + ext, base + "-Bold" + ext]
    bold_candidates += ["C:/Windows/Fonts/msyhbd.ttc", "C:/Windows/Fonts/simhei.ttf"]
    for path in bold_candidates:
        if not path or not os.path.isfile(path):
            continue
        if os.path.abspath(path) == os.path.abspath(regular_path):
            break
        try:
            pdfmetrics.registerFont(TTFont("MRecCJK-Bold", path, subfontIndex=0))
            bold_name = "MRecCJK-Bold"
            break
        except Exception:
            continue

    pdfmetrics.registerFontFamily(
        "MRecCJK",
        normal=regular_name,
        bold=bold_name,
        italic=regular_name,
        boldItalic=bold_name,
    )
    # Paragraph styles must carry a *concrete* registered font name: reportlab's
    # paragraph parser calls ps2tt(style.fontName) on the style's fontName, so
    # handing it the family alias "MRecCJK" would fail even though the family
    # mapping exists.  With the concrete name ps2tt() resolves back to the
    # "mreccjk" family and <b>/<i> markup still maps to the bold/italic faces.
    return regular_name, regular_name, True


def render_pdf(document: ReportDocument, config: dict[str, Any] | None = None) -> bytes:
    """生成 .pdf 字节；reportlab 缺失时抛出 ImportError，由 builder 跳过该格式。"""
    from reportlab.lib.colors import HexColor
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.lib.utils import ImageReader
    from reportlab.platypus import (
        HRFlowable,
        Image,
        KeepTogether,
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )
    from reportlab.platypus.flowables import Flowable

    family, regular_font, cjk = _register_fonts(config)

    INK = HexColor("#1D2421")
    INK_SOFT = HexColor("#3C4340")
    MUTED = HexColor("#6C6A60")
    ACCENT = HexColor("#B3402E")
    TEAL = HexColor("#2F5D57")
    GOLD = HexColor("#8A5A1C")
    RULE = HexColor("#D9D0C0")
    PAPER_ALT = HexColor("#F7F2E8")
    SPEAKER_COLORS = {"me": TEAL, "other": GOLD, "unknown": MUTED}
    DIARIZE_COLORS = [
        TEAL,
        GOLD,
        HexColor("#34486E"),
        HexColor("#6B3559"),
        HexColor("#3C5A2C"),
        HexColor("#7A382C"),
    ]

    def _speaker_color_for(speaker: str) -> Any:
        color = SPEAKER_COLORS.get(speaker)
        if color is not None:
            return color
        palette = speaker_diarize_index(speaker)
        if palette is not None:
            return DIARIZE_COLORS[palette]
        return MUTED

    page_width, page_height = A4
    left_margin = 2.0 * cm
    right_margin = 2.0 * cm
    top_margin = 1.8 * cm
    bottom_margin = 1.9 * cm
    content_width = page_width - left_margin - right_margin

    base = ParagraphStyle(
        "MRecBase",
        fontName=family,
        fontSize=10,
        leading=16,
        textColor=INK,
        wordWrap="CJK",
        spaceAfter=5,
    )
    styles = {
        "kicker": ParagraphStyle(
            "MRecKicker", parent=base, fontSize=8.5, leading=12, textColor=ACCENT, spaceAfter=2,
            fontName=family,
        ),
        "title": ParagraphStyle(
            "MRecTitle", parent=base, fontSize=24, leading=31, textColor=INK, spaceAfter=7,
        ),
        "meta": ParagraphStyle(
            "MRecMeta", parent=base, fontSize=9, leading=14, textColor=MUTED, spaceAfter=2,
        ),
        "error": ParagraphStyle(
            "MRecError", parent=base, fontSize=9.3, leading=14, textColor=ACCENT, spaceBefore=4, spaceAfter=6,
            backColor=HexColor("#FBEFEA"), borderColor=HexColor("#E7C8BF"), borderWidth=0.5, borderPadding=5,
        ),
        "h1": ParagraphStyle(
            "MRecH1", parent=base, fontSize=15.5, leading=21, textColor=INK, spaceBefore=15, spaceAfter=4,
        ),
        "h2": ParagraphStyle(
            "MRecH2", parent=base, fontSize=12, leading=17, textColor=INK, spaceBefore=10, spaceAfter=3,
            keepWithNext=True,
        ),
        "h3": ParagraphStyle(
            "MRecH3", parent=base, fontSize=10.5, leading=15, textColor=INK_SOFT, spaceBefore=7, spaceAfter=2,
            keepWithNext=True,
        ),
        "body": ParagraphStyle("MRecBody", parent=base),
        "body_soft": ParagraphStyle("MRecBodySoft", parent=base, textColor=INK_SOFT),
        "muted": ParagraphStyle(
            "MRecMuted", parent=base, fontSize=9.2, leading=14, textColor=MUTED, spaceAfter=4,
        ),
        "muted_small": ParagraphStyle(
            "MRecMutedSmall", parent=base, fontSize=8.4, leading=12, textColor=MUTED, spaceAfter=2,
        ),
        "bullet": ParagraphStyle(
            "MRecBullet", parent=base, textColor=INK_SOFT, leftIndent=16, bulletIndent=4, spaceAfter=3,
            bulletFontName=family, bulletFontSize=9.5, bulletColor=ACCENT,
        ),
        "table_cell": ParagraphStyle(
            "MRecTableCell", parent=base, fontSize=9.2, leading=13.5, textColor=INK_SOFT, spaceAfter=0,
        ),
        "table_head": ParagraphStyle(
            "MRecTableHead", parent=base, fontSize=9.2, leading=13.5, textColor=HexColor("#FFFDF8"), spaceAfter=0,
        ),
        "table_due": ParagraphStyle(
            "MRecTableDue", parent=base, fontSize=9.2, leading=13.5, textColor=ACCENT, spaceAfter=0,
        ),
        "keyframe": ParagraphStyle(
            "MRecKeyframe", parent=base, fontSize=9.8, leading=15, textColor=INK_SOFT, leftIndent=4,
            spaceAfter=2,
        ),
        "seg_head": ParagraphStyle(
            "MRecSegHead", parent=base, fontSize=9.6, leading=14, spaceBefore=9, spaceAfter=2, keepWithNext=True,
        ),
        "seg_text": ParagraphStyle(
            "MRecSegText", parent=base, fontSize=10.3, leading=17, textColor=INK, spaceAfter=3,
        ),
        "frame_head": ParagraphStyle(
            "MRecFrameHead", parent=base, fontSize=10.3, leading=15, textColor=INK, spaceBefore=6, spaceAfter=2,
            keepWithNext=True,
        ),
        "frame_reason": ParagraphStyle(
            "MRecFrameReason", parent=base, fontSize=8.5, leading=12.5, textColor=MUTED, spaceAfter=2,
            keepWithNext=True,
        ),
        "frame_label": ParagraphStyle(
            "MRecFrameLabel", parent=base, fontSize=8.2, leading=11, textColor=GOLD, spaceBefore=3, spaceAfter=1,
            keepWithNext=True,
        ),
        "frame_text": ParagraphStyle(
            "MRecFrameText", parent=base, fontSize=9.7, leading=15, textColor=INK_SOFT, spaceAfter=3,
        ),
        "code": ParagraphStyle(
            "MRecCode", parent=base, fontSize=8.8, leading=13, textColor=INK_SOFT, leftIndent=8, rightIndent=4,
            backColor=HexColor("#F4EFE6"), borderPadding=5, spaceBefore=3, spaceAfter=6,
        ),
        "quote": ParagraphStyle(
            "MRecQuote", parent=base, fontSize=9.8, leading=15.5, textColor=MUTED, leftIndent=12, spaceAfter=4,
        ),
    }

    story: list[Flowable] = []

    def add(flowable: Any) -> None:
        story.append(flowable)

    def spacer(height: float = 4) -> None:
        story.append(Spacer(1, height))

    def heading(text: str, level: int = 1) -> None:
        style_name = "h1" if level <= 1 else ("h2" if level == 2 else "h3")
        add(Paragraph(_esc(text), styles[style_name]))
        if level <= 1:
            add(HRFlowable(width="100%", thickness=0.7, color=RULE, spaceBefore=1, spaceAfter=7))

    def bullet(text: str, marker: str = "•") -> None:
        add(Paragraph(_inline_markdown(text), styles["bullet"], bulletText=marker))

    def add_image(path: Any, max_height: float = 320) -> bool:
        try:
            reader = ImageReader(str(path))
            pixel_width, pixel_height = reader.getSize()
            if not pixel_width or not pixel_height:
                return False
            max_width = content_width - 6
            scale = min(max_width / float(pixel_width), max_height / float(pixel_height))
            image_width = pixel_width * scale
            image_height = pixel_height * scale
            image = Image(str(path), width=image_width, height=image_height)
            image.hAlign = "CENTER"
            add(image)
            return True
        except Exception:
            return False

    # ---------- 报头 ----------
    add(Paragraph("MEETING NOTES · 会议记录", styles["kicker"]))
    add(Paragraph(_esc(document.title), styles["title"]))
    status_label, _ = status_info(document.status)
    meta_bits: list[str] = []
    if document.created_at:
        meta_bits.append(f"会议时间：{format_created_at(document.created_at)}")
    meta_bits.append(f"时长：{format_duration(document.duration_ms)}")
    meta_bits.append(f"状态：{status_label}")
    add(Paragraph(_esc("　｜　".join(meta_bits)), styles["meta"]))
    precision = precision_label(document.transcript_precision)
    counts_line = f"逐字稿 {len(document.segments)} 段" + (f"（{precision}）" if precision else "")
    counts_line += f"　｜　画面 {len(document.frames)} 张　｜　手动标记 {document.manual_count} 处"
    add(Paragraph(_esc(counts_line), styles["meta"]))
    add(HRFlowable(width="100%", thickness=0.7, color=RULE, spaceBefore=4, spaceAfter=8))
    if document.error:
        add(Paragraph("<b>处理提示：</b>" + _esc(document.error), styles["error"]))

    # ---------- Markdown（summary.md 原文）----------
    def markdown_flowables(text: str) -> list[Flowable]:
        flowables: list[Flowable] = []
        lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        paragraph_buffer: list[str] = []
        in_code = False
        code_lines: list[str] = []
        list_counter = 0

        def flush_paragraph() -> None:
            nonlocal paragraph_buffer, list_counter
            if paragraph_buffer:
                joined = "\n".join(paragraph_buffer)
                flowables.append(Paragraph(_inline_markdown(joined), styles["body_soft"]))
                paragraph_buffer = []
            list_counter = 0

        def flush_code() -> None:
            nonlocal code_lines
            if code_lines:
                flowables.append(Paragraph(_inline_markdown("\n".join(code_lines)), styles["code"]))
            code_lines = []

        for raw_line in lines:
            stripped = raw_line.strip()
            if stripped.startswith("```"):
                if in_code:
                    in_code = False
                    flush_code()
                else:
                    flush_paragraph()
                    in_code = True
                    code_lines = []
                continue
            if in_code:
                code_lines.append(raw_line.rstrip())
                continue
            if not stripped:
                flush_paragraph()
                continue
            heading_match = re.match(r"^(#{1,6})\s+(.*)$", stripped)
            if heading_match:
                flush_paragraph()
                level = min(3, len(heading_match.group(1)))
                style_name = "h1" if level == 1 else ("h2" if level == 2 else "h3")
                flowables.append(Paragraph(_inline_markdown(heading_match.group(2)), styles[style_name]))
                if level == 1:
                    flowables.append(HRFlowable(width="100%", thickness=0.7, color=RULE, spaceBefore=1, spaceAfter=6))
                continue
            if re.match(r"^([-*_])\1{2,}\s*$", stripped):
                flush_paragraph()
                flowables.append(HRFlowable(width="100%", thickness=0.5, color=RULE, spaceBefore=3, spaceAfter=5))
                continue
            bullet_match = re.match(r"^[-*+]\s+(.*)$", stripped)
            numbered_match = re.match(r"^\d+[.)]\s+(.*)$", stripped)
            quote_match = re.match(r"^>\s?(.*)$", stripped)
            if bullet_match or numbered_match:
                flush_paragraph()
                if bullet_match:
                    list_counter += 1
                    flowables.append(
                        Paragraph(_inline_markdown(bullet_match.group(1)), styles["bullet"], bulletText="•")
                    )
                else:
                    list_counter += 1
                    flowables.append(
                        Paragraph(
                            _inline_markdown(numbered_match.group(1)),
                            styles["bullet"],
                            bulletText=f"{list_counter}.",
                        )
                    )
                continue
            if quote_match:
                flush_paragraph()
                flowables.append(Paragraph(_inline_markdown(quote_match.group(1)), styles["quote"]))
                continue
            paragraph_buffer.append(stripped)
        flush_paragraph()
        if in_code or code_lines:
            flush_code()
        return flowables

    # ---------- 智能纪要 ----------
    heading("智能纪要", 1)
    summary = document.summary

    def add_keyframes() -> None:
        heading("关键帧索引", 2)
        if not document.keyframes:
            add(Paragraph(_esc("暂无关键帧。手动标记与纪要提到的关键画面会自动汇总在这里。"), styles["muted"]))
            return
        for keyframe in document.keyframes:
            parts = [f'<font color="#B3402E"><b>{keyframe.index:02d}</b></font>']
            if keyframe.time_label:
                parts.append(f'<font color="#1D2421"><b>　{_esc(keyframe.time_label)}　</b></font>')
            else:
                parts.append("　")
            parts.append(_esc(keyframe.label))
            if keyframe.is_manual:
                parts.append('　<font color="#B3402E"><b>（手动标记）</b></font>')
            add(Paragraph("".join(parts), styles["keyframe"]))

    if summary.raw_markdown:
        for flowable in markdown_flowables(summary.raw_markdown):
            add(flowable)
        add_keyframes()
    elif not summary.structured:
        add(Paragraph(_esc(EMPTY_SUMMARY_NOTE), styles["muted"]))
        add_keyframes()
    else:
        if summary.overview:
            heading("概述", 2)
            add(Paragraph(_inline_markdown(summary.overview), styles["body_soft"]))
        if summary.conclusion:
            heading("结论", 2)
            add(Paragraph(_inline_markdown(summary.conclusion), styles["body"]))
        if summary.topics:
            heading("议题", 2)
            for index, topic in enumerate(summary.topics, start=1):
                if topic.title:
                    add(Paragraph(f"{index}. {_inline_markdown(topic.title)}", styles["h3"]))
                if topic.summary:
                    add(Paragraph(_inline_markdown(topic.summary), styles["body_soft"]))
        if summary.decisions:
            heading("决议", 2)
            for decision in summary.decisions:
                bullet(decision)
        if summary.todos:
            heading("待办", 2)
            column_widths = [content_width * 0.52, content_width * 0.22, content_width * 0.26]
            table_data: list[list[Any]] = [
                [
                    Paragraph("待办事项", styles["table_head"]),
                    Paragraph("负责人", styles["table_head"]),
                    Paragraph("截止时间", styles["table_head"]),
                ]
            ]
            for todo in summary.todos:
                table_data.append(
                    [
                        Paragraph(_esc(todo.task or "—"), styles["table_cell"]),
                        Paragraph(_esc(todo.owner or "—"), styles["table_cell"]),
                        Paragraph(_esc(todo.due or "—"), styles["table_due"] if todo.due else styles["table_cell"]),
                    ]
                )
            table = Table(table_data, colWidths=column_widths, repeatRows=1, hAlign="LEFT")
            table.setStyle(
                TableStyle(
                    [
                        ("BACKGROUND", (0, 0), (-1, 0), INK),
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                        ("GRID", (0, 0), (-1, -1), 0.4, RULE),
                        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [HexColor("#FFFDF8"), PAPER_ALT]),
                        ("LEFTPADDING", (0, 0), (-1, -1), 6),
                        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                        ("TOPPADDING", (0, 0), (-1, -1), 5),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                    ]
                )
            )
            add(table)
            spacer(7)
        if summary.risks:
            heading("风险", 2)
            for risk in summary.risks:
                bullet(risk)
        if summary.open_questions:
            heading("未决问题", 2)
            for index, question in enumerate(summary.open_questions, start=1):
                bullet(question, marker=f"{index}.")
        add_keyframes()

    # ---------- 时间轴 ----------
    heading("时间轴", 1)

    def frame_flowables(frame: Frame) -> list[Flowable]:
        result: list[Flowable] = []
        bits = [format_duration(frame.ts), source_label(frame.source)]
        if frame.frame_type:
            bits.append(frame_type_label(frame.frame_type))
        caption = "画面 · " + " · ".join(bit for bit in bits if bit)
        head = f'<font color="{"#B3402E" if frame.is_manual else "#1D2421"}"><b>{_esc(caption)}</b></font>'
        if frame.is_manual:
            head += '　<font color="#B3402E"><b>【手动标记】</b></font>'
        head_paragraph = Paragraph(head, styles["frame_head"])
        head_group: list[Flowable] = [head_paragraph]
        if frame.reasons:
            head_group.append(
                Paragraph(_esc("触发原因：" + "；".join(frame.reasons)), styles["frame_reason"])
            )
        if frame.exists and frame.disk_path is not None:
            # 先试读尺寸，保证图片与标题能放在同一页；失败时退回文字占位。
            try:
                reader = ImageReader(str(frame.disk_path))
                pixel_width, pixel_height = reader.getSize()
                max_width = content_width - 6
                max_height = 320.0
                scale = min(max_width / float(pixel_width), max_height / float(pixel_height))
                image = Image(
                    str(frame.disk_path),
                    width=pixel_width * scale,
                    height=pixel_height * scale,
                )
                image.hAlign = "CENTER"
                result.append(KeepTogether(head_group + [Spacer(1, 3), image, Spacer(1, 3)]))
            except Exception:
                result.append(KeepTogether(head_group + [Spacer(1, 2)]))
                result.append(Paragraph("（截图不可用：无法嵌入图片）", styles["muted"]))
        else:
            result.append(KeepTogether(head_group + [Spacer(1, 2)]))
            result.append(Paragraph("（截图不可用）", styles["muted"]))
        if frame.ocr_text:
            ocr_label = ParagraphStyle("MRecOcrLabel", parent=styles["frame_label"], textColor=GOLD)
            result.append(Paragraph("OCR", ocr_label))
            result.append(Paragraph(_esc(frame.ocr_text).replace("\n", "<br/>"), styles["frame_text"]))
        if frame.ocr_items and frame.ocr_size:
            layout_lines = layout_text_lines(frame.ocr_items)
            if layout_lines:
                layout_label = ParagraphStyle("MRecOcrLayoutLabel", parent=styles["frame_label"], textColor=GOLD)
                result.append(Paragraph("文字版式", layout_label))
                for layout_line in layout_lines:
                    escaped_line = _esc(layout_line).replace("  ", "&nbsp;&nbsp;")
                    result.append(Paragraph(escaped_line, styles["frame_text"]))
        if frame.vlm_description:
            vlm_label = ParagraphStyle("MRecVlmLabel", parent=styles["frame_label"], textColor=TEAL)
            result.append(Paragraph("画面描述", vlm_label))
            result.append(Paragraph(_esc(frame.vlm_description).replace("\n", "<br/>"), styles["frame_text"]))
        result.append(Spacer(1, 5))
        return result

    def mark_flowables(mark: MarkEvent) -> list[Flowable]:
        text = (
            f'<font color="#B3402E"><b>手动标记 · {format_duration(mark.ts)}</b></font>'
            f'　{_esc(mark.label)}'
        )
        return [KeepTogether([Spacer(1, 3), Paragraph(text, styles["frame_text"]), Spacer(1, 2)])]

    if not document.entries:
        add(Paragraph("暂无逐字稿与截图。", styles["muted"]))
    else:
        for entry in document.entries:
            if entry.kind == "segment" and entry.segment is not None:
                segment = entry.segment
                speaker_color = _speaker_color_for(segment.speaker)
                head = (
                    f'<font color="#6C6A60"><b>[{format_duration(segment.start_ms)} – '
                    f"{format_duration(segment.end_ms)}]</b></font>　"
                    f'<font color="#{speaker_color.hexval()[2:]}"><b>{_esc(speaker_label(segment.speaker))}</b></font>'
                )
                add(Paragraph(head, styles["seg_head"]))
                if segment.text:
                    add(Paragraph(_esc(segment.text).replace("\n", "<br/>"), styles["seg_text"]))
                elif not segment.items:
                    add(Paragraph("（此段没有转写文本）", styles["muted"]))
                for item in segment.items:
                    if isinstance(item, Frame):
                        for flowable in frame_flowables(item):
                            add(flowable)
                    else:
                        for flowable in mark_flowables(item):
                            add(flowable)
            elif entry.kind == "frame" and entry.frame is not None:
                for flowable in frame_flowables(entry.frame):
                    add(flowable)
            elif entry.kind == "mark" and entry.mark is not None:
                for flowable in mark_flowables(entry.mark):
                    add(flowable)

    # ---------- 页脚 ----------
    footer_prefix = "mrec · 会议报告 · 第 " if cjk else "mrec · Meeting Report · "
    footer_suffix = " 页" if cjk else ""

    def draw_footer(canvas: Any, doc: Any) -> None:
        canvas.saveState()
        canvas.setStrokeColor(RULE)
        canvas.setLineWidth(0.4)
        canvas.line(left_margin, 1.55 * cm, page_width - right_margin, 1.55 * cm)
        canvas.setFont(regular_font, 8)
        canvas.setFillColor(MUTED)
        footer_text = f"{footer_prefix}{doc.page}{footer_suffix}"
        canvas.drawCentredString(page_width / 2.0, 1.02 * cm, footer_text)
        canvas.restoreState()

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=left_margin,
        rightMargin=right_margin,
        topMargin=top_margin,
        bottomMargin=bottom_margin,
        title=document.title,
        author="mrec",
        subject="会议报告",
        creator="mrec report builder",
    )
    doc.build(story, onFirstPage=draw_footer, onLaterPages=draw_footer)
    return buffer.getvalue()
