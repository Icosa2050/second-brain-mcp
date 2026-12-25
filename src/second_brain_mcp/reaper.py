"""Explicit, same-user orphan cleanup; never import gateway configuration."""

import argparse
import math
import os
from pathlib import Path
import re
import sys

import psutil


def is_server_command(command: list[str]) -> bool:
    """Match an entry point or Python module, never a substring in arguments."""
    if not command:
        return False
    executable = Path(command[0]).name
    if executable == "second-brain-mcp":
        return True
    if not re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", executable, re.IGNORECASE):
        return False
    if (len(command) > 1 and not command[1].startswith("-")
            and Path(command[1]).name == "second-brain-mcp"):
        return True
    return len(command) > 2 and command[1:3] == ["-m", "second_brain_mcp.server"]


def _verified_system_init() -> bool:
    """PID 1 is not necessarily init inside a container/PID namespace."""
    try:
        init = psutil.Process(1)
        name = init.name().lower()
        executable = Path(init.exe()).name.lower()
        return ((name in {"init", "systemd"} and executable in {"init", "systemd"})
                or (name == "launchd" and executable == "launchd"))
    except psutil.Error:
        return False


def _eligible(process: psutil.Process) -> bool:
    """Check one process; main() must have verified PID 1 for the scan and before each signal."""
    try:
        if process.pid <= 1 or process.pid == os.getpid() or not process.is_running():
            return False
        if process.status() == psutil.STATUS_ZOMBIE or process.ppid() != 1:
            return False
        owner = process.uids()
        uid = os.getuid()
        return owner.real == uid and owner.effective == uid and is_server_command(process.cmdline())
    except psutil.Error:
        # Missing identity or ownership information is never permission to signal.
        return False


def _grace(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError("grace must be a finite nonnegative number")
    return number


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="List only same-user orphaned Second Brain MCP servers.")
    parser.add_argument("--terminate", action="store_true", help="send SIGTERM, then SIGKILL to remaining orphans")
    parser.add_argument("--grace", type=_grace, default=3.0, help="seconds to wait after each signal (default: 3)")
    args = parser.parse_args(argv)
    if not hasattr(os, "getuid") or os.getuid() != os.geteuid():
        parser.error("cleanup requires POSIX ownership information and matching real/effective user IDs")

    def require_system_init() -> None:
        if not _verified_system_init():
            parser.error("PID 1 is not a verified system init (systemd, init, launchd); refusing cleanup")

    # One check covers the scan. PID 1 can still replace its own executable, so
    # it is checked again immediately before each signal.
    # That check and the signal are not atomic. The remaining gap cannot be closed
    # from userspace and is accepted as negligible: no slow work happens in it.
    require_system_init()
    candidates = [process for process in psutil.process_iter() if _eligible(process)]
    mode = "terminate" if args.terminate else "dry-run"
    print(f"{mode}: {len(candidates)} eligible orphaned second-brain-mcp process(es)")
    for process in candidates:
        print(f"PID {process.pid} (PPID 1, current user)")
    if not args.terminate:
        return 0

    failed = False
    terminating = []
    for process in candidates:
        if not _eligible(process):
            continue
        require_system_init()
        try:
            # psutil also checks process creation time to prevent PID reuse.
            process.terminate()
            terminating.append(process)
            print(f"SIGTERM PID {process.pid}")
        except psutil.NoSuchProcess:
            continue
        except psutil.Error as error:
            print(f"PID {process.pid}: {type(error).__name__}", file=sys.stderr)
            failed = True

    _, remaining = psutil.wait_procs(terminating, timeout=args.grace)
    killing = []
    for process in remaining:
        if not _eligible(process):
            continue
        require_system_init()
        try:
            process.kill()
            killing.append(process)
            print(f"SIGKILL PID {process.pid}")
        except psutil.NoSuchProcess:
            continue
        except psutil.Error as error:
            print(f"PID {process.pid}: {type(error).__name__}", file=sys.stderr)
            failed = True
    if killing:
        _, survivors = psutil.wait_procs(killing, timeout=args.grace)
        for process in survivors:
            if _eligible(process):
                print(f"PID {process.pid}: still running after SIGKILL", file=sys.stderr)
                failed = True
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
