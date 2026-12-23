"""阶段结果缓存：内容寻址、原子 JSON 落盘、断点续跑。

缓存键只包含阶段名、脱敏后的角色参数、输入内容哈希和额外参数；
API 密钥及认证类字段永远不会进入缓存键或缓存文件。
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import uuid
from pathlib import Path
from typing import Any, Mapping

_OPERATIONAL_KEYS = {
    "timeout_s",
    "max_retries",
    "concurrency",
    "only_for",
    "chunk_minutes",
    "api_key_set",
    "api_key_source",
    "api_key_env",
    "sleep",
}
_SENSITIVE_KEYS = {
    "api_key",
    "apikey",
    "key",
    "authorization",
    "auth",
    "token",
    "access_token",
    "refresh_token",
    "secret",
    "password",
    "headers",
}


def _is_sensitive(key: str) -> bool:
    lowered = key.lower()
    return lowered in _SENSITIVE_KEYS or lowered.endswith(("_key", "_secret", "_token", "_password"))


def _sanitize(value: Any) -> Any:
    """递归移除敏感字段，并把非 JSON 原生类型转为稳定表示。"""

    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key in sorted(value, key=lambda item: str(item)):
            key_str = str(key)
            if _is_sensitive(key_str):
                continue
            result[key_str] = _sanitize(value[key])
        return result
    if isinstance(value, (list, tuple)):
        return [_sanitize(item) for item in value]
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"__bytes_sha256__": hashlib.sha256(bytes(value)).hexdigest()}
    if isinstance(value, Path):
        return str(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _role_fingerprint(role_config: Mapping[str, Any] | None) -> dict[str, Any]:
    role = role_config if isinstance(role_config, Mapping) else {}
    result: dict[str, Any] = {}
    for key, value in role.items():
        key_str = str(key)
        if _is_sensitive(key_str) or key_str.lower() in _OPERATIONAL_KEYS:
            continue
        result[key_str] = _sanitize(value)
    # 即使调用方省略某些字段，也保证这些协议要素稳定地出现在指纹中。
    for required in ("provider", "base_url", "model", "protocol"):
        result.setdefault(required, "")
    base_url = result.get("base_url")
    if isinstance(base_url, str):
        result["base_url"] = base_url.strip().rstrip("/")
    for required in ("provider", "model", "protocol"):
        value = result.get(required)
        result[required] = value.strip() if isinstance(value, str) else value
    return result


class StageCache:
    """会话级缓存目录；每个条目是一个独立的原子 JSON 文件。"""

    def __init__(self, root: str | Path):
        self.root = Path(root)

    def key(
        self,
        stage: str,
        role_config: Mapping[str, Any] | None,
        input_bytes_or_str: bytes | bytearray | memoryview | str,
        extra: Any = None,
    ) -> str:
        if isinstance(input_bytes_or_str, str):
            raw = input_bytes_or_str.encode("utf-8")
        elif isinstance(input_bytes_or_str, (bytes, bytearray, memoryview)):
            raw = bytes(input_bytes_or_str)
        else:
            raw = str(input_bytes_or_str).encode("utf-8")
        payload = {
            "stage": str(stage),
            "role": _role_fingerprint(role_config),
            "input_sha256": hashlib.sha256(raw).hexdigest(),
            "extra": _sanitize(extra),
        }
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _path(self, key: str) -> Path:
        if not isinstance(key, str) or not key or "/" in key or "\\" in key or key in {".", ".."}:
            raise ValueError(f"非法缓存键：{key!r}")
        return self.root / f"{key}.json"

    def get(self, key: str) -> Any:
        path = self._path(key)
        try:
            text = path.read_text(encoding="utf-8")
            return json.loads(text)
        except (OSError, ValueError, json.JSONDecodeError):
            return None

    def put(self, key: str, value: Any) -> Path:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(value, ensure_ascii=False, indent=2)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}.tmp")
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
        return path

    def clear(self) -> int:
        """删除缓存根目录下的 JSON 条目（不递归删除切片或逐帧缓存）。"""

        if not self.root.exists():
            return 0
        removed = 0
        for path in self.root.glob("*.json"):
            if path.is_file():
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    pass
        return removed
