"""系统代理环境变量的读取与规范化。

背景
----
Windows 与部分企业网络环境会把 ``NO_PROXY`` 写成
``localhost,127.0.0.1,::1,[::1]``。httpx 0.29 解析带方括号的 IPv6 时会拼出
``all://*[::1]``，并在 ``httpx.Client()`` **构造阶段**抛出
``httpx.InvalidURL: Invalid port: ':1]'``——请求还没发出去就已经失败，
表现出来就是「配置了大模型却连接不上」。

本模块只读取环境变量，不修改系统设置：构造客户端时把 ``NO_PROXY`` 规范化成
httpx 能安全解析的写法，再让 httpx 按原有语义继续工作。

规范化规则
----------
===================== ==================== ==============================
原始写法              规范化结果            说明
===================== ==================== ==============================
``[::1]``             ``::1``              httpx 只认裸 IPv6
``[::1]:8080``        ``::1``              httpx 不支持端口粒度的 IPv6
``[::1]/128``         ``::1``              掩码写法 httpx 会拼出非法 URL
``::1/128``           ``::1``              同上
``*:*``               ``*``                与 ``*`` 一致：忽略全部代理
``example.com:*``     ``example.com``      去掉 httpx 无法解析的通配端口
===================== ==================== ==============================

无法安全表示的条目会被丢弃，并记录在 :func:`normalize_no_proxy` 的结果中，
供上层提示用户。
"""

from __future__ import annotations

import ipaddress
import os
import threading
from collections.abc import Iterator, MutableMapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from urllib.request import getproxies

import httpx

__all__ = [
    "NoProxyScan",
    "build_client",
    "describe_proxy_environment",
    "normalize_no_proxy",
]

_ENV_LOCK = threading.Lock()
_ENV_KEYS = ("NO_PROXY", "no_proxy")
_PROXY_ENV_KEYS = ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")


@dataclass(frozen=True)
class NoProxyScan:
    """``NO_PROXY`` 规范化结果。"""

    entries: tuple[str, ...]
    dropped: tuple[str, ...]

    @property
    def value(self) -> str:
        """规范化后的 ``NO_PROXY`` 值，可直接写回环境变量。"""
        return ",".join(self.entries)


def _is_ipv4(host: str) -> bool:
    try:
        ipaddress.IPv4Address(host)
    except ValueError:
        return False
    return True


def _is_ipv6(host: str) -> bool:
    try:
        ipaddress.IPv6Address(host)
    except ValueError:
        return False
    return True


def _split_host_port_mask(raw: str) -> tuple[str, str | None, str | None]:
    """拆出 ``host`` / ``port`` / ``mask``。

    ``raw`` 形如 ``example.com``、``example.com:8080``、``192.168.0.0/16``、
    ``[::1]``、``[::1]:8080``、``[::1]/128``、``::1/128``。
    """

    host, port, mask = raw, None, None
    if "/" in host:
        host, _, mask_text = host.partition("/")
        mask = mask_text or None
    if host.startswith("["):
        end = host.find("]")
        if end == -1:
            return raw, None, None
        inner = host[1:end]
        rest = host[end + 1 :]
        if rest.startswith(":"):
            port = rest[1:] or None
        return inner, port, mask
    if host.count(":") == 1:
        name, _, port_text = host.partition(":")
        host, port = name, (port_text or None)
    return host, port, mask


def _normalize_entry(entry: str) -> str | None:
    """把单条 ``NO_PROXY`` 归一化成 httpx 可解析的写法。

    无法表示时返回 ``None``。
    """

    raw = entry.strip()
    if not raw:
        return None
    if raw in {"*", "*:*"}:
        # httpx 只要在列表里看到 "*" 就会忽略全部代理，与 curl 语义一致
        return "*"
    if "://" in raw:
        return raw  # 带 scheme 的条目 httpx 原样使用
    host, port, _mask = _split_host_port_mask(raw)
    if not host:
        return None
    if host == "*":
        return "*"
    if _is_ipv6(host):
        # httpx 只认裸 IPv6：带方括号会拼出 all://*[::1]，带掩码会拼出
        # all://[::1/128]，两者都会让 Client 构造失败。端口粒度在 httpx 里
        # 本来就不生效，这里一并去掉。
        return host
    if _is_ipv4(host):
        return raw  # IPv4 / IPv4+CIDR 在 httpx 里可以直接用
    if port == "*":
        return host  # 去掉 httpx 无法解析的通配端口
    return raw


def _httpx_mount_key(entry: str) -> str | None:
    """复刻 httpx 0.29 ``get_environment_proxies`` 的条目映射。

    返回该条目对应的挂载键；``"*"``（忽略全部代理）返回 ``None``。
    """

    if entry == "*":
        return None
    if "://" in entry:
        return entry
    head = entry.split("/")[0]
    if _is_ipv4(head):
        return f"all://{entry}"
    if _is_ipv6(head):
        return f"all://[{entry}]"
    if entry.lower() == "localhost":
        return f"all://{entry}"
    return f"all://*{entry}"


def _is_usable(entry: str) -> bool:
    """判断 httpx 能否安全解析该条目。"""

    key = _httpx_mount_key(entry)
    if key is None:
        return True
    try:
        httpx.URL(key)
    except Exception:
        return False
    return True


def normalize_no_proxy(raw: str | None) -> NoProxyScan:
    """规范化 ``NO_PROXY`` 字符串。

    返回可安全交给 httpx 的条目，以及被丢弃的原始条目。
    """

    entries: list[str] = []
    dropped: list[str] = []
    for item in (raw or "").split(","):
        text = item.strip()
        if not text:
            continue
        normalized = _normalize_entry(text)
        if normalized is None or not _is_usable(normalized):
            dropped.append(text)
            continue
        if normalized not in entries:
            entries.append(normalized)
    if "*" in entries:
        # httpx 见到 "*" 会忽略全部代理，其余条目没有意义
        return NoProxyScan(entries=("*",), dropped=tuple(dropped))
    return NoProxyScan(entries=tuple(entries), dropped=tuple(dropped))


@contextmanager
def _patched_no_proxy(
    env: MutableMapping[str, str] | None = None,
    *,
    ignore_all: bool = False,
) -> Iterator[None]:
    """在 ``with`` 作用域内把 ``NO_PROXY`` 换成 httpx 能解析的写法。"""

    target = os.environ if env is None else env
    with _ENV_LOCK:
        originals = {key: target[key] for key in _ENV_KEYS if key in target}
        if ignore_all:
            value = "*"
        else:
            raw = target.get("NO_PROXY") or target.get("no_proxy") or ""
            value = normalize_no_proxy(raw).value
        try:
            for key in _ENV_KEYS:
                target[key] = value
            yield
        finally:
            for key in _ENV_KEYS:
                target.pop(key, None)
            target.update(originals)


def build_client(**kwargs: Any) -> httpx.Client:
    """构造 ``httpx.Client``，自动规避 ``NO_PROXY`` 中 httpx 解析不了的写法。

    与 ``httpx.Client(...)`` 的区别只在于构造阶段的环境变量处理：

    1. 先用规范化后的 ``NO_PROXY`` 构造，保留用户原本的代理意图；
    2. 万一仍然构造失败（畸形代理地址等），忽略全部代理再试一次；
    3. 最后退回到 ``trust_env=False``，保证构造一定成功。
    """

    try:
        with _patched_no_proxy():
            return httpx.Client(**kwargs)
    except (httpx.InvalidURL, ValueError):
        pass
    try:
        with _patched_no_proxy(ignore_all=True):
            return httpx.Client(**kwargs)
    except (httpx.InvalidURL, ValueError):
        pass
    kwargs.pop("trust_env", None)
    return httpx.Client(trust_env=False, **kwargs)


def describe_proxy_environment() -> dict[str, Any]:
    """返回当前进程可见的代理环境摘要，供配置页展示提示。"""

    try:
        proxies = getproxies()
    except Exception:  # pragma: no cover - 读取注册表失败不应影响主流程
        proxies = {}
    raw = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    scan = normalize_no_proxy(raw)
    # 只保留 httpx 真正会用到的三种 scheme，其余（如 NODE_USE_ENV_PROXY）忽略
    active = sorted({proxies[key] for key in ("http", "https", "all") if proxies.get(key)})
    env_proxies = {key: os.environ.get(key) for key in _PROXY_ENV_KEYS if os.environ.get(key)}
    return {
        "proxy_enabled": bool(active),
        "proxies": active,
        "env_proxies": env_proxies,
        "no_proxy": raw,
        "normalized_no_proxy": scan.value,
        "dropped": list(scan.dropped),
        "adjusted": scan.value != raw,
    }
