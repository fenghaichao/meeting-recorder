"""各 AI 阶段的提示词与消息构造。"""

from __future__ import annotations

from typing import Any

OCR_PROMPT_VERSION = "ocr-v1"
VISION_PROMPT_VERSION = "vision-v1"
SUMMARY_PROMPT_VERSION = "summary-v1"

OCR_SYSTEM_PROMPT = (
    "你是一个精准的屏幕截图 OCR 引擎。只提取图片中可见的文字，不要解释、不要补全、"
    "不要总结。尽量保留原有换行与阅读顺序；如果图片中没有可识别文字，返回空字符串。"
    "必须只输出一个 JSON 对象，格式为 {\"text\": \"提取出的文字\"}，不要输出 Markdown 代码块。"
)
OCR_USER_PROMPT = "请提取这张图片中的全部文字，并按 JSON 格式返回：{\"text\": \"...\"}。"

VISION_SYSTEM_PROMPT = (
    "你是一个会议截图视觉理解助手。请用简洁、客观的中文描述图片中的图表、架构图、"
    "流程图、表格或照片所表达的关键信息、趋势、结构和值得在会议纪要中引用的数据。"
    "不要臆测图片中看不到的内容。必须只输出一个 JSON 对象，格式为 "
    "{\"description\": \"描述文字\"}，不要输出 Markdown 代码块。"
)


def build_ocr_messages(image_data_url: str) -> list[dict[str, Any]]:
    """构造 OCR 请求；图片以 OpenAI 兼容 image_url content block 传入。"""

    return [
        {"role": "system", "content": OCR_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": OCR_USER_PROMPT},
                {"type": "image_url", "image_url": {"url": image_data_url}},
            ],
        },
    ]


def build_vision_messages(image_data_url: str, ocr_text: str = "") -> list[dict[str, Any]]:
    """构造图表/图片理解请求；OCR 文本仅作为辅助提示。"""

    hint = (ocr_text or "").strip()
    prompt = (
        "请描述这张会议截图的关键信息，返回 JSON：{\"description\": \"...\"}。"
        + (f"\n已提取到的 OCR 文字（仅供定位参考，可能有误）：\n{hint}" if hint else "")
    )
    return [
        {"role": "system", "content": VISION_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": image_data_url}},
            ],
        },
    ]


def build_summary_messages(
    *,
    transcript_text: str,
    frames_text: str,
    title: str = "",
) -> list[dict[str, Any]]:
    """根据逐字稿与截图 OCR/VLM 索引构造会议纪要请求。"""

    system = (
        "你是一个严谨的中文会议纪要助手。请只依据提供的逐字稿和截图索引整理会议纪要，"
        "不要编造未出现的信息；无法确认的信息放入未决问题。\n"
        "必须只输出一个 JSON 对象，不要输出 Markdown 代码块或额外解释。JSON 必须包含以下键：\n"
        "- conclusion: 字符串，一句话结论；\n"
        "- topics: 字符串数组，核心议题；\n"
        "- decisions: 字符串数组，已形成的决议；\n"
        "- todos: 数组，每项为 {\"task\": \"待办事项\", \"owner\": \"负责人或空字符串\", "
        "\"due\": \"截止时间或空字符串\"}；\n"
        "- risks: 字符串数组，风险与分歧；\n"
        "- open_questions: 字符串数组，未决问题；\n"
        "- keyframes: 数组，每项为 {\"id\": \"帧 ID\", \"reason\": \"为何关键\"}，"
        "只引用截图中实际出现的帧 ID。\n"
        "没有内容的数组请返回 []，不要省略任何键。"
    )
    title_line = f"会议标题：{title.strip()}\n\n" if title and title.strip() else ""
    user = (
        f"{title_line}"
        "【逐字稿】\n"
        f"{transcript_text or '（无逐字稿）'}\n\n"
        "【截图索引（帧 ID @ 时间戳；OCR / VLM）】\n"
        f"{frames_text or '（无截图）'}\n\n"
        "请输出符合上述字段要求的 JSON 会议纪要。"
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
