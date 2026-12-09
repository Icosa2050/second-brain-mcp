"""Lifetime of a stdio server belongs to the process which launched it."""

from contextlib import contextmanager
import os
import sys
import threading

import psutil


def _parent_has_ended(parent: psutil.Process | None) -> bool:
    if parent is None:
        return False
    try:
        # is_running compares the captured PID/creation-time identity.
        return not parent.is_running() or parent.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True
    except psutil.AccessDenied:
        # Loss of inspection permission alone is not loss of the client.
        return False


def _monitor_parent(parent_pid: int, stopped: threading.Event, interval: float,
                    parent: psutil.Process | None = None) -> None:
    while not stopped.is_set():
        current_parent = os.getppid()
        if current_parent != parent_pid or _parent_has_ended(parent):
            # Cancellation alone cannot stop a thread blocked in stdin/HTTP I/O.
            # There is no client left to receive a result; end all worker threads.
            os._exit(0)
        stopped.wait(interval)


@contextmanager
def parent_guard():
    """Exit on loss of the original parent; PID 1 can be a legitimate client."""
    if sys.platform not in {"linux", "darwin"}:
        yield
        return
    parent_pid = os.getppid()
    try:
        parent = psutil.Process(parent_pid)
        parent.create_time()  # Capture identity before the watcher starts.
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        parent = None  # The PPID-change check still works without this metadata.
    stopped = threading.Event()
    watcher = threading.Thread(target=_monitor_parent, args=(parent_pid, stopped, 0.5, parent),
                               name="mcp-parent-watchdog", daemon=True)
    watcher.start()
    try:
        yield
    finally:
        stopped.set()
        watcher.join(timeout=1)
