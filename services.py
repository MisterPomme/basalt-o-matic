"""Definition and control of the services (basalt).

Uses subprocess.Popen (not QProcess) : a QProcess kills its child process
on destruction, which would kill basalt when the application closes.
With Popen, services started by the app survive its closure.
The logs (combined stdout/stderr) are written by the server into a
dedicated log file (see log_dir) ; a daemon thread tails it
("tail -f") and emits the lines via Qt signals (auto connection =>
queue to the main thread). Since the file is regular, another instance
of the app that detects the already-running server finds it via
/proc/<pid>/fd and can re-read the history.
"""
from __future__ import annotations

import os
import re
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field

from PySide6.QtCore import QObject, Signal


def log_dir() -> str:
    """Service logs directory ($XDG_DATA_HOME/basalt-o-matic/logs)."""
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(
        os.path.expanduser("~"), ".local", "share"
    )
    return os.path.join(base, "basalt-o-matic", "logs")


def log_path(key: str) -> str:
    """Path of a service's log file (one file per service)."""
    return os.path.join(log_dir(), f"{key}.log")


@dataclass
class Service:
    """Description of a service managed by the application."""

    key: str                     # internal identifier
    name: str                    # displayed name
    binary: str                  # executable
    args: list[str]              # arguments
    env: dict[str, str] = field(default_factory=dict)   # environment variables
    cwd: str | None = None       # working directory (derived from the config)
    port: int | None = None      # HTTP port for monitoring
    health_path: str = "/health" # health-check path (None for TCP only)
    kill_grace_s: int = 10       # delay before SIGKILL after SIGTERM
    stop_patterns: list[str] = field(default_factory=list)  # patterns to kill too (pgrep -f)

    def full_command(self) -> str:
        return " ".join([self.binary] + self.args)

    def env_with(self, base: dict[str, str]) -> dict[str, str]:
        merged = dict(base)
        merged.update(self.env)
        return merged


def build_services(app_cfg=None) -> dict[str, Service]:
    """Builds the services from the app config (or the defaults).

    `app_cfg` : appconfig.AppConfig instance ; None => built-in defaults.
    """
    import appconfig as ac

    cfg = app_cfg or ac.AppConfig.load()
    bd = cfg.basalt_defaults()

    # basalt resolves its relative paths against its config file and handles
    # its own working directory : the launched cwd is derived from the
    # config, no need to ask the user.
    basalt_config = cfg.basalt.config_file or bd["config_file"]
    basalt = Service(
        key="basalt",
        name="Basalt",
        binary=cfg.basalt.binary or bd["binary"],
        args=["serve", "--config", basalt_config],
        cwd=os.path.dirname(basalt_config),
        port=cfg.basalt.port or bd["port"],
        kill_grace_s=15,
        stop_patterns=["basalt serve"],
    )
    basalt.args += cfg.basalt.extra_args

    return {"basalt": basalt}


class ServiceProcess(QObject):
    """subprocess.Popen wrapper with simple states for the UI.

    Unlike QProcess, the child process is NOT killed when the object is
    destroyed : "keep the services" on close works.
    """

    state_changed = Signal(str)     # stopped | starting | running | stopping
    output_line = Signal(str, str)  # service_key, line (combined stdout/stderr)

    def __init__(self, service: Service, parent: QObject | None = None):
        super().__init__(parent)
        self.service = service
        self.state = "stopped"
        self.started_at: float | None = None
        self._proc: subprocess.Popen | None = None
        self._reader: threading.Thread | None = None
        self._log_path: str | None = None
        self._stopping = False

    # ------------------------------------------------------------------ API

    def is_active(self) -> bool:
        return self.state in ("starting", "running")

    def start(self) -> bool:
        if self.is_active():
            return False
        svc = self.service
        if not os.path.exists(svc.binary) and not _which(svc.binary):
            self.output_line.emit(svc.key, _t("binary_not_found", path=svc.binary))
            return False

        env = dict(os.environ)
        env.update(svc.env)

        # server stdout/stderr -> log file (truncated at each
        # run) : the _tail_loop thread displays it live, and another
        # app instance adopting the service finds it via
        # /proc/<pid>/fd (regular fd, not a pipe) and re-reads the history.
        log_file = log_path(svc.key)
        try:
            os.makedirs(os.path.dirname(log_file), exist_ok=True)
            with open(log_file, "wb") as lf:
                self._proc = subprocess.Popen(
                    [svc.binary] + svc.args,
                    stdout=lf,
                    stderr=subprocess.STDOUT,
                    env=env,
                    cwd=svc.cwd,
                    start_new_session=True,  # clean process group
                )
        except OSError as e:
            self.output_line.emit(svc.key, _t("start_error") + f" ({e})")
            self._proc = None
            return False
        self._log_path = log_file

        # "starting" until the port is open ; flips to "running"
        # as soon as the TCP health-check answers (see MainWindow).
        self._stopping = False
        self.started_at = time.time()
        self._set_state("starting")
        self.output_line.emit(svc.key, _t("log_file_info", path=log_file))

        self._reader = threading.Thread(
            target=self._tail_loop, args=(self._proc,), daemon=True
        )
        self._reader.start()
        return True

    def mark_running(self) -> None:
        """Called by the monitoring when the port answers : starting -> running."""
        if self.state == "starting":
            self._set_state("running")

    def adopt(self) -> None:
        """Marks the service as running although it was started externally.

        The process is not attached : stopping goes through the
        `stop_patterns` (pgrep -f + SIGTERM/SIGKILL) and the port PID.
        """
        self.started_at = time.time()
        self._set_state("running")

    def is_externally_managed(self) -> bool:
        return self.state != "stopped" and self._proc is None

    def stop(self) -> None:
        if self.state == "stopped":
            return
        self._stopping = True
        self._set_state("stopping")
        proc = self._proc
        if proc is not None and proc.poll() is None:
            _sigterm_wait_kill(proc.pid, self.service.kill_grace_s)
        else:
            # Service started externally : direct SIGTERM on the port PID.
            port = self.service.port
            pid = find_pid_on_port(port) if port else None
            if pid:
                _sigterm_wait_kill(pid, self.service.kill_grace_s)
            else:
                self.output_line.emit(
                    self.service.key, _t("no_process_on_port")
                )
        # Also cleans up any children/orphans
        self._kill_strays()
        self._proc = None
        self._set_state("stopped")

    def restart(self) -> bool:
        self.stop()
        return self.start()

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc else None

    @property
    def log_file(self) -> str | None:
        """Path of the service log file (None if never started by the app)."""
        return self._log_path

    # -------------------------------------------------------------- internal

    def _tail_loop(self, proc: subprocess.Popen) -> None:
        """Tails the process log file and emits the lines.

        The server writes stdout/stderr into the file ; this thread reads
        it with short polls ("tail -f") while it lives, then drains the
        rest when it dies. Other app instances read the same file
        (resolved via /proc/<pid>/fd) : see main.py.

        NB : the signal may emit from this non-Qt thread (auto
        connection => queued) ; if the object is destroyed meanwhile
        (app closing), we shut up cleanly.
        """
        key = self.service.key
        path = self._log_path
        if not path:
            return
        offset = 0
        partial = b""

        def flush() -> None:
            nonlocal partial
            while b"\n" in partial:
                ln, partial = partial.split(b"\n", 1)
                text = ln.decode("utf-8", errors="replace").rstrip("\r")
                if text.strip():
                    self.output_line.emit(key, text)

        try:
            while proc.poll() is None:
                try:
                    size = os.path.getsize(path)
                except OSError:
                    size = offset
                if size < offset:  # file truncated meanwhile
                    offset, partial = 0, b""
                if size > offset:
                    with open(path, "rb") as f:
                        f.seek(offset)
                        chunk = f.read(size - offset)
                    offset += len(chunk)
                    partial += chunk
                    flush()
                    time.sleep(0.05)
                else:
                    time.sleep(0.2)
            # process finished : drain the rest of the file (frozen)
            while True:
                try:
                    size = os.path.getsize(path)
                except OSError:
                    break
                if size <= offset:
                    break
                with open(path, "rb") as f:
                    f.seek(offset)
                    chunk = f.read(size - offset)
                if not chunk:
                    break
                offset += len(chunk)
                partial += chunk
                flush()
            if partial.strip():
                text = partial.decode("utf-8", errors="replace").rstrip("\r")
                if text.strip():
                    self.output_line.emit(key, text)
        except (ValueError, OSError, RuntimeError):
            return  # Qt object destroyed (app closing) : stop
        code = proc.wait()
        # if the process dies on its own (not via stop()), report it
        try:
            if self.state == "running" and not self._stopping:
                self.output_line.emit(key, _t("proc_terminated", code=code))
            if self.state != "stopped":
                self._set_state("stopped")
        except RuntimeError:
            pass

    def _kill_strays(self) -> None:
        """Kills orphan processes matching the patterns (e.g. uvx)."""
        for pattern in self.service.stop_patterns:
            try:
                out = subprocess.run(
                    ["pgrep", "-f", pattern],
                    capture_output=True, text=True, timeout=5,
                )
                my_pid = str(self.pid or "")
                for pid in out.stdout.split():
                    if pid and pid != my_pid:
                        try:
                            os.kill(int(pid), signal.SIGTERM)
                        except (ProcessLookupError, ValueError, PermissionError):
                            pass
            except Exception:
                pass

    def _set_state(self, state: str) -> None:
        if state != self.state:
            self.state = state
            self.state_changed.emit(state)


def _t(key: str, **kwargs) -> str:
    """Translation with silent fallback (avoids a circular dependency)."""
    try:
        from i18n import t
        return t(key, **kwargs)
    except Exception:
        return key


def _which(name: str) -> str | None:
    for d in os.get_exec_path():
        p = os.path.join(d, name)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None


def find_pid_on_port(port: int) -> int | None:
    """PID of the process listening on the port (via ss), else None."""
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


def _sigterm_wait_kill(pid: int, grace_s: int) -> None:
    """SIGTERM on pid, wait `grace_s`, then SIGKILL if still alive."""
    try:
        os.kill(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    deadline = time.time() + grace_s
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.3)
    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def port_occupant(port: int) -> str | None:
    """Short description of the process listening on the port ('name (pid X)'), else None."""
    pid = find_pid_on_port(port)
    if pid is None:
        return None
    try:
        with open(f"/proc/{pid}/comm", "r", encoding="utf-8", errors="replace") as f:
            name = f.read().strip() or str(pid)
    except OSError:
        name = str(pid)
    return f"{name} (pid {pid})"


def read_proc_stats(pid: int) -> dict | None:
    """CPU % and RSS MiB of a process (from /proc). None if it no longer exists."""
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as f:
            stat = f.read()
        # comm in brackets may contain spaces : split after ')'
        rest = stat[stat.rindex(")") + 2:].split()
        utime, stime = int(rest[11]), int(rest[12])
        rss_pages = int(rest[21])
        page_size = os.sysconf("SC_PAGE_SIZE")
        hz = os.sysconf("SC_CLK_TCK")
        cpu = (utime + stime) / hz  # cumulative CPU seconds
        rss_mib = rss_pages * page_size / 2**20
        return {"cpu_s": cpu, "rss_mib": rss_mib}
    except (OSError, ValueError, IndexError):
        return None