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
