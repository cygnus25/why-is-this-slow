"""Capture the active foreground window and process on Windows."""

from __future__ import annotations

import ctypes
import sys
from dataclasses import dataclass

import psutil


@dataclass(frozen=True)
class ForegroundContext:
    """Active window metadata at sample time."""

    pid: int | None
    process_name: str
    window_title: str


def get_foreground_context() -> ForegroundContext:
    """Return the active window PID, process name, and window title.

    Falls back cleanly on non-Windows hosts or when the desktop is locked.
    """
    if sys.platform != "win32":
        return ForegroundContext(pid=None, process_name="unknown", window_title="")

    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ForegroundContext(pid=None, process_name="idle/locked", window_title="")

        length = user32.GetWindowTextLengthW(hwnd)
        title = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip()

        pid_c = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_c))
        pid = int(pid_c.value) or None

        proc_name = "unknown"
        if pid is not None:
            try:
                proc_name = psutil.Process(pid).name()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                proc_name = f"pid:{pid}"

        return ForegroundContext(pid=pid, process_name=proc_name, window_title=title)
    except Exception:
        return ForegroundContext(pid=None, process_name="unknown", window_title="")
