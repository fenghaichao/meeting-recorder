"""报告子系统测试：全部使用 tmp_path 与合成数据，不访问网络。"""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest
from PIL import Image

from mrec.core.session import SessionNotFound, SessionStore
from mrec.report import ReportBuilder

HAS_DOCX = importlib.util.find_spec("docx") is not None
HAS_REPORTLAB = importlib.util.find_spec("reportlab") is not None


def _make_image(path: Path, color: tuple[int, int, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (320, 180), color).save(path, format="JPEG")


def _new_session(tmp_path: Path, title: str = "产品周会"):
    store = SessionStore(tmp_path / "data")
    meta = store.create_session(1_700_000_000_000, title)
    session_id = meta["id"]
    directory = store.session_dir(session_id)
    return store, session_id, directory


def _finish_meta(store: SessionStore, session_id: str, **updates) -> None:
    meta = store.read_meta(session_id)
    meta.update({"status": "done", "duration_ms": 65000, "error": None})
    meta.update(updates)
    store.write_meta(session_id, meta)


def _write_full_fixture(store: SessionStore, session_id: str, directory: Path) -> None:
    _finish_meta(store, session_id)
    _make_image(directory / "frames" / "whiteboard.jpg", (214, 204, 186))
    _make_image(directory / "frames" / "manual.jpg", (164, 68, 56))

    # 故意乱序，报告需要按 start_ms 排序。
    store.write_json(
        directory / "transcript.json",
        {
            "precision": "segment",
            "segments": [
                {"start_ms": 45000, "end_ms": 60000, "speaker": "unknown", "text": "第三段：确认下一步行动。"},
                {"start_ms": 2000, "end_ms": 8000, "speaker": "me", "text": "第一段：大家早上好，今天讨论发布计划。"},
                {"start_ms": 10000, "end_ms": 30000, "speaker": "other", "text": "第二段：我们需要先完成离线报告。"},
            ],
        },
    )
    store.write_json(
        directory / "frames_ai.json",
        {
            "frames": [
                {
                    "id": "f1",
                    "ts": 4000,
                    "file": "frames/whiteboard.jpg",
                    "source": "ai",
                    "reasons": ["场景切换"],
                    "ocr_text": "OKR 目标：Q4 发布",
                    "vlm_description": "白板上的季度目标",
                    "frame_type": "slide",
                },
                {
                    "id": "f2",
                    "ts": 12000,
                    "file": "frames/manual.jpg",
                    "source": "manual",
                    "reasons": ["手动标记：预算确认"],
                    "ocr_text": "",
                    "vlm_description": "记录预算结论的白板",
                    "frame_type": "manual",
                },
                {
                    "id": "f3",
                    "ts": 1000,
                    "file": "frames/whiteboard.jpg",
                    "source": "ai",
                    "reasons": ["开场画面"],
                    "ocr_text": "欢迎",
                    "vlm_description": "开场幻灯片",
                    "frame_type": "slide",
                },
                {
                    "id": "f4",
                    "ts": 35000,
                    "file": "frames/whiteboard.jpg",
                    "source": "ai",
                    "reasons": ["过渡画面"],
                    "ocr_text": "",
                    "vlm_description": "讨论间隙的画面",
                    "frame_type": "scene",
                },
            ]
        },
    )
    store.write_json(
        directory / "summary.json",
        {
            "overview": "本次会议聚焦离线报告与发布节奏。",
            "conclusion": "离线报告方案通过，按计划发布。",
            "topics": [
                "离线报告：完成 HTML、Markdown、Word 与 PDF。",
                {"title": "发布节奏", "summary": "下周完成联调。"},
            ],
            "decisions": ["采用双栏编辑排版", {"text": "手动标记始终高亮"}],
            "todos": [
                {"task": "完成报告导出", "owner": "小王", "due": "周五"},
                "补充回归测试",
            ],
            "risks": ["可选依赖缺失时需降级"],
            "open_questions": ["是否需要额外导出 PPT？"],
            "keyframes": [
                {"id": "f2", "reason": "手动标记的关键画面"},
                {"ts": 35000, "reason": "过渡画面"},
            ],
        },
    )
    # frames_ai.json 里没有的事实记录也应作为回退帧出现在时间轴里。
    store.append_jsonl(
        session_id,
        "frames.jsonl",
        {
            "id": "f5",
            "ts": 47000,
            "file": "frames/whiteboard.jpg",
            "source": "ai",
            "reasons": ["事实回退记录"],
        },
    )
    store.append_jsonl(
        session_id,
        "marks.jsonl",
        {"id": "m1", "ts": 5000, "kind": "mark", "label": "重点：预算确认"},
    )


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _segment_block(html: str, dom_id: str) -> str:
    match = re.search(
        rf'<article class="tl-entry tl-segment" id="{re.escape(dom_id)}".*?</article>',
        html,
        re.S,
    )
    assert match, f"找不到时间段 {dom_id}"
    return match.group(0)


def test_build_full_report_creates_all_available_outputs(tmp_path: Path) -> None:
    store, session_id, directory = _new_session(tmp_path)
    _write_full_fixture(store, session_id, directory)

    outputs = ReportBuilder(store).build(session_id)

    for key in ("html", "export_html", "md"):
        assert key in outputs
    if HAS_DOCX:
        assert "docx" in outputs
    else:
        assert "docx" not in outputs
    if HAS_REPORTLAB:
        assert "pdf" in outputs
    else:
        assert "pdf" not in outputs

    expected_names = {
        "html": "report.html",
        "export_html": "export.html",
        "md": "report.md",
        "docx": "report.docx",
        "pdf": "report.pdf",
    }
    for key, path_string in outputs.items():
        path = Path(path_string)
        assert path.is_absolute()
        assert path == (directory / expected_names[key]).resolve()
        assert path.is_file() and path.stat().st_size > 0

    report_html = _read(Path(outputs["html"]))
    export_html = _read(Path(outputs["export_html"]))
    report_md = _read(Path(outputs["md"]))

    assert "产品周会" in report_html
    assert "离线报告方案通过，按计划发布。" in report_html
    assert "完成报告导出" in report_html and "小王" in report_html and "周五" in report_html
    assert "是否需要额外导出 PPT？" in report_html
    assert "第三段：确认下一步行动。" in report_html
    assert "OKR 目标：Q4 发布" in report_html
    assert "白板上的季度目标" in report_html

    # report.html 用相对 frames/ 路径；export.html 全部内嵌为 data:image。
    assert 'src="frames/whiteboard.jpg"' in report_html
    assert 'src="frames/manual.jpg"' in report_html
    assert "src=\"data:image/jpeg;base64," in export_html
    assert 'src="frames/' not in export_html
    assert "data:image/jpeg;base64," in export_html

    # 报告内容与导出链接。
    for link in ('href="report.md"', 'href="report.docx"', 'href="report.pdf"', 'href="export.html"'):
        assert link in report_html
    assert "# 产品周会" in report_md or "产品周会" in report_md
    assert "离线报告方案通过，按计划发布。" in report_md
    assert "frames/whiteboard.jpg" in report_md
    assert "完成报告导出" in report_md

    # 交互 UI 与可访问结构。
    for marker in (
        'id="search-input"',
        'id="search-count"',
        'id="lightbox"',
        'id="lightbox-close"',
        'id="expand-all"',
        'id="collapse-all"',
        'class="kf-link"',
        "data-lightbox",
    ):
        assert marker in report_html, f"缺少交互标记：{marker}"
    assert '<details class="segment" open>' in report_html
    assert "data-target=" in report_html

    if HAS_DOCX:
        docx_bytes = Path(outputs["docx"]).read_bytes()
        assert docx_bytes[:2] == b"PK"
        assert len(docx_bytes) > 5000
    if HAS_REPORTLAB:
        pdf_bytes = Path(outputs["pdf"]).read_bytes()
        assert pdf_bytes.startswith(b"%PDF-")
        assert len(pdf_bytes) > 5000


def test_html_is_fully_offline_and_has_no_external_resources(tmp_path: Path) -> None:
    store, session_id, directory = _new_session(tmp_path)
    _write_full_fixture(store, session_id, directory)
    outputs = ReportBuilder(store).build(session_id)

    for key in ("html", "export_html"):
        text = _read(Path(outputs[key]))
        assert "http://" not in text
        assert "https://" not in text
        assert not re.search(r"<script[^>]+\bsrc\s*=", text, re.I)
        assert not re.search(r"<link[^>]+\bhref\s*=", text, re.I)
        assert "@import" not in text
        assert "url(http" not in text
        # 所有 img src 只能是相对 frames/ 或 data:image。
        sources = re.findall(r'<img[^>]+\bsrc="([^"]+)"', text)
        assert sources
        for source in sources:
            if key == "html":
                assert source.startswith("frames/"), source
            else:
                assert source.startswith("data:image/"), source


def test_timeline_places_frames_into_segments_and_gaps(tmp_path: Path) -> None:
    store, session_id, directory = _new_session(tmp_path)
    _write_full_fixture(store, session_id, directory)
    outputs = ReportBuilder(store).build(session_id)
    html = _read(Path(outputs["html"]))

    # 乱序输入的逐字稿按时间排序：seg-1 为 2000–8000，seg-2 为 10000–30000，seg-3 为 45000–60000。
    seg1 = _segment_block(html, "tl-seg-1")
    seg2 = _segment_block(html, "tl-seg-2")
    seg3 = _segment_block(html, "tl-seg-3")
    assert "第一段：大家早上好" in seg1
    assert "第二段：我们需要先完成离线报告。" in seg2
    assert "第三段：确认下一步行动。" in seg3

    # 命中活动区间（start_ms <= ts < end_ms）的帧进入对应段。
    assert 'data-frame-id="f1"' in seg1
    assert 'data-frame-id="f2"' in seg2
    assert 'data-frame-id="f3"' not in seg1 + seg2 + seg3
    assert 'data-frame-id="f4"' not in seg1 + seg2 + seg3
    assert 'data-frame-id="f5"' in seg3
    assert "事实回退记录" in seg3
    assert "重点：预算确认" in seg1
    assert 'class="mark-card is-manual"' in seg1

    # 第一段之前的帧排在时间轴最上方；段间空档的帧位于 seg-2 与 seg-3 之间。
    assert html.index('data-frame-id="f3"') < html.index('id="tl-seg-1"')
    assert html.index('id="tl-seg-2"') < html.index('data-frame-id="f4"') < html.index('id="tl-seg-3"')


def test_manual_frame_is_highlighted_and_indexed(tmp_path: Path) -> None:
    store, session_id, directory = _new_session(tmp_path)
    _write_full_fixture(store, session_id, directory)
    outputs = ReportBuilder(store).build(session_id)
    html = _read(Path(outputs["html"]))

    match = re.search(r'<figure class="frame-card is-manual"[^>]*data-frame-id="f2"', html)
    assert match, "source=manual 的帧应带 is-manual 高亮类"
    assert 'class="badge badge-manual">手动标记' in html
    # 关键帧索引应包含手动帧的跳转链接与“手动”徽标。
    assert 'data-target="tl-frame-' in html
    assert '<span class="kf-badge">手动</span>' in html
    assert "手动标记的关键画面" in html
    assert "手动标记：预算确认" in html


def test_xss_payloads_are_escaped_in_html_and_markdown(tmp_path: Path) -> None:
    store, session_id, directory = _new_session(tmp_path, '<script>alert("title")</script> 周会')
    _finish_meta(store, session_id)
    _make_image(directory / "frames" / "ok.jpg", (90, 120, 150))

    title_payload = '<script>alert("title")</script> 周会'
    transcript_payload = '<img src=x onerror=alert(1)> & "quoted"'
    ocr_payload = '</script><script>alert("ocr")</script>'
    vlm_payload = '<svg onload=alert(1)>'
    conclusion_payload = "<script>alert('summary')</script>"
    topic_title_payload = "<b>topic</b>"
    topic_summary_payload = "<iframe src=javascript:alert(1)>"
    todo_payload = '<img src=x onerror=alert(2)>'
    owner_payload = "<script>x</script>"
    due_payload = "<svg/onload=alert(3)>"
    decision_payload = "<script>alert('d')</script>"
    risk_payload = "<b>risk</b>"
    question_payload = "<u>q</u>"
    kf_payload = "<script>kf</script>"

    store.write_json(
        directory / "transcript.json",
        {"precision": "word", "segments": [{"start_ms": 0, "end_ms": 3000, "speaker": "me", "text": transcript_payload}]},
    )
    store.write_json(
        directory / "frames_ai.json",
        {
            "frames": [
                {
                    "id": "evil-path",
                    "ts": 1000,
                    "file": "../../secret.jpg",
                    "source": "ai",
                    "reasons": ["<b>reason</b>"],
                    "ocr_text": ocr_payload,
                    "vlm_description": vlm_payload,
                },
                {
                    "id": "ok",
                    "ts": 1500,
                    "file": "frames/ok.jpg",
                    "source": "ai",
                    "reasons": ["正常截图"],
                },
            ]
        },
    )
    store.write_json(
        directory / "summary.json",
        {
            "conclusion": conclusion_payload,
            "topics": [{"title": topic_title_payload, "summary": topic_summary_payload}],
            "decisions": [decision_payload],
            "todos": [{"task": todo_payload, "owner": owner_payload, "due": due_payload}],
            "risks": [risk_payload],
            "open_questions": [question_payload],
            "keyframes": [{"ts": 0, "reason": kf_payload}],
        },
    )
    # 路径穿越的截图不应被读取或写入；secret.jpg 位于会话目录之外。
    secret = directory.parent.parent / "secret.jpg"
    _make_image(secret, (1, 2, 3))

    outputs = ReportBuilder(store).build(session_id)
    html = _read(Path(outputs["html"]))
    export_html = _read(Path(outputs["export_html"]))
    report_md = _read(Path(outputs["md"]))

    raw_payloads = [
        title_payload,
        transcript_payload,
        ocr_payload,
        vlm_payload,
        conclusion_payload,
        topic_title_payload,
        topic_summary_payload,
        todo_payload,
        owner_payload,
        due_payload,
        decision_payload,
        risk_payload,
        question_payload,
        kf_payload,
    ]
    for payload in raw_payloads:
        assert payload not in html, f"HTML 中出现了未转义的载荷：{payload}"
        assert payload not in export_html, f"export.html 中出现了未转义的载荷：{payload}"
        assert payload not in report_md, f"Markdown 中出现了未转义的载荷：{payload}"

    # 文本仍应可读（被转义而不是丢弃）。
    assert "&lt;script&gt;alert(&quot;title&quot;)&lt;/script&gt; 周会" in html
    assert "&lt;img src=x onerror=alert(1)&gt; &amp; &quot;quoted&quot;" in html
    assert "&lt;svg onload=alert(1)&gt;" in html
    assert "&lt;b&gt;topic&lt;/b&gt;" in html
    assert "&lt;iframe src=javascript:alert(1)&gt;" in html

    # JSON 数据块必须能被 JSON 解析，且不能包含原始 </script> 造成脚本逃逸。
    json_match = re.search(
        r'<script type="application/json" id="report-data">(.*?)</script>',
        html,
        re.S,
    )
    assert json_match
    json_block = json_match.group(1)
    assert "</script>" not in json_block
    data = json.loads(json_block)
    assert data["title"] == title_payload

    # 路径穿越载荷不能进入任何 img src，且越界文件不会被读取为 base64。
    assert "secret.jpg" not in html
    assert "secret.jpg" not in export_html
    assert 'src="../../secret.jpg"' not in html
    assert 'src="frames/../' not in html
    assert "截图不可用" in html
    # 合法帧仍然正常输出。
    assert 'data-frame-id="ok"' in html
    assert 'src="frames/ok.jpg"' in html
    assert "data:image/jpeg;base64," in export_html


def test_build_succeeds_with_meta_only(tmp_path: Path) -> None:
    store, session_id, directory = _new_session(tmp_path, "空会议")
    _finish_meta(store, session_id, duration_ms=0)

    outputs = ReportBuilder(store).build(session_id)

    assert set(outputs) >= {"html", "export_html", "md"}
    for key in ("html", "export_html", "md"):
        path = Path(outputs[key])
        assert path.is_absolute() and path.is_file() and path.stat().st_size > 0
    html = _read(Path(outputs["html"]))
    assert "空会议" in html
    assert "暂无时间轴内容" in html
    assert "暂无纪要" in html
    assert 'src="data:image' not in _read(Path(outputs["export_html"]))
    if HAS_DOCX:
        assert "docx" in outputs and Path(outputs["docx"]).read_bytes()[:2] == b"PK"
    if HAS_REPORTLAB:
        assert "pdf" in outputs and Path(outputs["pdf"]).read_bytes().startswith(b"%PDF-")


def test_summary_markdown_fallback_and_frames_jsonl(tmp_path: Path) -> None:
    store, session_id, directory = _new_session(tmp_path, "手工纪要")
    _finish_meta(store, session_id)
    _make_image(directory / "frames" / "fallback.jpg", (70, 110, 90))

    # 没有 summary.json 时使用 summary.md 原文；frames_ai.json 为裸列表。
    (directory / "summary.md").write_text(
        "## 手工纪要\n\n- **决定**：按计划发布。\n- 待办：补充回归测试。\n",
        encoding="utf-8",
    )
    store.write_json(
        directory / "frames_ai.json",
        [
            {
                "id": "list-frame",
                "ts": 1000,
                "file": "frames/fallback.jpg",
                "source": "ai",
                "reasons": ["列表形式帧"],
                "ocr_text": "手工 OCR",
            }
        ],
    )
    store.append_jsonl(
        session_id,
        "frames.jsonl",
        {"id": "fact-frame", "ts": 2000, "file": "frames/fallback.jpg", "source": "ai", "reasons": ["事实记录帧"]},
    )
    store.append_jsonl(session_id, "marks.jsonl", {"id": "fact-mark", "ts": 3000, "kind": "mark", "label": "事实手动标记"})

    outputs = ReportBuilder(store).build(session_id)
    html = _read(Path(outputs["html"]))

    assert "手工纪要" in html
    assert "按计划发布。" in html
    assert "待办：补充回归测试。" in html
    assert 'data-frame-id="list-frame"' in html
    assert "列表形式帧" in html and "手工 OCR" in html
    assert "事实记录帧" in html
    assert "事实手动标记" in html
    assert 'class="mark-card is-manual"' in html


def test_optional_renderers_failing_are_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, session_id, directory = _new_session(tmp_path)
    _finish_meta(store, session_id)

    import mrec.report.docx_render as docx_render
    import mrec.report.pdf_render as pdf_render

    def unavailable(*args, **kwargs):
        raise ImportError("optional dependency unavailable")

    monkeypatch.setattr(docx_render, "render_docx", unavailable)
    monkeypatch.setattr(pdf_render, "render_pdf", unavailable)

    outputs = ReportBuilder(store).build(session_id)
    assert set(outputs) == {"html", "export_html", "md"}
    assert not (directory / "report.docx").exists()
    assert not (directory / "report.pdf").exists()
    for path_string in outputs.values():
        assert Path(path_string).is_file()


def test_unknown_session_raises(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "data")
    with pytest.raises(SessionNotFound):
        ReportBuilder(store).build("missing-session")


def test_speaker_diarize_labels_and_classes() -> None:
    from mrec.report.model import speaker_class, speaker_label

    assert speaker_label("spk0") == "说话人 1"
    assert speaker_label("spk1") == "说话人 2"
    assert speaker_label("SPK11") == "说话人 12"
    assert speaker_label("me") == "我"
    assert speaker_label("other") == "对方"
    assert speaker_label("unknown") == "未知说话人"
    assert speaker_class("spk0") == "speaker-diarize-0"
    assert speaker_class("spk1") == "speaker-diarize-1"
    assert speaker_class("spk6") == speaker_class("spk0")
    assert speaker_class("me") == "speaker-me"
    assert speaker_class("other") == "speaker-other"


def test_diarized_segments_render_in_all_formats(tmp_path: Path) -> None:
    store, session_id, directory = _new_session(tmp_path)
    _finish_meta(store, session_id)
    store.write_json(
        directory / "transcript.json",
        {
            "precision": "segment",
            "segments": [
                {"start_ms": 0, "end_ms": 3000, "speaker": "spk0", "text": "第一位说话人"},
                {"start_ms": 3000, "end_ms": 6000, "speaker": "SPK1", "text": "第二位说话人"},
            ],
        },
    )

    outputs = ReportBuilder(store).build(session_id)
    report_html = _read(Path(outputs["html"]))
    report_md = _read(Path(outputs["md"]))

    assert "说话人 1" in report_html and "说话人 2" in report_html
    assert "speaker-diarize-0" in report_html and "speaker-diarize-1" in report_html
    assert "说话人 1" in report_md and "说话人 2" in report_md

    from mrec.report.model import load_report_document

    document = load_report_document(store, session_id)
    assert [segment.speaker for segment in document.segments] == ["spk0", "spk1"]
    if HAS_DOCX:
        from mrec.report.docx_render import render_docx

        assert render_docx(document).startswith(b"PK")
    if HAS_REPORTLAB:
        from mrec.report.pdf_render import render_pdf

        assert render_pdf(document).startswith(b"%PDF-")


# ---------------------------------------------------------------------------
# OCR 坐标布局
# ---------------------------------------------------------------------------


def _write_layout_fixture(store: SessionStore, session_id: str, directory: Path) -> None:
    _finish_meta(store, session_id)
    _make_image(directory / "frames" / "layout.jpg", (238, 238, 238))
    store.write_json(
        directory / "frames_ai.json",
        {
            "frames": [
                {
                    "id": "layout",
                    "ts": 4000,
                    "file": "frames/layout.jpg",
                    "source": "ai",
                    "reasons": ["坐标帧"],
                    "ocr_text": "A1  A2\nB1  B2",
                    "vlm_description": "带坐标的幻灯片",
                    "frame_type": "slide",
                    "ocr_size": [1920, 1080],
                    "ocr_items": [
                        {"text": "B2", "box": [960, 540, 192, 54], "score": 0.91},
                        {"text": "A1", "box": [192, 108, 480, 108], "score": 0.95},
                        {"text": "坏块", "box": [10, 10, 0, 20], "score": 0.5},
                        {"text": "B1", "box": [96, 540, 384, 54], "score": 0.93},
                        {"text": "A2", "box": [960, 104, 192, 108], "score": 0.9},
                    ],
                },
                {
                    "id": "old-frame",
                    "ts": 12000,
                    "file": "frames/layout.jpg",
                    "source": "ai",
                    "reasons": ["旧格式帧"],
                    "ocr_text": "旧帧只有文字",
                    "ocr_items": [{"text": "无效尺寸块", "box": [10, 10, 100, 20], "score": 0.9}],
                    "ocr_size": [0, 1080],
                },
            ]
        },
    )
    store.write_json(
        directory / "summary.json",
        {
            "overview": "验证 OCR 坐标布局。",
            "conclusion": "布局画布可用。",
            "keyframes": [{"id": "layout", "reason": "坐标帧"}],
        },
    )


def test_layout_cluster_orders_visual_rows_and_columns() -> None:
    from mrec.report.layout import cluster_ocr_lines, layout_text_lines
    from mrec.report.model import OcrBlock

    blocks = [
        OcrBlock(text="B2", x=150, y=302, w=100, h=40),
        OcrBlock(text="A1", x=10, y=100, w=100, h=40),
        OcrBlock(text="B1", x=20, y=300, w=100, h=40),
        OcrBlock(text="A2", x=300, y=104, w=100, h=40),
    ]
    lines = cluster_ocr_lines(blocks)
    assert [[block.text for block in line] for line in lines] == [["A1", "A2"], ["B1", "B2"]]
    assert layout_text_lines(blocks) == ["A1  A2", "B1  B2"]
    assert layout_text_lines([]) == []
    # y 中心差距超过容差（0.6 × 40 = 24）时拆成新行。
    separated = [
        OcrBlock(text="上", x=0, y=100, w=80, h=40),
        OcrBlock(text="下", x=0, y=146, w=80, h=40),
    ]
    assert layout_text_lines(separated) == ["上", "下"]


def test_report_model_reads_ocr_items_and_skips_bad_data(tmp_path: Path) -> None:
    from mrec.report.model import OcrBlock, load_report_document

    store, session_id, directory = _new_session(tmp_path, "坐标模型")
    _write_layout_fixture(store, session_id, directory)
    store.write_json(
        directory / "frames_ai.json",
        {
            "frames": [
                {
                    "id": "layout",
                    "ts": 1000,
                    "file": "frames/layout.jpg",
                    "ocr_text": "标题\n正文\n坏数据",
                    "ocr_size": [1920, 1080],
                    "ocr_items": [
                        {"text": "标题", "box": [192, 108, 480, 54], "score": 0.97},
                        {"text": "正文", "box": [960, 540, 300, 40]},
                        {"text": "负坐标", "box": [-1, 10, 100, 20], "score": 0.8},
                        {"text": "零尺寸", "box": [10, 10, 0, 20], "score": 0.8},
                        {"text": "非数值", "box": [10, 10, "x", 20], "score": 0.8},
                        {"text": "", "box": [10, 10, 100, 20], "score": 0.8},
                    ],
                },
                {
                    "id": "bad-size",
                    "ts": 2000,
                    "file": "frames/layout.jpg",
                    "ocr_text": "尺寸坏了",
                    "ocr_size": [1920, -1],
                    "ocr_items": [{"text": "不应渲染", "box": [10, 10, 100, 20], "score": 0.9}],
                },
            ]
        },
    )
    document = load_report_document(store, session_id)
    first, second = document.frames
    assert first.ocr_size == (1920.0, 1080.0)
    assert first.ocr_items == [
        OcrBlock(text="标题", x=192.0, y=108.0, w=480.0, h=54.0, score=0.97),
        OcrBlock(text="正文", x=960.0, y=540.0, w=300.0, h=40.0, score=None),
    ]
    assert second.ocr_size is None and second.ocr_items == []


def test_html_renders_ocr_canvas_with_percentages_and_keeps_plain_ocr(tmp_path: Path) -> None:
    store, session_id, directory = _new_session(tmp_path, "坐标画布")
    _write_layout_fixture(store, session_id, directory)

    outputs = ReportBuilder(store).build(session_id)
    report_html = _read(Path(outputs["html"]))
    export_html = _read(Path(outputs["export_html"]))

    for html in (report_html, export_html):
        assert html.count('class="ocr-layout"') == 1
        layout_tag = re.search(r'<details class="ocr-layout"[^>]*>', html)
        assert layout_tag and layout_tag.group(0) == '<details class="ocr-layout">'
        assert html.count('class="ocr-block searchable"') == 4
        assert "<summary class=\"ocr-layout-head\"><span>按原图布局</span>" in html
        assert "aspect-ratio:1920 / 1080;" in html
        assert 'class="ocr-layout-canvas"' in html
        assert "container-type: inline-size" in html
        assert "max(8px," in html and "cqw)" in html
        assert "overflow: hidden;" in html
        # 百分比坐标由原图像素换算而来（A1: x=192/1920, y=108/1080）。
        assert "left:10.000%;top:10.000%;width:25.000%;height:10.000%" in html
        assert "left:50.000%;top:50.000%;width:10.000%;height:5.000%" in html
        assert "left:5.000%;top:50.000%;width:20.000%;height:5.000%" in html
        assert "left:50.000%;top:9.630%;width:10.000%;height:10.000%" in html
        # 纯文本 OCR 列表与旧帧仍保留。
        assert '<details class="frame-text ocr">' in html
        assert "A1  A2" in html and "旧帧只有文字" in html
        # 坏 item 与坏 size 不渲染。
        assert "坏块" not in html
        assert "无效尺寸块" not in html

    assert "src=\"data:image/jpeg;base64," in export_html
    assert "src=\"frames/" not in export_html


def test_ocr_text_and_layout_are_collapsed_by_default_in_report_and_export(tmp_path: Path) -> None:
    store, session_id, directory = _new_session(tmp_path, "OCR 默认收起")
    _write_layout_fixture(store, session_id, directory)

    outputs = ReportBuilder(store).build(session_id)

    for key in ("html", "export_html"):
        html = _read(Path(outputs[key]))

        # 按原图布局默认收起：details 不携带 open。
        layout_tags = re.findall(r'<details class="ocr-layout"[^>]*>', html)
        assert layout_tags == ['<details class="ocr-layout">']
        assert "按原图布局" in html and "4 个文字块" in html
        assert 'class="ocr-layout-canvas"' in html

        # 图片转成的 OCR 纯文本以 details 渲染，默认不展开，标题仍为 OCR。
        ocr_blocks = re.findall(r'<details class="frame-text ocr">.*?</details>', html, re.S)
        assert len(ocr_blocks) == 2
        for block in ocr_blocks:
            assert re.match(r'<details class="frame-text ocr">', block)
            assert '<summary class="frame-label">OCR</summary>' in block
            assert '<p class="ocr-text searchable">' in block
            assert " open" not in block.split(">", 1)[0]
        joined = "\n".join(ocr_blocks)
        assert "A1  A2" in joined and "B1  B2" in joined
        assert "旧帧只有文字" in joined

        # 检索命中后自动展开 unit 内所有 details 的脚本逻辑保持存在。
        assert "unit.querySelectorAll('details')" in html
        assert "detail.open = true;" in html


def test_old_report_without_coordinates_stays_unchanged(tmp_path: Path) -> None:
    store, session_id, directory = _new_session(tmp_path)
    _write_full_fixture(store, session_id, directory)

    outputs = ReportBuilder(store).build(session_id)
    report_html = _read(Path(outputs["html"]))
    export_html = _read(Path(outputs["export_html"]))
    report_md = _read(Path(outputs["md"]))

    for html in (report_html, export_html):
        assert "ocr-layout" not in html
        assert "按原图布局" not in html
        assert "ocr-block" not in html
        assert "container-type" not in html
        assert "aspect-ratio" not in html
        # 旧无坐标报告的 OCR 纯文本同样默认收起。
        ocr_tags = re.findall(r'<details class="frame-text ocr"[^>]*>', html)
        assert len(ocr_tags) == 2
        assert all(tag == '<details class="frame-text ocr">' for tag in ocr_tags)
        assert '<p class="ocr-text searchable">' in html
    assert "文字版式" not in report_md
    if HAS_DOCX:
        from docx import Document

        doc = Document(str(Path(outputs["docx"])))
        assert all("文字版式" not in paragraph.text for paragraph in doc.paragraphs)
    if HAS_REPORTLAB:
        import mrec.report.pdf_render as pdf_render
        from mrec.report.model import load_report_document

        calls: list[object] = []

        def spy(items):
            calls.append(list(items))
            return ["不应出现"]

        original = pdf_render.layout_text_lines
        pdf_render.layout_text_lines = spy  # type: ignore[assignment]
        try:
            pdf_bytes = pdf_render.render_pdf(load_report_document(store, session_id))
        finally:
            pdf_render.layout_text_lines = original  # type: ignore[assignment]
        assert pdf_bytes.startswith(b"%PDF-")
        assert calls == []


def test_markdown_docx_pdf_render_layout_lines_from_coordinates(tmp_path: Path) -> None:
    store, session_id, directory = _new_session(tmp_path, "版式测试")
    _write_layout_fixture(store, session_id, directory)

    outputs = ReportBuilder(store).build(session_id)
    report_md = _read(Path(outputs["md"]))
    ocr_index = report_md.index("**OCR**")
    layout_index = report_md.index("**文字版式**")
    vlm_index = report_md.index("**画面描述**")
    assert ocr_index < layout_index < vlm_index
    layout_part = report_md[layout_index:vlm_index]
    assert "A1  A2\nB1  B2" in layout_part
    assert layout_part.index("A1  A2") < layout_part.index("B1  B2")
    assert "```" in layout_part

    if HAS_DOCX:
        from docx import Document

        doc = Document(str(Path(outputs["docx"])))
        texts = [paragraph.text for paragraph in doc.paragraphs]
        assert "文字版式" in texts
        label_index = texts.index("文字版式")
        assert texts[label_index + 1] == "A1  A2"
        assert texts[label_index + 2] == "B1  B2"

    if HAS_REPORTLAB:
        import mrec.report.pdf_render as pdf_render
        from mrec.report.model import load_report_document

        document = load_report_document(store, session_id)
        calls: list[list[object]] = []
        original = pdf_render.layout_text_lines

        def spy(items):
            result = original(items)
            calls.append(result)
            return result

        pdf_render.layout_text_lines = spy  # type: ignore[assignment]
        try:
            pdf_bytes = pdf_render.render_pdf(document)
        finally:
            pdf_render.layout_text_lines = original  # type: ignore[assignment]
        assert pdf_bytes.startswith(b"%PDF-")
        assert calls == [["A1  A2", "B1  B2"]]
