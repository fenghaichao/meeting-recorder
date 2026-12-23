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
    monkeypatch.setattr(
        update,
        "urlopen",
        lambda request, timeout: _FakeResponse(
            {
                "tag_name": "v0.2.0",
                "html_url": "https://github.com/o/r/releases/tag/v0.2.0",
                "published_at": "2026-01-01T00:00:00Z",
                "body": "notes",
            }
        ),
    )
    result = update.check_for_update(current="0.1.0")
    assert result["ok"] is True
    assert result["latest"] == "0.2.0"
    assert result["update_available"] is True
    assert result["url"].endswith("v0.2.0")


def test_check_for_update_reports_network_errors(monkeypatch):
    def boom(request, timeout):
        raise OSError("offline")

    monkeypatch.setattr(update, "urlopen", boom)
    result = update.check_for_update(current="0.1.0")
    assert result["ok"] is False
    assert "offline" in result["error"]
    assert result["update_available"] is False


def test_check_for_update_rejects_bad_repo_without_request(monkeypatch):
    def boom(request, timeout):
        raise AssertionError("不应联网")

    monkeypatch.setattr(update, "urlopen", boom)
    result = update.check_for_update(repo="not-a-repo", current="0.1.0")
    assert result["ok"] is False
    assert "仓库名不合法" in result["error"]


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
