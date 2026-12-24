"""系统代理环境变量处理测试。

覆盖 httpx 无法解析的 ``NO_PROXY`` 写法（带方括号的 IPv6、带掩码的 IPv6、
通配端口），以及客户端构造阶段不再崩溃的回归用例。
"""

from __future__ import annotations

import os

import httpx
import pytest

from mrec.ai.client import OpenAICompatibleClient
from mrec.core.proxy import (
    build_client,
    describe_proxy_environment,
    normalize_no_proxy,
)

_BROKEN_NO_PROXY = "localhost,127.0.0.1,::1,[::1]"


def _clear_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(key, raising=False)


def _mount_patterns(client: httpx.Client) -> list[str]:
    mounts = getattr(client, "_mounts", None)
    if mounts is None:  # pragma: no cover - httpx 结构变化时的兜底
        return []
    return sorted(pattern.pattern for pattern in mounts)


# ---------------------------------------------------------------------------
# 规范化
# ---------------------------------------------------------------------------


def test_normalize_strips_ipv6_brackets() -> None:
    scan = normalize_no_proxy(_BROKEN_NO_PROXY)
    assert scan.entries == ("localhost", "127.0.0.1", "::1")
    assert scan.dropped == ()
    assert scan.value == "localhost,127.0.0.1,::1"


def test_normalize_strips_ipv6_mask() -> None:
    assert normalize_no_proxy("::1/128").entries == ("::1",)
    assert normalize_no_proxy("[::1]/128").entries == ("::1",)
    assert normalize_no_proxy("[::1]:8080").entries == ("::1",)
    assert normalize_no_proxy("[fe80::1]").entries == ("fe80::1",)


def test_normalize_handles_wildcards() -> None:
    assert normalize_no_proxy("*:*").entries == ("*",)
    assert normalize_no_proxy("example.com:*").entries == ("example.com",)
    # httpx 只要看到 "*" 就忽略全部代理，其余条目没有意义
    assert normalize_no_proxy("localhost,*").entries == ("*",)


def test_normalize_keeps_usable_entries() -> None:
    raw = "localhost,127.0.0.1,::1,192.168.0.0/16,*.example.com,example.com,fe80::1"
    assert normalize_no_proxy(raw).entries == tuple(raw.split(","))
    assert normalize_no_proxy("http://skip.example.com").entries == ("http://skip.example.com",)


def test_normalize_drops_malformed_entries() -> None:
    scan = normalize_no_proxy("[::1,localhost")
    assert scan.entries == ("localhost",)
    assert scan.dropped == ("[::1",)


# ---------------------------------------------------------------------------
# 客户端构造
# ---------------------------------------------------------------------------


def test_build_client_survives_broken_no_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("NO_PROXY", _BROKEN_NO_PROXY)
    client = build_client(timeout=httpx.Timeout(5))
    try:
        patterns = _mount_patterns(client)
        # 规范化后的 IPv6 必须仍然作为直连白名单存在
        assert "all://[::1]" in patterns
        assert "all://localhost" in patterns
    finally:
        client.close()


def test_build_client_restores_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("NO_PROXY", _BROKEN_NO_PROXY)
    build_client(timeout=httpx.Timeout(5)).close()
    assert os.environ.get("NO_PROXY") == _BROKEN_NO_PROXY


def test_build_client_falls_back_on_broken_proxy_url(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTP_PROXY", "http://[::1")
    monkeypatch.setenv("NO_PROXY", "localhost")
    client = build_client(timeout=httpx.Timeout(5))
    try:
        assert client is not None
    finally:
        client.close()


def test_ai_client_construction_is_not_blocked_by_broken_no_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("NO_PROXY", _BROKEN_NO_PROXY)
    client = OpenAICompatibleClient(
        {
            "base_url": "https://api.example.com",
            "api_key": "secret",
            "model": "demo",
            "timeout_s": 5,
        }
    )
    try:
        assert client.base_url == "https://api.example.com"
    finally:
        client.close()


# ---------------------------------------------------------------------------
# 诊断
# ---------------------------------------------------------------------------


def test_describe_proxy_environment_reports_adjustment(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("NO_PROXY", _BROKEN_NO_PROXY)
    info = describe_proxy_environment()
    assert info["no_proxy"] == _BROKEN_NO_PROXY
    assert info["normalized_no_proxy"] == "localhost,127.0.0.1,::1"
    assert info["adjusted"] is True
    assert info["dropped"] == []
