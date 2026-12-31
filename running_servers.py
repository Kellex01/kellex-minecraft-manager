"""Remember which servers are running, across manager restarts.

The manager holds a handle to each server it starts, and used to know nothing
else. Close and reopen the manager while a server runs and it reported
"stopped", so backups, restores, world deletes and a second start all went
ahead on a world that was in use. This notes each server's process on disk.

A process id alone is not proof, because Windows reuses them, so the process's
start time is kept with it and both must match.
"""
import json
import os
import signal
import socket
import sys
import threading
import time

_lock = threading.Lock()


def started_at(pid):
    """When process `pid` started, as an opaque number; None if it is not running."""
    if not pid:
        return None
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        k.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
        k.CloseHandle.argtypes = (wintypes.HANDLE,)
        h = k.OpenProcess(0x1000 | 0x100000, False, int(pid))   # query limited info, synchronize
        if not h:
            return None
        try:
            if k.WaitForSingleObject(h, 0) != 0x102:            # not WAIT_TIMEOUT: it has ended
                return None
            t = [wintypes.FILETIME() for _ in range(4)]
            if not k.GetProcessTimes(h, *(ctypes.byref(x) for x in t)):
                return None
            return (t[0].dwHighDateTime << 32) | t[0].dwLowDateTime
        finally:
            k.CloseHandle(h)
    try:
        with open(f"/proc/{int(pid)}/stat", encoding="utf-8", errors="replace") as fh:
            fields = fh.read().rsplit(")", 1)[1].split()
        return None if fields[0] == "Z" else int(fields[19])
    except (OSError, IndexError, ValueError):
        return None


def _load(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, indent=2)
    for left in range(40, -1, -1):
        try:
            return os.replace(tmp, path)
        except PermissionError:     # Windows, while anything (an antivirus, say) has the file open
            if not left:
                raise
            time.sleep(0.05)


def remember(path, profile_id, pid):
    born = started_at(pid)
    if born is None:
        return
    with _lock:
        data = _load(path)
        data[profile_id] = {"pid": pid, "started": born}
        _save(path, data)


def forget(path, profile_id, pid=None):
    """Drop the note; with `pid`, only if it is still about that process."""
    with _lock:
        data = _load(path)
        note = data.get(profile_id)
        if note and (pid is None or note.get("pid") == pid):
            del data[profile_id]
            _save(path, data)


def find(path, profile_id):
    """The pid of a server noted earlier and still running, else None."""
    with _lock:
        note = _load(path).get(profile_id)
    if not isinstance(note, dict) or not note.get("started"):
        return None
    return note.get("pid") if started_at(note.get("pid")) == note["started"] else None


def end(path, profile_id):
    """Force a noted server to end. True if there was one."""
    pid = find(path, profile_id)
    if pid is None:
        return False
    os.kill(pid, signal.SIGTERM)       # on Windows this is TerminateProcess
    return True


def port_answers(port):
    """True if something on this PC already accepts connections on TCP `port`."""
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.3):
            return True
    except (OSError, ValueError, TypeError, OverflowError):
        return False
