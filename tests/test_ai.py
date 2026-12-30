"""会后 AI 管线测试：HTTP 客户端、缓存、切片规划、纪要解析与端到端管线。

全部使用合成数据；管线测试用假的模型客户端、假 FFmpeg 辅助与假报告生成器，
不访问网络、不依赖 report 模块或真实媒体文件。
"""

from __future__ import annotations

import io
import json
import struct
import wave
import zlib
from pathlib import Path
from typing import Any

import httpx
import pytest

import mrec.ai.pipeline as pipeline_mod
from mrec.ai.cache import StageCache
from mrec.ai.client import (
    AIError,
    OpenAICompatibleClient,
    build_endpoint,
    chat_completions_url,
    speech_to_text_url,
    transcriptions_url,
)
from mrec.ai.media import (
    detect_silences,
    plan_chunks,
    probe_duration_s,
    slice_to_flac,
    to_flac,
)
from mrec.ai.pipeline import Pipeline, normalize_asr_segments
from mrec.ai.probe import test_role_connection as probe_role_connection
from mrec.ai.summary import (
    classify_frame,
    format_frames,
    format_transcript,
    markdown_from_summary,
    parse_summary,
)
from mrec.core.session import SessionStore

# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------


def test_endpoint_normalization() -> None:
    assert chat_completions_url("https://api.example.com/") == "https://api.example.com/v1/chat/completions"
    assert chat_completions_url("https://api.example.com/v1/") == "https://api.example.com/v1/chat/completions"
    assert chat_completions_url("https://api.example.com/api") == "https://api.example.com/api/v1/chat/completions"
    assert transcriptions_url("https://api.example.com/v1") == "https://api.example.com/v1/audio/transcriptions"
    assert transcriptions_url("https://api.example.com") == "https://api.example.com/v1/audio/transcriptions"
    assert speech_to_text_url("https://api.minimax.cn/v1/") == "https://api.minimax.cn/v1/speech_to_text"
    assert build_endpoint("https://x.test/base/", "/v1/chat/completions") == "https://x.test/base/v1/v1/chat/completions"


def test_endpoint_keeps_explicit_version_segment() -> None:
    """带版本段的 base_url 不再被补一个 /v1（智谱 v4、方舟 v3）。"""
    assert (
        chat_completions_url("https://open.bigmodel.cn/api/paas/v4")
        == "https://open.bigmodel.cn/api/paas/v4/chat/completions"
    )
    assert (
        chat_completions_url("https://ark.cn-beijing.volces.com/api/v3")
        == "https://ark.cn-beijing.volces.com/api/v3/chat/completions"
    )
    assert (
        chat_completions_url("https://dashscope.aliyuncs.com/compatible-mode/v1")
        == "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
    )


def test_chat_retries_429_then_succeeds_with_retry_after() -> None:
    calls: list[httpx.Request] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"error": "rate limited"})
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "你好"}}],
                "usage": {"total_tokens": 7},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = OpenAICompatibleClient(
            {
                "provider": "test",
                "base_url": "https://api.example.com",
                "api_key": "sk-secret-123",
                "model": "fake-model",
                "protocol": "openai",
                "max_retries": 2,
                "timeout_s": 5,
            },
            role_name="llm",
            sleep=sleeps.append,
            http_client=http_client,
        )
        result = client.chat([{"role": "user", "content": "hi"}], temperature=0.2)

    assert result["text"] == "你好"
    assert result["usage"] == {"total_tokens": 7}
    assert result["raw"]["choices"][0]["message"]["content"] == "你好"
    assert len(calls) == 2
    assert sleeps == [0.0]
    assert str(calls[0].url) == "https://api.example.com/v1/chat/completions"
    assert calls[0].headers["authorization"] == "Bearer sk-secret-123"


def test_chat_no_retry_on_401_and_never_leaks_api_key() -> None:
    calls: list[httpx.Request] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(401, json={"error": "bad key sk-secret-abc"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = OpenAICompatibleClient(
            {
                "base_url": "https://api.example.com/v1",
                "api_key": "sk-secret-abc",
                "model": "fake-model",
                "max_retries": 3,
            },
            role_name="llm",
            sleep=sleeps.append,
            http_client=http_client,
        )
        with pytest.raises(AIError) as excinfo:
            client.chat([{"role": "user", "content": "hi"}])

    error = excinfo.value
    assert error.status == 401
    assert error.retryable is False
    assert len(calls) == 1
    assert sleeps == []
    assert "sk-secret-abc" not in str(error)
    assert "***" in str(error)


def test_chat_malformed_json_raises_ai_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>not json</html>")

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = OpenAICompatibleClient(
            {"base_url": "https://api.example.com", "api_key": "k", "model": "m"},
            role_name="ocr",
            http_client=http_client,
        )
        with pytest.raises(AIError) as excinfo:
            client.chat([{"role": "user", "content": "hi"}])

    assert excinfo.value.status == 200
    assert excinfo.value.retryable is False
    assert "非 JSON" in str(excinfo.value)


def test_missing_role_config_has_clear_chinese_error() -> None:
    with pytest.raises(AIError) as excinfo:
        OpenAICompatibleClient({"provider": "x", "base_url": "", "model": ""}, role_name="asr")
    message = str(excinfo.value)
    assert "asr" in message
    assert "base_url" in message
    assert "api_key" in message
    assert excinfo.value.retryable is False


def test_chat_supports_image_content_blocks_passthrough() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    messages = [
        {"role": "system", "content": "只输出 JSON"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "看图"},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}},
            ],
        },
    ]
    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = OpenAICompatibleClient(
            {"base_url": "https://api.example.com/v1", "api_key": "k", "model": "MiniMax-M3.1-Flash"},
            role_name="vision",
            http_client=http_client,
        )
        result = client.chat(messages, temperature=0.7)
    assert result["text"] == "OK"
    assert seen[0]["messages"] == messages
    # MiniMax-M3.1-Flash 不发送可调 temperature。
    assert "temperature" not in seen[0]


def test_transcribe_minimax_and_openai_multipart() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/speech_to_text"):
            return httpx.Response(200, json={"text": "会议开始", "segments": []})
        return httpx.Response(200, json={"text": "hello", "segments": [{"start": 0, "end": 1, "text": "hello"}]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        minimax = OpenAICompatibleClient(
            {
                "base_url": "https://api.minimax.cn/v1/",
                "api_key": "k",
                "model": "asr-1.0",
                "protocol": "minimax_asr",
            },
            role_name="asr",
            http_client=http_client,
        )
        raw = minimax.transcribe(b"fLaC-audio", filename="chunk.flac", language="zh")
        assert raw["text"] == "会议开始"
        assert str(requests[0].url) == "https://api.minimax.cn/v1/speech_to_text"
        assert requests[0].headers["language"] == "zh"
        body = requests[0].content
        assert b'name="model"' in body and b"asr-1.0" in body
        assert b'name="timestamp_level"' in body and b"word" in body
        assert b'name="response_format"' in body and b"verbose_json" in body

        openai_client = OpenAICompatibleClient(
            {
                "base_url": "https://api.example.com",
                "api_key": "k",
                "model": "whisper-1",
                "protocol": "openai",
            },
            role_name="asr",
            http_client=http_client,
        )
        raw2 = openai_client.transcribe(b"RIFF-audio", filename="chunk.wav", language="zh", prompt="术语")
        assert raw2["text"] == "hello"
        assert str(requests[1].url) == "https://api.example.com/v1/audio/transcriptions"
        body2 = requests[1].content
        assert b'name="language"' in body2 and b"zh" in body2
        assert b'name="prompt"' in body2
        assert b"timestamp_level" not in body2
        assert b'name="spk"' not in body2


def test_transcribe_spk_only_sent_for_openai_protocol() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"text": "ok", "segments": []})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        openai_client = OpenAICompatibleClient(
            {
                "base_url": "http://asr.local:8000/v1",
                "api_key": "local",
                "model": "paraformer",
                "protocol": "openai",
            },
            role_name="asr",
            http_client=http_client,
        )
        openai_client.transcribe(b"fLaC-audio", filename="mixed.flac", language="zh", spk=True)
        body_spk = requests[0].content
        assert b'name="spk"' in body_spk and b"true" in body_spk
        assert b'name="model"' in body_spk and b"paraformer" in body_spk
        assert b'name="response_format"' in body_spk and b"verbose_json" in body_spk
        assert str(requests[0].url) == "http://asr.local:8000/v1/audio/transcriptions"

        openai_client.transcribe(b"fLaC-audio", filename="mixed.flac", language="zh", spk=False)
        assert b'name="spk"' not in requests[1].content

        minimax = OpenAICompatibleClient(
            {
                "base_url": "https://api.minimax.cn/v1",
                "api_key": "k",
                "model": "asr-1.0",
                "protocol": "minimax_asr",
            },
            role_name="asr",
            http_client=http_client,
        )
        minimax.transcribe(b"fLaC-audio", filename="mixed.flac", language="zh", spk=True)
        assert b'name="spk"' not in requests[2].content


def test_role_connection_probe_never_raises() -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("/speech_to_text"):
            return httpx.Response(200, json={"text": "", "segments": []})
        if request.headers.get("authorization") == "Bearer bad-key":
            return httpx.Response(401, json={"error": "unauthorized bad-key"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        llm = probe_role_connection(
            "llm",
            {"base_url": "https://api.example.com", "api_key": "good-key", "model": "m"},
            http_client=http_client,
        )
        asr = probe_role_connection(
            "minimax_asr",
            {
                "base_url": "https://api.minimax.cn/v1",
                "api_key": "good-key",
                "model": "asr-1.0",
                "protocol": "minimax_asr",
            },
            http_client=http_client,
        )
        bad = probe_role_connection(
            "llm",
            {"base_url": "https://api.example.com", "api_key": "bad-key", "model": "m"},
            http_client=http_client,
        )
        missing = probe_role_connection("llm", {"provider": "x"}, http_client=http_client)

    assert llm["ok"] is True and isinstance(llm["latency_ms"], int) and llm["message"]
    assert asr["ok"] is True
    assert "/v1/chat/completions" in paths and "/v1/speech_to_text" in paths
    assert bad["ok"] is False and "bad-key" not in bad["message"]
    assert missing["ok"] is False and "base_url" in missing["message"]


def test_role_connection_probe_ignores_diarize_mixed_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    import mrec.ai.probe as probe_mod

    seen: list[float] = []
    bodies: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request.content)
        return httpx.Response(200, json={"text": "", "segments": []})

    class RecordingClient(OpenAICompatibleClient):
        def __init__(self, role: Any, **kwargs: Any):
            super().__init__(role, **kwargs)
            seen.append(self.timeout_s)

    monkeypatch.setattr(probe_mod, "OpenAICompatibleClient", RecordingClient)
    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        result = probe_role_connection(
            "asr",
            {
                "base_url": "http://asr.local:8000/v1",
                "api_key": "local",
                "model": "paraformer",
                "protocol": "openai",
                "diarize_mixed": True,
                "timeout_s": 3600,
            },
            http_client=http_client,
        )
    assert result["ok"] is True
    assert seen == [30.0]
    assert bodies and b'name="spk"' not in bodies[0]

    direct = OpenAICompatibleClient(
        {
            "base_url": "http://asr.local:8000/v1",
            "api_key": "local",
            "model": "paraformer",
            "protocol": "openai",
            "diarize_mixed": True,
            "timeout_s": 180,
        },
        role_name="asr",
    )
    try:
        assert direct.timeout_s == 3600.0
    finally:
        direct.close()


def test_role_connection_probe_explains_401_with_key_surface_hint() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={"error": {"type": "authorized_error", "message": "invalid api key (2049)"}},
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        result = probe_role_connection(
            "ocr",
            {
                "provider": "minimax_cn",
                "base_url": "https://api.minimax.cn/v1",
                "api_key": "sk-cp-secret-value",
                "model": "MiniMax-M3.1-Flash",
            },
            http_client=http_client,
        )

    assert result["ok"] is False
    assert "HTTP 401" in result["message"]
    assert "sk-cp-secret-value" not in result["message"]
    hint = result["hint"]
    assert "sk-cp-" in hint and "sk-api-" in hint
    assert "MiniMax-M3.1-Flash" in hint
    assert "platform.minimax.cn/console/plan" in hint


def test_role_connection_probe_has_no_hint_for_other_providers() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "unauthorized"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        result = probe_role_connection(
            "llm",
            {
                "provider": "deepseek",
                "base_url": "https://api.deepseek.com",
                "api_key": "sk-bad",
                "model": "deepseek-chat",
            },
            http_client=http_client,
        )

    assert result["ok"] is False
    assert "hint" not in result


# ---------------------------------------------------------------------------
# 缓存、切片与文本处理
# ---------------------------------------------------------------------------


def test_stage_cache_key_excludes_api_key_and_roundtrips(tmp_path: Path) -> None:
    cache = StageCache(tmp_path / "cache")
    role = {
        "provider": "test",
        "base_url": "https://api.example.com/v1",
        "model": "m1",
        "protocol": "openai",
        "api_key": "sk-secret-A",
        "temperature": 0.2,
        "timeout_s": 90,
        "max_retries": 3,
    }
    key1 = cache.key("summary", role, "same-input", extra={"prompt_version": "v1", "api_key": "nested-secret"})
    key2 = cache.key(
        "summary",
        {**role, "api_key": "sk-secret-B", "timeout_s": 5, "max_retries": 0},
        "same-input",
        extra={"prompt_version": "v1", "api_key": "other-nested"},
    )
    assert key1 == key2
    assert len(key1) == 64 and "sk-secret" not in key1
    assert key1 != cache.key("summary", {**role, "model": "m2"}, "same-input", extra={"prompt_version": "v1"})
    assert key1 != cache.key("summary", role, "different-input", extra={"prompt_version": "v1"})
    assert key1 != cache.key("asr", role, "same-input", extra={"prompt_version": "v1"})

    assert cache.get(key1) is None
    value = {"text": "结果", "usage": {"total_tokens": 1}, "nested": ["中文", 1]}
    cache.put(key1, value)
    assert cache.get(key1) == value
    cache.put(key1, {"replaced": True})
    assert cache.get(key1) == {"replaced": True}
    files = list((tmp_path / "cache").glob("*.json"))
    assert len(files) == 1
    assert not list((tmp_path / "cache").glob("*.tmp"))


@pytest.mark.parametrize(
    "duration,target,min_seconds",
    [(0, 8, 20), (5, 8, 20), (480, 8, 20), (1000, 8, 20), (1200, 8, 20), (3600, 8, 20), (1450, 8, 20)],
)
def test_plan_chunks_full_coverage(duration: float, target: float, min_seconds: float) -> None:
    chunks = plan_chunks(duration, [], target_minutes=target, min_seconds=min_seconds)
    if duration == 0:
        assert chunks == []
        return
    assert chunks[0][0] == 0.0
    assert chunks[-1][1] == pytest.approx(duration)
    for previous, current in zip(chunks, chunks[1:]):
        assert previous[1] == pytest.approx(current[0])
    for start, end in chunks:
        assert end > start


def test_plan_chunks_prefers_silence_midpoint_and_merges_tiny_tail() -> None:
    chunks = plan_chunks(1000.0, [(470.0, 490.0)], target_minutes=8, min_seconds=20)
    assert chunks[0] == pytest.approx((0.0, 480.0))
    assert chunks[0][1] == pytest.approx(480.0)
    assert sum(end - start for start, end in chunks) == pytest.approx(1000.0)

    merged = plan_chunks(490.0, [(470.0, 490.0)], target_minutes=8, min_seconds=20)
    assert merged == [(0.0, 490.0)]

    # 远离目标切点的静音不应把切片拉走。
    fallback = plan_chunks(1000.0, [(30.0, 40.0)], target_minutes=8, min_seconds=20)
    assert fallback[0][1] == pytest.approx(480.0)


def test_classify_frame_parse_summary_and_markdown() -> None:
    assert classify_frame("") == "chart"
    assert classify_frame("架构图\n延迟目标 200ms") == "chart"
    long_text = (
        "会议讨论了项目范围、里程碑、风险、预算以及后续行动项，大家一致同意下周完成初版报告并安排评审，"
        "同时确认了各负责人的交付时间和验收标准。会议纪要将在周五前发送给所有参会人员并同步到项目群。"
    )
    assert len(long_text) > 80
    assert classify_frame(long_text, (1280, 720)) == "text"
    assert classify_frame(long_text) == "text"

    raw = (
        "以下是纪要：\n```json\n"
        + json.dumps(
            {
                "conclusion": "达成一致",
                "topics": [{"title": "范围", "summary": "先做本地版"}],
                "decisions": ["本周冻结范围"],
                "todos": [{"task": "写报告", "owner": "张三", "due": "周五"}],
                "risks": ["延期"],
                "open_questions": ["预算是否追加"],
                "keyframes": [{"id": "f1", "ts": 1200, "reason": "架构图"}],
            },
            ensure_ascii=False,
        )
        + "\n```\n"
    )
    summary = parse_summary(raw)
    assert set(summary) == {"conclusion", "topics", "decisions", "todos", "risks", "open_questions", "keyframes"}
    assert summary["conclusion"] == "达成一致"
    assert summary["topics"] == [{"title": "范围", "summary": "先做本地版"}]
    assert summary["decisions"] == ["本周冻结范围"]
    assert summary["todos"] == [{"task": "写报告", "owner": "张三", "due": "周五"}]
    assert summary["keyframes"] == [{"id": "f1", "ts": 1200, "reason": "架构图"}]

    # 容忍尾逗号与纯文本兜底。
    assert parse_summary('{"conclusion": "ok", "topics": [],}')["conclusion"] == "ok"
    with pytest.raises(ValueError):
        parse_summary("不是 JSON")

    markdown = markdown_from_summary(summary)
    assert markdown == markdown_from_summary(parse_summary(raw))
    assert "## 结论" in markdown and "达成一致" in markdown
    assert "## 核心议题" in markdown and "先做本地版" in markdown
    assert "## 待办" in markdown and "负责人：张三" in markdown and "截止：周五" in markdown
    assert "帧 f1：架构图" in markdown

    assert format_transcript(
        [{"start_ms": 3723000, "end_ms": 4000000, "speaker": "me", "text": "你好\n世界"}]
    ) == "[01:02:03] me: 你好 世界"
    frames_text = format_frames(
        [{"id": "f1", "ts": 1200, "ocr_text": "图\n表", "vlm_description": "柱状图"}]
    )
    assert "[f1 @ 1200] OCR: 图 表；VLM: 柱状图" == frames_text


def test_real_ffmpeg_convert_probe_slice_and_detect_silence(tmp_path: Path) -> None:
    """环境有 ffmpeg 时验证真实媒体辅助（合成 WAV，无外部资源）。"""
    import shutil

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not available")
    wav = tmp_path / "sample.wav"
    rate = 16000
    samples: list[int] = []
    # 0.5s 静音 + 0.4s 音调 + 0.5s 静音 + 0.4s 音调
    for seconds, tone in ((0.5, False), (0.4, True), (0.5, False), (0.4, True)):
        count = int(rate * seconds)
        if tone:
            import math

            samples.extend(int(8000 * math.sin(2 * math.pi * 440 * i / rate)) for i in range(count))
        else:
            samples.extend([0] * count)
    with wave.open(str(wav), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(b"".join(int(sample).to_bytes(2, "little", signed=True) for sample in samples))

    assert probe_duration_s(wav) == pytest.approx(1.8, abs=0.05)
    flac = tmp_path / "sample.flac"
    to_flac(wav, flac)
    assert flac.is_file() and flac.stat().st_size > 0
    assert flac.read_bytes()[:4] == b"fLaC"
    assert probe_duration_s(flac) == pytest.approx(1.8, abs=0.05)

    sliced = tmp_path / "slice.flac"
    slice_to_flac(flac, 0.5, 0.9, sliced)
    assert sliced.is_file() and sliced.read_bytes()[:4] == b"fLaC"
    assert probe_duration_s(sliced) == pytest.approx(0.4, abs=0.08)

    silences = detect_silences(flac, noise_db=-35, min_duration=0.4)
    assert any(start < 0.1 and end > 0.4 for start, end in silences), silences


# ---------------------------------------------------------------------------
# 管线
# ---------------------------------------------------------------------------


LONG_OCR = (
    "会议讨论了项目范围、里程碑、风险、预算以及后续行动项，大家一致同意下周完成初版报告并安排评审，"
    "同时确认了各负责人的交付时间和验收标准。会议纪要将在周五前发送给所有参会人员并同步到项目群。"
)
SUMMARY_OBJECT = {
    "conclusion": "项目按计划推进",
    "topics": [{"title": "进度", "summary": "当前进度正常"}],
    "decisions": ["下周提交初版报告"],
    "todos": [{"task": "整理报告", "owner": "张三", "due": "周五"}],
    "risks": ["排期紧张"],
    "open_questions": ["预算是否追加"],
    "keyframes": [{"id": "f1", "ts": 1000, "reason": "架构图"}],
}


def _make_wav(path: Path, seconds: float = 0.1) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(b"\x00\x00" * int(16000 * seconds))
    path.write_bytes(buffer.getvalue())


def _png_bytes(width: int = 16, height: int = 16) -> bytes:
    """生成一个合法的最小 RGB PNG（不依赖 Pillow）。"""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


class FakeProvider:
    def __init__(self, *, fail_llm: bool = False):
        self.fail_llm = fail_llm
        self.ocr_calls = 0
        self.vlm_calls = 0
        self.llm_calls = 0
        self.asr_calls: list[tuple[str, str]] = []
        self.asr_spk_calls: list[tuple[str, bool]] = []
        self.mixed_response: dict[str, Any] | None = None
        self.roles: list[str] = []
        self.client_proxies: list[tuple[str, str]] = []
        self.report_calls = 0
        self.ocr_messages: list[Any] = []
        self.ocr_payloads: list[str] | None = None
        self.vlm_messages: list[Any] = []
        self.llm_messages: list[Any] = []


def _install_fake_provider(monkeypatch: pytest.MonkeyPatch, provider: FakeProvider) -> None:
    class FakeClient:
        def __init__(self, role: dict[str, Any], *, role_name: str | None = None, **kwargs: Any):
            self.role = dict(role)
            self.role_name = role_name or "ai"
            provider.roles.append(self.role_name)
            provider.client_proxies.append((self.role_name, str(kwargs.get("proxy", ""))))

        def ensure_protocol(self, capability: str) -> None:
            return None

        def close(self) -> None:
            return None

        def chat(
            self,
            messages: list[dict[str, Any]],
            temperature: float | None = None,
            max_tokens: int | None = None,
            response_format: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            if self.role_name == "ocr":
                provider.ocr_calls += 1
                provider.ocr_messages.append(messages)
                if provider.ocr_payloads:
                    raw_text = provider.ocr_payloads[(provider.ocr_calls - 1) % len(provider.ocr_payloads)]
                else:
                    text = "架构图\n延迟目标 200ms" if provider.ocr_calls == 1 else LONG_OCR
                    raw_text = json.dumps({"text": text}, ensure_ascii=False)
                return {"text": raw_text, "usage": {}, "raw": {"kind": "ocr"}}
            if self.role_name == "vision":
                provider.vlm_calls += 1
                provider.vlm_messages.append(messages)
                return {
                    "text": json.dumps({"description": "柱状图显示延迟下降"}, ensure_ascii=False),
                    "usage": {},
                    "raw": {"kind": "vision"},
                }
            if self.role_name == "llm":
                provider.llm_calls += 1
                provider.llm_messages.append(messages)
                if provider.fail_llm:
                    raise AIError("LLM 调用失败：sk-llm-secret", status=401, retryable=False)
                return {
                    "text": "```json\n" + json.dumps(SUMMARY_OBJECT, ensure_ascii=False) + "\n```",
                    "usage": {"total_tokens": 12},
                    "raw": {"kind": "llm"},
                }
            raise AssertionError(f"unexpected role {self.role_name}")

        def transcribe(
            self,
            file_path_or_bytes: Any,
            filename: str | None = None,
            language: str | None = None,
            prompt: str | None = None,
            spk: bool = False,
        ) -> dict[str, Any]:
            name = str(filename or "")
            provider.asr_calls.append((self.role_name, name))
            provider.asr_spk_calls.append((name, spk))
            if name.startswith("sys"):
                return {"segments": [{"start": 1.0, "end": 2.5, "text": "大家好"}]}
            if name.startswith("mixed") and provider.mixed_response is not None:
                return provider.mixed_response
            return {"text": "我补充一点"}

    monkeypatch.setattr(pipeline_mod, "OpenAICompatibleClient", FakeClient)


class FakeConfigManager:
    def __init__(self, resolved: dict[str, Any]):
        self.resolved = resolved


def _fake_media(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_to_flac(src: Any, dst: Any, **kwargs: Any) -> None:
        Path(dst).parent.mkdir(parents=True, exist_ok=True)
        Path(dst).write_bytes(b"fLaC" + Path(src).read_bytes()[:32])

    def fake_slice(src: Any, start_s: float, end_s: float, dst: Any, **kwargs: Any) -> None:
        Path(dst).parent.mkdir(parents=True, exist_ok=True)
        Path(dst).write_bytes(
            b"fLaC-slice|" + Path(src).name.encode("ascii") + f"|{start_s:.6f}|{end_s:.6f}".encode("ascii")
        )

    def fake_probe(path: Any, **kwargs: Any) -> float:
        name = Path(path).name
        if name.startswith("mixed"):
            return 30.0
        if name.startswith("sys"):
            return 100.0
        if name.startswith("mic"):
            return 90.0
        return 0.0

    def fake_detect(path: Any, **kwargs: Any) -> list[tuple[float, float]]:
        return []

    monkeypatch.setattr(pipeline_mod, "to_flac", fake_to_flac)
    monkeypatch.setattr(pipeline_mod, "slice_to_flac", fake_slice)
    monkeypatch.setattr(pipeline_mod, "probe_duration_s", fake_probe)
    monkeypatch.setattr(pipeline_mod, "detect_silences", fake_detect)


def _make_config(
    *,
    keep_wav: bool = False,
    include_asr: bool = True,
    include_ocr: bool = True,
    include_vision: bool = True,
    include_llm: bool = True,
) -> dict[str, Any]:
    ai: dict[str, Any] = {}
    if include_asr:
        ai["asr"] = {
            "provider": "fake",
            "base_url": "https://fake.example/v1",
            "api_key": "sk-asr-secret",
            "model": "fake-asr",
            "protocol": "minimax_asr",
            "chunk_minutes": 8,
            "language": "zh",
            "timeout_s": 5,
            "max_retries": 0,
        }
    if include_ocr:
        ai["ocr"] = {
            "provider": "fake",
            "base_url": "https://fake.example/v1",
            "api_key": "sk-ocr-secret",
            "model": "fake-ocr",
            "protocol": "openai",
            "timeout_s": 5,
            "max_retries": 0,
        }
    if include_vision:
        ai["vision"] = {
            "provider": "fake",
            "base_url": "https://fake.example/v1",
            "api_key": "sk-vision-secret",
            "model": "fake-vision",
            "protocol": "openai",
            "only_for": "chart",
            "timeout_s": 5,
            "max_retries": 0,
        }
    if include_llm:
        ai["llm"] = {
            "provider": "fake",
            "base_url": "https://fake.example/v1",
            "api_key": "sk-llm-secret",
            "model": "fake-llm",
            "protocol": "openai",
            "temperature": 0.2,
            "timeout_s": 5,
            "max_retries": 0,
        }
    return {"ai": ai, "capture": {"keep_wav": keep_wav}}


def _make_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    provider: FakeProvider | None = None,
    config: dict[str, Any] | None = None,
    audio: bool = True,
    frames: bool = True,
    install_media: bool = True,
    png_frames: bool = False,
) -> tuple[SessionStore, str, FakeProvider, list[dict[str, Any]], list[dict[str, Any]]]:
    provider = provider or FakeProvider()
    _install_fake_provider(monkeypatch, provider)
    if install_media:
        _fake_media(monkeypatch)
    config = config or _make_config()
    store = SessionStore(tmp_path / "data")
    meta = store.create_session(1_700_000_000_000, "周会")
    sid = meta["id"]
    meta = store.read_meta(sid)
    meta["status"] = "stopped"
    meta["audio"]["sys"]["offset_ms"] = 100
    meta["audio"]["mic"]["offset_ms"] = 250
    store.write_meta(sid, meta)
    directory = store.session_dir(sid)
    if audio:
        _make_wav(directory / "audio/sys.wav")
        _make_wav(directory / "audio/mic.wav")
    if frames:
        (directory / "frames").mkdir(exist_ok=True)
        suffix = ".png" if png_frames else ".jpg"
        (directory / f"frames/frame1{suffix}").write_bytes(
            _png_bytes() if png_frames else b"\xff\xd8FAKE-JPEG-ONE"
        )
        (directory / f"frames/frame2{suffix}").write_bytes(
            _png_bytes() if png_frames else b"\xff\xd8FAKE-JPEG-TWO"
        )
        store.append_jsonl(
            sid,
            "frames.jsonl",
            {
                "id": "f1",
                "ts": 1000,
                "file": f"frames/frame1{suffix}",
                "source": "auto",
                "reasons": ["periodic"],
                "width": 1280,
                "height": 720,
            },
        )
        store.append_jsonl(
            sid,
            "frames.jsonl",
            {
                "id": "f2",
                "ts": 5000,
                "file": f"frames/frame2{suffix}",
                "source": "auto",
                "reasons": ["periodic"],
                "width": 1280,
                "height": 720,
            },
        )
    bus_events: list[tuple[str, dict[str, Any]]] = []

    class FakeBus:
        def publish(self, topic: str, data: dict[str, Any]) -> None:
            bus_events.append((topic, dict(data)))

    provider.report_calls = 0

    def factory(s: SessionStore) -> Any:
        class FakeReportBuilder:
            def __init__(self, store: SessionStore):
                self.store = store

            def build(self, session_id: str) -> None:
                provider.report_calls += 1
                self.store.atomic_write_bytes(
                    self.store.session_dir(session_id) / "report.html",
                    b"<!doctype html><html><body>report</body></html>",
                )

        return FakeReportBuilder(s)

    # 让调用方通过返回的 provider 找到同一个 bus；把 factory 挂在 provider 上避免重复创建。
    provider.factory = factory  # type: ignore[attr-defined]
    provider.bus = FakeBus()  # type: ignore[attr-defined]
    provider.bus_events = bus_events  # type: ignore[attr-defined]
    return store, sid, provider, config, bus_events


def _run_pipeline(store: SessionStore, config: dict[str, Any], provider: FakeProvider) -> Any:
    pipeline = Pipeline(
        store,
        FakeConfigManager(config),
        report_builder_factory=provider.factory,  # type: ignore[attr-defined]
        ffmpeg="fake-ffmpeg",
        ffprobe="fake-ffprobe",
        bus=provider.bus,  # type: ignore[attr-defined]
    )
    return pipeline.run


def test_pipeline_success_writes_outputs_and_removes_only_wavs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, sid, provider, config, bus_events = _make_env(tmp_path, monkeypatch)
    directory = store.session_dir(sid)
    original_frame = (directory / "frames/frame1.jpg").read_bytes()

    result = _run_pipeline(store, config, provider)(sid)

    assert result["status"] == "done"
    for key in ("transcript", "frames_ai", "summary", "summary_md", "summary_json", "report"):
        path = Path(result["files"][key])
        assert path.is_file() and path.stat().st_size > 0, key
    assert result["warnings"] == []

    transcript = store.read_json(directory / "transcript.json")
    assert transcript["precision"] == "segment"
    assert transcript["segments"] == [
        {"start_ms": 250, "end_ms": 90250, "speaker": "me", "text": "我补充一点"},
        {"start_ms": 1100, "end_ms": 2600, "speaker": "other", "text": "大家好"},
    ]
    assert [t["track"] for t in transcript["tracks"]] == ["sys", "mic"]
    assert transcript["tracks"][0]["offset_ms"] == 100
    assert transcript["tracks"][1]["offset_ms"] == 250
    assert transcript["tracks"][0]["duration_ms"] == 100000
    assert transcript["tracks"][0]["chunks"][0]["start_ms"] == 100
    assert transcript["tracks"][0]["chunks"][0]["end_ms"] == 100100

    frames_ai = store.read_json(directory / "frames_ai.json")
    assert [f["id"] for f in frames_ai["frames"]] == ["f1", "f2"]
    first, second = frames_ai["frames"]
    assert first["frame_type"] == "chart"
    assert first["ocr_text"] == "架构图\n延迟目标 200ms"
    assert first["vlm_description"] == "柱状图显示延迟下降"
    assert second["frame_type"] == "text"
    assert second["ocr_text"] == LONG_OCR
    assert second["vlm_description"] is None
    assert first["file"] == "frames/frame1.jpg" and first["width"] == 1280 and first["height"] == 720

    assert provider.asr_calls == [("asr", "sys_0.flac"), ("asr", "mic_0.flac")]
    assert provider.ocr_calls == 2
    assert provider.vlm_calls == 1
    assert provider.llm_calls == 1
    assert provider.report_calls == 1
    # 图像以 data URL 传入，VLM 仅处理 chart 帧。
    assert provider.ocr_messages[0][-1]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert "柱状图" not in json.dumps(provider.ocr_messages, ensure_ascii=False)
    assert provider.vlm_messages[0][-1]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")

    summary = store.read_json(directory / "summary.json")
    assert summary["conclusion"] == "项目按计划推进"
    assert set(summary) == {"conclusion", "topics", "decisions", "todos", "risks", "open_questions", "keyframes"}
    assert "## 结论" in (directory / "summary.md").read_text(encoding="utf-8")
    assert (directory / "report.html").is_file()

    state = store.pipeline_state(sid)
    assert state["status"] == "done"
    assert state["progress"] == 100
    assert state["error"] is None
    assert state["errors"] == []
    assert all(state["stages"][name]["status"] == "done" for name in Pipeline.STAGES)
    assert state["files"]["report"] == str(directory / "report.html")
    assert any(topic == "pipeline" for topic, _ in bus_events)
    for topic, data in bus_events:
        assert topic == "pipeline"
        assert set(data) == {"session_id", "state", "stage", "progress", "message"}
        assert data["session_id"] == sid

    # keep_wav 默认 false：仅删除两个 WAV；FLAC、帧、原始 JSONL 与缓存保留。
    assert not (directory / "audio/sys.wav").exists()
    assert not (directory / "audio/mic.wav").exists()
    assert (directory / "audio/sys.flac").is_file()
    assert (directory / "audio/mic.flac").is_file()
    assert (directory / "frames/frame1.jpg").read_bytes() == original_frame
    assert store.read_jsonl(sid, "frames.jsonl") == store.read_jsonl(sid, "frames.jsonl")
    assert len(store.read_jsonl(sid, "frames.jsonl")) == 2
    assert (directory / "cache/asr_slices/sys_0.flac").is_file()
    assert (directory / "cache/asr_slices/mic_0.flac").is_file()
    assert (directory / "cache/frames_ai/f1.json").is_file()
    assert (directory / "cache/frames_ai/f2.json").is_file()
    cached_first = store.read_json(directory / "cache/frames_ai/f1.json")
    assert cached_first["ocr_text"] == "架构图\n延迟目标 200ms"
    assert cached_first["vlm_description"] == "柱状图显示延迟下降"
    assert cached_first["ocr_key"] and cached_first["vlm_key"]
    top_cache = list((directory / "cache").glob("*.json"))
    assert len(top_cache) >= 3  # 2 个 ASR 原始结果 + 1 个纪要原始结果

    # 续跑：ASR、OCR、VLM、LLM 均命中缓存，不再调用任何模型服务。
    result2 = _run_pipeline(store, config, provider)(sid)
    assert result2["status"] == "done"
    assert provider.asr_calls == [("asr", "sys_0.flac"), ("asr", "mic_0.flac")]
    assert provider.ocr_calls == 2
    assert provider.vlm_calls == 1
    assert provider.llm_calls == 1
    assert provider.report_calls == 2
    assert store.read_json(directory / "transcript.json")["segments"] == transcript["segments"]
    assert store.pipeline_state(sid)["status"] == "done"


def test_pipeline_passes_configured_proxy_to_all_clients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _make_config()
    config["proxy"] = "http://127.0.0.1:19999"
    store, sid, provider, config, _bus_events = _make_env(tmp_path, monkeypatch, config=config)

    result = _run_pipeline(store, config, provider)(sid)

    assert result["status"] == "done"
    assert provider.client_proxies
    assert all(proxy == "http://127.0.0.1:19999" for _role, proxy in provider.client_proxies)
    assert {role for role, _proxy in provider.client_proxies} == {"asr", "ocr", "vision", "llm"}


def test_pipeline_keep_wav_true_preserves_wavs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, sid, provider, config, _ = _make_env(
        tmp_path, monkeypatch, config=_make_config(keep_wav=True)
    )
    result = _run_pipeline(store, config, provider)(sid)
    assert result["status"] == "done"
    directory = store.session_dir(sid)
    assert (directory / "audio/sys.wav").is_file()
    assert (directory / "audio/mic.wav").is_file()
    assert (directory / "audio/sys.flac").is_file()


def test_pipeline_failure_preserves_wav_and_cache_and_marks_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = FakeProvider(fail_llm=True)
    store, sid, provider, config, _ = _make_env(tmp_path, monkeypatch, provider=provider)
    directory = store.session_dir(sid)
    run = _run_pipeline(store, config, provider)

    with pytest.raises(AIError) as excinfo:
        run(sid)
    assert excinfo.value.status == 401
    assert "sk-llm-secret" not in str(excinfo.value)

    state = store.pipeline_state(sid)
    assert state["status"] == "failed"
    assert state["error"] and "sk-llm-secret" not in state["error"]
    assert state["error"] == state["errors"][-1]
    assert state["stages"]["summary"]["status"] == "failed"
    assert state["stages"]["report"]["status"] == "pending"
    assert state["finished_at"]
    # 任何失败都不能删除 WAV 或已完成的缓存。
    assert (directory / "audio/sys.wav").is_file()
    assert (directory / "audio/mic.wav").is_file()
    assert (directory / "transcript.json").is_file()
    assert (directory / "frames_ai.json").is_file()
    assert (directory / "cache/frames_ai/f1.json").is_file()
    assert not (directory / "report.html").exists()
    assert provider.asr_calls and provider.ocr_calls == 2 and provider.vlm_calls == 1
    assert provider.report_calls == 0

    # 修复 LLM 后续跑：ASR/OCR/VLM 命中缓存，只补一次 LLM 与报告。
    provider.fail_llm = False
    result = _run_pipeline(store, config, provider)(sid)
    assert result["status"] == "done"
    assert provider.ocr_calls == 2 and provider.vlm_calls == 1
    assert provider.llm_calls == 2
    assert provider.report_calls == 1
    assert (directory / "report.html").is_file()
    assert store.pipeline_state(sid)["status"] == "done"


def test_pipeline_missing_asr_config_fails_before_removing_wav(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _make_config(include_asr=False)
    store, sid, provider, config, _ = _make_env(tmp_path, monkeypatch, config=config)
    directory = store.session_dir(sid)
    with pytest.raises(AIError) as excinfo:
        _run_pipeline(store, config, provider)(sid)
    message = str(excinfo.value)
    assert "asr" in message and "base_url" in message and "api_key" in message and "model" in message
    state = store.pipeline_state(sid)
    assert state["status"] == "failed" and state["stage"] == "prepare"
    assert (directory / "audio/sys.wav").is_file()
    assert (directory / "audio/mic.wav").is_file()
    assert not (directory / "transcript.json").exists()
    assert provider.asr_calls == []


def test_pipeline_missing_llm_config_fails_with_chinese_role_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _make_config(include_llm=False)
    store, sid, provider, config, _ = _make_env(tmp_path, monkeypatch, config=config)
    with pytest.raises(AIError) as excinfo:
        _run_pipeline(store, config, provider)(sid)
    assert "llm" in str(excinfo.value)
    assert store.pipeline_state(sid)["status"] == "failed"
    assert (store.session_dir(sid) / "audio/sys.wav").is_file()


def test_pipeline_optional_ocr_and_vision_missing_only_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _make_config(include_ocr=False, include_vision=False)
    store, sid, provider, config, _ = _make_env(tmp_path, monkeypatch, config=config)
    directory = store.session_dir(sid)
    result = _run_pipeline(store, config, provider)(sid)
    assert result["status"] == "done"
    assert any("OCR" in warning for warning in result["warnings"])
    assert any("VLM" in warning for warning in result["warnings"])
    frames_ai = store.read_json(directory / "frames_ai.json")
    assert all(frame["ocr_text"] == "" for frame in frames_ai["frames"])
    assert all(frame["vlm_description"] is None for frame in frames_ai["frames"])
    assert provider.ocr_calls == 0 and provider.vlm_calls == 0 and provider.llm_calls == 1
    assert (directory / "report.html").is_file()


def test_pipeline_no_audio_with_frames_allows_empty_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _make_config(include_asr=False)
    store, sid, provider, config, _ = _make_env(
        tmp_path, monkeypatch, config=config, audio=False, frames=True
    )
    directory = store.session_dir(sid)
    result = _run_pipeline(store, config, provider)(sid)
    assert result["status"] == "done"
    assert any("sys" in warning for warning in result["warnings"])
    assert any("mic" in warning for warning in result["warnings"])
    transcript = store.read_json(directory / "transcript.json")
    assert transcript["segments"] == [] and transcript["tracks"] == []
    assert provider.asr_calls == []
    assert provider.ocr_calls == 2 and provider.vlm_calls == 1 and provider.llm_calls == 1
    assert (directory / "report.html").is_file()


def test_pipeline_with_real_report_builder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """不注入报告工厂：走真实的 mrec.report.builder.ReportBuilder。"""
    pytest.importorskip("mrec.report.builder")
    store, sid, provider, config, _ = _make_env(tmp_path, monkeypatch, png_frames=True)
    directory = store.session_dir(sid)
    pipeline = Pipeline(
        store,
        FakeConfigManager(config),
        ffmpeg="fake-ffmpeg",
        ffprobe="fake-ffprobe",
    )

    result = pipeline.run(sid)

    assert result["status"] == "done"
    html = (directory / "report.html").read_text(encoding="utf-8")
    assert "<!doctype html" in html.lower() or "<html" in html.lower()
    assert "周会" in html
    assert "大家好" in html and "我补充一点" in html
    assert "柱状图显示延迟下降" in html
    for name in ("export.html", "report.md"):
        output = directory / name
        assert output.is_file() and output.stat().st_size > 0, name
    assert provider.report_calls == 0  # 未使用测试替身报告生成器
    state = store.pipeline_state(sid)
    assert state["status"] == "done"
    assert state["stages"]["report"]["status"] == "done"
    assert state["files"]["report"] == str(directory / "report.html")
    assert not (directory / "audio/sys.wav").exists()


def test_resolve_tracks_maps_recorded_and_imported_audio() -> None:
    from mrec.ai.pipeline import _resolve_tracks

    assert _resolve_tracks(None) == [("sys", "other"), ("mic", "me")]
    assert _resolve_tracks({}) == [("sys", "other"), ("mic", "me")]
    assert _resolve_tracks({"sys": {}, "mic": {}}) == [("sys", "other"), ("mic", "me")]
    # 导入视频只有混合音轨，无法区分说话人。
    assert _resolve_tracks({"mixed": {"file": "audio/mixed.wav"}}) == [("mixed", "unknown")]
    # 未知轨名不谎称是「对方」。
    assert _resolve_tracks({"custom": {}}) == [("custom", "unknown")]


def test_pipeline_imported_mixed_track_marks_unknown_speaker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, sid, provider, config, _ = _make_env(tmp_path, monkeypatch, frames=False)
    directory = store.session_dir(sid)
    meta = store.read_meta(sid)
    meta["audio"] = {
        "mixed": {"file": "audio/mixed.wav", "format": "wav", "rate": 16000, "channels": 1, "offset_ms": 0}
    }
    store.write_meta(sid, meta)
    (directory / "audio/mixed.wav").write_bytes(b"RIFF" + b"\x00" * 64)

    result = _run_pipeline(store, config, provider)(sid)

    assert result["status"] == "done"
    transcript = store.read_json(directory / "transcript.json")
    assert [track["track"] for track in transcript["tracks"]] == ["mixed"]
    assert [segment["speaker"] for segment in transcript["segments"]] == ["unknown"]
    assert provider.asr_calls == [("asr", "mixed_0.flac")]
    assert not (directory / "audio/mixed.wav").exists()
    assert (directory / "audio/mixed.flac").is_file()


def test_normalize_asr_segments_speaker_mapping() -> None:
    raw = {
        "segments": [
            {"start": 0.0, "end": 1.0, "speaker": "SPK0", "text": "甲"},
            {"start": 1.0, "end": 2.0, "speaker": "spk1", "text": "乙"},
            {"start": 2.0, "end": 3.0, "speaker": "SPK-unknown", "text": "丙"},
            {"start": 3.0, "end": 4.0, "text": "丁"},
        ]
    }
    mixed = normalize_asr_segments(
        raw, track="mixed", speaker="unknown", offset_ms=0, chunk_start_s=0.0, chunk_end_s=4.0
    )
    assert [seg["speaker"] for seg in mixed] == ["spk0", "spk1", "unknown", "unknown"]
    assert [(seg["start_ms"], seg["end_ms"]) for seg in mixed] == [
        (0, 1000),
        (1000, 2000),
        (2000, 3000),
        (3000, 4000),
    ]

    # sys / mic 永远使用音轨映射，忽略服务端返回的 speaker。
    sys_segments = normalize_asr_segments(
        raw, track="sys", speaker="other", offset_ms=100, chunk_start_s=0.0, chunk_end_s=4.0
    )
    mic_segments = normalize_asr_segments(
        raw, track="mic", speaker="me", offset_ms=200, chunk_start_s=0.0, chunk_end_s=4.0
    )
    assert {seg["speaker"] for seg in sys_segments} == {"other"}
    assert {seg["speaker"] for seg in mic_segments} == {"me"}


def _use_mixed_track(store: SessionStore, sid: str) -> None:
    directory = store.session_dir(sid)
    meta = store.read_meta(sid)
    meta["audio"] = {
        "mixed": {"file": "audio/mixed.wav", "format": "wav", "rate": 16000, "channels": 1, "offset_ms": 0}
    }
    store.write_meta(sid, meta)
    (directory / "audio/mixed.wav").write_bytes(b"RIFF" + b"\x00" * 64)


def test_pipeline_mixed_diarize_single_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, sid, provider, config, _ = _make_env(tmp_path, monkeypatch, frames=False)
    directory = store.session_dir(sid)
    _use_mixed_track(store, sid)
    config["ai"]["asr"]["diarize_mixed"] = True
    config["ai"]["asr"]["diarize_max_minutes"] = 120
    provider.mixed_response = {
        "segments": [
            {"start": 0.0, "end": 1.5, "speaker": "SPK0", "text": "大家好"},
            {"start": 1.5, "end": 3.0, "speaker": "SPK1", "text": "你好"},
        ]
    }

    result = _run_pipeline(store, config, provider)(sid)

    assert result["status"] == "done"
    assert provider.asr_calls == [("asr", "mixed.flac")]
    assert provider.asr_spk_calls == [("mixed.flac", True)]
    assert not (directory / "cache/asr_slices").exists()
    transcript = store.read_json(directory / "transcript.json")
    assert transcript["segments"] == [
        {"start_ms": 0, "end_ms": 1500, "speaker": "spk0", "text": "大家好"},
        {"start_ms": 1500, "end_ms": 3000, "speaker": "spk1", "text": "你好"},
    ]
    assert transcript["tracks"][0]["chunks"] == [
        {"index": 0, "start_s": 0.0, "end_s": 30.0, "start_ms": 0, "end_ms": 30000}
    ]

    # 续跑命中带 spk=True 的缓存键，不再发起 ASR 请求。
    result2 = _run_pipeline(store, config, provider)(sid)
    assert result2["status"] == "done"
    assert provider.asr_calls == [("asr", "mixed.flac")]
    assert store.read_json(directory / "transcript.json")["segments"] == transcript["segments"]


def test_pipeline_mixed_diarize_falls_back_when_too_long(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, sid, provider, config, _ = _make_env(tmp_path, monkeypatch, frames=False)
    directory = store.session_dir(sid)
    _use_mixed_track(store, sid)
    config["ai"]["asr"]["diarize_mixed"] = True
    config["ai"]["asr"]["diarize_max_minutes"] = 1
    config["ai"]["asr"]["chunk_minutes"] = 1
    monkeypatch.setattr(pipeline_mod, "probe_duration_s", lambda path, **kwargs: 120.0)

    result = _run_pipeline(store, config, provider)(sid)

    assert result["status"] == "done"
    assert any("diarize_max_minutes" in warning for warning in result["warnings"])
    assert len(provider.asr_calls) == 2
    assert all(name.startswith("mixed_") for _role, name in provider.asr_calls)
    assert all(spk is False for _name, spk in provider.asr_spk_calls)
    transcript = store.read_json(directory / "transcript.json")
    assert [seg["speaker"] for seg in transcript["segments"]] == ["unknown", "unknown"]
    assert len(transcript["tracks"][0]["chunks"]) == 2
    assert (directory / "cache/asr_slices/mixed_0.flac").is_file()
    assert (directory / "cache/asr_slices/mixed_1.flac").is_file()


def test_pipeline_dual_track_ignores_diarize_mixed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, sid, provider, config, _ = _make_env(tmp_path, monkeypatch, frames=False)
    directory = store.session_dir(sid)
    config["ai"]["asr"]["diarize_mixed"] = True
    config["ai"]["asr"]["diarize_max_minutes"] = 120

    result = _run_pipeline(store, config, provider)(sid)

    assert result["status"] == "done"
    assert provider.asr_calls == [("asr", "sys_0.flac"), ("asr", "mic_0.flac")]
    assert all(spk is False for _name, spk in provider.asr_spk_calls)
    transcript = store.read_json(directory / "transcript.json")
    assert {seg["speaker"] for seg in transcript["segments"]} == {"me", "other"}
    assert (directory / "cache/asr_slices/sys_0.flac").is_file()
    assert (directory / "cache/asr_slices/mic_0.flac").is_file()
    assert "说话人 1" in format_transcript(
        [{"start_ms": 0, "end_ms": 1000, "speaker": "spk0", "text": "甲"}]
    )


# ---------------------------------------------------------------------------
# OCR 坐标结果解析与持久化
# ---------------------------------------------------------------------------


def test_parse_ocr_result_with_items_size_and_legacy_fallbacks() -> None:
    raw = json.dumps(
        {
            "text": " 标题\n正文 ",
            "size": [1920, 1080],
            "items": [
                {"text": " 标题 ", "box": [100, 80, 400, 60], "score": 0.98},
                {"text": "正文", "box": [120.5, 200, 300, 40]},
                {"text": "无 score 坏框", "box": [1, 2, 3], "score": 0.5},
                {"text": "负宽", "box": [10, 10, -5, 20], "score": 0.5},
                {"text": "负坐标", "box": [-1, 10, 50, 20], "score": 0.5},
                {"text": "", "box": [10, 10, 50, 20], "score": 0.5},
                {"text": "坏分数", "box": [10, 10, 50, 20], "score": "high"},
                {"text": 123, "box": [10, 10, 50, 20], "score": 0.5},
                "not-a-dict",
            ],
        },
        ensure_ascii=False,
    )
    text, items, size = pipeline_mod._parse_ocr_result(raw)
    assert text == "标题\n正文"
    assert size == [1920, 1080]
    assert items == [
        {"text": "标题", "box": [100.0, 80.0, 400.0, 60.0], "score": 0.98},
        {"text": "正文", "box": [120.5, 200.0, 300.0, 40.0]},
        {"text": "坏分数", "box": [10.0, 10.0, 50.0, 20.0]},
    ]

    # 旧格式（只有 text）与纯文本：保留 ocr_text，不带坐标。
    text, items, size = pipeline_mod._parse_ocr_result(json.dumps({"text": "旧格式"}, ensure_ascii=False))
    assert (text, items, size) == ("旧格式", [], None)
    text, items, size = pipeline_mod._parse_ocr_result("纯文本 OCR\n第二行")
    assert (text, items, size) == ("纯文本 OCR\n第二行", [], None)

    # size 非法时 items 不可用于渲染，只保留 text。
    for bad_size in ([0, 1080], [1920], [-1, 10], ["1920", 1080], None):
        raw_bad = json.dumps(
            {
                "text": "仅文字",
                "size": bad_size,
                "items": [{"text": "块", "box": [10, 10, 50, 20], "score": 0.9}],
            },
            ensure_ascii=False,
        )
        text, items, size = pipeline_mod._parse_ocr_result(raw_bad)
        assert text == "仅文字" and items == [] and size is None


def test_parse_ocr_result_caps_items_at_2000() -> None:
    raw = json.dumps(
        {
            "text": "很多行",
            "size": [1000, 1000],
            "items": [
                {"text": f"t{index}", "box": [0, index % 900, 10, 10], "score": 0.9}
                for index in range(2005)
            ],
        },
        ensure_ascii=False,
    )
    _, items, size = pipeline_mod._parse_ocr_result(raw)
    assert size == [1000, 1000]
    assert len(items) == 2000
    assert items[0]["text"] == "t0" and items[-1]["text"] == "t1999"


def test_pipeline_persists_ocr_items_and_size_in_outputs_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = FakeProvider()
    provider.ocr_payloads = [
        json.dumps(
            {
                "text": "标题\n右侧正文",
                "size": [1920, 1080],
                "items": [
                    {"text": "标题", "box": [192, 108, 480, 54], "score": 0.97},
                    {"text": "右侧正文", "box": [960, 540, 300, 40]},
                    {"text": "坏框", "box": [10, 10, 0, 20], "score": 0.5},
                ],
            },
            ensure_ascii=False,
        ),
        json.dumps({"text": "旧格式文字"}, ensure_ascii=False),
    ]
    store, sid, provider, config, _ = _make_env(tmp_path, monkeypatch, provider=provider)
    directory = store.session_dir(sid)

    result = _run_pipeline(store, config, provider)(sid)

    assert result["status"] == "done"
    frames_ai = store.read_json(directory / "frames_ai.json")
    first, second = frames_ai["frames"]
    assert first["ocr_text"] == "标题\n右侧正文"
    assert first["ocr_size"] == [1920, 1080]
    assert first["ocr_items"] == [
        {"text": "标题", "box": [192.0, 108.0, 480.0, 54.0], "score": 0.97},
        {"text": "右侧正文", "box": [960.0, 540.0, 300.0, 40.0]},
    ]
    assert second["ocr_text"] == "旧格式文字"
    assert second["ocr_items"] == [] and second["ocr_size"] is None

    cached_first = store.read_json(directory / "cache/frames_ai/f1.json")
    assert cached_first["ocr_size"] == [1920, 1080]
    assert cached_first["ocr_items"] == first["ocr_items"]

    # 续跑命中缓存：字段从 cache 恢复，不再调用 OCR。
    result2 = _run_pipeline(store, config, provider)(sid)
    assert result2["status"] == "done"
    assert provider.ocr_calls == 2
    frames_ai2 = store.read_json(directory / "frames_ai.json")
    assert frames_ai2["frames"][0]["ocr_items"] == first["ocr_items"]
    assert frames_ai2["frames"][0]["ocr_size"] == [1920, 1080]
    assert frames_ai2["frames"][1]["ocr_items"] == [] and frames_ai2["frames"][1]["ocr_size"] is None


def test_ocr_prompt_version_bumped_for_coordinates() -> None:
    from mrec.ai.prompts import OCR_PROMPT_VERSION

    assert OCR_PROMPT_VERSION == "ocr-v2"
