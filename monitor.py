"""Monitoring : HTTP health-check of the services."""
from __future__ import annotations

import socket
import time
import urllib.request

import requests


class Monitor:
    """Periodic probing of the services via TCP + HTTP."""

    def __init__(self, services: dict, interval_s: float = 5.0):
        self.services = services  # {key: Service}
        self.interval_s = interval_s
        self._session = requests.Session()
        self._session.trust_env = False  # ignore proxy environment variables

    def check(self, key: str, svc) -> dict:
        """Returns {'online': bool, 'latency_ms': float|None, 'http_code': int|None}."""
        if svc.port is None:
            return {"online": True, "latency_ms": None, "http_code": None}

        host = "127.0.0.1"
        # TCP first : fast and independent of the app
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(1.5)
        t0 = time.monotonic()
        try:
            if sock.connect_ex((host, svc.port)) != 0:
                return {"online": False, "latency_ms": None, "http_code": None}
        except OSError:
            return {"online": False, "latency_ms": None, "http_code": None}
        finally:
            sock.close()

        latency = (time.monotonic() - t0) * 1000
        http_code = None
        online = False
        # HTTP health-check if defined : only a 200 counts as basalt. Another
        # process on the port (e.g. Steam on 8080) answers with any code and
        # must not pass for basalt.
        if svc.health_path:
            url = f"http://{host}:{svc.port}{svc.health_path}"
            try:
                r = self._session.get(url, timeout=3)
                http_code = r.status_code
                online = r.status_code == 200
            except requests.RequestException:
                http_code = None
        if not online:
            # open port without a basalt answer : does the PID really listen
            # for a basalt ? otherwise another process occupies the port
            pid = self.find_pid_on_port(svc.port)
            online = pid is not None and self._is_basalt_proc(pid)
        return {"online": online, "latency_ms": latency, "http_code": http_code}

    @staticmethod
    def _is_basalt_proc(pid: int) -> bool:
        """True if the given process is a basalt (comm / cmdline)."""
        try:
            with open(f"/proc/{pid}/comm", encoding="utf-8") as f:
                if "basalt" in f.read():
                    return True
            with open(f"/proc/{pid}/cmdline", encoding="utf-8") as f:
                return "basalt" in f.read()
        except OSError:
            return False
        return False

    @staticmethod
    def find_pid_on_port(port: int) -> int | None:
        """Return the PID of the process listening on the given port (ss), else None."""
        import re
        import subprocess

        try:
            out = subprocess.run(
                ["ss", "-ltnp"], capture_output=True, text=True, timeout=5,
            ).stdout
        except Exception:  # noqa: BLE001
            return None
        for line in out.splitlines():
            if f":{port}" in line:
                m = re.search(r"pid=(\d+)", line)
                if m:
                    return int(m.group(1))
        return None

    def check_all(self) -> dict[str, dict]:
        return {key: self.check(key, svc) for key, svc in self.services.items()}