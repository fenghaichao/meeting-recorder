"""命令行入口：``python -m mrec`` 启动本机录制服务与控制台。"""

from __future__ import annotations

import argparse
import threading
import webbrowser

import uvicorn

from mrec import __version__
from mrec.core import ConfigError, ConfigManager
from mrec.server import _data_dir, create_app


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mrec", description="本地优先的会议记录与复盘工具")
    parser.add_argument("--version", action="version", version=f"mrec {__version__}")
    parser.add_argument("--config", help="配置文件路径（默认 ./config.yaml，可用 MREC_CONFIG 指定）")
    parser.add_argument("--host", help="覆盖监听地址，只允许 127.0.0.1 / localhost / ::1")
    parser.add_argument("--port", type=int, help="覆盖监听端口")
    parser.add_argument("--no-hotkeys", action="store_true", help="不注册全局快捷键")
    parser.add_argument("--open", action="store_true", help="启动后在默认浏览器打开控制台")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        config_manager = ConfigManager(args.config)
    except ConfigError as exc:
        print(f"配置错误：{exc}")
        return 2
    config = config_manager.resolved
    host = args.host or config["server"]["host"]
    if host not in {"127.0.0.1", "localhost", "::1"}:
        print("配置错误：mrec 只允许监听本机回环地址（127.0.0.1 / localhost / ::1）")
        return 2
    port = args.port if args.port is not None else config["server"]["port"]
    if not 1 <= port <= 65535:
        print("配置错误：端口必须在 1–65535 之间")
        return 2
    app = create_app(
        config_manager=config_manager,
        start_hotkeys=not args.no_hotkeys,
    )
    url_host = "127.0.0.1" if host in {"127.0.0.1", "localhost"} else "[::1]"
    url = f"http://{url_host}:{port}"
    print(f"mrec {__version__} · 控制台 {url}")
    print(f"数据目录 {_data_dir(config_manager)}")
    if args.open:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
