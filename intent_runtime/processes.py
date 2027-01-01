"""What commands and MCP servers have in common: stopping them, and showing what they said."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess

from .runtime import ERROR_LIMIT


def signal_group(process: subprocess.Popen, number: int) -> None:
    """Signal a process that was started in its own session, and its children."""
    with contextlib.suppress(ProcessLookupError, PermissionError):  # they have all gone already
        os.killpg(process.pid, number)


def stop(process: subprocess.Popen, grace: float) -> None:
    """Stop a process and its children: ask first, then kill whatever is left."""
    signal_group(process, signal.SIGTERM)
    try:
        process.wait(grace)
    except subprocess.TimeoutExpired:
        pass
    finally:
        signal_group(process, signal.SIGKILL)
        process.wait()


def with_output(reason: str, *files, start: int = 0) -> str:
    """Add the end of what a program printed from ``start``, leaving room for the reason. Uses the first file with
    anything in it."""
    for file in files:
        size = file.seek(0, os.SEEK_END)
        file.seek(max(start, size - (ERROR_LIMIT - len(reason.encode()) - 10)))
        if text := file.read().decode(errors="replace").strip():
            return f"{reason}: {text}"
    return reason
