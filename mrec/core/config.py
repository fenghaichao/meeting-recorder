"""配置加载、环境变量展开、校验与脱敏。

配置文件只保存用户覆盖项；运行时与默认值深合并。API 密钥可以写成
``${ENV_NAME}`` 占位符，公开接口永远不返回解析后的密钥。
"""

from __future__ import annotations

import copy
import os
import re
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import yaml


class ConfigError(ValueError):
    """配置缺失、格式错误或不安全。"""


_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


DEFAULT_CONFIG: dict[str, Any] = {
    "proxy": "",
    "capture": {
        "probe_interval_ms": 1000,
        "probe_width": 480,
        "scene_threshold": 0.15,
        "phash_threshold": 5,
        "max_gap_s": 60,
        "settle_ms": 800,
        "frame_format": "jpeg",
        "jpeg_quality": 92,
        "audio_rate": 48000,
        "keep_wav": False,
        "speaker": "",
        "microphone": "",
    },
    "hotkeys": {
        "start": "ctrl+alt+r",
        "mark": "ctrl+alt+k",
        "pause": "ctrl+alt+p",
        "stop": "ctrl+alt+s",
        "auto_screenshot_off": "ctrl+alt+z",
        "auto_screenshot_on": "ctrl+alt+x",
    },
    "ai": {
        "asr": {
            "provider": "minimax_cn",
            "protocol": "minimax_asr",
            "base_url": "https://api.minimax.cn/v1",
            "api_key": "",
            "model": "asr-1.0",
            "chunk_minutes": 8,
            "concurrency": 4,
            "language": "zh",
            "timeout_s": 180,
            "max_retries": 3,
            "diarize_mixed": False,
            "diarize_max_minutes": 120,
        },
        "ocr": {
            "provider": "deepseek",
            "protocol": "openai",
            "base_url": "https://api.deepseek.com",
            "api_key": "",
            "model": "deepseek-flash",
            "timeout_s": 90,
            "max_retries": 3,
        },
        "vision": {
            "provider": "minimax_cn",
            "protocol": "openai",
            "base_url": "https://api.minimax.cn/v1",
            "api_key": "",
            "model": "MiniMax-M3.1-Flash",
            "only_for": "chart",
            "timeout_s": 90,
            "max_retries": 3,
        },
        "llm": {
            "provider": "minimax_cn",
            "protocol": "openai",
            "base_url": "https://api.minimax.cn/v1",
            "api_key": "",
            "model": "MiniMax-M3.1-Flash",
            "temperature": 0.2,
            "timeout_s": 240,
            "max_retries": 3,
        },
    },
    "server": {
        "host": "127.0.0.1",
        "port": 8765,
        "data_dir": "data",
    },
    "processing": {
        "auto_start": False,
    },
    "update": {
        "auto_check": False,
        "repo": "fenghaichao/meeting-recorder",
    },
}


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """返回深合并后的新字典；override 中的 list 等非 dict 值整体替换。"""
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def expand_env(value: Any, env: dict[str, str] | None = None) -> Any:
    """递归展开 ``${VAR}``；未定义的环境变量展开为空字符串。"""
    source = os.environ if env is None else env
    if isinstance(value, str):
        return _ENV_RE.sub(lambda m: source.get(m.group(1), ""), value)
    if isinstance(value, list):
        return [expand_env(item, source) for item in value]
    if isinstance(value, dict):
        return {key: expand_env(item, source) for key, item in value.items()}
    return copy.deepcopy(value)


def _require_int(value: Any, name: str, low: int, high: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ConfigError(f"{name} 必须是 {low}–{high} 的整数")


def _require_number(value: Any, name: str, low: float, high: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise ConfigError(f"{name} 必须是 {low}–{high} 的数字")


def _require_proxy_url(value: Any) -> None:
    if not isinstance(value, str):
        raise ConfigError("proxy 必须是字符串")
    raw = value.strip()
    if not raw:
        return
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise ConfigError("proxy 不能包含控制字符")
    if any(char.isspace() for char in raw):
        raise ConfigError("proxy 必须是合法的 http:// 或 https:// 代理地址（需包含 host）")
    try:
        parts = urlsplit(raw)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise ConfigError("proxy 必须是合法的 http:// 或 https:// 代理地址（需包含 host）") from None
    if parts.scheme.lower() not in {"http", "https"} or not host:
        raise ConfigError("proxy 必须是合法的 http:// 或 https:// 代理地址（需包含 host）")
    if port is not None and not 1 <= port <= 65535:
        raise ConfigError("proxy 端口必须在 1–65535 之间")
    try:
        httpx.Proxy(raw)
    except Exception:
        raise ConfigError("proxy 必须是合法的 http:// 或 https:// 代理地址（需包含 host）") from None


def validate_config(config: dict[str, Any]) -> None:
    """校验已合并的配置；失败抛出 ConfigError。"""
    if not isinstance(config, dict):
        raise ConfigError("配置根节点必须是映射")
    if "proxy" not in config:
        raise ConfigError("缺少配置项：proxy")
    _require_proxy_url(config["proxy"])
    for section in ("capture", "hotkeys", "ai", "server", "processing", "update"):
        if not isinstance(config.get(section), dict):
            raise ConfigError(f"缺少配置段：{section}")

    capture = config["capture"]
    _require_int(capture.get("probe_interval_ms"), "capture.probe_interval_ms", 100, 60_000)
    _require_int(capture.get("probe_width"), "capture.probe_width", 160, 1920)
    _require_number(capture.get("scene_threshold"), "capture.scene_threshold", 0.0, 1.0)
    _require_int(capture.get("phash_threshold"), "capture.phash_threshold", 0, 64)
    _require_int(capture.get("max_gap_s"), "capture.max_gap_s", 1, 86_400)
    _require_int(capture.get("settle_ms"), "capture.settle_ms", 0, 30_000)
    if capture.get("frame_format") not in {"jpeg", "png"}:
        raise ConfigError("capture.frame_format 只能是 jpeg 或 png")
    _require_int(capture.get("jpeg_quality"), "capture.jpeg_quality", 1, 100)
    _require_int(capture.get("audio_rate"), "capture.audio_rate", 8_000, 192_000)
    if not isinstance(capture.get("keep_wav"), bool):
        raise ConfigError("capture.keep_wav 必须是布尔值")
    for key in ("speaker", "microphone"):
        if not isinstance(capture.get(key), str):
            raise ConfigError(f"capture.{key} 必须是字符串")

    hotkeys = config["hotkeys"]
    for action in ("start", "mark", "pause", "stop", "auto_screenshot_off", "auto_screenshot_on"):
        if not isinstance(hotkeys.get(action), str) or not hotkeys[action].strip():
            raise ConfigError(f"hotkeys.{action} 必须是非空快捷键字符串")

    ai = config["ai"]
    if set(ai) != {"asr", "ocr", "vision", "llm"}:
        raise ConfigError("ai 必须且只能包含 asr、ocr、vision、llm 四个角色")
    for role_name, role in ai.items():
        if not isinstance(role, dict):
            raise ConfigError(f"ai.{role_name} 必须是映射")
        for key in ("provider", "protocol", "base_url", "api_key", "model"):
            if not isinstance(role.get(key), str):
                raise ConfigError(f"ai.{role_name}.{key} 必须是字符串")
        if not role["provider"].strip():
            raise ConfigError(f"ai.{role_name}.provider 不能为空")
        allowed_protocols = {"openai"} if role_name != "asr" else {"openai", "minimax_asr", "minimax_speech_to_text"}
        if role["protocol"] not in allowed_protocols:
            raise ConfigError(f"ai.{role_name}.protocol 不受支持：{role['protocol']}")
        base_url = role["base_url"].strip()
        if base_url and not re.match(r"^https?://", base_url):
            raise ConfigError(f"ai.{role_name}.base_url 必须是 http(s) URL 或留空")
        timeout_high = 3600 if role_name == "asr" else 900
        _require_int(role.get("timeout_s"), f"ai.{role_name}.timeout_s", 5, timeout_high)
        _require_int(role.get("max_retries"), f"ai.{role_name}.max_retries", 0, 10)
        if role_name == "asr":
            _require_int(role.get("chunk_minutes"), "ai.asr.chunk_minutes", 1, 60)
            _require_int(role.get("concurrency"), "ai.asr.concurrency", 1, 16)
            if not isinstance(role.get("language"), str):
                raise ConfigError("ai.asr.language 必须是字符串")
            if not isinstance(role.get("diarize_mixed"), bool):
                raise ConfigError("ai.asr.diarize_mixed 必须是布尔值")
            _require_int(role.get("diarize_max_minutes"), "ai.asr.diarize_max_minutes", 1, 480)
        if role_name == "vision" and role.get("only_for") not in {"chart", "all", "none"}:
            raise ConfigError("ai.vision.only_for 只能是 chart、all 或 none")
        if role_name == "llm":
            _require_number(role.get("temperature"), "ai.llm.temperature", 0.0, 2.0)

    server = config["server"]
    if server.get("host") not in {"127.0.0.1", "localhost", "::1"}:
        raise ConfigError("server.host 只能监听本机回环地址")
    _require_int(server.get("port"), "server.port", 1, 65535)
    if not isinstance(server.get("data_dir"), str) or not server["data_dir"].strip():
        raise ConfigError("server.data_dir 不能为空")
    if not isinstance(config["processing"].get("auto_start"), bool):
        raise ConfigError("processing.auto_start 必须是布尔值")
    update = config["update"]
    if not isinstance(update.get("auto_check"), bool):
        raise ConfigError("update.auto_check 必须是布尔值")
    repo = update.get("repo")
    if not isinstance(repo, str) or not re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", repo.strip()):
        raise ConfigError("update.repo 必须是 owner/name 形式")


def normalize_config(config: dict[str, Any]) -> dict[str, Any]:
    """规范化派生配置：开启整段说话人分离时 ASR 有效超时固定为 3600 秒。"""
    if isinstance(config, dict) and isinstance(config.get("proxy"), str):
        config["proxy"] = config["proxy"].strip()
    ai = config.get("ai") if isinstance(config, dict) else None
    if isinstance(ai, dict):
        asr = ai.get("asr")
        if isinstance(asr, dict) and asr.get("diarize_mixed") is True:
            asr["timeout_s"] = 3600
    return config


def load_raw_config(path: str | Path) -> dict[str, Any]:
    """读取 YAML 并补齐默认值（保留 ${ENV} 占位符）。"""
    config_path = Path(path)
    if config_path.exists():
        try:
            loaded = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as exc:
            raise ConfigError(f"配置文件 YAML 解析失败：{exc}") from exc
        if not isinstance(loaded, dict):
            raise ConfigError("配置文件根节点必须是映射")
    else:
        loaded = {}
    merged = deep_merge(DEFAULT_CONFIG, loaded)
    validate_config(merged)
    return normalize_config(merged)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _public_role(raw_role: dict[str, Any], resolved_role: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(resolved_role)
    raw_key = raw_role.get("api_key", "") if isinstance(raw_role, dict) else ""
    resolved_key = resolved_role.get("api_key", "")
    result["api_key"] = ""
    result["api_key_set"] = bool(resolved_key)
    if isinstance(raw_key, str) and raw_key.startswith("${"):
        match = _ENV_RE.search(raw_key)
        result["api_key_source"] = "env"
        result["api_key_env"] = match.group(1) if match else ""
    elif raw_key:
        result["api_key_source"] = "config"
        result["api_key_env"] = ""
    else:
        result["api_key_source"] = "none"
        result["api_key_env"] = ""
    return result


class ConfigManager:
    """线程安全的配置访问器；保存后立即对后续调用生效。"""

    def __init__(self, path: str | Path | None = None):
        env_path = os.environ.get("MREC_CONFIG")
        self.path = Path(path or env_path or (Path.cwd() / "config.yaml")).resolve()
        self._lock = threading.RLock()
        self._raw: dict[str, Any] = {}
        self._resolved: dict[str, Any] = {}
        self.reload()

    def reload(self) -> None:
        with self._lock:
            raw = load_raw_config(self.path)
            resolved = expand_env(raw)
            validate_config(resolved)
            self._raw = raw
            self._resolved = resolved

    @property
    def raw(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._raw)

    @property
    def resolved(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._resolved)

    def public(self) -> dict[str, Any]:
        with self._lock:
            result = copy.deepcopy(self._resolved)
            for role_name, role in result["ai"].items():
                result["ai"][role_name] = _public_role(self._raw["ai"][role_name], role)
            result["_meta"] = {
                "config_path": str(self.path),
                "config_exists": self.path.exists(),
            }
            return result

    def update(self, updates: dict[str, Any]) -> dict[str, Any]:
        """合并更新并原子保存；空 api_key 表示保持原密钥，clear_api_key 表示清除。"""
        if not isinstance(updates, dict):
            raise ConfigError("更新内容必须是对象")
        cleaned = copy.deepcopy(updates)
        cleaned.pop("_meta", None)
        ai_updates = cleaned.get("ai")
        if isinstance(ai_updates, dict):
            for role_name, role_update in list(ai_updates.items()):
                if not isinstance(role_update, dict):
                    continue
                role_update.pop("api_key_set", None)
                role_update.pop("api_key_source", None)
                role_update.pop("api_key_env", None)
                clear = role_update.pop("clear_api_key", False)
                if clear:
                    role_update["api_key"] = ""
                elif not role_update.get("api_key"):
                    role_update.pop("api_key", None)
        with self._lock:
            merged = deep_merge(self._raw, cleaned)
            validate_config(merged)
            normalize_config(merged)
            resolved = expand_env(merged)
            validate_config(resolved)
            text = yaml.safe_dump(merged, allow_unicode=True, sort_keys=False, default_flow_style=False)
            _atomic_write_text(self.path, text)
            self._raw = merged
            self._resolved = resolved
        return self.public()
