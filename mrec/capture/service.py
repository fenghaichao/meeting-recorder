"""单会话录制协调器：状态机、采集线程、帧落盘与会后处理调度。"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..core.clock import PausableSessionClock, epoch_ms_now, iso_now
from ..core.config import ConfigManager
from ..core.events import EventBus
from ..core.session import SessionError, SessionNotFound, SessionStore
from .audio import AudioTrackRecorder
from .hotkey import HotkeyWorker
from .keyframe import KeyframeConfig
from .screen import ScreenWorker, grab_screen, save_image_atomic


class ServiceError(RuntimeError):
    """录制操作在当前状态下不允许。"""


HOTKEY_ACTIONS = ("start", "mark", "pause", "stop", "auto_screenshot_off", "auto_screenshot_on")


@dataclass
class _ActiveSession:
    sid: str
    meta: dict[str, Any]
    clock: PausableSessionClock
    running: threading.Event
    stop: threading.Event
    directory: Path
    audio_workers: list[Any] = field(default_factory=list)
    screen_worker: Any = None
    status: str = "recording"
    auto_screenshot: bool = True


class RecorderService:
    def __init__(
        self,
        store: SessionStore,
        config_manager: ConfigManager,
        bus: EventBus | None = None,
        *,
        clock_factory: Callable[[int], PausableSessionClock] = PausableSessionClock,
        audio_factory: Callable[..., Any] = AudioTrackRecorder,
        screen_factory: Callable[..., Any] = ScreenWorker,
        hotkey_factory: Callable[..., Any] = HotkeyWorker,
        pipeline_factory: Callable[..., Any] | None = None,
        start_hotkeys: bool = True,
    ):
        self.store = store
        self.config_manager = config_manager
        self.bus = bus or EventBus()
        self._clock_factory = clock_factory
        self._audio_factory = audio_factory
        self._screen_factory = screen_factory
        self._hotkey_factory = hotkey_factory
        self._pipeline_factory = pipeline_factory
        self._lock = threading.RLock()
        self._auto_lock = threading.Lock()
        self._active: _ActiveSession | None = None
        self._last_session_id: str | None = None
        self._processing_id: str | None = None
        self._processing_thread: threading.Thread | None = None
        self._hotkey_worker: Any = None
        self._closed = False
        self.store.recover_orphans(set())
        if start_hotkeys:
            self._start_hotkeys()

    # ---------- 状态与只读视图 ----------
    @property
    def active_session_id(self) -> str | None:
        active = self._active
        return active.sid if active else None

    def _state_payload_locked(self) -> dict[str, Any]:
        active = self._active
        if active is not None:
            return {
                "status": active.status,
                "active_session_id": active.sid,
                "elapsed_ms": int(active.clock.now_ms()),
                "session": active.meta,
                "auto_screenshot": bool(active.auto_screenshot),
            }
        meta = None
        status = "idle"
        elapsed = 0
        if self._last_session_id:
            try:
                meta = self.store.read_meta(self._last_session_id)
                status = str(meta.get("status") or "idle")
                elapsed = int(meta.get("duration_ms") or 0)
            except Exception:
                meta = None
        return {
            "status": status,
            "active_session_id": None,
            "elapsed_ms": elapsed,
            "session": meta,
            "auto_screenshot": False,
        }

    def state(self) -> dict[str, Any]:
        with self._lock:
            payload = self._state_payload_locked()
        resolved = self.config_manager.resolved
        ai = resolved["ai"]
        payload["config_ready"] = bool(
            all(ai[role].get("api_key") and ai[role].get("base_url") and ai[role].get("model") for role in ("asr", "llm"))
        )
        payload["processing_session_id"] = self._processing_id
        return payload

    def _publish_state(self) -> None:
        payload = self.state()
        self.bus.publish("state", payload)

    def list_sessions(self) -> list[dict[str, Any]]:
        sessions = self.store.list_sessions()
        for meta in sessions:
            sid = str(meta.get("id") or "")
            meta["has_summary"] = self.store.has_valid_summary(sid) if sid else False
        return sessions

    def get_session_detail(self, session_id: str) -> dict[str, Any]:
        meta = self.store.read_meta(session_id)
        directory = self.store.session_dir(session_id)
        summary_md = None
        summary_md_path = directory / "summary.md"
        if summary_md_path.is_file():
            try:
                summary_md = summary_md_path.read_text(encoding="utf-8")
            except (OSError, ValueError):
                summary_md = None
        reports = {
            "html": (directory / "report.html").exists(),
            "export_html": (directory / "export.html").exists(),
            "md": (directory / "report.md").exists(),
            "docx": (directory / "report.docx").exists(),
            "pdf": (directory / "report.pdf").exists(),
        }
        return {
            "meta": meta,
            "frames": self.store.read_jsonl(session_id, "frames.jsonl"),
            "marks": self.store.read_jsonl(session_id, "marks.jsonl"),
            "pipeline": self.store.pipeline_state(session_id),
            "transcript": self.store.read_json(directory / "transcript.json"),
            "frames_ai": self.store.read_json(directory / "frames_ai.json"),
            "summary": self.store.read_json(directory / "summary.json"),
            "summary_md": summary_md,
            "has_summary": self.store.has_valid_summary(session_id),
            "reports": reports,
        }

    # ---------- 热键 ----------
    def _start_hotkeys(self) -> None:
        if self._closed:
            return
        bindings = self.config_manager.resolved["hotkeys"]
        callbacks = {action: (lambda a=action: self._dispatch_hotkey(a)) for action in HOTKEY_ACTIONS}
        try:
            worker = self._hotkey_factory(bindings, callbacks, on_error=lambda msg: self.bus.publish("error", {"message": msg}))
            self._hotkey_worker = worker
            worker.start()
        except Exception as exc:
            self.bus.publish("error", {"message": f"全局快捷键启动失败：{exc}"})

    def restart_hotkeys(self) -> None:
        with self._lock:
            old = self._hotkey_worker
            self._hotkey_worker = None
        if old is not None:
            try:
                old.stop()
            except Exception:
                pass
        self._start_hotkeys()

    def _dispatch_hotkey(self, action: str) -> None:
        try:
            if action == "start":
                if self._active is None:
                    self.start_recording()
            elif action == "mark":
                self.mark()
            elif action == "pause":
                self.toggle_pause()
            elif action == "stop":
                if self._active is not None:
                    self.stop_recording()
            elif action in ("auto_screenshot_off", "auto_screenshot_on"):
                if self._active is None:
                    return
                try:
                    self.set_auto_screenshot(action == "auto_screenshot_on")
                except ServiceError:
                    return
        except Exception as exc:
            self.bus.publish("error", {"message": f"快捷键 {action} 执行失败：{exc}"})

    # ---------- 录制状态机 ----------
    def start_recording(self, title: str | None = None, auto_screenshot: bool = True) -> dict[str, Any]:
        with self._lock:
            if self._closed:
                raise ServiceError("服务正在关闭，无法开始录制。")
            if self._active is not None:
                raise ServiceError("已有录制会话正在进行，请先停止当前会话。")
            capture = self.config_manager.resolved["capture"]
            t0 = epoch_ms_now()
            clock = self._clock_factory(t0)
            meta = self.store.create_session(t0, title)
            sid = meta["id"]
            directory = self.store.session_dir(sid)
            running = threading.Event()
            running.set()
            stop = threading.Event()
            active = _ActiveSession(
                sid=sid,
                meta=meta,
                clock=clock,
                running=running,
                stop=stop,
                directory=directory,
                auto_screenshot=bool(auto_screenshot),
            )
            self._active = active
            self._last_session_id = sid
            try:
                rate = int(capture["audio_rate"])
                specs = [
                    ("sys", "sys.wav", 2, True, str(capture.get("speaker") or "")),
                    ("mic", "mic.wav", 1, False, str(capture.get("microphone") or "")),
                ]
                for track, filename, channels, loopback, device_name in specs:
                    worker = self._audio_factory(
                        track=track,
                        path=directory / "audio" / filename,
                        rate=rate,
                        channels=channels,
                        loopback=loopback,
                        device_name=device_name,
                        clock=clock,
                        running_event=running,
                        stop_event=stop,
                        on_first_frame=lambda offset, t=track: self._on_track_first(active, t, offset),
                        on_error=lambda message, t=track: self._on_track_error(active, t, message),
                    )
                    active.audio_workers.append(worker)
                keyframe_config = KeyframeConfig(
                    scene_threshold=float(capture["scene_threshold"]),
                    phash_threshold=int(capture["phash_threshold"]),
                    max_gap_s=int(capture["max_gap_s"]),
                    settle_ms=int(capture["settle_ms"]),
                    probe_width=int(capture["probe_width"]),
                    probe_interval_ms=int(capture["probe_interval_ms"]),
                    frame_format=str(capture["frame_format"]),
                    jpeg_quality=int(capture["jpeg_quality"]),
                )
                active.screen_worker = self._screen_factory(
                    clock=clock,
                    running_event=running,
                    stop_event=stop,
                    config=keyframe_config,
                    auto_screenshot=bool(auto_screenshot),
                    saver=lambda image, ts, source, reasons, probe, diff, phash: self._save_frame(
                        active, image, ts, source, reasons, probe, diff, phash
                    ),
                    capture=grab_screen,
                    on_error=lambda message: self._on_track_error(active, "screen", message),
                )
            except Exception:
                running.clear()
                stop.set()
                self._active = None
                raise
            for worker in active.audio_workers:
                worker.start()
            active.screen_worker.start()
            self._publish_state()
            self.bus.publish("session.started", meta)
            return dict(meta)

    def set_auto_screenshot(self, enabled: bool) -> bool:
        """切换当前活跃录制的自动截图开关；无活跃录制时抛出 ServiceError。"""
        enabled = bool(enabled)
        # 专用锁串行化「读取/更新会话状态 → 应用 worker → 发布 state」；
        # 调用 worker 前必须释放 self._lock，避免与 worker 持 _capture_lock 调 saver 争锁死锁。
        with self._auto_lock:
            with self._lock:
                active = self._active
                if active is None or active.status not in {"recording", "paused"}:
                    raise ServiceError("当前没有正在进行的录制，无法切换自动截图。")
                previous = active.auto_screenshot
                changed = previous != enabled
                active.auto_screenshot = enabled
                worker = active.screen_worker
            setter = getattr(worker, "set_auto_screenshot", None)
            if callable(setter):
                try:
                    setter(enabled)
                except Exception as exc:
                    with self._lock:
                        actual = getattr(worker, "auto_screenshot", None)
                        active.auto_screenshot = actual if isinstance(actual, bool) else previous
                    raise ServiceError(f"切换自动截图失败：{exc}") from exc
            with self._lock:
                if self._active is active and active.status in {"recording", "paused"}:
                    if changed:
                        self._publish_state()
                    return enabled
                # 会话在切换过程中停止或被新会话替换：不发布旧会话 state，并回滚旧会话标记。
                if active.auto_screenshot == enabled:
                    active.auto_screenshot = previous
                raise ServiceError("当前没有正在进行的录制，无法切换自动截图。")

    def _on_track_first(self, active: _ActiveSession, track: str, offset_ms: int) -> None:
        with self._lock:
            if self._active is not active:
                return
            audio_meta = active.meta.setdefault("audio", {})
            if track in audio_meta:
                audio_meta[track]["offset_ms"] = int(offset_ms)
            self.store.write_meta(active.sid, active.meta)
            self.bus.publish("track", {"track": track, "offset_ms": int(offset_ms), "error": None})
            self.bus.publish("state", self._state_payload_locked())

    def _on_track_error(self, active: _ActiveSession, track: str, message: str) -> None:
        with self._lock:
            if self._active is not active:
                return
            active.meta["error"] = message
            errors = active.meta.setdefault("track_errors", {})
            errors[track] = message
            self.store.write_meta(active.sid, active.meta)
            self.bus.publish("track", {"track": track, "offset_ms": None, "error": message})
            self.bus.publish("error", {"message": message, "session_id": active.sid})
            self.bus.publish("state", self._state_payload_locked())

    def _save_frame(
        self,
        active: _ActiveSession,
        image: Any,
        ts: int,
        source: str,
        reasons: list[str],
        probe: Any,
        diff: float,
        frame_hash: int,
    ) -> dict[str, Any]:
        with self._lock:
            if self._active is not active:
                raise ServiceError("录制会话已结束，无法保存帧。")
            capture = self.config_manager.resolved["capture"]
            fmt = str(capture["frame_format"])
            ext = ".png" if fmt == "png" else ".jpg"
            index = int(active.meta.get("frames_count") or 0) + 1
            ts_int = int(ts)
            total_s = max(0, ts_int // 1000)
            hours, remainder = divmod(total_s, 3600)
            minutes, seconds = divmod(remainder, 60)
            stamp = f"{hours % 24:02d}{minutes:02d}{seconds:02d}"
            filename = f"{index:04d}_{stamp}{ext}"
            path = active.directory / "frames" / filename
            save_image_atomic(image, path, fmt=fmt, quality=int(capture["jpeg_quality"]))
            record = {
                "id": f"{index:04d}",
                "ts": ts_int,
                "file": f"frames/{filename}",
                "source": source,
                "reasons": list(reasons),
                "phash": f"{int(frame_hash):016x}",
                "diff": round(float(diff), 5),
                "width": int(getattr(image, "width", 0)),
                "height": int(getattr(image, "height", 0)),
            }
            self.store.append_jsonl(active.sid, "frames.jsonl", record)
            active.meta["frames_count"] = index
            active.meta["duration_ms"] = max(int(active.meta.get("duration_ms") or 0), ts_int)
            self.store.write_meta(active.sid, active.meta)
            self.bus.publish("frame", record)
            if source == "manual":
                mark_index = int(active.meta.get("marks_count") or 0) + 1
                mark = {
                    "id": f"mark-{mark_index:04d}",
                    "ts": ts_int,
                    "frame_id": record["id"],
                    "file": record["file"],
                    "label": "手动标记",
                }
                self.store.append_jsonl(active.sid, "marks.jsonl", mark)
                active.meta["marks_count"] = mark_index
                self.store.write_meta(active.sid, active.meta)
                self.bus.publish("mark", mark)
            self.bus.publish("state", self._state_payload_locked())
            return record

    def pause_recording(self) -> dict[str, Any]:
        with self._lock:
            active = self._active
            if active is None:
                raise ServiceError("当前没有正在进行的录制。")
            if active.status != "recording":
                raise ServiceError("只有正在录制的会话可以暂停。")
            active.clock.pause()
            active.running.clear()
            active.status = "paused"
            active.meta["status"] = "paused"
            active.meta["duration_ms"] = max(int(active.meta.get("duration_ms") or 0), int(active.clock.now_ms()))
            self.store.write_meta(active.sid, active.meta)
            self._publish_state()
            self.bus.publish("session.paused", {"session_id": active.sid})
            return dict(active.meta)

    def resume_recording(self) -> dict[str, Any]:
        with self._lock:
            active = self._active
            if active is None:
                raise ServiceError("当前没有可恢复的录制。")
            if active.status != "paused":
                raise ServiceError("只有已暂停的会话可以恢复。")
            active.clock.resume()
            active.running.set()
            active.status = "recording"
            active.meta["status"] = "recording"
            self.store.write_meta(active.sid, active.meta)
            self._publish_state()
            self.bus.publish("session.resumed", {"session_id": active.sid})
            return dict(active.meta)

    def toggle_pause(self) -> dict[str, Any]:
        active = self._active
        if active is None:
            raise ServiceError("当前没有正在进行的录制。")
        if active.status == "recording":
            return self.pause_recording()
        if active.status == "paused":
            return self.resume_recording()
        raise ServiceError("当前状态不支持暂停或恢复。")

    def mark(self) -> dict[str, Any]:
        active = self._active
        if active is None:
            raise ServiceError("当前没有正在进行的录制，无法手动截图。")
        if active.status != "recording":
            raise ServiceError("录制已暂停，恢复后才能手动截图。")
        return active.screen_worker.manual_capture()

    def stop_recording(self) -> dict[str, Any]:
        with self._lock:
            active = self._active
            if active is None:
                raise ServiceError("当前没有正在进行的录制。")
            if active.status not in {"recording", "paused"}:
                raise ServiceError("当前状态不能停止录制。")
            active.status = "stopping"
            active.clock.pause()
            active.running.clear()
            active.stop.set()
            duration_ms = int(active.clock.now_ms())
        for worker in active.audio_workers:
            try:
                worker.join(timeout=5.0)
            except Exception:
                pass
        try:
            active.screen_worker.join(timeout=5.0)
        except Exception:
            pass
        with self._lock:
            for worker in active.audio_workers:
                if getattr(worker, "is_alive", lambda: False)():
                    active.meta["error"] = active.meta.get("error") or "音频采集线程未能在超时内停止，已保留已写入数据。"
            active.meta["duration_ms"] = max(int(active.meta.get("duration_ms") or 0), duration_ms)
            active.meta["status"] = "stopped"
            active.meta["ended_at"] = iso_now()
            self.store.write_meta(active.sid, active.meta)
            self._active = None
            self._last_session_id = active.sid
            self._publish_state()
            self.bus.publish("session.stopped", dict(active.meta))
            stopped_meta = dict(active.meta)
        if self.config_manager.resolved.get("processing", {}).get("auto_start"):
            try:
                self.start_processing(active.sid)
            except Exception as exc:
                self.bus.publish("error", {"message": f"自动开始会后处理失败：{exc}"})
        return stopped_meta

    # ---------- 会话删除 ----------
    def delete_session(self, session_id: str) -> None:
        with self._lock:
            if self._active is not None and self._active.sid == session_id:
                raise ServiceError("录制或暂停中的会话不能删除，请先停止。")
            if self._processing_id == session_id:
                raise ServiceError("会后处理中的会话不能删除。")
            meta = self.store.read_meta(session_id)
            status = str(meta.get("status") or "")
            if status in self.store.ACTIVE_STATUSES:
                if status == "processing":
                    raise ServiceError("会后处理中的会话不能删除。")
                raise ServiceError("录制或暂停中的会话不能删除，请先停止。")
            self.store.delete_session(session_id)
            if self._last_session_id == session_id:
                self._last_session_id = None
            self._publish_state()

    # ---------- 归档与回收站 ----------
    def archive_session(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            if self._active is not None and self._active.sid == session_id:
                raise ServiceError("录制或暂停中的会话不能归档，请先停止并保存。")
            if self._processing_id == session_id:
                raise ServiceError("会后处理中的会话不能归档，请等待处理完成。")
            try:
                meta = self.store.read_meta(session_id)
                reason = self.store.archive_block_reason(session_id, meta)
            except SessionNotFound:
                raise
            except SessionError as exc:
                raise ServiceError(str(exc)) from exc
            if reason:
                raise ServiceError(reason)
            try:
                updated = self.store.archive_session(session_id)
            except SessionNotFound:
                raise
            except SessionError as exc:
                raise ServiceError(str(exc)) from exc
            self._publish_state()
            return updated

    def list_trash(self) -> list[dict[str, Any]]:
        return self.store.list_trash()

    def clear_trash(self) -> int:
        with self._lock:
            return self.store.clear_trash()

    def restore_from_trash(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            # 先做会话 ID 校验：非法/越界 ID 按现有 SessionError 行为拒绝。
            self.store.trash_session_dir(session_id)
            if self._active is not None and self._active.sid == session_id:
                raise ServiceError("当前活跃会话不能从回收站还原覆盖，请先停止录制。")
            if self._processing_id == session_id:
                raise ServiceError("会后处理中的会话不能从回收站还原覆盖，请等待处理完成。")
            try:
                meta = self.store.restore_from_trash(session_id)
            except SessionNotFound:
                raise
            except SessionError as exc:
                raise ServiceError(str(exc)) from exc
            self._publish_state()
            return meta

    # ---------- 会后处理 ----------
    def start_processing(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            if self._active is not None and self._active.sid == session_id:
                raise ServiceError("正在录制或暂停的会话不能开始会后处理，请先停止。")
            if self._processing_id is not None:
                raise ServiceError("已有会后处理任务在运行，请等待完成后再试。")
            meta = self.store.read_meta(session_id)
            if meta.get("archived"):
                raise ServiceError("已归档的会话仅保留智能纪要，不能重新进行 AI 处理。")
            if meta.get("status") in {"recording", "paused", "processing"}:
                raise ServiceError("当前会话状态不允许开始处理。")
            meta["status"] = "processing"
            meta["error"] = None
            self.store.write_meta(session_id, meta)
            self._processing_id = session_id
            self._last_session_id = session_id
            thread = threading.Thread(target=self._run_pipeline, args=(session_id,), name=f"mrec-pipeline-{session_id}", daemon=True)
            self._processing_thread = thread
            self._publish_state()
            self.bus.publish("pipeline", {"session_id": session_id, "status": "processing", "stage": "queued", "progress": 0, "message": "已进入会后处理队列"})
            thread.start()
            return {"status": "processing", "session_id": session_id}

    def start_import(
        self,
        path: str,
        *,
        title: str | None = None,
        frame_interval_s: int = 60,
        max_frames: int = 30,
    ) -> dict[str, Any]:
        """导入已有视频：建会话、抽帧抽音轨，完成后自动进入会后 AI 管线。"""

        with self._lock:
            if self._active is not None:
                raise ServiceError("正在录制或暂停时不能导入视频，请先停止录制。")
            if self._processing_id is not None:
                raise ServiceError("已有会后处理任务在运行，请等待完成后再试。")
            source = Path(path).expanduser()
            if not source.is_file():
                raise ServiceError(f"找不到视频文件：{source}")
            meta = self.store.create_session(epoch_ms_now(), title)
            session_id = str(meta["id"])
            meta["status"] = "processing"
            meta["source"] = "import"
            meta["source_name"] = source.name
            meta["source_path"] = str(source)
            self.store.write_meta(session_id, meta)
            self._processing_id = session_id
            self._last_session_id = session_id
            thread = threading.Thread(
                target=self._run_import,
                args=(session_id, source, title, int(frame_interval_s), int(max_frames)),
                name=f"mrec-import-{session_id}",
                daemon=True,
            )
            self._processing_thread = thread
            self._publish_state()
            self.bus.publish(
                "pipeline",
                {
                    "session_id": session_id,
                    "status": "processing",
                    "stage": "import",
                    "progress": 0,
                    "message": f"正在导入视频：{source.name}",
                },
            )
            thread.start()
            return {"status": "processing", "session_id": session_id}

    def _run_import(
        self,
        session_id: str,
        source: Path,
        title: str | None,
        frame_interval_s: int,
        max_frames: int,
    ) -> None:
        pipeline_started = False
        try:
            from .import_video import ImportOptions, import_video

            def on_progress(stage: str, progress: int, message: str) -> None:
                self.bus.publish(
                    "pipeline",
                    {
                        "session_id": session_id,
                        "status": "processing",
                        "stage": stage,
                        "progress": int(progress),
                        "message": message,
                    },
                )

            import_video(
                source,
                self.store,
                session_id=session_id,
                title=title,
                options=ImportOptions(frame_interval_s=frame_interval_s, max_frames=max_frames),
                on_progress=on_progress,
            )
            with self._lock:
                meta = self.store.read_meta(session_id)
                meta["status"] = "processing"
                meta["error"] = None
                self.store.write_meta(session_id, meta)
            pipeline_started = True
            self._run_pipeline(session_id)
        except Exception as exc:
            message = str(exc) or exc.__class__.__name__
            with self._lock:
                try:
                    meta = self.store.read_meta(session_id)
                    meta["status"] = "failed"
                    meta["error"] = f"导入失败：{message}"
                    self.store.write_meta(session_id, meta)
                except Exception:
                    pass
                self.bus.publish(
                    "pipeline",
                    {
                        "session_id": session_id,
                        "status": "failed",
                        "stage": "import",
                        "progress": 0,
                        "message": f"导入失败：{message}",
                    },
                )
                self.bus.publish("error", {"session_id": session_id, "message": f"导入失败：{message}"})
        finally:
            if not pipeline_started:
                with self._lock:
                    if self._processing_id == session_id:
                        self._processing_id = None
                    self._processing_thread = None
                    if self._active is None and self._last_session_id == session_id:
                        self.bus.publish("state", self._state_payload_locked())

    def _run_pipeline(self, session_id: str) -> None:
        try:
            if self._pipeline_factory is not None:
                pipeline = self._pipeline_factory(self.store, self.config_manager, bus=self.bus)
            else:
                from ..ai.pipeline import Pipeline

                pipeline = Pipeline(self.store, self.config_manager, bus=self.bus)
            result = pipeline.run(session_id)
            with self._lock:
                meta = self.store.read_meta(session_id)
                meta["status"] = "done"
                meta["error"] = None
                self.store.write_meta(session_id, meta)
                self.bus.publish("pipeline", {"session_id": session_id, "status": "done", "stage": "done", "progress": 100, "message": "处理完成", "files": (result or {}).get("files", {})})
                if self._active is None and self._last_session_id == session_id:
                    self.bus.publish("state", self._state_payload_locked())
        except Exception as exc:
            message = str(exc) or exc.__class__.__name__
            with self._lock:
                try:
                    meta = self.store.read_meta(session_id)
                    meta["status"] = "failed"
                    meta["error"] = message
                    self.store.write_meta(session_id, meta)
                    state = self.store.pipeline_state(session_id)
                    state["status"] = "failed"
                    state["error"] = message
                    state["finished_at"] = iso_now()
                    self.store.write_pipeline_state(session_id, state)
                except Exception:
                    pass
                self.bus.publish("pipeline", {"session_id": session_id, "status": "failed", "stage": "failed", "progress": 0, "message": message})
                self.bus.publish("error", {"session_id": session_id, "message": f"会后处理失败：{message}"})
                if self._active is None and self._last_session_id == session_id:
                    self.bus.publish("state", self._state_payload_locked())
        finally:
            with self._lock:
                if self._processing_id == session_id:
                    self._processing_id = None
                self._processing_thread = None

    def wait_for_processing(self, timeout: float | None = None) -> None:
        thread = self._processing_thread
        if thread is not None:
            thread.join(timeout=timeout)

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            hotkey = self._hotkey_worker
            self._hotkey_worker = None
            active = self._active
        if hotkey is not None:
            try:
                hotkey.stop()
            except Exception:
                pass
        if active is not None:
            try:
                self.stop_recording()
            except Exception:
                pass
