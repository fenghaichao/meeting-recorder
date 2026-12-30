"""mrec 本机 HTTP 服务：FastAPI 路由、SSE 与静态控制台。"""

from __future__ import annotations

import asyncio
import json
import mimetypes
import queue
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from mrec import __version__
from mrec.capture.audio_test import test_audio_device
from mrec.capture.com import ensure_com_initialized
from mrec.capture.devices import DeviceError, list_audio_devices
from mrec.capture.service import RecorderService, ServiceError
from mrec.core import ConfigError, ConfigManager, EventBus, SessionError, SessionNotFound, SessionStore
from mrec.update import DEFAULT_REPO, UpdateChecker

REPORT_FILES = {
    "html": ("report.html", "text/html; charset=utf-8"),
    "export_html": ("export.html", "text/html; charset=utf-8"),
    "md": ("report.md", "text/markdown; charset=utf-8"),
    "docx": (
        "report.docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ),
    "pdf": ("report.pdf", "application/pdf"),
}
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")


class RecordStartBody(BaseModel):
    title: str | None = Field(default=None, max_length=120)
    auto_screenshot: bool = True


class AutoScreenshotBody(BaseModel):
    enabled: bool


class ImportBody(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    title: str | None = Field(default=None, max_length=120)
    frame_interval_s: int = Field(default=60, ge=1, le=3600)
    max_frames: int = Field(default=30, ge=1, le=500)


def _data_dir(config_manager: ConfigManager) -> Path:
    raw = config_manager.resolved["server"]["data_dir"]
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = config_manager.path.parent / path
    return path.resolve()


def _safe_child(base: Path, name: str) -> Path:
    if not name or name in {".", ".."} or ".." in name or not _SAFE_NAME.match(name):
        raise HTTPException(status_code=400, detail="文件名不合法")
    path = (base / name).resolve()
    if path.parent != base.resolve():
        raise HTTPException(status_code=400, detail="文件名不合法")
    return path


def create_app(
    config_path: str | Path | None = None,
    *,
    start_hotkeys: bool = True,
    service: RecorderService | None = None,
    config_manager: ConfigManager | None = None,
    store: SessionStore | None = None,
    bus: EventBus | None = None,
    static_dir: str | Path | None = None,
) -> FastAPI:
    """构造应用。测试可注入假的 RecorderService，默认使用真实服务。"""
    if service is None:
        config_manager = config_manager or ConfigManager(config_path)
        store = store or SessionStore(_data_dir(config_manager))
        bus = bus or EventBus()
        service = RecorderService(
            store,
            config_manager,
            bus,
            start_hotkeys=start_hotkeys,
        )
    else:
        config_manager = config_manager or service.config_manager
        store = store or service.store
        bus = bus or service.bus
    assert config_manager is not None and store is not None and bus is not None
    static_root = Path(static_dir) if static_dir else Path(__file__).parent / "web" / "static"
    update_cfg = config_manager.resolved.get("update", {})
    update_checker = UpdateChecker(
        repo=str(update_cfg.get("repo") or DEFAULT_REPO),
        current=__version__,
        proxy_provider=lambda: str(config_manager.resolved.get("proxy") or ""),
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        # 主线程持有 COM 公寓（MTA），让音频设备枚举在整个进程生命周期内可用。
        ensure_com_initialized()
        # 更新检查是可选的外部请求，默认关闭；只提示，不下载、不安装。
        if bool(update_cfg.get("auto_check")):
            update_checker.check_in_background()
        try:
            yield
        finally:
            service.shutdown()

    app = FastAPI(title="mrec", version=__version__, lifespan=lifespan)
    app.state.service = service
    app.state.config = config_manager
    app.state.store = store
    app.state.bus = bus
    app.state.update = update_checker

    @app.exception_handler(ServiceError)
    async def service_error_handler(_: Request, exc: ServiceError):
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(ConfigError)
    async def config_error_handler(_: Request, exc: ConfigError):
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.exception_handler(SessionNotFound)
    async def session_not_found_handler(_: Request, exc: SessionNotFound):
        return JSONResponse(status_code=404, content={"detail": str(exc) or "会话不存在"})

    @app.exception_handler(SessionError)
    async def session_error_handler(_: Request, exc: SessionError):
        return JSONResponse(status_code=400, content={"detail": str(exc) or "会话操作失败"})

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(_: Request, exc: RequestValidationError):
        parts = []
        for error in exc.errors():
            location = ".".join(str(item) for item in error.get("loc", ()))
            parts.append(f"{location}: {error.get('msg', '参数不合法')}")
        return JSONResponse(status_code=422, content={"detail": "请求参数不合法：" + "；".join(parts)})

    def require_session(session_id: str) -> None:
        store.read_meta(session_id)

    # ---------- 状态与录制控制 ----------
    @app.get("/api/state")
    def api_state() -> dict[str, Any]:
        return service.state()

    @app.get("/api/sessions")
    def api_sessions() -> dict[str, Any]:
        return {"sessions": service.list_sessions()}

    @app.get("/api/sessions/{session_id}")
    def api_session_detail(session_id: str) -> dict[str, Any]:
        return service.get_session_detail(session_id)

    @app.post("/api/record/start")
    def api_start(body: RecordStartBody | None = None) -> dict[str, Any]:
        return service.start_recording(
            title=body.title if body else None,
            auto_screenshot=body.auto_screenshot if body else True,
        )

    @app.post("/api/record/auto-screenshot")
    def api_auto_screenshot(body: AutoScreenshotBody) -> dict[str, Any]:
        enabled = service.set_auto_screenshot(body.enabled)
        return {"ok": True, "auto_screenshot": bool(enabled)}

    @app.post("/api/record/pause")
    def api_pause() -> dict[str, Any]:
        return service.pause_recording()

    @app.post("/api/record/resume")
    def api_resume() -> dict[str, Any]:
        return service.resume_recording()

    @app.post("/api/record/stop")
    def api_stop() -> dict[str, Any]:
        return service.stop_recording()

    @app.post("/api/record/mark")
    def api_mark() -> dict[str, Any]:
        return service.mark()

    @app.post("/api/import")
    def api_import(body: ImportBody) -> dict[str, Any]:
        return service.start_import(
            body.path,
            title=body.title,
            frame_interval_s=body.frame_interval_s,
            max_frames=body.max_frames,
        )

    @app.delete("/api/sessions/{session_id}")
    def api_delete_session(session_id: str) -> dict[str, Any]:
        service.delete_session(session_id)
        return {"ok": True}

    @app.post("/api/sessions/{session_id}/archive")
    def api_archive_session(session_id: str) -> dict[str, Any]:
        return {"ok": True, "session": service.archive_session(session_id)}

    @app.get("/api/trash")
    def api_trash() -> dict[str, Any]:
        return {"entries": service.list_trash()}

    @app.delete("/api/trash")
    def api_clear_trash() -> dict[str, Any]:
        return {"ok": True, "removed": service.clear_trash()}

    @app.post("/api/trash/{session_id}/restore")
    def api_restore_trash(session_id: str) -> dict[str, Any]:
        return {"ok": True, "session": service.restore_from_trash(session_id)}

    @app.post("/api/sessions/{session_id}/process")
    def api_process(session_id: str) -> dict[str, Any]:
        return service.start_processing(session_id)

    # ---------- SSE ----------
    @app.get("/api/sessions/{session_id}/events")
    async def api_events(session_id: str, request: Request) -> StreamingResponse:
        require_session(session_id)
        sub = bus.subscribe()
        loop = asyncio.get_running_loop()

        def encode(event: dict[str, Any]) -> str:
            payload = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
            return f"event: {event['type']}\ndata: {payload}\n\n"

        async def stream():
            try:
                initial = {"type": "state", "ts": 0, "data": service.state()}
                yield encode(initial)
                idle_ticks = 0
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        event = await loop.run_in_executor(None, sub.get, True, 0.25)
                    except queue.Empty:
                        idle_ticks += 1
                        if idle_ticks >= 60:
                            idle_ticks = 0
                            yield ": keep-alive\n\n"
                        continue
                    idle_ticks = 0
                    yield encode(event)
            finally:
                bus.unsubscribe(sub)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # ---------- 报告与素材 ----------
    def report_response(session_id: str, key: str, *, attachment: bool) -> FileResponse:
        if key not in REPORT_FILES:
            raise HTTPException(status_code=400, detail="不支持的报告格式")
        require_session(session_id)
        filename, media_type = REPORT_FILES[key]
        path = store.session_dir(session_id) / "reports" / filename
        if not path.exists():
            path = store.session_dir(session_id) / filename
        if not path.is_file():
            raise HTTPException(status_code=404, detail="报告尚未生成，请先完成会后处理。")
        suffix = Path(filename).suffix
        download_name = f"mrec-{session_id}{suffix}"
        if attachment:
            return FileResponse(path, media_type=media_type, filename=download_name)
        return FileResponse(
            path,
            media_type=media_type,
            headers={"Content-Disposition": f'inline; filename="{download_name}"'},
        )

    @app.get("/api/sessions/{session_id}/report")
    def api_report(session_id: str, download: bool = False) -> FileResponse:
        return report_response(session_id, "html", attachment=download)

    @app.get("/api/sessions/{session_id}/export")
    def api_export(session_id: str, format: str = "html") -> FileResponse:  # noqa: A002
        key = "export_html" if format == "html" else format
        if key not in {"export_html", "md", "docx", "pdf"}:
            raise HTTPException(status_code=400, detail="导出格式只能是 html、md、docx 或 pdf")
        return report_response(session_id, key, attachment=True)

    @app.get("/api/sessions/{session_id}/frames/{filename}")
    def api_frame(session_id: str, filename: str) -> FileResponse:
        require_session(session_id)
        base = store.session_dir(session_id) / "frames"
        path = _safe_child(base, filename)
        if not path.is_file():
            raise HTTPException(status_code=404, detail="截图不存在")
        media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        return FileResponse(path, media_type=media_type)

    @app.get("/api/sessions/{session_id}/audio/{filename}")
    def api_audio(session_id: str, filename: str) -> FileResponse:
        require_session(session_id)
        if filename not in {"sys.wav", "mic.wav", "sys.flac", "mic.flac", "mixed.wav", "mixed.flac"}:
            raise HTTPException(status_code=400, detail="音频文件名不合法")
        base = store.session_dir(session_id) / "audio"
        path = _safe_child(base, filename)
        if not path.is_file():
            raise HTTPException(status_code=404, detail="音频文件不存在")
        media_type = "audio/flac" if path.suffix == ".flac" else "audio/wav"
        return FileResponse(path, media_type=media_type)

    # ---------- 配置 ----------
    @app.get("/api/config")
    def api_get_config() -> dict[str, Any]:
        return config_manager.public()

    @app.get("/api/model-catalog")
    def api_model_catalog() -> dict[str, Any]:
        """返回可选服务商与模型目录，供配置页下拉选择。"""
        from mrec.core.model_catalog import catalog_payload

        return catalog_payload()

    @app.put("/api/config")
    def api_put_config(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        updated = config_manager.update(payload)
        try:
            service.restart_hotkeys()
        except Exception:
            # 快捷键占用等运行时问题不影响配置已保存；服务会通过事件总线提示。
            pass
        return updated

    @app.post("/api/config/test")
    def api_test_config(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        role = payload.get("role")
        if role not in {"asr", "ocr", "vision", "llm"}:
            raise HTTPException(status_code=400, detail="role 必须是 asr、ocr、vision 或 llm")
        try:
            from mrec.ai import test_role_connection
        except (ImportError, AttributeError):
            return {"ok": False, "message": "AI 模块尚未就绪", "latency_ms": 0}
        role_cfg = config_manager.resolved["ai"][role]
        proxy = config_manager.resolved.get("proxy", "")
        proxy = proxy if isinstance(proxy, str) else ""
        try:
            return test_role_connection(role, role_cfg, proxy=proxy)
        except Exception as exc:  # 连接测试应返回结果而不是 500
            return {"ok": False, "message": f"连接测试失败：{exc}", "latency_ms": 0}

    # ---------- 更新提示 ----------
    @app.get("/api/update")
    def api_update() -> dict[str, Any]:
        return update_checker.snapshot()

    @app.post("/api/update/check")
    def api_update_check() -> dict[str, Any]:
        return update_checker.check()

    # ---------- 音频设备 ----------
    @app.get("/api/audio/devices")
    def api_audio_devices() -> dict[str, Any]:
        try:
            return list_audio_devices()
        except DeviceError as exc:
            return {
                "speakers": [],
                "microphones": [],
                "default_speaker": None,
                "default_microphone": None,
                "error": str(exc),
            }

    @app.post("/api/audio/test")
    def api_audio_test(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        track = str(payload.get("track") or "").strip().lower()
        if track not in {"sys", "mic"}:
            raise HTTPException(status_code=400, detail="track 只能是 sys（系统声）或 mic（麦克风）")
        if service.active_session_id:
            raise HTTPException(status_code=409, detail="录制进行中，请先停止录制再测试设备。")
        device_name = str(payload.get("device") or "").strip()
        try:
            duration_ms = int(payload.get("duration_ms") or 900)
        except (TypeError, ValueError):
            duration_ms = 900
        duration_ms = max(200, min(5000, duration_ms))
        rate = int(config_manager.resolved["capture"].get("audio_rate") or 48000)
        try:
            return test_audio_device(track, device_name, duration_ms=duration_ms, rate=rate)
        except DeviceError as exc:
            return {"ok": False, "track": track, "device": device_name, "message": str(exc)}
        except Exception as exc:  # 设备测试应返回结果而不是 500
            return {"ok": False, "track": track, "device": device_name, "message": f"设备测试失败：{exc}"}

    # ---------- 静态控制台 ----------
    if static_root.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_root)), name="static")

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        path = static_root / "index.html"
        if not path.is_file():
            raise HTTPException(status_code=503, detail="控制台静态资源尚未就绪")
        return FileResponse(path, media_type="text/html; charset=utf-8")

    return app
