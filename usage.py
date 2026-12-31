"""How much CPU and memory each running server uses, for the Dashboard's graphs."""

import os
import threading
import time
from collections import deque

import core_v10

try:
    import psutil
except ImportError:
    psutil = None       # the Dashboard then says how to get it

EVERY = 15
MOST = 240              # points sent to the page; more than that are averaged
CORES = getattr(os, "process_cpu_count", os.cpu_count)() or 1       # a container may have fewer than the computer

# shortcut: kept in memory for a day, so restarting the manager clears it. Save it if longer history is wanted.
_points = {}            # profile id -> (time, percent of the whole CPU, bytes of memory)
_last = {}              # profile id -> (process id, clock, CPU seconds used so far)
_lock = threading.Lock()


def sample():
    with core_v10._v10_proc_lock:
        live = {profile: proc.pid for profile, proc in core_v10._v10_processes.items() if proc.poll() is None}
    for gone in set(_last) - set(live):
        del _last[gone]
    for profile, pid in live.items():
        cpu = ram = 0
        try:
            main = psutil.Process(pid)
            family = [main, *main.children(recursive=True)]     # Forge starts Java from a script
        except psutil.Error:
            continue
        for p in family:
            try:
                times = p.cpu_times()
                ram += p.memory_info().rss
                cpu += times.user + times.system
            except psutil.Error:
                pass
        clock, before = time.monotonic(), _last.get(profile)
        _last[profile] = (pid, clock, cpu)
        if before and before[0] == pid and clock > before[1]:
            percent = 100 * (cpu - before[2]) / (clock - before[1]) / CORES
            with _lock:
                _points.setdefault(profile, deque(maxlen=24 * 3600 // EVERY)).append(
                    (int(time.time()), round(min(max(percent, 0), 100), 1), ram))


def history(profile, hours):
    """{points, every}: at most MOST points from the last hours, each covering `every` seconds."""
    start = time.time() - hours * 3600
    every = max(EVERY, hours * 3600 // MOST)
    with _lock:
        points = [p for p in _points.get(profile, ()) if p[0] >= start]
    slots = {}
    for p in points:
        slots.setdefault(p[0] // every, []).append(p)
    return {"every": every, "points": [
        (s[-1][0], round(sum(p[1] for p in s) / len(s), 1), sum(p[2] for p in s) // len(s)) for s in slots.values()]}


def computer():
    m = psutil.virtual_memory()
    return {"ram_total": m.total, "ram_used": m.total - m.available}


def start():
    def run():
        while True:
            try:
                sample()
            except Exception as e:
                print(f"[usage] {e}")
            time.sleep(EVERY)
    if psutil:
        threading.Thread(target=run, daemon=True).start()
