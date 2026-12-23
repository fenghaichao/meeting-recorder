"""静态会议报告构建器：HTML / 单文件 HTML / Markdown / Word / PDF。

所有输出写入会话根目录，文件名固定：
- report.html（引用相对路径 frames/...）
- export.html（图片 base64 内嵌的单文件版本）
- report.md
- report.docx（可选依赖 python-docx）
- report.pdf（可选依赖 reportlab）

不访问网络、不加载外部 CDN/字体/脚本，也不修改会话元数据或管线状态。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from mrec.core.session import SessionStore

from .html_render import render_report_html
from .markdown_render import render_markdown
from .model import ReportDocument, load_report_document

logger = logging.getLogger(__name__)


class ReportBuilder:
    """从 SessionStore 的会话目录读取素材并生成离线报告。"""

    def __init__(self, store: SessionStore, config: dict | None = None) -> None:
        self.store = store
        self.config: dict[str, Any] = dict(config) if isinstance(config, dict) else {}

    def build(self, session_id: str) -> dict[str, str]:
        """生成会话报告，返回已写入文件的绝对路径映射。

        必需输出（`html` / `export_html` / `md`）若失败会抛出异常；可选的
        `docx` / `pdf` 在依赖不可用或渲染失败时跳过对应键，不影响其余输出。
        """
        session_dir = Path(self.store.session_dir(session_id)).resolve()
        document: ReportDocument = load_report_document(self.store, session_id)
        session_dir.mkdir(parents=True, exist_ok=True)

        outputs: dict[str, str] = {}

        def write_output(key: str, filename: str, data: bytes) -> None:
            target = (session_dir / filename).resolve()
            # 固定文件名只落在会话目录内；防御性校验，避免任何意外越界。
            if target.parent != session_dir:
                raise ValueError(f"报告输出路径越界：{filename}")
            self._write_atomic(target, data)
            outputs[key] = str(target)

        write_output("html", "report.html", render_report_html(document, inline_images=False).encode("utf-8"))
        write_output("export_html", "export.html", render_report_html(document, inline_images=True).encode("utf-8"))
        write_output("md", "report.md", render_markdown(document).encode("utf-8"))

        # 可选格式：延迟导入，缺失依赖或渲染异常时跳过，不拖垮主报告。
        try:
            from .docx_render import render_docx
        except Exception as exc:  # pragma: no cover - 取决于环境是否安装 python-docx
            logger.info("跳过 DOCX 报告（python-docx 不可用）：%s", exc)
        else:
            try:
                write_output("docx", "report.docx", render_docx(document, self.config))
            except Exception:
                logger.warning("生成 DOCX 报告失败，已跳过 report.docx", exc_info=True)

        try:
            from .pdf_render import render_pdf
        except Exception as exc:  # pragma: no cover - 取决于环境是否安装 reportlab
            logger.info("跳过 PDF 报告（reportlab 不可用）：%s", exc)
        else:
            try:
                write_output("pdf", "report.pdf", render_pdf(document, self.config))
            except Exception:
                logger.warning("生成 PDF 报告失败，已跳过 report.pdf", exc_info=True)

        return outputs

    def _write_atomic(self, target: Path, data: bytes) -> None:
        """优先复用 SessionStore 的原子写；自定义 store 时退回本地实现。"""
        atomic = getattr(self.store, "atomic_write_bytes", None)
        if callable(atomic):
            atomic(target, data)
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        try:
            with open(temp, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, target)
        finally:
            try:
                if temp.exists():
                    temp.unlink()
            except OSError:
                pass


__all__ = ["ReportBuilder"]
