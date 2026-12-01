"""Cross-process single-instance locks for the WeChat watcher and the scheduler.

A lock is a small JSON file (``data/locks/<name>.lock``) created atomically with O_EXCL and holding
the owner's PID and process start time. A lock whose PID is gone (or was reused by an unrelated
process) is treated as stale and replaced automatically, so a crash never wedges the workbench.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import socket
import threading
import time
from pathlib import Path
from typing import Any

import psutil

from workbench.db import now_iso

logger = logging.getLogger(__name__)

WECHAT_WATCHER_LOCK = "wechat-watcher"
SCHEDULER_LOCK = "scheduler"

LOCK_LABELS = {
    WECHAT_WATCHER_LOCK: "微信监听",
    SCHEDULER_LOCK: "定时简报服务",
}

# Locks currently held by *this* process (name -> InstanceLock).
_held: dict[str, "InstanceLock"] = {}
_held_guard = threading.Lock()


class AlreadyRunningError(RuntimeError):
    """Another live process (or another component of this process) holds the lock."""

    def __init__(self, name: str, info: dict[str, Any]) -> None:
        self.name = name
        self.info = info
        label = LOCK_LABELS.get(name, name)
        pid = info.get("pid", "?")
        owner = info.get("owner") or ""
        since = info.get("started_at") or ""
        detail = "，".join(x for x in (f"来源 {owner}" if owner else "", f"启动于 {since}" if since else "") if x)
        message = f"{label}已在运行 (PID {pid}{'，' + detail if detail else ''})。请先关闭那个窗口/进程，或在看板中停止后再试。"
        super().__init__(message)


def _process_create_time(pid: int) -> float | None:
    try:
        return float(psutil.Process(pid).create_time())
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, ValueError, OSError):
        return None


def _is_alive(info: dict[str, Any]) -> bool:
    try:
        pid = int(info.get("pid") or 0)
    except (TypeError, ValueError):
        return False
    if pid <= 0 or not psutil.pid_exists(pid):
        return False
    try:
        proc = psutil.Process(pid)
        if proc.status() == psutil.STATUS_ZOMBIE:
            return False
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True  # exists but owned by someone else: assume alive
    recorded = info.get("create_time")
    actual = _process_create_time(pid)
    if recorded and actual is not None and abs(float(recorded) - actual) > 2.0:
        return False  # PID was recycled by an unrelated process
    return True


def read_lock_info(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


class InstanceLock:
    """PID lock file. Use :meth:`acquire` / :meth:`release` or as a context manager."""

    def __init__(self, name: str, lock_dir: Path | str, *, owner: str = "") -> None:
        self.name = name
        self.lock_dir = Path(lock_dir)
        self.path = self.lock_dir / f"{name}.lock"
        self.owner = owner
        self._acquired = False

    @property
    def acquired(self) -> bool:
        return self._acquired

    def _payload(self) -> dict[str, Any]:
        pid = os.getpid()
        return {
            "name": self.name,
            "pid": pid,
            "create_time": _process_create_time(pid),
            "owner": self.owner,
            "host": socket.gethostname(),
            "started_at": now_iso(),
        }

    def acquire(self) -> "InstanceLock":
        if self._acquired:
            return self
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        for _ in range(5):
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            except FileExistsError:
                info = read_lock_info(self.path)
                if info is None:
                    continue  # vanished between open and read; retry
                with _held_guard:
                    held_here = self.name in _held
                same_process = int(info.get("pid") or 0) == os.getpid()
                if held_here or (not same_process and info and _is_alive(info)):
                    raise AlreadyRunningError(self.name, info)
                logger.warning("清理失效的%s锁文件（PID %s 已不存在）: %s", LOCK_LABELS.get(self.name, self.name), info.get("pid"), self.path)
                try:
                    self.path.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    time.sleep(0.05)
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self._payload(), handle, ensure_ascii=False)
            self._acquired = True
            with _held_guard:
                _held[self.name] = self
            return self
        raise RuntimeError(f"无法获取锁文件: {self.path}")

    def release(self) -> None:
        if not self._acquired:
            return
        self._acquired = False
        with _held_guard:
            if _held.get(self.name) is self:
                _held.pop(self.name, None)
        info = read_lock_info(self.path)
        if info is not None and int(info.get("pid") or 0) == os.getpid():
            try:
                self.path.unlink()
            except OSError as exc:
                logger.warning("删除锁文件失败 %s: %s", self.path, exc)

    def __enter__(self) -> "InstanceLock":
        return self.acquire()

    def __exit__(self, *_: Any) -> None:
        self.release()


def lock_status(name: str, lock_dir: Path | str) -> dict[str, Any]:
    """Report who (if anyone) currently holds ``name`` - handy for the dashboard."""
    path = Path(lock_dir) / f"{name}.lock"
    info = read_lock_info(path)
    if not info:
        return {"locked": False}
    alive = int(info.get("pid") or 0) == os.getpid() and name in _held or (
        int(info.get("pid") or 0) != os.getpid() and _is_alive(info)
    )
    return {"locked": bool(alive), "pid": info.get("pid"), "owner": info.get("owner", ""), "started_at": info.get("started_at", ""), "this_process": int(info.get("pid") or 0) == os.getpid()}


@atexit.register
def _release_all() -> None:
    with _held_guard:
        locks = list(_held.values())
    for lock in locks:
        try:
            lock.release()
        except Exception:
            pass
