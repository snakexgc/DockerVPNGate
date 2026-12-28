from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from .config import DATA_DIR

_lock = threading.RLock()
_last_cleanup_time = 0.0


def iter_file_lines_reverse(
    path: Path, chunk_size: int = 64 * 1024, *, start: int = 0, end: int | None = None,
) -> Iterator[str]:
    """Yield UTF-8 lines newest-first without loading the complete log file."""
    with open(path, "rb") as stream:
        position = stream.seek(0, 2) if end is None else end
        pending = b""
        while position > start:
            read_size = min(chunk_size, position - start)
            position -= read_size
            stream.seek(position)
            pending = stream.read(read_size) + pending
            lines = pending.split(b"\n")
            pending = lines[0]
            for line in reversed(lines[1:]):
                if line:
                    yield line.rstrip(b"\r").decode("utf-8", errors="replace")
        if pending:
            yield pending.rstrip(b"\r").decode("utf-8", errors="replace")


def cleanup_old_logs(logs_dir: Path) -> None:
    global _last_cleanup_time
    now = time.time()
    with _lock:
        if now - _last_cleanup_time < 3600:
            return
        _last_cleanup_time = now
    try:
        three_days = 3 * 24 * 60 * 60
        for path in logs_dir.glob("*.json"):
            try:
                file_day = time.mktime(time.strptime(path.stem, "%Y-%m-%d"))
                today = time.mktime(time.strptime(time.strftime("%Y-%m-%d", time.localtime()), "%Y-%m-%d"))
                expired = today - file_day >= three_days
            except (ValueError, OSError):
                expired = now - path.stat().st_mtime > three_days
            if expired:
                with _lock:
                    path.unlink()
                print(f"[清理] 已删除3天前的旧日志文件: {path.name}", flush=True)
    except Exception as exc:
        print(f"[清理错误] 清理旧日志失败: {exc}", flush=True)


def log_to_json(level: str, module: str, message: str) -> None:
    try:
        logs_dir = DATA_DIR / "logs"
        logs_dir.mkdir(exist_ok=True, parents=True)
        log_file = logs_dir / f"{time.strftime('%Y-%m-%d', time.localtime())}.json"
        entry = {
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            "epoch": round(time.time(), 3),
            "level": str(level or "INFO").upper(),
            "module": str(module or "System"),
            "thread": threading.current_thread().name,
            "message": str(message),
        }
        with _lock, open(log_file, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
        cleanup_old_logs(logs_dir)
    except Exception as exc:
        print(f"[Log Error] Failed to write JSON log: {exc}", flush=True)


@dataclass(frozen=True)
class _LogFile:
    path: Path
    device: int
    inode: int
    size: int
    modified: int

    def tail(self, end: int) -> bytes:
        with self.path.open("rb") as stream:
            start = max(0, end - 128)
            stream.seek(start)
            return stream.read(end - start)


@dataclass
class _LogPage:
    files: list[_LogFile]
    tail: bytes
    # Newest first, including the line length for the cache size bound.
    rows: list[tuple[dict[str, Any], int]]

    def append_offset(self, files: list[_LogFile]) -> int:
        old, new = self.files[0], files[0]
        if (
            files[1:] == self.files[1:]
            and (old.path, old.device, old.inode) == (new.path, new.device, new.inode)
            and new.size > old.size and self.tail.endswith(b"\n")
            and new.tail(old.size) == self.tail
        ):
            return old.size
        return 0


_log_pages: OrderedDict[tuple[Path, int, str, str], _LogPage] = OrderedDict()
_cache_lock = threading.Lock()


def read_log_entries(limit: int = 500, level: str = "", search: str = "") -> list[dict[str, Any]]:
    """Read newest matching entries. Repeated polls only scan appended complete-line ranges."""
    limit = max(1, min(2000, int(limit)))
    requested_level = str(level or "").upper()
    needle = str(search or "").casefold()
    logs_dir = DATA_DIR / "logs"
    key = (logs_dir, limit, requested_level, needle)
    files = []
    try:
        for path in sorted(logs_dir.glob("*.json"), reverse=True):
            try:
                stat = path.stat()
                files.append(_LogFile(path, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns))
            except OSError:
                continue
    except OSError:
        return []
    if not files:
        return []

    # Neither file reads nor JSON parsing block writers or unrelated queries.
    with _cache_lock:
        cached = _log_pages.get(key)
        if cached:
            _log_pages.move_to_end(key)
    if cached and cached.files == files:
        return [entry.copy() for entry, _ in reversed(cached.rows)]
    try:
        start = cached.append_offset(files) if cached else 0
        tail = files[0].tail(files[0].size)
    except OSError:
        start, tail = 0, b""

    rows: list[tuple[dict[str, Any], int]] = []
    cacheable = True
    for file in files[:1] if start else files:
        try:
            for line in iter_file_lines_reverse(file.path, start=start, end=file.size):
                try:
                    entry = json.loads(line)
                except (json.JSONDecodeError, TypeError):
                    continue
                if not isinstance(entry, dict):
                    continue
                if requested_level and str(entry.get("level") or "").upper() != requested_level:
                    continue
                if needle:
                    haystack = " ".join(str(entry.get(k) or "") for k in ("module", "thread", "message"))
                    if needle not in haystack.casefold():
                        continue
                rows.append((entry, len(line)))
                if len(rows) >= limit:
                    break
        except OSError:
            cacheable = False
        if len(rows) >= limit:
            break
    if start and cached:
        rows.extend(cached.rows[:limit - len(rows)])
    if cacheable and sum(size for _, size in rows) <= 1024 * 1024:
        with _cache_lock:
            _log_pages[key] = _LogPage(files, tail, rows)
            _log_pages.move_to_end(key)
            if len(_log_pages) > 8:
                _log_pages.popitem(last=False)
    return [entry.copy() for entry, _ in reversed(rows)]
