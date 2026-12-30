from __future__ import annotations

import json

import httpx
import pytest
import yaml

from mrec.ai.client import OpenAICompatibleClient
from mrec.core import (
    ConfigError,
    ConfigManager,
    EventBus,
    SessionClock,
    SessionError,
    SessionNotFound,
    SessionStore,
    expand_env,
    format_duration,
    validate_config,
)
from mrec.core.config import DEFAULT_CONFIG, load_raw_config


def test_clock_relative_and_epoch():
    clock = SessionClock(t0_epoch_ms=1_700_000_000_000)
    first = clock.now_ms()
    assert clock.epoch_ms(1500) == 1_700_000_001_500
    assert clock.iso(1500).endswith("+08:00") or clock.iso(1500).endswith("Z")
    assert format_duration(65_000) == "01:05"
    assert format_duration(3_665_000) == "01:01:05"
    assert clock.now_ms() >= first


def test_config_defaults_and_env_expansion(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_MREC_KEY", "secret-value")
    path = tmp_path / "config.yaml"
    path.write_text(
        yaml.safe_dump({"ai": {"llm": {"api_key": "${TEST_MREC_KEY}", "model": "m"}}}),
        encoding="utf-8",
    )
    manager = ConfigManager(path)
    assert manager.resolved["ai"]["llm"]["api_key"] == "secret-value"
    public = manager.public()
    assert public["ai"]["llm"]["api_key"] == ""
    assert public["ai"]["llm"]["api_key_set"] is True
    assert public["ai"]["llm"]["api_key_source"] == "env"
    assert "secret-value" not in json.dumps(public)
    assert manager.raw["ai"]["llm"]["api_key"] == "${TEST_MREC_KEY}"
    assert expand_env({"a": "${NOPE_X}", "b": ["${TEST_MREC_KEY}"]}) == {
        "a": "",
        "b": ["secret-value"],
    }


def test_config_update_preserves_masked_key_and_atomic(tmp_path):
    path = tmp_path / "config.yaml"
    manager = ConfigManager(path)
    manager.update({"ai": {"llm": {"api_key": "sk-abc", "model": "x"}}})
    manager.update({"ai": {"llm": {"api_key": "", "model": "y"}}})
    assert manager.resolved["ai"]["llm"]["api_key"] == "sk-abc"
    assert manager.resolved["ai"]["llm"]["model"] == "y"
    manager.update({"ai": {"llm": {"clear_api_key": True}}})
    assert manager.resolved["ai"]["llm"]["api_key"] == ""
    assert not list(tmp_path.glob("*.tmp"))


def test_config_rejects_bad_values(tmp_path):
    with pytest.raises(ConfigError):
        ConfigManager(tmp_path / "missing.yaml").update({"server": {"host": "0.0.0.0"}})
    with pytest.raises(ConfigError):
        ConfigManager(tmp_path / "missing.yaml").update({"server": {"port": 0}})
    with pytest.raises(ConfigError):
        ConfigManager(tmp_path / "missing.yaml").update({"update": {"repo": "not-a-repo"}})
    bad = dict(DEFAULT_CONFIG)
    bad["ai"] = dict(DEFAULT_CONFIG["ai"])
    bad["ai"]["llm"] = dict(DEFAULT_CONFIG["ai"]["llm"], protocol="unknown")
    with pytest.raises(ConfigError):
        validate_config(bad)


def test_config_auto_screenshot_hotkey_defaults_and_validation(tmp_path):
    assert DEFAULT_CONFIG["hotkeys"]["auto_screenshot_off"] == "ctrl+alt+z"
    assert DEFAULT_CONFIG["hotkeys"]["auto_screenshot_on"] == "ctrl+alt+x"

    path = tmp_path / "config.yaml"
    path.write_text(
        yaml.safe_dump({"hotkeys": {"start": "ctrl+alt+r", "mark": "ctrl+alt+k", "pause": "ctrl+alt+p", "stop": "ctrl+alt+s"}}),
        encoding="utf-8",
    )
    manager = ConfigManager(path)
    assert manager.resolved["hotkeys"]["auto_screenshot_off"] == "ctrl+alt+z"
    assert manager.resolved["hotkeys"]["auto_screenshot_on"] == "ctrl+alt+x"
    manager.update({"hotkeys": {"auto_screenshot_off": "ctrl+shift+z", "auto_screenshot_on": "ctrl+shift+x"}})
    assert manager.resolved["hotkeys"]["auto_screenshot_off"] == "ctrl+shift+z"
    assert manager.resolved["hotkeys"]["auto_screenshot_on"] == "ctrl+shift+x"

    for action in ("auto_screenshot_off", "auto_screenshot_on"):
        for bad_value in (None, "", "   "):
            bad = json.loads(json.dumps(DEFAULT_CONFIG))
            bad["hotkeys"][action] = bad_value
            with pytest.raises(ConfigError, match=f"hotkeys.{action}"):
                validate_config(bad)
        missing = json.loads(json.dumps(DEFAULT_CONFIG))
        missing["hotkeys"].pop(action)
        with pytest.raises(ConfigError, match=f"hotkeys.{action}"):
            validate_config(missing)


def test_config_proxy_default_validation_and_persistence(tmp_path):
    path = tmp_path / "config.yaml"
    manager = ConfigManager(path)
    assert DEFAULT_CONFIG["proxy"] == ""
    assert manager.resolved["proxy"] == ""
    assert manager.public()["proxy"] == ""

    manager.update({"proxy": "  http://127.0.0.1:19999  "})
    assert manager.resolved["proxy"] == "http://127.0.0.1:19999"
    assert manager.public()["proxy"] == "http://127.0.0.1:19999"
    reloaded = ConfigManager(path)
    assert reloaded.resolved["proxy"] == "http://127.0.0.1:19999"

    # 空白输入合法并归一化为空串（直连），同时持久化。
    for blank in ("", "   ", " \t\n "):
        manager.update({"proxy": blank})
        assert manager.resolved["proxy"] == ""
        assert manager.public()["proxy"] == ""
        assert yaml.safe_load(path.read_text(encoding="utf-8"))["proxy"] == ""
        assert ConfigManager(path).resolved["proxy"] == ""

    # 已有配置文件写纯空白也可加载并按空代理生效。
    path.write_text('proxy: "   "\n', encoding="utf-8")
    assert load_raw_config(path)["proxy"] == ""
    assert ConfigManager(path).resolved["proxy"] == ""

    manager = ConfigManager(path)
    for good in (
        "https://proxy.example.com:8443",
        "http://[::1]:8080",
        "http://[2001:db8::1]",
        "http://user:pass@proxy.example.com:3128",
        "https://user:p%40ss@proxy.example.com:8443",
        "HTTP://Proxy.Example.com:8080",
    ):
        manager.update({"proxy": good})
        assert manager.resolved["proxy"] == good
        assert ConfigManager(path).resolved["proxy"] == good
        with httpx.Client(proxy=good, trust_env=False):
            pass

    manager.update({"proxy": "http://127.0.0.1:19999"})
    valid_text = path.read_text(encoding="utf-8")
    for bad in (
        "ftp://127.0.0.1:21",
        "socks5://127.0.0.1:1080",
        "http://",
        "https:///path",
        "http://:8080",
        "http://127.0.0.1:99999",
        "http://127.0.0.1:65536",
        "http://127.0.0.1:0",
        "http://127.0.0.1:abc",
        "http://127.0.0.1:-1",
        "http://exa mple.com",
        "http://host/a b",
        "http://host\x00",
        "http://host\n",
        "http://exa\nmple.com",
        "http://host\r",
        "http://host\t:8080",
        "http://host\x1f",
        "http://host\x7f",
        "\thttp://host\t",
        "\x00",
        "not-a-url",
        123,
        None,
        True,
        ["http://127.0.0.1:19999"],
    ):
        with pytest.raises(ConfigError):
            manager.update({"proxy": bad})
        assert manager.resolved["proxy"] == "http://127.0.0.1:19999"
        assert path.read_text(encoding="utf-8") == valid_text


def test_session_atomic_write_and_traversal(tmp_path):
    store = SessionStore(tmp_path)
    meta = store.create_session(1_700_000_000_000, title="测试会议")
    sid = meta["id"]
    assert meta["title"] == "测试会议"
    assert meta["status"] == "recording"
    assert (tmp_path / "sessions" / sid / "audio").is_dir()
    store.write_json(tmp_path / "sessions" / sid / "meta.json", {"x": 1})
    assert store.read_json(tmp_path / "sessions" / sid / "meta.json") == {"x": 1}
    assert not list((tmp_path / "sessions" / sid).glob(".*.tmp"))
    with pytest.raises(SessionError):
        store.session_dir("../escape")
    with pytest.raises(SessionError):
        store.session_dir("a/b")
    with pytest.raises(SessionError):
        store.read_meta("nonexistent")


def test_jsonl_append_and_trailing_corruption(tmp_path):
    store = SessionStore(tmp_path)
    sid = store.create_session(1_700_000_000_000)["id"]
    store.append_jsonl(sid, "frames.jsonl", {"ts": 100, "file": "a.jpg"})
    store.append_jsonl(sid, "frames.jsonl", {"ts": 200, "file": "b.jpg"})
    path = tmp_path / "sessions" / sid / "frames.jsonl"
    with open(path, "a", encoding="utf-8") as handle:
        handle.write('{"ts": 300, "file": "half')
    assert store.read_jsonl(sid, "frames.jsonl") == [
        {"ts": 100, "file": "a.jpg"},
        {"ts": 200, "file": "b.jpg"},
    ]


def test_rebuild_meta_and_recover_orphans(tmp_path):
    store = SessionStore(tmp_path)
    sid = store.create_session(1_700_000_000_000)["id"]
    store.append_jsonl(sid, "frames.jsonl", {"ts": 1500, "file": "frames/a.jpg"})
    store.append_jsonl(sid, "marks.jsonl", {"ts": 2200, "kind": "mark"})
    meta = store.rebuild_meta(sid)
    assert meta["frames_count"] == 1
    assert meta["marks_count"] == 1
    assert meta["duration_ms"] == 2200
    recovered = store.recover_orphans(set())
    assert recovered == [sid]
    meta = store.read_meta(sid)
    assert meta["status"] == "interrupted"
    assert meta["frames_count"] == 1
    assert store.recover_orphans(set()) == []
    assert store.recover_orphans({sid}) == []
    assert store.read_meta(sid)["status"] == "interrupted"


def test_repair_wav(tmp_path):
    store = SessionStore(tmp_path)
    wav = tmp_path / "audio.wav"
    pcm = b"\x00\x01" * 100
    header = b"RIFF" + (0).to_bytes(4, "little") + b"WAVEfmt " + (16).to_bytes(4, "little")
    header += (1).to_bytes(2, "little") + (1).to_bytes(2, "little") + (48000).to_bytes(4, "little")
    header += (96000).to_bytes(4, "little") + (2).to_bytes(2, "little") + (16).to_bytes(2, "little")
    header += b"data" + (0).to_bytes(4, "little")
    wav.write_bytes(header + pcm)
    assert store.repair_wav(wav) is True
    data = wav.read_bytes()
    assert int.from_bytes(data[4:8], "little") == len(data) - 8
    assert int.from_bytes(data[40:44], "little") == len(pcm)
    assert store.repair_wav(wav) is False


def test_event_bus_publishes_and_drops_oldest():
    bus = EventBus(max_queue=2)
    q = bus.subscribe()
    bus.publish("a")
    bus.publish("b", {"n": 2})
    bus.publish("c")
    assert q.qsize() == 2
    assert q.get_nowait()["type"] == "b"
    assert q.get_nowait()["type"] == "c"
    bus.unsubscribe(q)
    assert bus.subscriber_count == 0


def test_list_sessions_newest_first(tmp_path):
    store = SessionStore(tmp_path)
    a = store.create_session(1_700_000_000_000)
    b = store.create_session(1_700_000_001_000)
    c = store.create_session(1_700_000_001_000)
    assert len({a["id"], b["id"], c["id"]}) == 3
    assert store.list_sessions()[0]["t0_epoch_ms"] >= store.list_sessions()[-1]["t0_epoch_ms"]


def test_config_asr_diarize_defaults_and_validation(tmp_path):
    manager = ConfigManager(tmp_path / "config.yaml")
    asr = manager.resolved["ai"]["asr"]
    assert asr["diarize_mixed"] is False
    assert asr["diarize_max_minutes"] == 120

    manager.update({"ai": {"asr": {"diarize_mixed": True, "diarize_max_minutes": 480}}})
    assert manager.resolved["ai"]["asr"]["diarize_mixed"] is True
    assert manager.resolved["ai"]["asr"]["diarize_max_minutes"] == 480
    # 只更新其它 ASR 字段时，新键必须保留而不被覆盖丢失。
    manager.update({"ai": {"asr": {"chunk_minutes": 4}}})
    assert manager.resolved["ai"]["asr"]["diarize_mixed"] is True
    assert manager.resolved["ai"]["asr"]["diarize_max_minutes"] == 480
    assert manager.resolved["ai"]["asr"]["chunk_minutes"] == 4

    for bad in (0, 481, "120", True):
        with pytest.raises(ConfigError):
            manager.update({"ai": {"asr": {"diarize_max_minutes": bad}}})
    for bad in ("yes", 1, None):
        with pytest.raises(ConfigError):
            manager.update({"ai": {"asr": {"diarize_mixed": bad}}})


def test_config_timeout_asr_3600_others_stay_900(tmp_path):
    manager = ConfigManager(tmp_path / "config.yaml")
    manager.update({"ai": {"asr": {"timeout_s": 3600}}})
    assert manager.resolved["ai"]["asr"]["timeout_s"] == 3600
    with pytest.raises(ConfigError):
        manager.update({"ai": {"asr": {"timeout_s": 3601}}})
    with pytest.raises(ConfigError):
        manager.update({"ai": {"llm": {"timeout_s": 901}}})
    with pytest.raises(ConfigError):
        manager.update({"ai": {"ocr": {"timeout_s": 901}}})
    manager.update({"ai": {"llm": {"timeout_s": 900}}})
    assert manager.resolved["ai"]["llm"]["timeout_s"] == 900


def test_config_diarize_mixed_forces_timeout_3600(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        yaml.safe_dump({"ai": {"asr": {"api_key": "k", "diarize_mixed": True, "timeout_s": 180}}}),
        encoding="utf-8",
    )
    raw = load_raw_config(path)
    assert raw["ai"]["asr"]["timeout_s"] == 3600

    manager = ConfigManager(path)
    assert manager.raw["ai"]["asr"]["timeout_s"] == 3600
    assert manager.resolved["ai"]["asr"]["timeout_s"] == 3600
    assert manager.public()["ai"]["asr"]["timeout_s"] == 3600
    client = OpenAICompatibleClient(manager.resolved["ai"]["asr"], role_name="asr")
    try:
        assert client.timeout_s == 3600.0
    finally:
        client.close()

    # 配置写 3600 保持 3600；更新为 true + 180 时有效值仍强制 3600。
    manager.update({"ai": {"asr": {"diarize_mixed": True, "timeout_s": 3600}}})
    assert manager.resolved["ai"]["asr"]["timeout_s"] == 3600
    manager.update({"ai": {"asr": {"diarize_mixed": True, "timeout_s": 180}}})
    assert manager.resolved["ai"]["asr"]["timeout_s"] == 3600
    assert manager.public()["ai"]["asr"]["timeout_s"] == 3600
    # 关闭开关后按原 timeout_s 行为不变。
    manager.update({"ai": {"asr": {"diarize_mixed": False, "timeout_s": 180}}})
    assert manager.resolved["ai"]["asr"]["timeout_s"] == 180
    assert manager.public()["ai"]["asr"]["timeout_s"] == 180

    # 非法 timeout 不因开启 diarize_mixed 被静默放过。
    with pytest.raises(ConfigError):
        manager.update({"ai": {"asr": {"diarize_mixed": True, "timeout_s": 3601}}})

    # 直接构造客户端时也保持整段分离有效超时一致。
    direct = OpenAICompatibleClient(
        {
            "base_url": "http://127.0.0.1:9/v1",
            "api_key": "k",
            "model": "m",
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


ARCHIVE_FILES = {
    "audio/sys.wav": b"RIFF-sys",
    "audio/mic.wav": b"RIFF-mic",
    "frames/0001_000001.jpg": b"jpeg-1",
    "frames/nested/0002_000002.jpg": b"jpeg-2",
    "cache/chunks/a.json": b'{"cached": true}',
    "transcript.json": b'{"segments": []}',
    "frames_ai.json": b'{"frames": []}',
    "frames.jsonl": b'{"ts": 0, "id": "0001"}\n',
    "marks.jsonl": b"",
    "pipeline.json": b'{"status": "done"}',
    "report.html": b"<html>report</html>",
    "export.html": b"<html>export</html>",
    "reports/report.docx": b"PK-fake-docx",
}

ARCHIVE_SUMMARY = {
    "conclusion": "会议通过了本季度发布计划。",
    "topics": [{"title": "发布范围", "summary": "先做本地版"}],
    "decisions": ["周五完成联调"],
    "todos": [{"task": "补齐测试", "owner": "小王", "due": "周四"}],
    "risks": ["时间较紧"],
    "open_questions": ["是否需要灰度发布？"],
    "keyframes": [{"id": "0001", "reason": "架构图"}],
}


def _make_archivable_session(tmp_path, *, title="季度复盘", t0=1_700_000_000_000, summary_json=True, summary_md=True):
    store = SessionStore(tmp_path)
    meta = store.create_session(t0, title=title)
    sid = meta["id"]
    meta["status"] = "stopped"
    store.write_meta(sid, meta)
    directory = store.session_dir(sid)
    for rel, content in ARCHIVE_FILES.items():
        path = directory / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    if summary_json:
        store.write_json(directory / "summary.json", ARCHIVE_SUMMARY)
    if summary_md:
        (directory / "summary.md").write_text("# 会议纪要\n\n## 结论\n\n通过\n", encoding="utf-8")
    return store, sid


def _tree_files(root):
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_session_archive_keeps_minutes_and_moves_everything_else_to_trash(tmp_path):
    store, sid = _make_archivable_session(tmp_path, title="季度复盘")
    original_meta = store.read_meta(sid)

    updated = store.archive_session(sid)

    assert updated["archived"] is True
    assert isinstance(updated["archived_at"], str) and updated["archived_at"]
    assert updated["status"] == original_meta["status"] == "stopped"
    persisted = store.read_meta(sid)
    assert persisted["archived"] is True
    assert persisted["archived_at"] == updated["archived_at"]
    assert persisted["status"] == "stopped"

    session_dir = store.session_dir(sid)
    assert sorted(path.name for path in session_dir.iterdir()) == ["meta.json", "summary.json", "summary.md"]
    assert store.read_json(session_dir / "summary.json") == ARCHIVE_SUMMARY
    assert (session_dir / "summary.md").read_text(encoding="utf-8").startswith("# 会议纪要")

    trash_dir = store.trash_session_dir(sid)
    for rel, content in ARCHIVE_FILES.items():
        assert not (session_dir / rel).exists()
        moved = trash_dir / rel
        assert moved.is_file()
        assert moved.read_bytes() == content
    assert not (trash_dir / "summary.json").exists()
    assert not (trash_dir / "summary.md").exists()
    assert not (session_dir / "audio").exists()
    assert not (session_dir / "frames").exists()
    assert not (session_dir / "cache").exists()
    assert not (session_dir / "reports").exists()

    manifest = json.loads((trash_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["session_id"] == sid
    assert manifest["title"] == "季度复盘"
    assert manifest["archived_at"] == updated["archived_at"]
    assert manifest["file_count"] == len(ARCHIVE_FILES)
    assert manifest["size_bytes"] == sum(len(content) for content in ARCHIVE_FILES.values())
    assert sorted(item["path"] for item in manifest["files"]) == sorted(ARCHIVE_FILES)

    with pytest.raises(SessionError):
        store.archive_session(sid)
    assert sorted(path.name for path in session_dir.iterdir()) == ["meta.json", "summary.json", "summary.md"]


def test_session_archive_accepts_markdown_only_summary(tmp_path):
    store, sid = _make_archivable_session(tmp_path, title="仅 Markdown 纪要", summary_json=False)
    updated = store.archive_session(sid)
    assert updated["archived"] is True
    assert updated["status"] == "stopped"
    assert sorted(path.name for path in store.session_dir(sid).iterdir()) == ["meta.json", "summary.md"]
    trash_dir = store.trash_session_dir(sid)
    assert not (trash_dir / "summary.md").exists()
    assert (trash_dir / "audio" / "sys.wav").is_file()
    manifest = json.loads((trash_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["file_count"] == len(ARCHIVE_FILES)


@pytest.mark.parametrize("status", ["recording", "paused", "processing"])
def test_session_archive_rejects_active_status_without_changes(tmp_path, status):
    store, sid = _make_archivable_session(tmp_path, title=f"活跃-{status}")
    meta = store.read_meta(sid)
    meta["status"] = status
    store.write_meta(sid, meta)
    session_dir = store.session_dir(sid)
    before = _tree_files(session_dir)
    with pytest.raises(SessionError):
        store.archive_session(sid)
    assert _tree_files(session_dir) == before
    assert store.read_meta(sid)["status"] == status
    assert not store.read_meta(sid).get("archived")
    assert not store.trash_session_dir(sid).exists()


def test_session_archive_rejects_missing_or_empty_summary_without_changes(tmp_path):
    # 没有任何纪要文件
    store, sid = _make_archivable_session(tmp_path / "none", title="没有纪要", summary_json=False, summary_md=False)
    session_dir = store.session_dir(sid)
    before = _tree_files(session_dir)
    assert store.has_valid_summary(sid) is False
    assert "智能纪要" in (store.archive_block_reason(sid) or "")
    with pytest.raises(SessionError):
        store.archive_session(sid)
    assert _tree_files(session_dir) == before
    assert not store.read_meta(sid).get("archived")
    assert not store.trash_session_dir(sid).exists()

    # summary.json 只有空内容且 summary.md 只有空白
    store2, sid2 = _make_archivable_session(tmp_path / "empty", title="空纪要", summary_json=False, summary_md=False)
    directory = store2.session_dir(sid2)
    store2.write_json(directory / "summary.json", {"conclusion": "", "topics": [], "decisions": [], "todos": [], "risks": [], "open_questions": [], "keyframes": []})
    (directory / "summary.md").write_text("   \n\t\n", encoding="utf-8")
    before2 = _tree_files(directory)
    assert store2.has_valid_summary(sid2) is False
    with pytest.raises(SessionError):
        store2.archive_session(sid2)
    assert _tree_files(directory) == before2
    assert not store2.read_meta(sid2).get("archived")
    assert not store2.trash_session_dir(sid2).exists()


def test_session_archive_rolls_back_when_move_fails(tmp_path, monkeypatch):
    store, sid = _make_archivable_session(tmp_path, title="移动失败回滚")
    session_dir = store.session_dir(sid)
    before = _tree_files(session_dir)
    original_move = SessionStore._move_entry
    calls = {"count": 0}

    def flaky_move(source, destination):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("模拟第二次移动失败")
        return original_move(source, destination)

    monkeypatch.setattr(SessionStore, "_move_entry", staticmethod(flaky_move))
    with pytest.raises(SessionError):
        store.archive_session(sid)

    assert calls["count"] == 2
    assert _tree_files(session_dir) == before
    assert not store.read_meta(sid).get("archived")
    assert "archived_at" not in store.read_meta(sid)
    assert not store.trash_session_dir(sid).exists()
    assert list(store.trash_dir.iterdir()) == []


def test_session_archive_rolls_back_when_manifest_write_fails(tmp_path, monkeypatch):
    store, sid = _make_archivable_session(tmp_path, title="清单失败回滚")
    session_dir = store.session_dir(sid)
    before = _tree_files(session_dir)
    original_write_json = store.write_json

    def flaky_write_json(path, data):
        if path.name == "manifest.json":
            raise OSError("模拟 manifest 写入失败")
        return original_write_json(path, data)

    monkeypatch.setattr(store, "write_json", flaky_write_json)
    with pytest.raises(SessionError):
        store.archive_session(sid)

    assert _tree_files(session_dir) == before
    assert not store.read_meta(sid).get("archived")
    assert "archived_at" not in store.read_meta(sid)
    assert not store.trash_session_dir(sid).exists()
    assert list(store.trash_dir.iterdir()) == []


def test_trash_list_groups_survive_session_delete_and_clear(tmp_path):
    store = SessionStore(tmp_path)
    _, sid1 = _make_archivable_session(tmp_path, title="第一场", t0=1_700_000_000_000)
    store, sid2 = _make_archivable_session(tmp_path, title="第二场", t0=1_700_001_000_000)
    assert store.archive_session(sid1)["archived"] is True
    assert store.archive_session(sid2)["archived"] is True

    entries = store.list_trash()
    assert len(entries) == 2
    by_id = {entry["session_id"]: entry for entry in entries}
    expected_size = sum(len(content) for content in ARCHIVE_FILES.values())
    for sid, title in ((sid1, "第一场"), (sid2, "第二场")):
        entry = by_id[sid]
        assert entry["title"] == title
        assert entry["archived_at"]
        assert entry["file_count"] == len(ARCHIVE_FILES)
        assert entry["size_bytes"] == expected_size
        assert len(entry["files"]) == len(ARCHIVE_FILES)

    store.delete_session(sid1)
    entries = store.list_trash()
    assert len(entries) == 2
    by_id_after = {entry["session_id"]: entry for entry in entries}
    assert set(by_id_after) == {sid1, sid2}
    assert by_id_after[sid1]["session_deleted"] is True
    assert isinstance(by_id_after[sid1]["deleted_at"], str) and by_id_after[sid1]["deleted_at"]
    assert by_id_after[sid1]["file_count"] == len(ARCHIVE_FILES) + 3
    assert by_id_after[sid2]["session_deleted"] is False
    assert by_id_after[sid2]["file_count"] == len(ARCHIVE_FILES)

    assert store.clear_trash() == 2
    assert list(store.trash_dir.iterdir()) == []
    assert store.list_trash() == []
    assert store.clear_trash() == 0
    assert store.read_meta(sid2)["archived"] is True
    assert (store.session_dir(sid2) / "summary.json").is_file()


def test_session_delete_moves_to_trash_and_restore_roundtrip(tmp_path):
    store, sid = _make_archivable_session(tmp_path, title="普通删除会话")
    session_dir = store.session_dir(sid)
    before_files = _tree_files(session_dir)
    before_meta = store.read_meta(sid)

    store.delete_session(sid)

    assert not session_dir.exists()
    trash_dir = store.trash_session_dir(sid)
    assert trash_dir.is_dir()
    manifest = json.loads((trash_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["session_id"] == sid
    assert manifest["title"] == "普通删除会话"
    assert isinstance(manifest["deleted_at"], str) and manifest["deleted_at"]
    assert manifest["session_deleted"] is True
    assert manifest["archived"] is False
    assert manifest["file_count"] == len(before_files)
    assert manifest["size_bytes"] == sum(len(content) for content in before_files.values())
    assert sorted(item["path"] for item in manifest["files"]) == sorted(before_files)
    trash_files = _tree_files(trash_dir)
    trash_files.pop("manifest.json")
    assert trash_files == before_files

    entries = store.list_trash()
    assert len(entries) == 1
    entry = entries[0]
    assert entry["session_id"] == sid and entry["title"] == "普通删除会话"
    assert entry["session_deleted"] is True and entry["deleted"] is True
    assert entry["deleted_at"] == manifest["deleted_at"]
    assert entry["kind"] == "deleted"
    assert entry["file_count"] == len(before_files)
    assert entry["size_bytes"] == manifest["size_bytes"]
    assert sorted(item["path"] for item in entry["files"]) == sorted(before_files)

    restored = store.restore_from_trash(sid)
    assert restored["id"] == sid
    assert restored["title"] == "普通删除会话"
    assert restored["updated_at"]
    assert "archived" not in restored and "archived_at" not in restored
    assert {k: v for k, v in restored.items() if k != "updated_at"} == {
        k: v for k, v in before_meta.items() if k != "updated_at"
    }
    assert not trash_dir.exists()
    assert store.list_trash() == []
    restored_files = _tree_files(session_dir)
    assert {k: v for k, v in restored_files.items() if k != "meta.json"} == {
        k: v for k, v in before_files.items() if k != "meta.json"
    }
    assert store.read_json(session_dir / "summary.json") == ARCHIVE_SUMMARY
    assert (session_dir / "report.html").read_bytes() == ARCHIVE_FILES["report.html"]
    assert (session_dir / "reports" / "report.docx").read_bytes() == ARCHIVE_FILES["reports/report.docx"]
    with pytest.raises(SessionNotFound):
        store.restore_from_trash(sid)


def test_session_delete_rolls_back_when_move_or_manifest_fails(tmp_path, monkeypatch):
    store, sid = _make_archivable_session(tmp_path / "move", title="删除移动失败")
    session_dir = store.session_dir(sid)
    before = _tree_files(session_dir)
    original_move = SessionStore._move_entry
    calls = {"count": 0}

    def flaky_move(source, destination):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("模拟删除移动失败")
        return original_move(source, destination)

    monkeypatch.setattr(SessionStore, "_move_entry", staticmethod(flaky_move))
    with pytest.raises(SessionError):
        store.delete_session(sid)
    assert calls["count"] == 2
    assert _tree_files(session_dir) == before
    assert not store.trash_session_dir(sid).exists()
    assert list(store.trash_dir.iterdir()) == []

    monkeypatch.setattr(SessionStore, "_move_entry", staticmethod(original_move))
    store2, sid2 = _make_archivable_session(tmp_path / "manifest", title="删除清单失败")
    session_dir2 = store2.session_dir(sid2)
    before2 = _tree_files(session_dir2)
    original_write_json = store2.write_json

    def flaky_write_json(path, data):
        if path.name == "manifest.json":
            raise OSError("模拟删除 manifest 写入失败")
        return original_write_json(path, data)

    monkeypatch.setattr(store2, "write_json", flaky_write_json)
    with pytest.raises(SessionError):
        store2.delete_session(sid2)
    assert _tree_files(session_dir2) == before2
    assert not store2.trash_session_dir(sid2).exists()
    assert list(store2.trash_dir.iterdir()) == []


def test_archived_delete_merges_single_trash_entry_and_restores_full_session(tmp_path):
    store, sid = _make_archivable_session(tmp_path, title="归档后删除")
    archived_meta = store.archive_session(sid)
    archived_at = archived_meta["archived_at"]

    store.delete_session(sid)

    assert not store.session_dir(sid).exists()
    entries = store.list_trash()
    assert len(entries) == 1
    entry = entries[0]
    expected_paths = set(ARCHIVE_FILES) | {"meta.json", "summary.json", "summary.md"}
    assert entry["session_id"] == sid
    assert entry["session_deleted"] is True and entry["deleted"] is True
    assert entry["archived"] is True
    assert entry["archived_at"] == archived_at
    assert isinstance(entry["deleted_at"], str) and entry["deleted_at"]
    assert entry["kind"] == "deleted"
    assert {item["path"] for item in entry["files"]} == expected_paths
    assert entry["file_count"] == len(expected_paths)
    trash_dir = store.trash_session_dir(sid)
    manifest = json.loads((trash_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["session_id"] == sid
    assert manifest["archived_at"] == archived_at
    assert manifest["session_deleted"] is True
    assert manifest["deleted_at"] == entry["deleted_at"]
    assert manifest["file_count"] == len(expected_paths)
    assert manifest["size_bytes"] == entry["size_bytes"] == sum(
        (trash_dir / item["path"]).stat().st_size for item in entry["files"]
    )
    for rel, content in ARCHIVE_FILES.items():
        assert (trash_dir / rel).read_bytes() == content
    assert store.read_json(trash_dir / "summary.json") == ARCHIVE_SUMMARY

    restored = store.restore_from_trash(sid)

    assert restored["id"] == sid
    assert restored["title"] == "归档后删除"
    assert "archived" not in restored and "archived_at" not in restored
    assert not trash_dir.exists()
    assert store.list_trash() == []
    session_dir = store.session_dir(sid)
    for rel, content in ARCHIVE_FILES.items():
        assert (session_dir / rel).read_bytes() == content
    assert store.read_json(session_dir / "summary.json") == ARCHIVE_SUMMARY
    assert (session_dir / "summary.md").is_file()
    assert store.read_meta(sid)["status"] == "stopped"
    with pytest.raises(SessionNotFound):
        store.restore_from_trash(sid)


def test_trash_restore_into_existing_archived_session_restores_materials(tmp_path):
    store, sid = _make_archivable_session(tmp_path, title="归档直接还原")
    archived_meta = store.archive_session(sid)
    assert archived_meta["archived"] is True
    trash_dir = store.trash_session_dir(sid)
    assert (trash_dir / "audio" / "sys.wav").is_file()

    restored = store.restore_from_trash(sid)

    assert restored["id"] == sid
    assert "archived" not in restored and "archived_at" not in restored
    assert restored["updated_at"]
    session_dir = store.session_dir(sid)
    for rel, content in ARCHIVE_FILES.items():
        assert not (trash_dir / rel).exists()
        assert (session_dir / rel).read_bytes() == content
    assert store.read_json(session_dir / "summary.json") == ARCHIVE_SUMMARY
    assert (session_dir / "summary.md").is_file()
    assert not trash_dir.exists()
    assert store.list_trash() == []
    assert not store.read_meta(sid).get("archived")


def test_cleared_trash_then_archived_delete_restores_archived_minutes_only(tmp_path):
    store, sid = _make_archivable_session(tmp_path, title="归档清空后删除")
    archived_meta = store.archive_session(sid)
    assert store.clear_trash() == 1
    assert store.list_trash() == []

    store.delete_session(sid)

    assert not store.session_dir(sid).exists()
    entries = store.list_trash()
    assert len(entries) == 1
    entry = entries[0]
    assert entry["session_id"] == sid
    assert entry["session_deleted"] is True
    assert entry["archived"] is True
    assert entry["file_count"] == 3
    assert {item["path"] for item in entry["files"]} == {"meta.json", "summary.json", "summary.md"}
    trash_dir = store.trash_session_dir(sid)
    manifest = json.loads((trash_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["archived_at"] == archived_meta["archived_at"]
    assert manifest["session_deleted"] is True

    restored = store.restore_from_trash(sid)

    assert restored["archived"] is True
    assert restored["archived_at"] == archived_meta["archived_at"]
    session_dir = store.session_dir(sid)
    assert sorted(path.name for path in session_dir.iterdir()) == ["meta.json", "summary.json", "summary.md"]
    assert store.read_json(session_dir / "summary.json") == ARCHIVE_SUMMARY
    assert not (session_dir / "audio").exists()
    assert store.list_trash() == []
    assert not trash_dir.exists()


def test_trash_restore_rolls_back_when_move_fails(tmp_path, monkeypatch):
    store, sid = _make_archivable_session(tmp_path, title="还原移动失败")
    store.delete_session(sid)
    trash_dir = store.trash_session_dir(sid)
    before_trash = _tree_files(trash_dir)
    original_move = SessionStore._move_entry
    calls = {"count": 0}

    def flaky_move(source, destination):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("模拟还原移动失败")
        return original_move(source, destination)

    monkeypatch.setattr(SessionStore, "_move_entry", staticmethod(flaky_move))
    with pytest.raises(SessionError):
        store.restore_from_trash(sid)

    assert calls["count"] == 2
    assert not store.session_dir(sid).exists()
    assert _tree_files(trash_dir) == before_trash
    entries = store.list_trash()
    assert len(entries) == 1 and entries[0]["session_id"] == sid


def test_trash_restore_rolls_back_when_meta_write_fails(tmp_path, monkeypatch):
    store, sid = _make_archivable_session(tmp_path, title="还原元数据失败")
    store.delete_session(sid)
    trash_dir = store.trash_session_dir(sid)
    before_trash = _tree_files(trash_dir)

    def flaky_write_meta(session_id, meta):
        raise OSError("模拟还原写 meta 失败")

    monkeypatch.setattr(store, "write_meta", flaky_write_meta)
    with pytest.raises(SessionError):
        store.restore_from_trash(sid)

    assert not store.session_dir(sid).exists()
    assert _tree_files(trash_dir) == before_trash
    assert len(store.list_trash()) == 1


def test_trash_restore_into_existing_rolls_back_when_meta_write_fails(tmp_path, monkeypatch):
    store, sid = _make_archivable_session(tmp_path, title="归档还原失败")
    store.archive_session(sid)
    session_dir = store.session_dir(sid)
    trash_dir = store.trash_session_dir(sid)
    before_session = _tree_files(session_dir)
    before_trash = _tree_files(trash_dir)

    def flaky_write_meta(session_id, meta):
        raise OSError("模拟归档还原写 meta 失败")

    monkeypatch.setattr(store, "write_meta", flaky_write_meta)
    with pytest.raises(SessionError):
        store.restore_from_trash(sid)

    assert _tree_files(session_dir) == before_session
    assert _tree_files(trash_dir) == before_trash
    assert store.read_meta(sid)["archived"] is True
    assert len(store.list_trash()) == 1


def test_trash_restore_into_existing_rejects_conflict_without_changes(tmp_path):
    store, sid = _make_archivable_session(tmp_path, title="还原冲突")
    store.archive_session(sid)
    session_dir = store.session_dir(sid)
    (session_dir / "audio").mkdir(parents=True, exist_ok=True)
    (session_dir / "audio" / "sys.wav").write_bytes(b"existing-material")
    trash_dir = store.trash_session_dir(sid)
    before_session = _tree_files(session_dir)
    before_trash = _tree_files(trash_dir)
    before_meta = store.read_meta(sid)

    with pytest.raises(SessionError):
        store.restore_from_trash(sid)

    assert _tree_files(session_dir) == before_session
    assert _tree_files(trash_dir) == before_trash
    assert store.read_meta(sid) == before_meta
    assert len(store.list_trash()) == 1


def test_trash_list_legacy_manifest_defaults_and_actual_content_stats(tmp_path):
    store = SessionStore(tmp_path)
    meta = store.create_session(1_700_000_000_000, title="旧版归档")
    sid = meta["id"]
    meta["status"] = "stopped"
    store.write_meta(sid, meta)
    session_dir = store.session_dir(sid)
    store.write_json(session_dir / "summary.json", ARCHIVE_SUMMARY)
    archived_meta = store.read_meta(sid)
    archived_meta["archived"] = True
    archived_meta["archived_at"] = "2026-01-02T03:04:05+08:00"
    store.write_meta(sid, archived_meta)

    trash_dir = store.trash_session_dir(sid)
    (trash_dir / "audio").mkdir(parents=True, exist_ok=True)
    (trash_dir / "audio" / "sys.wav").write_bytes(b"RIFF-legacy")
    (trash_dir / "report.html").write_bytes(b"<html>legacy</html>")
    legacy_manifest = {
        "session_id": sid,
        "title": "旧版归档",
        "archived_at": "2026-01-02T03:04:05+08:00",
        "file_count": 99,
        "size_bytes": 999999,
        "files": [{"path": "stale.bin", "size": 1}],
    }
    store.write_json(trash_dir / "manifest.json", legacy_manifest)

    entries = store.list_trash()
    assert len(entries) == 1
    entry = entries[0]
    assert entry["session_id"] == sid
    assert entry["session_deleted"] is False and entry["deleted"] is False
    assert entry["deleted_at"] is None
    assert entry["archived"] is True
    assert entry["kind"] == "archived"
    assert entry["archived_at"] == legacy_manifest["archived_at"]
    assert entry["file_count"] == 2
    assert entry["size_bytes"] == len(b"RIFF-legacy") + len(b"<html>legacy</html>")
    assert {item["path"] for item in entry["files"]} == {"audio/sys.wav", "report.html"}

    orphan = store.trash_dir / "legacy-no-manifest"
    orphan.mkdir()
    (orphan / "audio").mkdir()
    (orphan / "audio" / "mic.wav").write_bytes(b"wav")
    entries = store.list_trash()
    orphan_entry = next(item for item in entries if item["session_id"] == "legacy-no-manifest")
    assert orphan_entry["session_deleted"] is False
    assert orphan_entry["kind"] == "archived"
    assert orphan_entry["file_count"] == 1
    assert orphan_entry["size_bytes"] == 3
    assert isinstance(orphan_entry["archived_at"], str) and orphan_entry["archived_at"]

    restored = store.restore_from_trash(sid)
    assert "archived" not in restored and "archived_at" not in restored
    assert (session_dir / "audio" / "sys.wav").read_bytes() == b"RIFF-legacy"
    assert (session_dir / "report.html").read_bytes() == b"<html>legacy</html>"
    assert not trash_dir.exists()


def test_multiple_archive_restore_cycles_keep_files_and_counts(tmp_path):
    store, sid = _make_archivable_session(tmp_path, title="组合流程")
    expected_paths = set(ARCHIVE_FILES) | {"meta.json", "summary.json", "summary.md"}
    session_dir = store.session_dir(sid)

    store.archive_session(sid)
    store.delete_session(sid)
    assert store.list_trash()[0]["file_count"] == len(expected_paths)
    store.restore_from_trash(sid)
    assert store.list_trash() == []
    assert set(_tree_files(session_dir)) == expected_paths

    store.archive_session(sid)
    assert store.list_trash()[0]["file_count"] == len(ARCHIVE_FILES)
    store.restore_from_trash(sid)
    assert store.list_trash() == []
    assert set(_tree_files(session_dir)) == expected_paths

    store.delete_session(sid)
    assert store.list_trash()[0]["file_count"] == len(expected_paths)
    assert store.list_trash()[0]["session_deleted"] is True
    store.restore_from_trash(sid)
    assert store.list_trash() == []
    assert set(_tree_files(session_dir)) == expected_paths
    assert store.read_json(session_dir / "summary.json") == ARCHIVE_SUMMARY


def test_restore_and_delete_reject_invalid_ids(tmp_path):
    store = SessionStore(tmp_path)
    for bad in ("../escape", "a/b", "", "bad id"):
        with pytest.raises(SessionError):
            store.restore_from_trash(bad)
        with pytest.raises(SessionError):
            store.delete_session(bad)
