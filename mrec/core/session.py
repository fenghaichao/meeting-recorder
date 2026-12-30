"""会话目录存储：目录即索引、JSONL 追加、JSON 原子替换与崩溃修复。"""

from __future__ import annotations

import json
import os
import re
import shutil
import struct
import threading
from pathlib import Path
from typing import Any

from .clock import iso_from_epoch_ms, iso_now


class SessionError(RuntimeError):
    """会话存储基础错误。"""


class SessionNotFound(SessionError):
    pass


class SessionStore:
    ACTIVE_STATUSES = {"recording", "paused", "processing"}
    SUMMARY_KEEP_FILES = frozenset({"meta.json", "summary.json", "summary.md"})
    SUMMARY_LIST_KEYS = ("topics", "decisions", "todos", "risks", "open_questions", "keyframes")
    _ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()
        self.sessions_dir = self.root / "sessions"
        self.trash_dir = self.root / "trash"
        self.logs_dir = self.root / "logs"
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.trash_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    # ---------- 路径与原子写入 ----------
    def _check_session_id(self, session_id: str) -> str:
        if not isinstance(session_id, str) or not self._ID_RE.match(session_id) or ".." in session_id:
            raise SessionError(f"非法会话 ID：{session_id!r}")
        return session_id

    def session_dir(self, session_id: str) -> Path:
        self._check_session_id(session_id)
        candidate = (self.sessions_dir / session_id).resolve()
        if candidate.parent != self.sessions_dir:
            raise SessionError(f"会话路径越界：{session_id!r}")
        return candidate

    def trash_session_dir(self, session_id: str) -> Path:
        self._check_session_id(session_id)
        candidate = (self.trash_dir / session_id).resolve()
        if candidate.parent != self.trash_dir:
            raise SessionError(f"回收站路径越界：{session_id!r}")
        return candidate

    def _atomic_write_bytes(self, path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            with open(tmp, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def write_json(self, path: Path, data: Any) -> None:
        self._atomic_write_bytes(path, json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))

    def read_json(self, path: Path, default: Any = None) -> Any:
        if not path.exists():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return default

    def atomic_write_bytes(self, path: Path, data: bytes) -> None:
        self._atomic_write_bytes(path, data)

    # ---------- 会话生命周期 ----------
    def create_session(self, t0_epoch_ms: int, title: str | None = None) -> dict[str, Any]:
        base_id = iso_from_epoch_ms(t0_epoch_ms)[:19].replace("-", "").replace(":", "").replace("T", "-")
        with self._lock:
            session_id = base_id
            suffix = 1
            while (self.sessions_dir / session_id).exists():
                session_id = f"{base_id}-{suffix:02d}"
                suffix += 1
            directory = self.session_dir(session_id)
            directory.mkdir(parents=True, exist_ok=False)
            for name in ("audio", "frames", "cache"):
                (directory / name).mkdir(parents=True, exist_ok=True)
            default_title = title.strip() if isinstance(title, str) and title.strip() else f"会议 {iso_from_epoch_ms(t0_epoch_ms)[:16].replace('T', ' ')}"
            meta: dict[str, Any] = {
                "id": session_id,
                "title": default_title,
                "status": "recording",
                "created_at": iso_from_epoch_ms(t0_epoch_ms),
                "updated_at": iso_now(),
                "ended_at": None,
                "t0_epoch_ms": int(t0_epoch_ms),
                "duration_ms": 0,
                "frames_count": 0,
                "marks_count": 0,
                "audio": {
                    "sys": {"file": "audio/sys.wav", "format": "wav", "rate": 48000, "channels": 2, "offset_ms": None},
                    "mic": {"file": "audio/mic.wav", "format": "wav", "rate": 48000, "channels": 1, "offset_ms": None},
                },
                "error": None,
            }
            self.write_json(directory / "meta.json", meta)
            return meta

    def write_meta(self, session_id: str, meta: dict[str, Any]) -> dict[str, Any]:
        meta = dict(meta)
        meta["updated_at"] = iso_now()
        self.write_json(self.session_dir(session_id) / "meta.json", meta)
        return meta

    def read_meta(self, session_id: str) -> dict[str, Any]:
        path = self.session_dir(session_id) / "meta.json"
        if not path.exists():
            raise SessionNotFound(f"会话不存在：{session_id}")
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SessionError(f"会话元数据损坏：{session_id}") from exc
        if not isinstance(meta, dict):
            raise SessionError(f"会话元数据格式错误：{session_id}")
        return meta

    # ---------- JSONL 事实记录 ----------
    def append_jsonl(self, session_id: str, name: str, record: dict[str, Any]) -> None:
        if name not in {"frames.jsonl", "marks.jsonl"}:
            raise SessionError(f"不支持的 JSONL 文件：{name}")
        path = self.session_dir(session_id) / name
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with self._lock:
            with open(path, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())

    def read_jsonl(self, session_id: str, name: str) -> list[dict[str, Any]]:
        path = self.session_dir(session_id) / name
        if not path.exists():
            return []
        records: list[dict[str, Any]] = []
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                # 进程被强杀时最后一行可能不完整；保留其余可解析事实。
                continue
            if isinstance(item, dict):
                records.append(item)
        return records

    def count_jsonl(self, session_id: str, name: str) -> int:
        return len(self.read_jsonl(session_id, name))

    # ---------- 元数据重建与孤儿恢复 ----------
    def rebuild_meta(self, session_id: str) -> dict[str, Any]:
        directory = self.session_dir(session_id)
        existing = self.read_json(directory / "meta.json")
        frames = self.read_jsonl(session_id, "frames.jsonl")
        marks = self.read_jsonl(session_id, "marks.jsonl")
        if isinstance(existing, dict):
            meta = dict(existing)
        else:
            stat = directory.stat()
            t0 = int(stat.st_mtime * 1000)
            meta = {
                "id": session_id,
                "title": f"会议 {iso_from_epoch_ms(t0)[:16].replace('T', ' ')}",
                "status": "interrupted",
                "created_at": iso_from_epoch_ms(t0),
                "t0_epoch_ms": t0,
                "ended_at": None,
                "duration_ms": 0,
                "audio": {},
                "error": None,
            }
        meta["id"] = session_id
        meta["frames_count"] = len(frames)
        meta["marks_count"] = len(marks)
        max_ts = max(
            [int(f.get("ts", 0)) for f in frames]
            + [int(m.get("ts", 0)) for m in marks]
            + [int(meta.get("duration_ms") or 0)]
        )
        if not meta.get("duration_ms"):
            meta["duration_ms"] = max_ts
        if not meta.get("ended_at") and meta.get("status") not in self.ACTIVE_STATUSES and meta.get("status") != "done":
            meta["ended_at"] = iso_now()
        return self.write_meta(session_id, meta)

    def list_sessions(self) -> list[dict[str, Any]]:
        sessions: list[dict[str, Any]] = []
        for directory in self.sessions_dir.iterdir():
            if not directory.is_dir():
                continue
            meta = self.read_json(directory / "meta.json")
            if isinstance(meta, dict):
                sessions.append(meta)
        sessions.sort(key=lambda item: (int(item.get("t0_epoch_ms") or 0), str(item.get("id"))), reverse=True)
        return sessions

    def pipeline_state(self, session_id: str) -> dict[str, Any]:
        state = self.read_json(self.session_dir(session_id) / "pipeline.json", {})
        return state if isinstance(state, dict) else {}

    def write_pipeline_state(self, session_id: str, state: dict[str, Any]) -> None:
        state = dict(state)
        state["updated_at"] = iso_now()
        self.write_json(self.session_dir(session_id) / "pipeline.json", state)

    def recover_orphans(self, active_ids: set[str] | None = None) -> list[str]:
        active = active_ids or set()
        recovered: list[str] = []
        for meta in self.list_sessions():
            sid = str(meta.get("id") or "")
            if not sid or sid in active:
                continue
            if meta.get("status") in self.ACTIVE_STATUSES:
                previous = meta.get("status")
                meta["status"] = "interrupted"
                meta["error"] = f"上次运行中断（原状态：{previous}），已保留原始素材"
                self.write_meta(sid, meta)
                for wav in (self.session_dir(sid) / "audio").glob("*.wav"):
                    self.repair_wav(wav)
                recovered.append(sid)
        return recovered

    def repair_wav(self, path: str | Path) -> bool:
        """修正被强杀后未写回的 RIFF/data 长度字段。"""
        wav_path = Path(path)
        if not wav_path.exists():
            return False
        try:
            data = bytearray(wav_path.read_bytes())
        except OSError:
            return False
        if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
            return False
        pos = 12
        changed = False
        while pos + 8 <= len(data):
            chunk_id = bytes(data[pos : pos + 4])
            chunk_size = struct.unpack_from("<I", data, pos + 4)[0]
            if chunk_id == b"data":
                data_start = pos + 8
                data_len = len(data) - data_start
                if data_len % 2:
                    data.append(0)
                    data_len += 1
                if struct.unpack_from("<I", data, pos + 4)[0] != data_len:
                    struct.pack_into("<I", data, pos + 4, data_len)
                    changed = True
                riff_size = len(data) - 8
                if struct.unpack_from("<I", data, 4)[0] != riff_size:
                    struct.pack_into("<I", data, 4, riff_size)
                    changed = True
                break
            pos += 8 + chunk_size + (chunk_size & 1)
        if changed:
            self._atomic_write_bytes(wav_path, bytes(data))
        return changed

    def delete_session(self, session_id: str) -> None:
        """删除会话：整个会话目录移入回收站并合并到唯一回收站条目，失败完整回滚。"""

        directory = self.session_dir(session_id)
        with self._lock:
            if not directory.is_dir():
                raise SessionNotFound(f"会话不存在：{session_id}")
            meta = self.read_meta(session_id)
            target_root = self.trash_session_dir(session_id)
            if target_root.exists() and not target_root.is_dir():
                raise SessionError(f"回收站条目路径异常：{session_id}")
            target_existed = target_root.is_dir()
            manifest_path = target_root / "manifest.json"
            old_manifest_exists = manifest_path.is_file()
            old_manifest_bytes: bytes | None = None
            if old_manifest_exists:
                try:
                    old_manifest_bytes = manifest_path.read_bytes()
                except OSError:
                    old_manifest_bytes = None
            existing_manifest = self.read_json(manifest_path, {}) if target_existed else {}
            if not isinstance(existing_manifest, dict):
                existing_manifest = {}

            dirs, files = self._tree_entries(directory)
            for relative in dirs:
                destination = target_root / relative
                if destination.exists() and not destination.is_dir():
                    raise SessionError(f"回收站中已存在同名路径，无法移入：{relative}")
            for relative in files:
                if (target_root / relative).exists():
                    raise SessionError(f"回收站中已存在同名文件，无法移入：{relative}")

            deleted_at = iso_now()
            title = (
                str(meta.get("title") or "").strip()
                or str(existing_manifest.get("title") or "").strip()
                or session_id
            )
            archived_at = existing_manifest.get("archived_at")
            if not isinstance(archived_at, str) or not archived_at.strip():
                archived_at = meta.get("archived_at")
            if not isinstance(archived_at, str) or not archived_at.strip():
                archived_at = None

            moved: list[tuple[Path, Path]] = []
            created_dirs: list[str] = []
            created_target = False
            try:
                if not target_existed:
                    self.trash_dir.mkdir(parents=True, exist_ok=True)
                    target_root.mkdir(parents=True, exist_ok=False)
                    created_target = True
                for relative in dirs:
                    destination = target_root / relative
                    if not destination.exists():
                        destination.mkdir(parents=True, exist_ok=True)
                        created_dirs.append(relative)
                for relative in files:
                    source = directory / relative
                    destination = target_root / relative
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    moved.append((source, destination))
                    self._move_entry(source, destination)
                for relative in reversed(dirs):
                    path = directory / relative
                    if path.is_dir():
                        try:
                            path.rmdir()
                        except OSError:
                            pass
                try:
                    directory.rmdir()
                except OSError as exc:
                    raise SessionError(f"会话目录未能清空：{session_id}") from exc
                trash_files = self._trash_files(target_root)
                manifest = {
                    "session_id": session_id,
                    "title": title,
                    "archived_at": archived_at,
                    "deleted_at": deleted_at,
                    "session_deleted": True,
                    "archived": bool(meta.get("archived")),
                    "file_count": len(trash_files),
                    "size_bytes": sum(int(item["size"]) for item in trash_files),
                    "files": trash_files,
                }
                self.write_json(manifest_path, manifest)
            except Exception as exc:
                rollback_errors: list[str] = []
                for source, destination in reversed(moved):
                    try:
                        source.parent.mkdir(parents=True, exist_ok=True)
                        if destination.exists():
                            os.replace(destination, source)
                    except Exception as rollback_exc:
                        rollback_errors.append(f"{source.name}: {rollback_exc}")
                try:
                    directory.mkdir(parents=True, exist_ok=True)
                    for relative in dirs:
                        (directory / relative).mkdir(parents=True, exist_ok=True)
                except Exception as rollback_exc:
                    rollback_errors.append(f"会话目录恢复: {rollback_exc}")
                try:
                    if old_manifest_exists and old_manifest_bytes is not None:
                        self.atomic_write_bytes(manifest_path, old_manifest_bytes)
                    elif not old_manifest_exists and manifest_path.exists():
                        manifest_path.unlink()
                except Exception as rollback_exc:
                    rollback_errors.append(f"回收站清单恢复: {rollback_exc}")
                try:
                    if created_target:
                        if target_root.exists():
                            shutil.rmtree(target_root)
                    else:
                        for relative in reversed(created_dirs):
                            try:
                                (target_root / relative).rmdir()
                            except OSError:
                                pass
                except Exception as rollback_exc:
                    rollback_errors.append(f"回收站清理: {rollback_exc}")
                if rollback_errors:
                    raise SessionError(f"删除会话失败且回滚不完整：{exc}；{'；'.join(rollback_errors)}") from exc
                raise SessionError(f"删除会话失败，已恢复原状：{exc}") from exc

    # ---------- 归档与回收站 ----------
    @classmethod
    def _summary_value_has_content(cls, value: Any) -> bool:
        if isinstance(value, str):
            return bool(value.strip())
        if isinstance(value, (list, tuple)):
            return any(cls._summary_value_has_content(item) for item in value)
        if isinstance(value, dict):
            return any(cls._summary_value_has_content(item) for item in value.values())
        return bool(value)

    @classmethod
    def _summary_data_has_content(cls, data: dict[str, Any]) -> bool:
        if cls._summary_value_has_content(data.get("conclusion")):
            return True
        return any(cls._summary_value_has_content(data.get(key)) for key in cls.SUMMARY_LIST_KEYS)

    def has_valid_summary(self, session_id: str) -> bool:
        """是否存在可归档的智能纪要：summary.json 有有效内容，或 summary.md 非空。"""

        try:
            directory = self.session_dir(session_id)
        except SessionError:
            return False
        if not directory.is_dir():
            return False
        summary_json = directory / "summary.json"
        if summary_json.is_file():
            try:
                data = json.loads(summary_json.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = None
            if isinstance(data, dict) and self._summary_data_has_content(data):
                return True
        summary_md = directory / "summary.md"
        if summary_md.is_file():
            try:
                return bool(summary_md.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                return False
        return False

    def archive_block_reason(self, session_id: str, meta: dict[str, Any] | None = None) -> str | None:
        if meta is None:
            meta = self.read_meta(session_id)
        if meta.get("archived"):
            return "这场会话已经归档，不能重复归档。"
        status = str(meta.get("status") or "")
        if status in self.ACTIVE_STATUSES:
            return "录制、暂停或处理中的会话不能归档，请等待结束后再试。"
        if not self.has_valid_summary(session_id):
            return "尚未生成智能纪要，不能归档；请先完成 AI 处理。"
        return None

    @staticmethod
    def _trash_files(directory: Path) -> list[dict[str, Any]]:
        files: list[dict[str, Any]] = []
        manifest_path = directory / "manifest.json"
        for path in sorted(directory.rglob("*"), key=lambda item: item.relative_to(directory).as_posix()):
            if not path.is_file() or path == manifest_path:
                continue
            try:
                size = path.stat().st_size
            except OSError:
                continue
            files.append({"path": path.relative_to(directory).as_posix(), "size": int(size)})
        return files

    @staticmethod
    def _tree_entries(directory: Path, *, exclude_manifest: bool = False) -> tuple[list[str], list[str]]:
        dirs: list[str] = []
        files: list[str] = []
        for path in directory.rglob("*"):
            if not path.is_dir() and not path.is_file():
                continue
            relative = path.relative_to(directory).as_posix()
            if exclude_manifest and relative == "manifest.json":
                continue
            if path.is_dir():
                dirs.append(relative)
            else:
                files.append(relative)
        dirs.sort(key=lambda item: (item.count("/"), item))
        files.sort()
        return dirs, files

    @staticmethod
    def _remove_trash_entry(directory: Path) -> None:
        manifest_path = directory / "manifest.json"
        if manifest_path.exists():
            manifest_path.unlink()
        if directory.exists():
            shutil.rmtree(directory)

    @staticmethod
    def _restore_conflicts(target: Path, dirs: list[str], files: list[str]) -> list[str]:
        conflicts: list[str] = []
        for relative in dirs:
            destination = target / relative
            if destination.exists() and not destination.is_dir():
                conflicts.append(relative)
        for relative in files:
            if (target / relative).exists():
                conflicts.append(relative)
        return conflicts

    @staticmethod
    def _move_entry(source: Path, destination: Path) -> None:
        shutil.move(str(source), str(destination))

    def archive_session(self, session_id: str) -> dict[str, Any]:
        """归档会话：仅保留 meta 与智能纪要，其余全部移入回收站；失败完整回滚。"""

        directory = self.session_dir(session_id)
        with self._lock:
            meta = self.read_meta(session_id)
            reason = self.archive_block_reason(session_id, meta)
            if reason:
                raise SessionError(reason)
            target_root = self.trash_session_dir(session_id)
            if target_root.exists():
                raise SessionError(f"回收站中已存在会话 {session_id} 的归档记录，无法再次归档。")
            entries = sorted(
                [
                    path
                    for path in directory.iterdir()
                    if not (path.is_file() and path.name in self.SUMMARY_KEEP_FILES)
                ],
                key=lambda path: path.name,
            )
            archived_at = iso_now()
            title = str(meta.get("title") or "").strip() or session_id
            moved: list[tuple[Path, Path]] = []
            try:
                self.trash_dir.mkdir(parents=True, exist_ok=True)
                target_root.mkdir(parents=True, exist_ok=False)
                for source in entries:
                    relative = source.relative_to(directory)
                    destination = target_root / relative
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    moved.append((source, destination))
                    self._move_entry(source, destination)
                files = self._trash_files(target_root)
                manifest = {
                    "session_id": session_id,
                    "title": title,
                    "archived_at": archived_at,
                    "file_count": len(files),
                    "size_bytes": sum(item["size"] for item in files),
                    "files": files,
                }
                self.write_json(target_root / "manifest.json", manifest)
                updated_meta = dict(meta)
                updated_meta["archived"] = True
                updated_meta["archived_at"] = archived_at
                return self.write_meta(session_id, updated_meta)
            except Exception as exc:
                rollback_errors: list[str] = []
                for source, destination in reversed(moved):
                    try:
                        source.parent.mkdir(parents=True, exist_ok=True)
                        if destination.exists():
                            os.replace(destination, source)
                    except Exception as rollback_exc:
                        rollback_errors.append(f"{source.name}: {rollback_exc}")
                try:
                    if target_root.exists():
                        shutil.rmtree(target_root)
                except Exception as rollback_exc:
                    rollback_errors.append(f"回收站清理: {rollback_exc}")
                if rollback_errors:
                    raise SessionError(
                        f"归档失败且回滚不完整：{exc}；{'；'.join(rollback_errors)}"
                    ) from exc
                raise SessionError(f"归档失败，已恢复原状：{exc}") from exc

    def list_trash(self) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        with self._lock:
            if not self.trash_dir.is_dir():
                return entries
            for directory in self.trash_dir.iterdir():
                if not directory.is_dir():
                    continue
                sid = directory.name
                manifest = self.read_json(directory / "manifest.json", {})
                if not isinstance(manifest, dict):
                    manifest = {}
                files = self._trash_files(directory)
                file_count = len(files)
                size_bytes = sum(int(item["size"]) for item in files)
                archived_at = manifest.get("archived_at")
                if not isinstance(archived_at, str) or not archived_at.strip():
                    try:
                        archived_at = iso_from_epoch_ms(int(directory.stat().st_mtime * 1000))
                    except OSError:
                        archived_at = None
                deleted_at = manifest.get("deleted_at")
                if not isinstance(deleted_at, str) or not deleted_at.strip():
                    deleted_at = None
                session_deleted = manifest.get("session_deleted")
                if not isinstance(session_deleted, bool):
                    legacy_deleted = manifest.get("deleted")
                    session_deleted = legacy_deleted if isinstance(legacy_deleted, bool) else False
                archived = manifest.get("archived")
                if not isinstance(archived, bool):
                    archived = not session_deleted
                title = manifest.get("title")
                if not isinstance(title, str) or not title.strip():
                    title = sid
                entries.append(
                    {
                        "session_id": str(manifest.get("session_id") or sid),
                        "title": title,
                        "archived_at": archived_at,
                        "deleted_at": deleted_at,
                        "session_deleted": session_deleted,
                        "deleted": session_deleted,
                        "archived": archived,
                        "kind": "deleted" if session_deleted else "archived",
                        "file_count": int(file_count),
                        "size_bytes": int(size_bytes),
                        "files": files,
                    }
                )
        entries.sort(
            key=lambda item: (
                str(item.get("deleted_at") or item.get("archived_at") or ""),
                str(item.get("session_id") or ""),
            ),
            reverse=True,
        )
        return entries

    def restore_from_trash(self, session_id: str) -> dict[str, Any]:
        """从回收站还原：目标会话不存在则重建完整会话；目标仍存在则合并归档素材。"""

        with self._lock:
            trash_entry = self.trash_session_dir(session_id)
            if not trash_entry.is_dir():
                raise SessionNotFound(f"回收站中不存在会话条目：{session_id}")
            target = self.session_dir(session_id)
            manifest_path = trash_entry / "manifest.json"
            manifest_raw: bytes | None = None
            if manifest_path.is_file():
                try:
                    manifest_raw = manifest_path.read_bytes()
                except OSError:
                    manifest_raw = None
            manifest = self.read_json(manifest_path, {})
            if not isinstance(manifest, dict):
                manifest = {}
            dirs, files = self._tree_entries(trash_entry, exclude_manifest=True)
            if target.exists():
                return self._restore_into_existing(
                    session_id, target, trash_entry, dirs, files, manifest, manifest_path, manifest_raw
                )
            return self._restore_new_session(
                session_id, target, trash_entry, dirs, files, manifest, manifest_path, manifest_raw
            )

    def _restore_new_session(
        self,
        session_id: str,
        target: Path,
        trash_entry: Path,
        dirs: list[str],
        files: list[str],
        manifest: dict[str, Any],
        manifest_path: Path,
        manifest_raw: bytes | None,
    ) -> dict[str, Any]:
        if target.exists():
            raise SessionError(f"目标会话目录已存在：{session_id}")
        meta_path = trash_entry / "meta.json"
        if not meta_path.is_file():
            raise SessionError(f"回收站条目缺少会话元数据：{session_id}")
        try:
            meta_raw = meta_path.read_bytes()
            meta_data = json.loads(meta_raw.decode("utf-8"))
        except (OSError, ValueError) as exc:
            raise SessionError(f"回收站条目会话元数据损坏：{session_id}") from exc
        if not isinstance(meta_data, dict):
            raise SessionError(f"回收站条目会话元数据格式错误：{session_id}")

        has_materials = any(relative not in self.SUMMARY_KEEP_FILES for relative in files)
        updated_meta = dict(meta_data)
        if updated_meta.get("archived"):
            if has_materials:
                updated_meta.pop("archived", None)
                updated_meta.pop("archived_at", None)
            else:
                archived_at = updated_meta.get("archived_at")
                if not isinstance(archived_at, str) or not archived_at.strip():
                    fallback = manifest.get("archived_at")
                    if isinstance(fallback, str) and fallback.strip():
                        updated_meta["archived_at"] = fallback

        moved: list[tuple[Path, Path]] = []
        created_session = False
        try:
            self.sessions_dir.mkdir(parents=True, exist_ok=True)
            target.mkdir(parents=True, exist_ok=False)
            created_session = True
            for relative in dirs:
                (target / relative).mkdir(parents=True, exist_ok=True)
            for relative in files:
                source = trash_entry / relative
                destination = target / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                moved.append((source, destination))
                self._move_entry(source, destination)
            restored = self.write_meta(session_id, updated_meta)
            self._remove_trash_entry(trash_entry)
            return restored
        except Exception as exc:
            rollback_errors: list[str] = []
            for source, destination in reversed(moved):
                try:
                    source.parent.mkdir(parents=True, exist_ok=True)
                    if destination.exists():
                        os.replace(destination, source)
                except Exception as rollback_exc:
                    rollback_errors.append(f"{source.name}: {rollback_exc}")
            try:
                meta_path.parent.mkdir(parents=True, exist_ok=True)
                self.atomic_write_bytes(meta_path, meta_raw)
            except Exception as rollback_exc:
                rollback_errors.append(f"回收站元数据恢复: {rollback_exc}")
            try:
                if manifest_raw is not None and not manifest_path.exists():
                    self.atomic_write_bytes(manifest_path, manifest_raw)
            except Exception as rollback_exc:
                rollback_errors.append(f"回收站清单恢复: {rollback_exc}")
            if created_session:
                try:
                    if target.exists():
                        shutil.rmtree(target)
                except Exception as rollback_exc:
                    rollback_errors.append(f"会话目录清理: {rollback_exc}")
            if rollback_errors:
                raise SessionError(f"还原失败且回滚不完整：{exc}；{'；'.join(rollback_errors)}") from exc
            raise SessionError(f"从回收站还原失败，已恢复原状：{exc}") from exc

    def _restore_into_existing(
        self,
        session_id: str,
        target: Path,
        trash_entry: Path,
        dirs: list[str],
        files: list[str],
        manifest: dict[str, Any],
        manifest_path: Path,
        manifest_raw: bytes | None,
    ) -> dict[str, Any]:
        if not target.is_dir():
            raise SessionError(f"目标会话路径异常：{session_id}")
        meta = self.read_meta(session_id)
        if str(meta.get("status") or "") in self.ACTIVE_STATUSES:
            raise SessionError("录制、暂停或处理中的会话不能从回收站还原素材。")
        if not meta.get("archived"):
            raise SessionError("目标会话不是已归档状态，无法合并回收站素材。")
        conflicts = self._restore_conflicts(target, dirs, files)
        if conflicts:
            preview = "、".join(conflicts[:3])
            suffix = f" 等 {len(conflicts)} 项" if len(conflicts) > 3 else ""
            raise SessionError(f"还原冲突：目标会话中已存在同名文件（{preview}{suffix}）。")

        meta_path = target / "meta.json"
        meta_raw: bytes | None = None
        try:
            meta_raw = meta_path.read_bytes()
        except OSError:
            meta_raw = None

        moved: list[tuple[Path, Path]] = []
        created_dirs: list[str] = []
        try:
            for relative in dirs:
                destination = target / relative
                if not destination.exists():
                    destination.mkdir(parents=True, exist_ok=True)
                    created_dirs.append(relative)
            for relative in files:
                source = trash_entry / relative
                destination = target / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                moved.append((source, destination))
                self._move_entry(source, destination)
            updated_meta = dict(meta)
            updated_meta.pop("archived", None)
            updated_meta.pop("archived_at", None)
            restored = self.write_meta(session_id, updated_meta)
            self._remove_trash_entry(trash_entry)
            return restored
        except Exception as exc:
            rollback_errors: list[str] = []
            for source, destination in reversed(moved):
                try:
                    source.parent.mkdir(parents=True, exist_ok=True)
                    if destination.exists():
                        os.replace(destination, source)
                except Exception as rollback_exc:
                    rollback_errors.append(f"{source.name}: {rollback_exc}")
            try:
                if meta_raw is not None:
                    self.atomic_write_bytes(meta_path, meta_raw)
                else:
                    self.write_json(meta_path, meta)
            except Exception as rollback_exc:
                rollback_errors.append(f"会话元数据恢复: {rollback_exc}")
            try:
                if manifest_raw is not None and not manifest_path.exists():
                    self.atomic_write_bytes(manifest_path, manifest_raw)
            except Exception as rollback_exc:
                rollback_errors.append(f"回收站清单恢复: {rollback_exc}")
            for relative in reversed(created_dirs):
                try:
                    (target / relative).rmdir()
                except OSError:
                    pass
            if rollback_errors:
                raise SessionError(f"还原失败且回滚不完整：{exc}；{'；'.join(rollback_errors)}") from exc
            raise SessionError(f"从回收站还原失败，已恢复原状：{exc}") from exc

    def clear_trash(self) -> int:
        removed = 0
        with self._lock:
            if not self.trash_dir.is_dir():
                return 0
            for child in list(self.trash_dir.iterdir()):
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child)
                else:
                    child.unlink()
                removed += 1
        return removed

    def session_size_bytes(self, session_id: str) -> int:
        directory = self.session_dir(session_id)
        return sum(path.stat().st_size for path in directory.rglob("*") if path.is_file())
