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
    _ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()
        self.sessions_dir = self.root / "sessions"
        self.logs_dir = self.root / "logs"
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    # ---------- 路径与原子写入 ----------
    def session_dir(self, session_id: str) -> Path:
        if not isinstance(session_id, str) or not self._ID_RE.match(session_id) or ".." in session_id:
            raise SessionError(f"非法会话 ID：{session_id!r}")
        candidate = (self.sessions_dir / session_id).resolve()
        if candidate.parent != self.sessions_dir:
            raise SessionError(f"会话路径越界：{session_id!r}")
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
        directory = self.session_dir(session_id)
        if not directory.exists():
            raise SessionNotFound(f"会话不存在：{session_id}")
        with self._lock:
            shutil.rmtree(directory)

    def session_size_bytes(self, session_id: str) -> int:
        directory = self.session_dir(session_id)
        return sum(path.stat().st_size for path in directory.rglob("*") if path.is_file())
