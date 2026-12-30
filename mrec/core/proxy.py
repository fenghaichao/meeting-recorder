"""应用级出站 HTTP(S) 客户端构造。

mrec 默认直连：构造客户端时强制关闭环境代理读取，不读取
``HTTP_PROXY`` / ``HTTPS_PROXY`` / ``ALL_PROXY`` / ``NO_PROXY`` 或系统注册表
代理，也不修改任何环境变量或系统设置。只有显式配置了应用级 ``proxy`` 时，
才把该代理挂载到所有 HTTP(S) 请求上。
"""

from __future__ import annotations

from typing import Any

import httpx

__all__ = ["build_client"]


def build_client(proxy: str = "", **kwargs: Any) -> httpx.Client:
    """构造 ``httpx.Client``，默认直连或使用显式配置的应用级代理。

    - ``proxy`` 为空（默认）：强制 ``trust_env=False``，不读取任何环境变量或
      系统代理，请求直接发往目标地址；
    - ``proxy`` 非空：同样不读取环境变量，只把该代理地址挂载到所有 HTTP(S)
      请求上。
    """

    proxy_url = (proxy or "").strip()
    kwargs["trust_env"] = False
    if proxy_url:
        kwargs["proxy"] = proxy_url
    else:
        kwargs.pop("proxy", None)
    return httpx.Client(**kwargs)
