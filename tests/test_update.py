"""更新检查：版本比较、GitHub 查询与缓存。"""

from __future__ import annotations

import json

import mrec.update as update


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


class _FakeOpener:
    def __init__(self, payload=None, error=None):
        self.payload = payload
        self.error = error
        self.calls = []

    def open(self, request, timeout=None):
        self.calls.append((request, timeout))
        if self.error is not None:
            raise self.error
        return _FakeResponse(self.payload)


def _patch_opener(monkeypatch, payload=None, error=None):
    captured = {"proxies": [], "opener": None}

    def fake_build_opener(handler):
        captured["proxies"].append(dict(handler.proxies))
        opener = _FakeOpener(payload=payload, error=error)
        captured["opener"] = opener
        return opener

    monkeypatch.setattr(update, "build_opener", fake_build_opener)
    return captured


def test_parse_version_handles_prefixes_and_suffixes():
    assert update.parse_version("v0.1.0") == (0, 1, 0)
    assert update.parse_version("1.2.3-beta") == (1, 2, 3)
    assert update.parse_version("  2 ") == (2,)
    assert update.parse_version("nightly") == ()


def test_is_newer_compares_numerically():
    assert update.is_newer("v0.2.0", "0.1.0")
    assert update.is_newer("1.0", "0.9.9")
    assert not update.is_newer("0.1.0", "0.1")
    assert not update.is_newer("0.1.0", "0.1.0")
    assert not update.is_newer("nightly", "0.1.0")


def test_check_for_update_reads_latest_release(monkeypatch):
    captured = _patch_opener(
        monkeypatch,
        payload={
            "tag_name": "v0.2.0",
            "html_url": "https://github.com/o/r/releases/tag/v0.2.0",
            "published_at": "2026-01-01T00:00:00Z",
            "body": "notes",
        },
    )
    result = update.check_for_update(current="0.1.0")
    assert result["ok"] is True
    assert result["latest"] == "0.2.0"
    assert result["update_available"] is True
    assert result["url"].endswith("v0.2.0")
    assert captured["proxies"] == [{}]
    assert captured["opener"].calls


def test_check_for_update_reports_network_errors(monkeypatch):
    _patch_opener(monkeypatch, error=OSError("offline"))
    result = update.check_for_update(current="0.1.0")
    assert result["ok"] is False
    assert "offline" in result["error"]
    assert result["update_available"] is False


def test_check_for_update_rejects_bad_repo_without_request(monkeypatch):
    calls = []

    monkeypatch.setattr(update, "build_opener", lambda handler: calls.append(handler))
    result = update.check_for_update(repo="not-a-repo", current="0.1.0")
    assert result["ok"] is False
    assert "仓库名不合法" in result["error"]
    assert calls == []


def test_check_for_update_default_ignores_environment_proxies(monkeypatch):
    for key in (
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
    ):
        monkeypatch.setenv(key, "http://127.0.0.1:9")
    captured = _patch_opener(monkeypatch, payload={"tag_name": "v0.2.0"})
    result = update.check_for_update(current="0.1.0")
    assert result["ok"] is True
    assert captured["proxies"] == [{}]


def test_check_for_update_uses_configured_proxy(monkeypatch):
    captured = _patch_opener(monkeypatch, payload={"tag_name": "v0.2.0"})
    result = update.check_for_update(current="0.1.0", proxy="http://127.0.0.1:19999")
    assert result["ok"] is True
    assert captured["proxies"] == [
        {"http": "http://127.0.0.1:19999", "https": "http://127.0.0.1:19999"}
    ]


def test_update_checker_reads_proxy_from_provider(monkeypatch):
    configured = {"value": ""}
    seen = []

    def fake_check_for_update(**kwargs):
        seen.append(kwargs["proxy"])
        return {"ok": True, "current": "0.1.0", "latest": "0.2.0", "update_available": True}

    monkeypatch.setattr(update, "check_for_update", fake_check_for_update)
    checker = update.UpdateChecker(
        current="0.1.0",
        proxy_provider=lambda: configured["value"],
    )
    assert checker.check()["ok"] is True
    configured["value"] = "http://127.0.0.1:19999"
    assert checker.check()["ok"] is True
    assert seen == ["", "http://127.0.0.1:19999"]


def test_update_checker_caches_and_never_raises():
    def boom():
        raise RuntimeError("boom")

    checker = update.UpdateChecker(current="0.1.0", fetcher=boom)
    initial = checker.snapshot()
    assert initial["ok"] is False
    assert initial["error"] is None
    assert initial["checking"] is False

    result = checker.check()
    assert result["ok"] is False
    assert "boom" in result["error"]
    assert checker.snapshot()["error"] == result["error"]
