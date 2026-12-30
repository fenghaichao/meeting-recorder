"""OCR 文字块的行聚类与版式近似（Markdown / DOCX / PDF 共用）。"""

from __future__ import annotations

import statistics
from typing import Sequence

from .model import OcrBlock


def cluster_ocr_lines(items: Sequence[OcrBlock]) -> list[list[OcrBlock]]:
    """按 y 中心把文字块聚类为视觉行，行按 y 排序、行内按 x 排序。"""

    blocks = [block for block in items if block.w > 0 and block.h > 0 and block.text.strip()]
    if not blocks:
        return []
    tolerance = 0.6 * statistics.median(block.h for block in blocks)
    lines: list[list[OcrBlock]] = []
    centers: list[float] = []
    for block in sorted(blocks, key=lambda item: (item.y + item.h / 2.0, item.x)):
        center = block.y + block.h / 2.0
        target: int | None = None
        for index, line_center in enumerate(centers):
            if abs(center - line_center) <= tolerance:
                target = index
                break
        if target is None:
            lines.append([block])
            centers.append(center)
        else:
            lines[target].append(block)
            centers[target] = sum(item.y + item.h / 2.0 for item in lines[target]) / len(lines[target])
    order = sorted(range(len(lines)), key=lambda index: centers[index])
    return [sorted(lines[index], key=lambda item: item.x) for index in order]


def layout_text_lines(items: Sequence[OcrBlock]) -> list[str]:
    """把聚类后的视觉行渲染为文本：行内块以两个空格连接。"""

    lines: list[str] = []
    for line in cluster_ocr_lines(items):
        parts = [block.text.replace("\r", " ").replace("\n", " ").strip() for block in line]
        text = "  ".join(part for part in parts if part)
        if text:
            lines.append(text)
    return lines
