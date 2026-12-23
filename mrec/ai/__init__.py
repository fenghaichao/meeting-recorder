"""会后 AI 管线：模型客户端、ASR、OCR、视觉理解、纪要与断点缓存。"""

from .cache import StageCache
from .client import (
    AIError,
    OpenAICompatibleClient,
    build_endpoint,
    chat_completions_url,
    speech_to_text_url,
    transcriptions_url,
)
from .media import (
    MediaError,
    detect_silences,
    plan_chunks,
    probe_duration_s,
    run_ffmpeg,
    slice_to_flac,
    to_flac,
)
from .pipeline import Pipeline, normalize_asr_segments
from .probe import test_role_connection
from .prompts import (
    build_ocr_messages,
    build_summary_messages,
    build_vision_messages,
)
from .summary import (
    classify_frame,
    extract_json_object,
    format_frames,
    format_transcript,
    markdown_from_summary,
    parse_summary,
    summarize,
)

__all__ = [
    "AIError",
    "MediaError",
    "OpenAICompatibleClient",
    "Pipeline",
    "StageCache",
    "build_endpoint",
    "build_ocr_messages",
    "build_summary_messages",
    "build_vision_messages",
    "chat_completions_url",
    "classify_frame",
    "detect_silences",
    "extract_json_object",
    "format_frames",
    "format_transcript",
    "markdown_from_summary",
    "normalize_asr_segments",
    "parse_summary",
    "plan_chunks",
    "probe_duration_s",
    "run_ffmpeg",
    "slice_to_flac",
    "speech_to_text_url",
    "summarize",
    "test_role_connection",
    "to_flac",
    "transcriptions_url",
]
