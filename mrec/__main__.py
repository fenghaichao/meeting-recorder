"""命令行入口：``python -m mrec`` 启动本机录制服务与控制台。"""

from __future__ import annotations

import argparse
import sys
import threading
import time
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
    parser.add_argument(
        "--tray",
        action="store_true",
        help="Windows 常驻托盘模式：隐藏到通知区域，双击打开控制台，右键退出",
    )
    return parser


def _startup_error(args: argparse.Namespace, message: str) -> None:
    print(message)
    if args.tray and sys.platform == "win32":
        from mrec import tray

        tray.show_error_dialog(message)


def _run_tray(app, host: str, port: int, url: str, *, open_at_start: bool) -> int:
    from mrec import tray

    if tray.is_mrec_running(url):
        tray.open_browser(url)
        return 0
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="info"))
    failures: list[BaseException] = []

    def _serve() -> None:
        try:
            server.run()
        except BaseException as exc:
            failures.append(exc)

    server_thread = threading.Thread(target=_serve, name="mrec-server", daemon=True)
    server_thread.start()
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        if server.started or not server_thread.is_alive():
            break
        time.sleep(0.05)
    if not server.started:
        server.should_exit = True
        server_thread.join(timeout=2.0)
        message = f"mrec 启动失败：{url} 无法监听，请检查端口是否被占用。"
        if failures:
            message += f"\n{failures[-1]}"
        print(message)
        tray.show_error_dialog(message)
        return 1

    def _on_exit() -> None:
        server.should_exit = True

    application = tray.TrayApplication(url, on_exit=_on_exit)
    if open_at_start:
        threading.Timer(0.15, lambda: tray.open_browser(url)).start()
    try:
        application.run()
    except Exception as exc:
        message = f"mrec 托盘启动失败：{exc}"
        print(message)
        tray.show_error_dialog(message)
        return 1
    finally:
        server.should_exit = True
        server_thread.join(timeout=8.0)
        if server_thread.is_alive():
            server.force_exit = True
            server_thread.join(timeout=2.0)
    return 0 if not server_thread.is_alive() else 1


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.tray and sys.platform != "win32":
        print("配置错误：--tray 仅支持 Windows")
        return 2
    try:
        config_manager = ConfigManager(args.config)
    except ConfigError as exc:
        _startup_error(args, f"配置错误：{exc}")
        return 2
    config = config_manager.resolved
    host = args.host or config["server"]["host"]
    if host not in {"127.0.0.1", "localhost", "::1"}:
        _startup_error(args, "配置错误：mrec 只允许监听本机回环地址（127.0.0.1 / localhost / ::1）")
        return 2
    port = args.port if args.port is not None else config["server"]["port"]
    if not 1 <= port <= 65535:
        _startup_error(args, "配置错误：端口必须在 1–65535 之间")
        return 2
    app = create_app(
        config_manager=config_manager,
        start_hotkeys=not args.no_hotkeys,
    )
    url_host = "127.0.0.1" if host in {"127.0.0.1", "localhost"} else "[::1]"
    url = f"http://{url_host}:{port}"
    print(f"mrec {__version__} · 控制台 {url}")
    print(f"数据目录 {_data_dir(config_manager)}")
    if args.tray:
        return _run_tray(app, host, port, url, open_at_start=args.open)
    if args.open:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
