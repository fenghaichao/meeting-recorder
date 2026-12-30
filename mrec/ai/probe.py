"""配置页使用的轻量 AI 角色连通性测试。

所有失败（配置缺失、认证失败、网络异常、响应异常）都收敛为
``{ok: False, message, latency_ms}``，不会向 HTTP 层抛出 500。
"""

from __future__ import annotations

import io
import time
import wave
from typing import Any, Callable, Mapping

import httpx

from ..core.model_catalog import auth_failure_hint
from .client import AIError, OpenAICompatibleClient


def _tiny_wav_bytes() -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(b"\x00\x00" * 8000)  # 0.5 秒静音
    return buffer.getvalue()


def test_role_connection(
    role: str,
    cfg: Mapping[str, Any],
    *,
    sleep: Callable[[float], None] | None = None,
    http_client: httpx.Client | None = None,
    proxy: str = "",
) -> dict[str, Any]:
    """对指定角色发起一次最小真实请求，返回 ``{ok, message, latency_ms}``。

    - ``openai`` / ``openai_chat`` 角色发送一条极短的聊天消息；
    - ``minimax_asr`` / ``minimax_speech_to_text`` 或角色名为 ``asr`` 时，
      上传一段 0.5 秒的合成静音 WAV 验证转写端点；
    - 连接测试不重试，单次超时最多 30 秒，避免配置页长时间等待。
    """

    started = time.perf_counter()
    client: OpenAICompatibleClient | None = None
    probe_cfg: dict[str, Any] = dict(cfg) if isinstance(cfg, Mapping) else {}
    try:
        if not isinstance(cfg, Mapping):
            raise AIError("角色配置必须是映射", retryable=False)
        probe_cfg["max_retries"] = 0
        # 连接测试只发 0.5 秒静音且不传 spk，不需要整段分离的 3600 秒超时兜底。
        probe_cfg.pop("diarize_mixed", None)
        try:
            configured_timeout = float(probe_cfg.get("timeout_s") or 30.0)
        except (TypeError, ValueError):
            configured_timeout = 30.0
        probe_cfg["timeout_s"] = max(1.0, min(configured_timeout, 30.0))

        role_name = str(role or "ai")
        client = OpenAICompatibleClient(
            probe_cfg,
            role_name=role_name,
            sleep=sleep,
            http_client=http_client,
            proxy=proxy,
        )
        protocol = client.protocol
        is_asr = role_name.lower() == "asr" or protocol in {"minimax_asr", "minimax_speech_to_text"}
        if is_asr:
            client.ensure_protocol("transcribe")
            raw = client.transcribe(
                _tiny_wav_bytes(),
                filename="ping.wav",
                language=probe_cfg.get("language") or None,
            )
            if not isinstance(raw, dict):
                raise AIError("ASR 连接测试响应不是 JSON 对象", retryable=False)
            message = "连接成功（ASR 端点可用）"
        else:
            client.ensure_protocol("chat")
            result = client.chat([{"role": "user", "content": "请只回复 OK"}])
            if not isinstance(result.get("text"), str):
                raise AIError("聊天连接测试响应缺少文本", retryable=False)
            message = "连接成功（聊天端点可用）"
        latency_ms = max(0, int(round((time.perf_counter() - started) * 1000)))
        return {"ok": True, "message": message, "latency_ms": latency_ms}
    except AIError as exc:
        latency_ms = max(0, int(round((time.perf_counter() - started) * 1000)))
        result: dict[str, Any] = {"ok": False, "message": str(exc), "latency_ms": latency_ms}
        if exc.status in (401, 403):
            hint = auth_failure_hint(
                str(probe_cfg.get("provider") or ""),
                model=str(probe_cfg.get("model") or ""),
                api_key=str(probe_cfg.get("api_key") or ""),
            )
            if hint:
                result["hint"] = hint
        return result
    except Exception as exc:  # 配置页测试接口永不因测试请求本身返回 500
        latency_ms = max(0, int(round((time.perf_counter() - started) * 1000)))
        message = f"连接测试失败：{exc}"
        # 兜底脱敏：即便异常来自第三方，也不回显配置中的密钥。
        try:
            api_key = str(cfg.get("api_key") or "") if isinstance(cfg, Mapping) else ""
        except Exception:
            api_key = ""
        if api_key:
            message = message.replace(api_key, "***")
        return {"ok": False, "message": message, "latency_ms": latency_ms}
    finally:
        if client is not None:
            client.close()
