"""检查 GitHub Releases 上的新版本：只提示，不下载、不安装。

这是 mrec 唯一可选的外部请求：默认关闭（``update.auto_check: false``），
也可以在界面上手动点「检查更新」触发。除 GitHub 接口外不访问任何服务，
也不会上传任何会议数据。
"""

from __future__ import annotations

import base64
import json
import re
import threading
from typing import Any, Callable
from urllib.parse import unquote
from urllib.request import OpenerDirector, ProxyHandler, Request, _parse_proxy, build_opener

from . import __version__

DEFAULT_REPO = "fenghaichao/meeting-recorder"
DEFAULT_TIMEOUT_S = 6.0
_RELEASES_API = "https://api.github.com/repos/{repo}/releases/latest"
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class _ExplicitProxyHandler(ProxyHandler):
    """显式代理处理器：无条件使用配置代理，不做 NO_PROXY/ProxyOverride 绕过判断。"""

    def proxy_open(self, req: Request, proxy: str, type: str) -> Any:
        orig_type = req.type
        proxy_type, user, password, hostport = _parse_proxy(proxy)
        if proxy_type is None:
            proxy_type = orig_type
        if user and password:
            user_pass = f"{unquote(user)}:{unquote(password)}"
            creds = base64.b64encode(user_pass.encode()).decode("ascii")
            req.add_header("Proxy-authorization", "Basic " + creds)
        hostport = unquote(hostport)
        req.set_proxy(hostport, proxy_type)
        if orig_type == proxy_type or orig_type == "https":
            return None
        return self.parent.open(req, timeout=req.timeout)


def _build_opener(proxy: str) -> OpenerDirector:
    """构造更新检查使用的 opener：默认直连，显式代理只使用给定地址。"""

    proxy_url = (proxy or "").strip()
    if proxy_url:
        proxies = {"http": proxy_url, "https": proxy_url}
        return build_opener(_ExplicitProxyHandler(proxies))
    return build_opener(ProxyHandler({}))


def parse_version(text: str) -> tuple[int, ...]:
    """把 v0.1.0 / 0.2 / 1.2.3-beta 解析为可比较的数字元组；无法识别时返回空元组。"""
    match = re.match(r"^\s*v?(\d+(?:\.\d+)*)", str(text or ""))
    if not match:
        return ()
    return tuple(int(part) for part in match.group(1).split("."))


def is_newer(latest: str, current: str = __version__) -> bool:
    """判断 latest 是否比 current 新；任一版本号无法解析时保守返回 False。"""
    newer, older = parse_version(latest), parse_version(current)
    if not newer or not older:
        return False
    width = max(len(newer), len(older))
    return newer + (0,) * (width - len(newer)) > older + (0,) * (width - len(older))


def check_for_update(
    *,
    repo: str = DEFAULT_REPO,
    current: str = __version__,
    timeout: float = DEFAULT_TIMEOUT_S,
    proxy: str = "",
    opener: OpenerDirector | None = None,
) -> dict[str, Any]:
    """查询最新 Release。网络或解析失败以 ok=False + error 返回，绝不抛出。"""
    slug = str(repo or "").strip().strip("/") or DEFAULT_REPO
    if not _REPO_RE.match(slug):
        return _error(current, f"检查更新失败：仓库名不合法（{slug}），格式应为 owner/name。")
    request = Request(
        _RELEASES_API.format(repo=slug),
        headers={"Accept": "application/vnd.github+json", "User-Agent": f"mrec/{current}"},
    )
    handle = opener or _build_opener(proxy)
    try:
        with handle.open(request, timeout=timeout) as response:
            data = json.load(response)
    except Exception as exc:  # noqa: BLE001 - 更新检查失败不能影响主流程
        return _error(current, f"检查更新失败：{exc}")
    if not isinstance(data, dict):
        return _error(current, "检查更新失败：返回内容不是对象。")
    tag = str(data.get("tag_name") or data.get("name") or "").strip()
    if not tag:
        return _error(current, "检查更新失败：返回内容缺少版本号。")
    latest = tag[1:] if tag.lower().startswith("v") else tag
    return {
        "ok": True,
        "current": current,
        "latest": latest,
        "tag": tag,
        "update_available": is_newer(tag, current),
        "url": str(data.get("html_url") or ""),
        "published_at": data.get("published_at"),
        "notes": str(data.get("body") or "")[:2000],
        "error": None,
    }


def _error(current: str, message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "current": current,
        "latest": None,
        "update_available": False,
        "url": "",
        "published_at": None,
        "notes": "",
        "error": message,
    }


class UpdateChecker:
    """线程安全地缓存最近一次检查结果；同一时刻只跑一个网络请求。"""

    def __init__(
        self,
        *,
        repo: str = DEFAULT_REPO,
        current: str = __version__,
        timeout: float = DEFAULT_TIMEOUT_S,
        fetcher: Callable[[], dict[str, Any]] | None = None,
        proxy: str = "",
        proxy_provider: Callable[[], str] | None = None,
    ):
        self.repo = repo
        self.current = current
        self.timeout = timeout
        self._fetcher = fetcher
        self.proxy = (proxy or "").strip()
        self._proxy_provider = proxy_provider
        self._lock = threading.Lock()
        self._result: dict[str, Any] | None = None
        self._checking = False

    def _snapshot_locked(self) -> dict[str, Any]:
        if self._result is not None:
            payload = dict(self._result)
        else:
            payload = {
                "ok": False,
                "checked": False,
                "current": self.current,
                "latest": None,
                "update_available": False,
                "url": "",
                "error": None,
            }
        payload["checking"] = self._checking
        return payload

    def snapshot(self) -> dict[str, Any]:
        """返回缓存结果（不发起网络请求）。"""
        with self._lock:
            return self._snapshot_locked()

    def check(self) -> dict[str, Any]:
        """执行一次检查并缓存结果；并发调用时复用正在进行的检查。"""
        with self._lock:
            if self._checking:
                return self._snapshot_locked()
            self._checking = True
        try:
            effective_proxy = self.proxy
            if self._proxy_provider is not None:
                try:
                    provided = self._proxy_provider()
                except Exception:  # noqa: BLE001 - 读取配置失败时回退到默认直连
                    provided = ""
                effective_proxy = (provided or "").strip() if isinstance(provided, str) else ""
            fetcher = self._fetcher or (
                lambda: check_for_update(
                    repo=self.repo,
                    current=self.current,
                    timeout=self.timeout,
                    proxy=effective_proxy,
                )
            )
            try:
                result = fetcher()
            except Exception as exc:  # noqa: BLE001 - 后台检查不能拖垮服务
                result = _error(self.current, f"检查更新失败：{exc}")
            if not isinstance(result, dict):
                result = _error(self.current, "检查更新失败：结果格式不正确。")
        finally:
            with self._lock:
                self._checking = False
        with self._lock:
            self._result = dict(result)
            return self._snapshot_locked()

    def check_in_background(self) -> None:
        """在后台线程执行检查；结果写入缓存，失败不抛出。"""
        threading.Thread(target=self.check, name="mrec-update-check", daemon=True).start()
