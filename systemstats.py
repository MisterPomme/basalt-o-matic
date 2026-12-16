"""System statistics : CPU/RAM/VRAM of the services and of the machine."""
from __future__ import annotations

import os
import subprocess
import time

from services import find_pid_on_port, read_proc_stats


def cpu_percent_of(pid: int, prev: dict, interval_s: float = 2.0) -> float | None:
    """CPU % of a process between two readings (delta utime+stime / delta time)."""
    stats = read_proc_stats(pid)
    if stats is None:
        return None
    now = time.monotonic()
    key = str(pid)
    out = None
    if key in prev:
        prev_cpu, prev_t = prev[key]
        dt = now - prev_t
        if dt > 0:
            out = max(0.0, (stats["cpu_s"] - prev_cpu) / dt * 100.0)
    prev[key] = (stats["cpu_s"], now)
    return out


def descendant_pids(root_pid: int) -> list[int]:
    """PID of the process + descendants, via /proc."""
    try:
        out = subprocess.run(
            ["ps", "-eo", "pid,ppid"], capture_output=True, text=True, timeout=5,
        ).stdout
    except Exception:  # noqa: BLE001
        return [root_pid]
    children: dict[int, list[int]] = {}
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2:
            try:
                children.setdefault(int(parts[1]), []).append(int(parts[0]))
            except ValueError:
                pass
    result = []
    stack = [root_pid]
    while stack:
        p = stack.pop()
        result.append(p)
        stack.extend(children.get(p, []))
    return result


def process_stats(pid: int, prev_cpu: dict) -> dict:
    """{cpu_pct, rss_mib, nthreads} for a process (and its children for RSS/CPU)."""
    pids = descendant_pids(pid)
    total_rss = 0.0
    total_cpu = 0.0
    n_threads = 0
    for p in pids:
        st = read_proc_stats(p)
        if st:
            total_rss += st["rss_mib"]
            n_threads += _thread_count(p)
        c = cpu_percent_of(p, prev_cpu)
        if c:
            total_cpu += c
    return {"cpu_pct": total_cpu, "rss_mib": total_rss, "threads": n_threads,
            "pids": pids}


def _thread_count(pid: int) -> int:
    try:
        with open(f"/proc/{pid}/status", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith("Threads:"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return 0


def nvidia_smi_stats() -> dict | None:
    """VRAM and GPU utilization via nvidia-smi. None if unavailable."""
    try:
        out = subprocess.run(
            ["nvidia-smi",
             "--query-gpu=memory.used,memory.total,utilization.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5,
        ).stdout
    except Exception:  # noqa: BLE001
        return None
    gpus = []
    for line in out.strip().splitlines():
        try:
            used, total, util = (x.strip() for x in line.split(","))
            gpus.append({"used_mib": float(used), "total_mib": float(total),
                         "util_pct": float(util)})
        except ValueError:
            continue
    if not gpus:
        return None
    return {
        "gpus": gpus,
        "used_mib": sum(g["used_mib"] for g in gpus),
        "total_mib": sum(g["total_mib"] for g in gpus),
        "util_pct": max(g["util_pct"] for g in gpus),
    }


def meminfo() -> dict:
    """Total/used RAM of the machine (MiB)."""
    info = {"total_mib": 0.0, "used_mib": 0.0, "available_mib": 0.0}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                k, v = line.split(":", 1)
                kb = int(v.strip().split()[0])
                if k == "MemTotal":
                    info["total_mib"] = kb / 1024
                elif k == "MemAvailable":
                    info["available_mib"] = kb / 1024
    except (OSError, ValueError):
        pass
    info["used_mib"] = info["total_mib"] - info["available_mib"]
    return info