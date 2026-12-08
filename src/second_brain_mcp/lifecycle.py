"""Lifetime of a stdio server belongs to the process which launched it."""

from contextlib import contextmanager
import os
import threading


def _monitor_parent(parent_pid: int, stopped: threading.Event, interval: float) -> None:
    while not stopped.is_set():
        current_parent = os.getppid()
        if current_parent == 1 or current_parent != parent_pid:
            # Cancellation alone cannot stop a thread blocked in stdin/HTTP I/O.
            # There is no client left to receive a result; end all worker threads.
            os._exit(0)
        stopped.wait(interval)


@contextmanager
def parent_guard():
    """Exit on orphaning/reparenting; do not time out a live, idle client."""
    parent_pid = os.getppid()
    stopped = threading.Event()
    watcher = threading.Thread(target=_monitor_parent, args=(parent_pid, stopped, 0.5),
                               name="mcp-parent-watchdog", daemon=True)
    watcher.start()
    try:
        yield
    finally:
        stopped.set()
        watcher.join(timeout=1)
