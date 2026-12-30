"""Word 报告渲染（report.docx）；python-docx 为可选依赖，在调用时才导入。"""

from __future__ import annotations

import io
import re
from typing import Any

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


def render_docx(document: ReportDocument, config: dict[str, Any] | None = None) -> bytes:
    """生成 .docx 字节；python-docx 缺失时抛出 ImportError，由 builder 跳过该格式。"""
    from docx import Document
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Cm, Pt, RGBColor

    report_config = config.get("report") if isinstance(config, dict) and isinstance(config.get("report"), dict) else {}
    font_name = str(report_config.get("docx_font") or report_config.get("font_name") or "Microsoft YaHei")
    mono_font = "Consolas"

    INK = RGBColor(0x1D, 0x24, 0x21)
    INK_SOFT = RGBColor(0x3C, 0x43, 0x3E)
    MUTED = RGBColor(0x6C, 0x6A, 0x60)
    ACCENT = RGBColor(0xB3, 0x40, 0x2E)
    TEAL = RGBColor(0x2F, 0x5D, 0x57)
    GOLD = RGBColor(0x8A, 0x5A, 0x1C)
    SPEAKER_COLORS = {"me": TEAL, "other": GOLD, "unknown": MUTED}
    DIARIZE_COLORS = [
        TEAL,
        GOLD,
        RGBColor(0x34, 0x48, 0x6E),
        RGBColor(0x6B, 0x35, 0x59),
        RGBColor(0x3C, 0x5A, 0x2C),
        RGBColor(0x7A, 0x38, 0x2C),
    ]

    def _speaker_color_for(speaker: str) -> Any:
        color = SPEAKER_COLORS.get(speaker)
        if color is not None:
            return color
        palette = speaker_diarize_index(speaker)
        if palette is not None:
            return DIARIZE_COLORS[palette]
        return MUTED

    doc = Document()
    section = doc.sections[0]
    section.page_width = Cm(21.0)
    section.page_height = Cm(29.7)
    section.left_margin = Cm(2.1)
    section.right_margin = Cm(2.1)
    section.top_margin = Cm(2.0)
    section.bottom_margin = Cm(1.9)
    content_width_cm = 16.8

    # ---------- 样式 ----------
    def set_style_font(style: Any, name: str, size: float, bold: bool | None = None, color: RGBColor | None = None) -> None:
        style.font.name = name
        style.font.size = Pt(size)
        if bold is not None:
            style.font.bold = bold
        if color is not None:
            style.font.color.rgb = color
        rpr = style.element.get_or_add_rPr()
        rfonts = rpr.find(qn("w:rFonts"))
        if rfonts is None:
            rfonts = OxmlElement("w:rFonts")
            rpr.append(rfonts)
        for attr in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
            rfonts.set(qn(attr), name)

    normal = doc.styles["Normal"]
    set_style_font(normal, font_name, 10.5, False, INK)
    normal.paragraph_format.line_spacing = 1.36
    normal.paragraph_format.space_after = Pt(5)

    title_style = doc.styles["Title"]
    set_style_font(title_style, font_name, 24, True, INK)
    title_style.paragraph_format.space_after = Pt(8)

    heading1 = doc.styles["Heading 1"]
    set_style_font(heading1, font_name, 16, True, INK)
    heading1.paragraph_format.space_before = Pt(18)
    heading1.paragraph_format.space_after = Pt(8)
    heading1.paragraph_format.keep_with_next = True

    heading2 = doc.styles["Heading 2"]
    set_style_font(heading2, font_name, 12, True, INK)
    heading2.paragraph_format.space_before = Pt(11)
    heading2.paragraph_format.space_after = Pt(4)
    heading2.paragraph_format.keep_with_next = True

    heading3 = doc.styles["Heading 3"]
    set_style_font(heading3, font_name, 10.5, True, INK_SOFT)
    heading3.paragraph_format.space_before = Pt(8)
    heading3.paragraph_format.space_after = Pt(2)
    heading3.paragraph_format.keep_with_next = True

    for list_style_name in ("List Bullet", "List Number"):
        try:
            list_style = doc.styles[list_style_name]
            set_style_font(list_style, font_name, 10.5, False, INK_SOFT)
            list_style.paragraph_format.space_after = Pt(3)
            list_style.paragraph_format.line_spacing = 1.34
        except KeyError:
            pass

    # ---------- 基础写入工具 ----------
    def style_run(run: Any, *, size: float | None = None, bold: bool = False, color: RGBColor | None = None,
                  italic: bool = False, font: str | None = None) -> Any:
        chosen = font or font_name
        run.font.name = chosen
        run._element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), font_name if chosen == mono_font else chosen)
        if size is not None:
            run.font.size = Pt(size)
        run.bold = bold
        run.italic = italic
        if color is not None:
            run.font.color.rgb = color
        return run

    def add_text_runs(paragraph: Any, text: str, *, size: float | None = None, bold: bool = False,
                      color: RGBColor | None = None, italic: bool = False, font: str | None = None) -> None:
        if text is None:
            return
        lines = str(text).replace("\r\n", "\n").replace("\r", "\n").split("\n")
        for index, line in enumerate(lines):
            if index:
                paragraph.add_run().add_break()
            if line:
                style_run(paragraph.add_run(line), size=size, bold=bold, color=color, italic=italic, font=font)

    def para(text: str = "", *, style: str | None = None, size: float = 10.5, bold: bool = False,
             color: RGBColor | None = INK, italic: bool = False, space_before: float | None = None,
             space_after: float | None = None, keep_with_next: bool = False, align: Any = None) -> Any:
        paragraph = doc.add_paragraph(style=style)
        add_text_runs(paragraph, text, size=size, bold=bold, color=color, italic=italic)
        fmt = paragraph.paragraph_format
        if space_before is not None:
            fmt.space_before = Pt(space_before)
        if space_after is not None:
            fmt.space_after = Pt(space_after)
        if keep_with_next:
            fmt.keep_with_next = True
        if align is not None:
            paragraph.alignment = align
        return paragraph

    def add_bottom_border(paragraph: Any, color: str = "D9D0C0", size: str = "6") -> None:
        ppr = paragraph._p.get_or_add_pPr()
        pbdr = OxmlElement("w:pBdr")
        bottom = OxmlElement("w:bottom")
        bottom.set(qn("w:val"), "single")
        bottom.set(qn("w:sz"), size)
        bottom.set(qn("w:space"), "4")
        bottom.set(qn("w:color"), color)
        pbdr.append(bottom)
        ppr.append(pbdr)

    def shade_cell(cell: Any, fill: str) -> None:
        tcpr = cell._tc.get_or_add_tcPr()
        shading = OxmlElement("w:shd")
        shading.set(qn("w:val"), "clear")
        shading.set(qn("w:color"), "auto")
        shading.set(qn("w:fill"), fill)
        tcpr.append(shading)

    def inline_runs(paragraph: Any, text: str, *, size: float = 10.5, color: RGBColor | None = INK_SOFT,
                    base_bold: bool = False) -> None:
        """处理 **粗体** 与 `行内代码` 的轻量 Markdown 行内文本。"""
        for token in re.split(r"(\*\*.+?\*\*|`[^`]+`)", text):
            if not token:
                continue
            if token.startswith("**") and token.endswith("**") and len(token) >= 4:
                add_text_runs(paragraph, token[2:-2], size=size, bold=True, color=INK)
            elif token.startswith("`") and token.endswith("`") and len(token) >= 2:
                add_text_runs(paragraph, token[1:-1], size=size - 0.5, color=INK, font=mono_font)
            else:
                add_text_runs(paragraph, token, size=size, bold=base_bold, color=color)

    def add_markdown(text: str) -> None:
        """把 summary.md 转成 Word 段落（标题/列表/粗体/行内代码/代码块）。"""
        lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        paragraph_buffer: list[str] = []
        in_code = False
        code_lines: list[str] = []

        def flush_paragraph() -> None:
            nonlocal paragraph_buffer
            if paragraph_buffer:
                paragraph = doc.add_paragraph()
                paragraph.paragraph_format.space_after = Pt(4)
                inline_runs(paragraph, "\n".join(paragraph_buffer))
                paragraph_buffer = []

        def flush_code() -> None:
            nonlocal code_lines
            if code_lines:
                for line in code_lines:
                    p = doc.add_paragraph()
                    p.paragraph_format.space_after = Pt(1)
                    p.paragraph_format.line_spacing = 1.15
                    style_run(p.add_run(line if line else " "), size=9, color=INK_SOFT, font=mono_font)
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
            heading = re.match(r"^(#{1,6})\s+(.*)$", stripped)
            if heading:
                flush_paragraph()
                level = min(3, len(heading.group(1)))
                p = doc.add_paragraph(style=f"Heading {level}")
                inline_runs(p, heading.group(2), size=16 if level == 1 else (12 if level == 2 else 10.5), color=INK, base_bold=True)
                continue
            bullet = re.match(r"^[-*+]\s+(.*)$", stripped)
            numbered = re.match(r"^\d+[.)]\s+(.*)$", stripped)
            if bullet or numbered:
                flush_paragraph()
                style_name = "List Number" if numbered else "List Bullet"
                try:
                    p = doc.add_paragraph(style=style_name)
                except KeyError:
                    p = doc.add_paragraph()
                    add_text_runs(p, "• " if bullet else "", size=10.5, color=INK_SOFT)
                inline_runs(p, (bullet or numbered).group(1))
                continue
            paragraph_buffer.append(stripped)
        flush_paragraph()
        if in_code or code_lines:
            flush_code()

    def heading(text: str, level: int = 1) -> Any:
        paragraph = doc.add_paragraph(style=f"Heading {min(3, level)}")
        add_text_runs(paragraph, text, size=16 if level == 1 else (12 if level == 2 else 10.5), bold=True, color=INK)
        if level == 1:
            add_bottom_border(paragraph, color="1D2421", size="8")
        return paragraph

    def add_image(path: Any, max_height_cm: float = 11.5) -> bool:
        width_cm = content_width_cm - 0.6
        try:
            from PIL import Image

            with Image.open(path) as image:
                width_px, height_px = image.size
            if width_px > 0 and height_px > 0:
                width_cm = min(width_cm, max_height_cm * width_px / height_px)
        except Exception:
            pass
        try:
            doc.add_picture(str(path), width=Cm(width_cm))
            picture_paragraph = doc.paragraphs[-1]
            picture_paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
            picture_paragraph.paragraph_format.space_before = Pt(3)
            picture_paragraph.paragraph_format.space_after = Pt(5)
            return True
        except Exception:
            return False

    # ---------- 报头 ----------
    kicker = doc.add_paragraph()
    kicker.paragraph_format.space_after = Pt(2)
    style_run(kicker.add_run("MEETING NOTES · 会议记录"), size=8.5, bold=True, color=ACCENT)

    title_paragraph = doc.add_paragraph(style="Title")
    add_text_runs(title_paragraph, document.title, size=24, bold=True, color=INK)

    status_label, _ = status_info(document.status)
    meta_bits: list[str] = []
    if document.created_at:
        meta_bits.append(f"会议时间：{format_created_at(document.created_at)}")
    meta_bits.append(f"时长：{format_duration(document.duration_ms)}")
    meta_bits.append(f"状态：{status_label}")
    meta = doc.add_paragraph()
    meta.paragraph_format.space_after = Pt(2)
    style_run(meta.add_run("　｜　".join(meta_bits)), size=9, color=MUTED)

    precision = precision_label(document.transcript_precision)
    counts_line = f"逐字稿 {len(document.segments)} 段" + (f"（{precision}）" if precision else "")
    counts_line += f"　｜　画面 {len(document.frames)} 张　｜　手动标记 {document.manual_count} 处"
    counts_paragraph = doc.add_paragraph()
    counts_paragraph.paragraph_format.space_after = Pt(4)
    style_run(counts_paragraph.add_run(counts_line), size=9, color=MUTED)

    if document.error:
        error_paragraph = doc.add_paragraph()
        error_paragraph.paragraph_format.space_before = Pt(4)
        error_paragraph.paragraph_format.space_after = Pt(6)
        style_run(error_paragraph.add_run("处理提示："), size=9.5, bold=True, color=ACCENT)
        style_run(error_paragraph.add_run(document.error), size=9.5, color=ACCENT)

    # ---------- 智能纪要 ----------
    heading("智能纪要", 1)
    summary = document.summary

    def add_keyframes() -> None:
        heading("关键帧索引", 2)
        if not document.keyframes:
            para("暂无关键帧。手动标记与纪要提到的关键画面会自动汇总在这里。", size=9.5, italic=True, color=MUTED)
            return
        for keyframe in document.keyframes:
            p = doc.add_paragraph()
            fmt = p.paragraph_format
            fmt.space_after = Pt(2)
            fmt.left_indent = Cm(0.2)
            style_run(p.add_run(f"{keyframe.index:02d}"), size=9, bold=True, color=ACCENT)
            if keyframe.time_label:
                style_run(p.add_run(f"  {keyframe.time_label}  "), size=9.5, bold=True, color=INK, font=mono_font)
            else:
                style_run(p.add_run("  "), size=9.5)
            style_run(p.add_run(keyframe.label), size=10, color=INK_SOFT)
            if keyframe.is_manual:
                style_run(p.add_run("  （手动标记）"), size=9, bold=True, color=ACCENT)

    if summary.raw_markdown:
        add_markdown(summary.raw_markdown)
        add_keyframes()
    elif not summary.structured:
        para(EMPTY_SUMMARY_NOTE, size=10, italic=True, color=MUTED)
        add_keyframes()
    else:
        if summary.overview:
            heading("概述", 2)
            para(summary.overview, color=INK_SOFT)
        if summary.conclusion:
            heading("结论", 2)
            para(summary.conclusion, color=INK, bold=False)
        if summary.topics:
            heading("议题", 2)
            for index, topic in enumerate(summary.topics, start=1):
                if topic.title:
                    p = doc.add_paragraph(style="Heading 3")
                    add_text_runs(p, f"{index}. {topic.title}", size=10.5, bold=True, color=INK)
                if topic.summary:
                    para(topic.summary, color=INK_SOFT)
        if summary.decisions:
            heading("决议", 2)
            for decision in summary.decisions:
                p = doc.add_paragraph(style="List Bullet")
                add_text_runs(p, decision, size=10.5, color=INK_SOFT)
        if summary.todos:
            heading("待办", 2)
            table = doc.add_table(rows=1, cols=3)
            table.alignment = WD_TABLE_ALIGNMENT.CENTER
            table.autofit = False
            try:
                table.style = "Table Grid"
            except Exception:
                pass
            widths = (Cm(8.4), Cm(3.8), Cm(4.6))
            headers = ("待办事项", "负责人", "截止时间")
            header_cells = table.rows[0].cells
            for index, (cell, label) in enumerate(zip(header_cells, headers)):
                cell.width = widths[index]
                shade_cell(cell, "1D2421")
                p = cell.paragraphs[0]
                p.paragraph_format.space_after = Pt(1)
                style_run(p.add_run(label), size=9, bold=True, color=RGBColor(0xFF, 0xFD, 0xF8))
            for todo in summary.todos:
                cells = table.add_row().cells
                values = (todo.task or "—", todo.owner or "—", todo.due or "—")
                for index, (cell, value) in enumerate(zip(cells, values)):
                    cell.width = widths[index]
                    p = cell.paragraphs[0]
                    p.paragraph_format.space_after = Pt(1)
                    p.paragraph_format.line_spacing = 1.25
                    style_run(
                        p.add_run(value),
                        size=9.5,
                        color=ACCENT if (index == 2 and todo.due) else INK_SOFT,
                        font=mono_font if (index == 2 and todo.due) else None,
                    )
            para("", space_after=2)
        if summary.risks:
            heading("风险", 2)
            for risk in summary.risks:
                p = doc.add_paragraph(style="List Bullet")
                add_text_runs(p, risk, size=10.5, color=INK_SOFT)
        if summary.open_questions:
            heading("未决问题", 2)
            for question in summary.open_questions:
                p = doc.add_paragraph(style="List Number")
                add_text_runs(p, question, size=10.5, color=INK_SOFT)
        add_keyframes()

    # ---------- 时间轴 ----------
    heading("时间轴", 1)

    def add_frame(frame: Frame) -> None:
        bits = [format_duration(frame.ts), source_label(frame.source)]
        if frame.frame_type:
            bits.append(frame_type_label(frame.frame_type))
        caption = "画面 · " + " · ".join(bit for bit in bits if bit)
        p = doc.add_paragraph()
        fmt = p.paragraph_format
        fmt.space_before = Pt(9)
        fmt.space_after = Pt(2)
        fmt.keep_with_next = True
        style_run(p.add_run(caption), size=10.5, bold=True, color=ACCENT if frame.is_manual else INK)
        if frame.is_manual:
            style_run(p.add_run("  【手动标记】"), size=9, bold=True, color=ACCENT)
        if frame.reasons:
            reason_paragraph = doc.add_paragraph()
            reason_paragraph.paragraph_format.space_after = Pt(2)
            reason_paragraph.paragraph_format.keep_with_next = True
            style_run(reason_paragraph.add_run("触发原因：" + "；".join(frame.reasons)), size=8.5, italic=True, color=MUTED)
        if frame.exists and frame.disk_path is not None:
            if not add_image(frame.disk_path):
                para("（截图不可用：无法嵌入图片）", size=9.5, italic=True, color=MUTED)
        else:
            para("（截图不可用）", size=9.5, italic=True, color=MUTED)
        if frame.ocr_text:
            label_paragraph = doc.add_paragraph()
            label_paragraph.paragraph_format.space_before = Pt(3)
            label_paragraph.paragraph_format.space_after = Pt(1)
            label_paragraph.paragraph_format.keep_with_next = True
            style_run(label_paragraph.add_run("OCR"), size=8, bold=True, color=GOLD)
            para(frame.ocr_text, size=9.8, color=INK_SOFT, space_after=4)
        if frame.ocr_items and frame.ocr_size:
            layout_lines = layout_text_lines(frame.ocr_items)
            if layout_lines:
                layout_label = doc.add_paragraph()
                layout_label.paragraph_format.space_before = Pt(2)
                layout_label.paragraph_format.space_after = Pt(1)
                layout_label.paragraph_format.keep_with_next = True
                style_run(layout_label.add_run("文字版式"), size=8, bold=True, color=GOLD)
                for layout_line in layout_lines:
                    para(layout_line, size=9.2, color=INK_SOFT, space_after=1)
        if frame.vlm_description:
            label_paragraph = doc.add_paragraph()
            label_paragraph.paragraph_format.space_before = Pt(3)
            label_paragraph.paragraph_format.space_after = Pt(1)
            label_paragraph.paragraph_format.keep_with_next = True
            style_run(label_paragraph.add_run("画面描述"), size=8, bold=True, color=TEAL)
            para(frame.vlm_description, size=9.8, color=INK_SOFT, space_after=4)

    def add_mark(mark: MarkEvent) -> None:
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(7)
        p.paragraph_format.space_after = Pt(2)
        style_run(p.add_run(f"手动标记 · {format_duration(mark.ts)}"), size=10, bold=True, color=ACCENT)
        style_run(p.add_run("　" + mark.label), size=10, color=INK)

    if not document.entries:
        para("暂无逐字稿与截图。", size=10, italic=True, color=MUTED)
    else:
        for entry in document.entries:
            if entry.kind == "segment" and entry.segment is not None:
                segment = entry.segment
                p = doc.add_paragraph()
                fmt = p.paragraph_format
                fmt.space_before = Pt(12)
                fmt.space_after = Pt(2)
                fmt.keep_with_next = True
                style_run(
                    p.add_run(f"[{format_duration(segment.start_ms)} – {format_duration(segment.end_ms)}]  "),
                    size=9.5,
                    bold=True,
                    color=MUTED,
                    font=mono_font,
                )
                style_run(
                    p.add_run(speaker_label(segment.speaker)),
                    size=9.5,
                    bold=True,
                    color=_speaker_color_for(segment.speaker),
                )
                if segment.text:
                    para(segment.text, size=10.5, color=INK, space_after=3)
                elif not segment.items:
                    para("（此段没有转写文本）", size=9.5, italic=True, color=MUTED)
                for item in segment.items:
                    if isinstance(item, Frame):
                        add_frame(item)
                    else:
                        add_mark(item)
            elif entry.kind == "frame" and entry.frame is not None:
                add_frame(entry.frame)
            elif entry.kind == "mark" and entry.mark is not None:
                add_mark(entry.mark)

    # ---------- 页脚与属性 ----------
    footer_paragraph = section.footer.paragraphs[0]
    footer_paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    style_run(footer_paragraph.add_run("mrec · 会议报告 · 本地离线生成"), size=8, color=MUTED)

    properties = doc.core_properties
    properties.title = document.title
    properties.author = "mrec"
    properties.subject = "会议报告"
    properties.comments = "由本地会议记录器离线生成"

    buffer = io.BytesIO()
    doc.save(buffer)
    return buffer.getvalue()
