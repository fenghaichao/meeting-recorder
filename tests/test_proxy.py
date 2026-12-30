"""应用级代理配置测试。

默认直连必须忽略系统/环境代理与畸形 ``NO_PROXY``；显式配置 ``proxy`` 时，
AI 客户端与连接测试只通过该代理构造。
"""

from __future__ import annotations

import os
from typing import Any

import httpx
import pytest

import mrec.ai.probe as probe_mod
from mrec.ai.client import OpenAICompatibleClient
from mrec.core.proxy import build_client

_BROKEN_NO_PROXY = "localhost,127.0.0.1,::1,[::1]"


def _set_all_proxy_env(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    for key in (
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
    ):
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("NO_PROXY", _BROKEN_NO_PROXY)
    monkeypatch.setenv("no_proxy", _BROKEN_NO_PROXY)


def _mount_patterns(client: httpx.Client) -> list[str]:
    mounts = getattr(client, "_mounts", None)
    if mounts is None:  # pragma: no cover - httpx 结构变化时的兜底
        return []
    return sorted(pattern.pattern for pattern in mounts)


def _proxy_endpoints(client: httpx.Client) -> list[tuple[str, str, int | None]]:
    endpoints: list[tuple[str, str, int | None]] = []
    for transport in getattr(client, "_mounts", {}).values():
        pool = getattr(transport, "_pool", None)
        proxy_url = getattr(pool, "_proxy_url", None)
        if proxy_url is None:
            continue
        scheme = proxy_url.scheme
        host = proxy_url.host
        endpoints.append(
            (
                scheme.decode() if isinstance(scheme, bytes) else str(scheme),
                host.decode() if isinstance(host, bytes) else str(host),
                proxy_url.port,
            )
        )
    return endpoints


def _role() -> dict[str, Any]:
    return {
        "base_url": "https://api.example.com",
        "api_key": "secret",
        "model": "demo",
        "timeout_s": 5,
    }


def test_build_client_default_is_direct_even_with_env_proxies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_all_proxy_env(monkeypatch, "http://127.0.0.1:9")
    client = build_client(timeout=httpx.Timeout(5))
    try:
        assert _mount_patterns(client) == []
        assert _proxy_endpoints(client) == []
        assert client._trust_env is False
    finally:
        client.close()
    # 不改写用户环境变量。
    assert os.environ["HTTP_PROXY"] == "http://127.0.0.1:9"
    assert os.environ["NO_PROXY"] == _BROKEN_NO_PROXY


def test_build_client_explicit_proxy_ignores_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_all_proxy_env(monkeypatch, "http://127.0.0.1:9")
    client = build_client(proxy="http://127.0.0.1:19999", timeout=httpx.Timeout(5))
    try:
        assert _mount_patterns(client) == ["all://"]
        assert _proxy_endpoints(client) == [("http", "127.0.0.1", 19999)]
        assert client._trust_env is False
    finally:
        client.close()


def test_build_client_survives_malformed_env_proxy_without_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://[::1")
    monkeypatch.setenv("HTTPS_PROXY", "not-a-url")
    monkeypatch.setenv("NO_PROXY", _BROKEN_NO_PROXY)
    client = build_client(timeout=httpx.Timeout(5))
    try:
        assert _mount_patterns(client) == []
        assert client._trust_env is False
    finally:
        client.close()


def test_ai_client_default_direct_with_broken_env_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://[::1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:1080")
    monkeypatch.setenv("NO_PROXY", _BROKEN_NO_PROXY)
    client = OpenAICompatibleClient(_role())
    try:
        assert client.base_url == "https://api.example.com"
        assert client.proxy == ""
        assert _mount_patterns(client._client) == []
        assert client._client._trust_env is False
    finally:
        client.close()


def test_ai_client_explicit_proxy_uses_only_configured_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_all_proxy_env(monkeypatch, "http://127.0.0.1:9")
    client = OpenAICompatibleClient(_role(), proxy=" http://127.0.0.1:19999 ")
    try:
        assert client.proxy == "http://127.0.0.1:19999"
        assert _mount_patterns(client._client) == ["all://"]
        assert _proxy_endpoints(client._client) == [("http", "127.0.0.1", 19999)]
        assert client._client._trust_env is False
    finally:
        client.close()


def test_probe_passes_configured_proxy_to_client(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    class RecordingClient:
        def __init__(self, role: dict[str, Any], **kwargs: Any) -> None:
            self.protocol = role.get("protocol", "openai")
            seen.append(str(kwargs.get("proxy", "")))

        def ensure_protocol(self, capability: str) -> None:
            return None

        def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
            return {"text": "OK"}

        def close(self) -> None:
            return None

    monkeypatch.setattr(probe_mod, "OpenAICompatibleClient", RecordingClient)
    ok = probe_mod.test_role_connection(
        "llm",
        {"base_url": "https://api.example.com", "api_key": "k", "model": "m"},
        proxy="http://127.0.0.1:19999",
    )
    direct = probe_mod.test_role_connection(
        "llm",
        {"base_url": "https://api.example.com", "api_key": "k", "model": "m"},
    )
    assert ok["ok"] is True and direct["ok"] is True
    assert seen == ["http://127.0.0.1:19999", ""]
