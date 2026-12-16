"""HF model downloads with detailed progress and a dedicated cache.

- Isolated HF cache (HF_HOME + HF_HUB_CACHE) in <basalt>/.hf-cache :
  .incomplete files stay out of models/ and are purged after every
  download (successful or cancelled).
- Checks free disk space before launching hf download.
- Parses the progress bars of `hf` (stderr, \r) to display
  %, MB/s, ETA and remaining size.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import threading
import time
from dataclasses import dataclass

from PySide6.QtCore import QObject, QProcess, Signal


class _DownloadCancelled(Exception):
    """Raised to interrupt an in-process download (cancellation)."""


def _capture_tqdm_source() -> str:
    """Source of the _CaptureTqdm class to inject into the subprocess."""
    return (
        "class _CaptureTqdm:\n"
        "    def __init__(self, iterable=None, desc=None, total=None,\n"
        "                 disable=None, position=None, leave=None, **kw):\n"
        "        self.total = total\n"
        "        self.n = 0\n"
        "        self.desc = desc or ''\n"
        "        self.format_dict = {'rate': None}\n"
        "    def update(self, n=1):\n"
        "        self.n += n\n"
        "        if self.total:\n"
        "            pct = self.n * 100 / self.total\n"
        "            rate = self.format_dict.get('rate')\n"
        "            rate_s = f'{rate / 2**20:.1f}' if rate else ''\n"
        "            print(f'PROG|{self.desc}|{pct:.1f}|{self.n}|{self.total}|{rate_s}',\n"
        "                  flush=True)\n"
        "    def set_description(self, desc=None, refresh=True):\n"
        "        if desc: self.desc = desc\n"
        "    def set_description_str(self, desc=None, refresh=True):\n"
        "        if desc: self.desc = desc\n"
        "    def set_postfix(self, *a, **k): pass\n"
        "    def set_postfix_str(self, s='', refresh=True): pass\n"
        "    def refresh(self): pass\n"
        "    def close(self): pass\n"
        "    def __enter__(self): return self\n"
        "    def __exit__(self, *a): pass\n"
        "    def __iter__(self): return iter(range(self.total or 0))\n"
    )


@dataclass
class DownloadProgress:
    percent: float | None = None       # 0-100
    speed_mibs: float | None = None    # Mo/s
    eta_s: float | None = None         # seconds remaining
    done_bytes: int | None = None
    total_bytes: int | None = None

    def format_line(self) -> str:
        parts = []
        if self.percent is not None:
            parts.append(f"{self.percent:5.1f} %")
        if self.done_bytes is not None and self.total_bytes:
            parts.append(f"{_fmt_bytes(self.done_bytes)} / {_fmt_bytes(self.total_bytes)}")
        if self.speed_mibs is not None:
            parts.append(f"{self.speed_mibs:.1f} Mo/s")
        if self.eta_s is not None:
            parts.append(f"ETA {_fmt_duration(self.eta_s)}")
        elif self.done_bytes is not None and self.total_bytes and self.speed_mibs:
            reste = self.total_bytes - self.done_bytes
            parts.append(f"reste {_fmt_bytes(reste)}")
        return "  ".join(parts)


def _fmt_bytes(n: float) -> str:
    for unit in ("o", "Ko", "Mo", "Go", "To"):
        if abs(n) < 1024 or unit == "To":
            return f"{n:.1f} {unit}" if unit != "o" else f"{int(n)} o"
        n /= 1024
    return f"{n:.1f To}"


def _fmt_duration(s: float) -> str:
    s = int(s)
    if s < 60:
        return f"{s} s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m} min {s:02d} s"
    h, m = divmod(m, 60)
    return f"{h} h {m:02d} min"


# Bar-like : "foo.basalt:  42%|████▏  | 200G/480G [10:00<20:00, 20.0MB/s]"
# or "Fetching 11 files:  55%|█████▍| 6/11 [00:00<00:00, 19.12it/s]"
_TQDM_RE = re.compile(
    r"^\s*(?P<name>[^|]+?)\s*:\s*(?P<pct>\d+)%\s*\|"
    r"[^|]*\|\s*(?P<done>[\d.,]+)(?P<du>[TGMK]?)B?/"
    r"(?P<total>[\d.,]+)(?P<tu>[TGMK]?)B?\s*"
    r"(?:\[(?P<elapsed>[^\]<]*)<?(?P<eta>[^\],]*),?\s*(?P<rate>[\d.,]+)(?P<ru>[TGMK]?)"
    r"(?:B/s|it/s)?\])?"
)

# hf "downloading bytes" bar (no percentage) :
# "foo.basalt: downloading bytes: ██▎  | 6.58GB,  431MB/s"
_DL_BYTES_RE = re.compile(
    r"^\s*(?P<name>[^\s|:]+)\s*:\s*downloading bytes:\s*"
    r"[^|]*\|\s*(?P<done>[\d.,]+)(?P<du>[TGMK]?)B?,?\s*"
    r"(?P<rate>[\d.,]+)(?P<ru>[TGMK]?)B/s"
)

# "reconstructing file" bar : "foo.basalt: reconstructing file:  16%|▏| 5.65GB / 34.4GB,  396M"
_RECONSTRUCT_RE = re.compile(
    r"^\s*(?P<name>[^\s|:]+)\s*:\s*reconstructing file:\s*(?P<pct>\d+)%\s*\|"
    r"[^|]*\|\s*(?P<done>[\d.,]+)(?P<du>[TGMK]?)B?\s*/\s*"
    r"(?P<total>[\d.,]+)(?P<tu>[TGMK]?)B?,?\s*(?P<rate>[\d.,]+)(?P<ru>[TGMK]?)"
)

_SUFX = {"T": 2**40, "G": 2**30, "M": 2**20, "K": 2**10, "": 1.0}


def _parse_num(s: str) -> float:
    return float(s.replace(",", "."))


def parse_progress_line(line: str) -> DownloadProgress | None:
    """Extract progress from an hf line (tqdm or native bar).

    Handles three formats emitted by `hf download` :
    - standard tqdm : "foo: 42%|...| 200G/480G [eta, rate]"
    - download : "foo: downloading bytes: ██ | 6.58GB, 431MB/s"
    - reconstruction : "foo: reconstructing file: 16%|...| 5.65GB / 34.4GB, 396M"
    None if not recognized.
    """
    m = _TQDM_RE.match(line)
    if m:
        p = DownloadProgress(percent=float(m.group("pct")))
        try:
            p.done_bytes = _parse_num(m.group("done")) * _SUFX.get(m.group("du"), 1)
            p.total_bytes = _parse_num(m.group("total")) * _SUFX.get(m.group("tu"), 1)
        except (ValueError, TypeError):
            pass
        if m.group("rate"):
            try:
                p.speed_mibs = _parse_num(m.group("rate")) * (
                    _SUFX.get(m.group("ru") or "M", 2**20) / 2**20
                )
            except (ValueError, TypeError):
                pass
        if m.group("eta"):
            eta = m.group("eta").strip()
            secs = _parse_eta(eta)
            if secs is not None:
                p.eta_s = secs
        return p

    # "downloading bytes" bar (no % : the total cannot be computed)
    m = _DL_BYTES_RE.match(line)
    if m:
        p = DownloadProgress()
        try:
            p.done_bytes = _parse_num(m.group("done")) * _SUFX.get(m.group("du"), 1)
            p.speed_mibs = _parse_num(m.group("rate")) * (
                _SUFX.get(m.group("ru") or "M", 2**20) / 2**20
            )
        except (ValueError, TypeError):
            pass
        return p

    # "reconstructing file" bar (% + size + rate)
    m = _RECONSTRUCT_RE.match(line)
    if m:
        p = DownloadProgress(percent=float(m.group("pct")))
        try:
            p.done_bytes = _parse_num(m.group("done")) * _SUFX.get(m.group("du"), 1)
            p.total_bytes = _parse_num(m.group("total")) * _SUFX.get(m.group("tu"), 1)
            p.speed_mibs = _parse_num(m.group("rate")) * (
                _SUFX.get(m.group("ru") or "M", 2**20) / 2**20
            )
        except (ValueError, TypeError):
            pass
        return p

    return None


def _parse_eta(s: str) -> float | None:
    """Parse a tqdm ETA : '20:00', '1:02:03', '30.5'..."""
    if not s:
        return None
    try:
        parts = [float(x) for x in s.split(":")]
    except ValueError:
        return None
    total = 0.0
    for x in parts:
        total = total * 60 + x
    return total


def free_space_bytes(path: str) -> int:
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize


def find_hf_binary() -> str | None:
    """Locate `hf` : known versions first (often the newest),
    then PATH, then uv archives (often stale)."""
    import glob

    home = os.path.expanduser("~")
    candidates = [
        os.path.join(home, ".local", "bin", "hf"),
        os.path.join(home, ".hf-cli", "venv", "bin", "hf"),
    ]
    for c in candidates:
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    found = shutil.which("hf") or shutil.which("huggingface-cli")
    if found:
        return found
    for pat in (
        os.path.join(home, ".cache/uv/archive-v0/*/bin/hf"),
        os.path.join(home, ".cache/uv/tools/huggingface-cli/*/bin/hf"),
    ):
        for p in glob.glob(pat):
            if os.access(p, os.X_OK):
                return p
    return None


def _find_hf_python() -> str | None:
    """Locate a python with huggingface_hub (hf-cli venv first)."""
    import glob
    import subprocess

    home = os.path.expanduser("~")
    candidates = [
        os.path.join(home, ".hf-cli", "venv", "bin", "python"),
        os.path.join(home, ".local", "bin", "python"),
    ]
    for c in candidates:
        if os.path.isfile(c) and os.access(c, os.X_OK):
            # check that huggingface_hub is importable
            try:
                r = subprocess.run(
                    [c, "-c", "import huggingface_hub"],
                    capture_output=True, timeout=10,
                )
                if r.returncode == 0:
                    return c
            except Exception:
                pass
    # fallback : current python if huggingface_hub is available
    try:
        import huggingface_hub  # noqa: F401
        return sys.executable
    except ImportError:
        pass
    return None


class _CaptureTqdm:
    """huggingface_hub-compatible tqdm class that captures progress.

    Emits « PROG|desc|pct|done|total|rate » lines on stdout, read by
    the download thread and re-broadcast as DownloadProgress.
    """

    def __init__(self, iterable=None, desc=None, total=None, disable=None,
                 position=None, leave=None, **kwargs):
        self.total = total
        self.n = 0
        self.desc = desc or ''
        self.format_dict = {'rate': None}

    def update(self, n=1):
        self.n += n
        if self.total:
            pct = self.n * 100 / self.total
            rate = self.format_dict.get('rate')
            rate_s = f"{rate / 2**20:.1f}" if rate else ""
            print(f"PROG|{self.desc}|{pct:.1f}|{self.n}|{self.total}|{rate_s}",
                  flush=True)

    def set_description(self, desc=None, refresh=True):
        if desc:
            self.desc = desc

    def set_description_str(self, desc=None, refresh=True):
        if desc:
            self.desc = desc

    def set_postfix(self, *args, **kwargs):
        pass

    def set_postfix_str(self, s='', refresh=True):
        pass

    def refresh(self):
        pass

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def __iter__(self):
        return iter(range(self.total or 0))


class DownloadWorker(QObject):
    """Downloads via the huggingface_hub API (thread) with captured progress.

    Uses the hf-cli venv (python + huggingface_hub) instead of the `hf`
    binary : the CLI only emits progress on an interactive terminal,
    while the API allows capturing progress via tqdm_class.
    """

    progress = Signal(object)       # DownloadProgress
    output_line = Signal(str)       # lignes non-progress (infos hf, erreurs)
    finished_ok = Signal(str)       # final path of the downloaded file
    finished_err = Signal(str)

    def __init__(self, repo_id: str, filename: str | None, local_dir: str,
                 cache_dir: str, hf_token: str | None = None,
                 parent: QObject | None = None):
        super().__init__(parent)
        self.repo_id = repo_id
        self.filename = filename
        self.local_dir = local_dir
        self.cache_dir = cache_dir  # dedicated HF_HOME (outside models/)
        self.hf_token = hf_token    # optional token (rate/limits lifted)
        self._proc: QProcess | None = None
        self._thread: threading.Thread | None = None
        self._cancel_requested = False
        self._last_pct_shown = -1.0
        self._last_speed: float | None = None

    # ------------------------------------------------------------------ API

    def start(self) -> str | None:
        """Validates the environment ; returns an error message or None if OK."""
        if getattr(sys, "frozen", False):
            # Frozen binary (AppImage) : no external interpreter →
            # IN-PROCESS download (huggingface_hub is bundled).
            try:
                import huggingface_hub  # noqa: F401
            except ImportError:
                return "huggingface_hub indisponible : AppImage incomplète."
            python = None  # mode en-process
        else:
            python = _find_hf_python()
            if not python:
                return (
                    "huggingface_hub introuvable. Installez-le :\n"
                    "  pip install -U huggingface_hub   (ou uv tool install huggingface_hub)"
                )

        os.makedirs(self.local_dir, exist_ok=True)
        # disk space : file size if known, else 600 GB of headroom
        need = self._estimate_size()
        free = free_space_bytes(self.local_dir)
        if need and free < need * 1.05:
            return (
                f"Espace disque insuffisant : {need / 2**30:.0f} Go requis "
                f"(+5 % de marge), {free / 2**30:.0f} Go disponibles sur "
                f"{self.local_dir}."
            )
        if not need:
            # size unknown : soft warning if < 100 GB free
            if free < 100 * 2**30:
                return (
                    f"Taille du fichier inconnue et seulement "
                    f"{free / 2**30:.0f} Go libres - risque d'espace insuffisant."
                )

        self.output_line.emit(f"Téléchargement de {self.repo_id} …")
        self.output_line.emit(f"Cache HF dédié : {self.cache_dir}")
        self.output_line.emit(
            f"Espace libre : {free / 2**30:.0f} Go"
            + (f" - requis ≈ {need / 2**30:.0f} Go" if need else "")
        )

        self._cancel_requested = False
        self._thread = threading.Thread(
            target=self._download_thread, args=(python,), daemon=True
        )
        self._thread.start()
        return None

    def cancel(self) -> None:
        self._cancel_requested = True

    # -------------------------------------------------------------- internal

    def _download_thread(self, python: str | None) -> None:
        """Download thread : huggingface_hub API + capturing tqdm.

        `python` is None in frozen mode (AppImage) → in-process download.
        """
        if python is None:
            self._download_inproc()
            return
        import subprocess
        import sys as _sys

        env = dict(os.environ)
        env["HF_HOME"] = self.cache_dir
        env["HF_HUB_CACHE"] = os.path.join(self.cache_dir, "hub")
        token = self.hf_token or os.environ.get("HF_TOKEN")
        if token:
            env["HF_TOKEN"] = token
        env["PYTHONUNBUFFERED"] = "1"

        # script below : import + snapshot_download with tqdm_class
        script = (
            "import os, sys\n"
            "os.environ['HF_HOME'] = os.environ['HF_HOME']\n"
            "from huggingface_hub import snapshot_download\n"
            + _capture_tqdm_source() + "\n"
            "try:\n"
            "    path = snapshot_download(\n"
            f"        {self.repo_id!r},\n"
            + (f"        allow_patterns=[{self.filename!r}],\n" if self.filename else "")
            + f"        local_dir={self.local_dir!r},\n"
            "        tqdm_class=_CaptureTqdm,\n"
            "    )\n"
            "    print('DL_OK|' + str(path), flush=True)\n"
            "except Exception as e:\n"
            "    print('DL_ERR|' + str(e), flush=True)\n"
            "    sys.exit(1)\n"
        )

        try:
            proc = subprocess.Popen(
                [python, "-c", script],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=env,
                text=True,
                bufsize=1,
            )
        except OSError as e:
            self.finished_err.emit(f"Impossible de démarrer le téléchargement : {e}")
            return

        for line in proc.stdout:  # type: ignore[union-attr]
            if self._cancel_requested:
                proc.kill()
                break
            line = line.rstrip("\n")
            if not line.strip():
                continue
            if line.startswith("PROG|"):
                self._handle_prog_line(line)
            elif line.startswith("DL_OK|"):
                self._purge_cache()
                self.finished_ok.emit(line[6:])
            elif line.startswith("DL_ERR|"):
                self._purge_cache()
                self.finished_err.emit(line[6:])
            else:
                self.output_line.emit(line)

        code = proc.wait()
        if self._cancel_requested:
            self._purge_cache()
            self.output_line.emit("Téléchargement annulé.")
        elif code != 0:
            self._purge_cache()
            self.finished_err.emit(
                f"Le téléchargement a échoué (code {code}). Le cache a été purgé."
            )

    def _download_inproc(self) -> None:
        """IN-PROCESS download (frozen / AppImage mode).

        No external interpreter : snapshot_download() runs in the current
        thread ; the tqdm class forwards progress to the worker (same
        « PROG|... » lines as subprocess mode, same smoothing via
        _handle_prog_line). Cancellation raises _DownloadCancelled from
        the tqdm callback.
        """
        os.environ["HF_HOME"] = self.cache_dir
        os.environ["HF_HUB_CACHE"] = os.path.join(self.cache_dir, "hub")
        token = self.hf_token or os.environ.get("HF_TOKEN")
        if token:
            os.environ["HF_TOKEN"] = token

        try:
            from huggingface_hub import snapshot_download
        except Exception as e:  # noqa: BLE001
            self.finished_err.emit(f"huggingface_hub indisponible : {e}")
            return

        worker = self

        class _InprocTqdm:
            """huggingface_hub-compatible tqdm class → worker progress."""

            def __init__(self, iterable=None, desc=None, total=None, **kw):
                self.total = total
                self.n = 0
                self.desc = desc or ""
                self.format_dict = {"rate": None}

            def update(self, n=1):
                if worker._cancel_requested:
                    raise _DownloadCancelled()
                self.n += n
                if self.total:
                    pct = self.n * 100 / self.total
                    rate = self.format_dict.get("rate")
                    rate_s = f"{rate / 2**20:.1f}" if rate else ""
                    worker._handle_prog_line(
                        f"PROG|{self.desc}|{pct:.1f}|{self.n}|{self.total}|{rate_s}"
                    )

            def set_description(self, desc=None, refresh=True):
                if desc:
                    self.desc = desc

            def set_description_str(self, desc=None, refresh=True):
                if desc:
                    self.desc = desc

            def set_postfix(self, *a, **k):
                pass

            def set_postfix_str(self, s="", refresh=True):
                pass

            def refresh(self):
                pass

            def close(self):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def __iter__(self):
                return iter(range(self.total or 0))

        try:
            path = snapshot_download(
                self.repo_id,
                allow_patterns=[self.filename] if self.filename else None,
                local_dir=self.local_dir,
                tqdm_class=_InprocTqdm,
            )
        except Exception as e:  # noqa: BLE001
            self._purge_cache()
            if self._cancel_requested or isinstance(e, _DownloadCancelled):
                self.output_line.emit("Téléchargement annulé.")
                return
            self.finished_err.emit(str(e))
            return
        self._purge_cache()
        self.finished_ok.emit(str(path))

    def _handle_prog_line(self, line: str) -> None:
        """Parse « PROG|desc|pct|done|total|rate » and emit DownloadProgress."""
        parts = line.split("|")
        if len(parts) < 5:
            return
        try:
            pct = float(parts[2])
            done = int(parts[3])
            total = int(parts[4])
            rate = float(parts[5]) if len(parts) > 5 and parts[5] else None
        except ValueError:
            return
        # emit only if the % moved by at least 0.5 pt or the speed changed
        speed_changed = (
            rate is not None
            and (self._last_speed is None or abs(rate - self._last_speed) > 1.0)
        )
        if (pct - self._last_pct_shown >= 0.5 or pct >= 99.9 or speed_changed):
            self._last_pct_shown = pct
            if rate is not None:
                self._last_speed = rate
            self.progress.emit(DownloadProgress(
                percent=pct, done_bytes=done, total_bytes=total,
                speed_mibs=rate,
            ))

    def _estimate_size(self) -> int | None:
        """Estimated size of the file(s) via the Hub API (None if unknown)."""
        try:
            import requests

            r = requests.get(
                f"https://huggingface.co/api/models/{self.repo_id}",
                params={"blobs": "true"}, timeout=10,
            )
            r.raise_for_status()
            data = r.json()
        except Exception:  # noqa: BLE001
            return None
        total = 0
        for s in data.get("siblings", []) or []:
            name = s.get("rfilename", "")
            if self.filename and name != self.filename:
                continue
            size = s.get("size")
            if size:
                total += size
        return total or None

    def _purge_cache(self) -> None:
        """Remove .incomplete files and the dedicated HF cache (saves disk)."""
        removed = 0
        for root, _dirs, files in os.walk(self.cache_dir):
            for f in files:
                if f.endswith(".incomplete") or f.endswith(".lock"):
                    try:
                        os.remove(os.path.join(root, f))
                        removed += 1
                    except OSError:
                        pass
        if removed:
            self.output_line.emit(f"Cache purgé : {removed} fichier(s) temporaire(s) supprimé(s).")


def _qenv(env: dict) -> "QProcessEnvironment":
    from PySide6.QtCore import QProcessEnvironment

    qenv = QProcessEnvironment.systemEnvironment()
    for k, v in env.items():
        qenv.insert(k, v)
    return qenv