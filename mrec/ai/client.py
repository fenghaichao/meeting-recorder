"""OpenAI 兼容与 MiniMax 协议的多角色 HTTP 客户端。

本模块只负责把不同服务商的请求格式隔离在客户端内：上层拿到的是
标准化的聊天结果（``text/usage/raw``）或原始 ASR JSON。所有网络错误
都会转换为 ``AIError``，错误文本中不会包含 API 密钥。
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit, urlunsplit

import httpx

from ..core.proxy import build_client


class AIError(RuntimeError):
    """AI 调用失败；携带 HTTP 状态码与是否可重试。"""

    def __init__(self, message: str, *, status: int | None = None, retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


_CHAT_PROTOCOLS = {"openai", "openai_chat"}
_TRANSCRIBE_PROTOCOLS = {"openai", "minimax_asr", "minimax_speech_to_text"}
_MAX_RETRY_AFTER_S = 30.0


_VERSIONED_PATH_RE = re.compile(r"/v\d+$")


def build_endpoint(base_url: str, suffix: str) -> str:
    """把 base_url 与 API 子路径拼接为完整 URL。

    末尾斜杠会被忽略；路径已经带版本段（``/v1``、``/v3``、``/v4`` 等）时
    直接追加子路径，否则在中间补上 ``/v1``。例如::

        build_endpoint("https://api.deepseek.com", "chat/completions")
        -> "https://api.deepseek.com/v1/chat/completions"
        build_endpoint("https://api.minimax.cn/v1/", "speech_to_text")
        -> "https://api.minimax.cn/v1/speech_to_text"
        build_endpoint("https://open.bigmodel.cn/api/paas/v4", "chat/completions")
        -> "https://open.bigmodel.cn/api/paas/v4/chat/completions"
    """

    base = (base_url or "").strip().rstrip("/")
    suffix = (suffix or "").strip("/")
    if not base:
        raise AIError("AI 服务 base_url 不能为空", retryable=False)
    parts = urlsplit(base)
    path = parts.path.rstrip("/")
    versioned = bool(_VERSIONED_PATH_RE.search(path))
    full_path = f"{path}/{suffix}" if versioned else f"{path}/v1/{suffix}"
    return urlunsplit((parts.scheme, parts.netloc, full_path, parts.query, ""))


def chat_completions_url(base_url: str) -> str:
    return build_endpoint(base_url, "chat/completions")


def transcriptions_url(base_url: str) -> str:
    return build_endpoint(base_url, "audio/transcriptions")


def speech_to_text_url(base_url: str) -> str:
    return build_endpoint(base_url, "speech_to_text")


def _audio_mime(filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    return {
        ".flac": "audio/flac",
        ".wav": "audio/wav",
        ".mp3": "audio/mpeg",
        ".m4a": "audio/mp4",
        ".ogg": "audio/ogg",
        ".opus": "audio/opus",
        ".webm": "audio/webm",
    }.get(suffix, "application/octet-stream")


def _content_to_text(content: Any) -> str | None:
    """提取 chat completion 的文本内容；无法识别时返回 None。"""

    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        saw_text = False
        for block in content:
            if isinstance(block, str):
                parts.append(block)
                saw_text = True
            elif isinstance(block, dict):
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
                    saw_text = True
        return "".join(parts) if saw_text else None
    return None


class OpenAICompatibleClient:
    """按角色配置创建的小型 HTTP 客户端。

    ``role`` 至少需要 ``base_url``、``api_key``、``model``，可选
    ``provider``、``protocol``、``timeout_s``、``max_retries``。``sleep``
    可注入测试用替身，避免重试测试真的等待。``proxy`` 为应用级显式代理，
    默认空字符串表示直连（忽略系统/环境代理）。
    """

    def __init__(
        self,
        role: Mapping[str, Any],
        *,
        role_name: str | None = None,
        sleep: Callable[[float], None] | None = None,
        http_client: httpx.Client | None = None,
        proxy: str = "",
    ):
        if not isinstance(role, Mapping):
            raise AIError("AI 角色配置必须是映射", retryable=False)
        self.role: dict[str, Any] = dict(role)
        self.role_name = str(
            role_name or self.role.get("role_name") or self.role.get("role") or self.role.get("name") or "ai"
        )
        missing = [
            field
            for field in ("base_url", "api_key", "model")
            if not isinstance(self.role.get(field), str) or not str(self.role.get(field)).strip()
        ]
        if missing:
            locations = "、".join(f"ai.{self.role_name}.{field}" for field in missing)
            raise AIError(
                f"AI 角色「{self.role_name}」缺少配置：{'、'.join(missing)}；请检查 {locations}",
                retryable=False,
            )
        self.base_url = str(self.role["base_url"]).strip()
        if not self.base_url.lower().startswith(("http://", "https://")):
            raise AIError(
                f"AI 角色「{self.role_name}」的 base_url 必须以 http:// 或 https:// 开头",
                retryable=False,
            )
        self.api_key = str(self.role["api_key"]).strip()
        self.model = str(self.role["model"]).strip()
        self.provider = str(self.role.get("provider") or "").strip()
        self.protocol = str(self.role.get("protocol") or "openai").strip().lower()
        try:
            self.timeout_s = float(self.role.get("timeout_s") or 60.0)
        except (TypeError, ValueError) as exc:
            raise AIError(f"AI 角色「{self.role_name}」的 timeout_s 配置无效", retryable=False) from exc
        if self.timeout_s <= 0:
            raise AIError(f"AI 角色「{self.role_name}」的 timeout_s 必须大于 0", retryable=False)
        if self.role.get("diarize_mixed") is True:
            # 配置层已归一化；直接构造角色参数时也保持整段分离有效超时一致。
            self.timeout_s = 3600.0
        try:
            self.max_retries = max(0, int(self.role.get("max_retries", 0) or 0))
        except (TypeError, ValueError) as exc:
            raise AIError(f"AI 角色「{self.role_name}」的 max_retries 配置无效", retryable=False) from exc

        self._sleep: Callable[[float], None] = sleep or time.sleep
        self.proxy = (proxy or "").strip()
        self._owns_client = http_client is None
        self._client = http_client or build_client(
            proxy=self.proxy,
            timeout=httpx.Timeout(self.timeout_s),
            follow_redirects=False,
        )

    # ---------- 生命周期 ----------
    def close(self) -> None:
        if self._owns_client:
            try:
                self._client.close()
            except Exception:
                pass

    def __enter__(self) -> "OpenAICompatibleClient":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ---------- 协议检查与错误脱敏 ----------
    def ensure_protocol(self, capability: str) -> None:
        if capability == "chat":
            if self.protocol not in _CHAT_PROTOCOLS:
                raise AIError(
                    f"AI 角色「{self.role_name}」不支持聊天协议：{self.protocol}（支持 openai / openai_chat）",
                    retryable=False,
                )
        elif capability == "transcribe":
            if self.protocol not in _TRANSCRIBE_PROTOCOLS:
                raise AIError(
                    f"ASR 角色「{self.role_name}」不支持转写协议：{self.protocol}"
                    "（支持 openai / minimax_asr / minimax_speech_to_text）",
                    retryable=False,
                )
        else:
            raise AIError(f"未知 AI 能力：{capability}", retryable=False)

    def _redact(self, text: str) -> str:
        if not text:
            return ""
        if self.api_key:
            text = text.replace(self.api_key, "***")
        return text

    def _headers(self, *, json_body: bool) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
        }
        if json_body:
            headers["Content-Type"] = "application/json"
        return headers

    def _response_error(self, response: httpx.Response, *, retryable: bool) -> AIError:
        status = response.status_code
        try:
            body = response.text or ""
        except Exception:
            body = ""
        body = body.strip().replace("\r\n", "\n").replace("\n", " ")
        if len(body) > 400:
            body = body[:400] + "…"
        body = self._redact(body)
        detail = f"：{body}" if body else ""
        return AIError(
            f"AI 服务返回 HTTP {status}（角色 {self.role_name}）{detail}",
            status=status,
            retryable=retryable,
        )

    def _retry_delay(self, attempt: int, response: httpx.Response | None = None) -> float:
        delay = min(30.0, 1.0 * (2**attempt))
        if response is not None:
            raw = response.headers.get("Retry-After")
            if raw is not None:
                try:
                    retry_after = float(str(raw).strip())
                except ValueError:
                    retry_after = None
                if retry_after is not None and 0.0 <= retry_after <= _MAX_RETRY_AFTER_S:
                    delay = retry_after
        return delay

    def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        attempts = self.max_retries + 1
        last_error: AIError | None = None
        for attempt in range(attempts):
            try:
                response = self._client.request(method, url, timeout=self.timeout_s, **kwargs)
            except httpx.TimeoutException:
                last_error = AIError(
                    f"AI 服务请求超时（角色 {self.role_name}，超时 {self.timeout_s:g}s）",
                    status=None,
                    retryable=True,
                )
                if attempt < self.max_retries:
                    self._sleep(self._retry_delay(attempt))
                    continue
                raise last_error from None
            except httpx.RequestError as exc:
                last_error = AIError(
                    self._redact(f"AI 服务网络错误（角色 {self.role_name}）：{exc}"),
                    status=None,
                    retryable=True,
                )
                if attempt < self.max_retries:
                    self._sleep(self._retry_delay(attempt))
                    continue
                raise last_error from None

            status = response.status_code
            if 200 <= status < 300:
                return response

            retryable = status == 429 or 500 <= status <= 599
            error = self._response_error(response, retryable=retryable)
            if retryable and attempt < self.max_retries:
                last_error = error
                self._sleep(self._retry_delay(attempt, response))
                continue
            raise error
        if last_error is not None:
            raise last_error
        raise AIError(f"AI 服务请求失败（角色 {self.role_name}）", retryable=True)

    def _parse_json(self, response: httpx.Response) -> dict[str, Any]:
        status = response.status_code
        try:
            data = response.json()
        except (ValueError, TypeError):
            raise AIError(
                f"AI 服务返回了非 JSON 响应（角色 {self.role_name}，HTTP {status}）",
                status=status,
                retryable=False,
            ) from None
        if not isinstance(data, dict):
            raise AIError(
                f"AI 服务响应格式异常（角色 {self.role_name}，HTTP {status}）：根节点不是 JSON 对象",
                status=status,
                retryable=False,
            )
        return data

    # ---------- Chat ----------
    def _should_omit_temperature(self) -> bool:
        # MiniMax-M3.1-Flash 不支持可调 temperature/top_p。
        return "minimax-m3.1-flash" in self.model.lower()

    def chat(
        self,
        messages: list[dict[str, Any]],
        temperature: float | None = None,
        max_tokens: int | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """调用 ``/v1/chat/completions``，返回 ``{text, usage, raw}``。"""

        self.ensure_protocol("chat")
        if not isinstance(messages, list) or not messages:
            raise AIError(f"AI 聊天请求失败（角色 {self.role_name}）：messages 不能为空", retryable=False)
        body: dict[str, Any] = {"model": self.model, "messages": messages}
        effective_temperature = temperature if temperature is not None else self.role.get("temperature")
        if effective_temperature is not None and not self._should_omit_temperature():
            body["temperature"] = effective_temperature
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        if response_format is not None:
            body["response_format"] = response_format

        url = chat_completions_url(self.base_url)
        response = self._request(
            "POST",
            url,
            headers=self._headers(json_body=True),
            json=body,
        )
        data = self._parse_json(response)
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise AIError(
                f"AI 服务响应格式异常（角色 {self.role_name}）：缺少 choices",
                status=response.status_code,
                retryable=False,
            )
        message = choices[0].get("message")
        if not isinstance(message, dict):
            raise AIError(
                f"AI 服务响应格式异常（角色 {self.role_name}）：缺少 choices[0].message",
                status=response.status_code,
                retryable=False,
            )
        text = _content_to_text(message.get("content"))
        if text is None:
            raise AIError(
                f"AI 服务响应格式异常（角色 {self.role_name}）：缺少文本内容",
                status=response.status_code,
                retryable=False,
            )
        usage = data.get("usage")
        if not isinstance(usage, dict):
            usage = {}
        return {"text": text, "usage": usage, "raw": data}

    # ---------- ASR ----------
    def transcribe(
        self,
        file_path_or_bytes: str | Path | bytes | bytearray | memoryview,
        filename: str | None = None,
        language: str | None = None,
        prompt: str | None = None,
        spk: bool = False,
    ) -> dict[str, Any]:
        """上传音频并返回服务商原始 JSON（OpenAI 或 MiniMax）。

        ``spk=True`` 仅在 OpenAI 兼容协议下附加 ``spk=true`` 表单字段以启用
        服务端说话人分离；其它协议忽略该参数，不发送任何额外字段。
        """

        self.ensure_protocol("transcribe")
        if isinstance(file_path_or_bytes, (bytes, bytearray, memoryview)):
            content = bytes(file_path_or_bytes)
            resolved_filename = str(filename or "audio.flac")
        else:
            path = Path(file_path_or_bytes)
            if not path.is_file():
                raise AIError(
                    f"待转写音频不存在（角色 {self.role_name}）：{path}",
                    retryable=False,
                )
            try:
                content = path.read_bytes()
            except OSError as exc:
                raise AIError(
                    f"读取待转写音频失败（角色 {self.role_name}）：{path}（{exc}）",
                    retryable=False,
                ) from None
            resolved_filename = str(filename or path.name)
        if not content:
            raise AIError(f"待转写音频为空（角色 {self.role_name}）：{resolved_filename}", retryable=False)
        if not resolved_filename:
            resolved_filename = "audio.flac"

        form: dict[str, str] = {
            "model": self.model,
            "response_format": "verbose_json",
        }
        headers = self._headers(json_body=False)
        if self.protocol in {"minimax_asr", "minimax_speech_to_text"}:
            url = speech_to_text_url(self.base_url)
            form["timestamp_level"] = "word"
            if language:
                # MiniMax ASR 通过请求头传递语言。
                headers["language"] = str(language)
        else:
            url = transcriptions_url(self.base_url)
            if language:
                form["language"] = str(language)
            if prompt:
                form["prompt"] = str(prompt)
            if spk:
                form["spk"] = "true"

        files = {"file": (resolved_filename, content, _audio_mime(resolved_filename))}
        response = self._request(
            "POST",
            url,
            headers=headers,
            data=form,
            files=files,
        )
        return self._parse_json(response)
