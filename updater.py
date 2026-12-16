"""basalt update check and update - published releases only.

basalt is installed from GitHub release archives (prebuilt binaries per
platform) : "update" = download the current platform's archive from the
latest published release, extract it and replace the release-managed
files in the basalt directory. No git pull, no compilation. Personal
files (basalt config, models, …) are never touched. Long operations run
in a daemon thread ; their output is emitted line by line via Qt signals ;
cancellation interrupts the download in progress.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import datetime

from PySide6.QtCore import QObject, Signal

# marker written at each install from a release ; it keeps the GitHub repo
# (no git clone needed afterwards) and the installed version
MARKER_FILE = ".basalt-release.json"

_GITHUB_URL_RE = re.compile(r"github\.com[:/]+([^/]+)/([^/]+?)(?:\.git)?/?$")


@dataclass
class UpdateInfo:
    """Result of an update check."""

    ok: bool = False            # the check ran normally
    error: str = ""             # error message if ok=False
    repo: str = ""              # GitHub repo "owner/project"
    describe: str = ""          # installed version (marker or git describe)
    source: str = ""            # "release" (marker) or "git" (local clone)
    release: str = ""           # tag of the latest published release
    up_to_date: bool = False    # installed version == release AND installed
                                # from a release archive
    asset_name: str = ""        # archive for the current platform
    asset_size: int = 0         # archive size (bytes)
    asset_url: str = ""         # archive download URL
    manifest_url: str = ""      # release.json URL (sha256), if provided


class _Cancelled(Exception):
    """Internal exception : operation cancelled by the user."""


def _t(key: str, **kwargs) -> str:
    """Translation with silent fallback (avoids a circular dependency)."""
    try:
        from i18n import t
        return t(key, **kwargs)
    except Exception:
        return key


# ------------------------------------------------------------ local state

def _git(args: list[str], cwd: str, timeout: int = 15) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", cwd] + args,
        capture_output=True, text=True, timeout=timeout,
    )


def _read_marker(basalt_dir: str) -> dict:
    """Release marker (.basalt-release.json) ; {} if missing/unreadable."""
    try:
        with open(os.path.join(basalt_dir, MARKER_FILE), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def read_installed_version(basalt_dir: str) -> tuple[str, str]:
    """(version, source) : release marker first, git describe as fallback."""
    tag = _read_marker(basalt_dir).get("tag")
    if isinstance(tag, str) and tag:
        return tag, "release"
    try:
        if _git(["rev-parse", "--git-dir"], basalt_dir).returncode == 0:
            desc = _git(["describe", "--tags", "--always"],
                        basalt_dir).stdout.strip()
            if desc:
                return desc, "git"
    except (subprocess.TimeoutExpired, OSError):
        pass
    return "", ""





def default_config_template(model: str = "", port: int = 8080) -> dict:
    """basalt_config.json skeleton "ready to fill" after a fresh
    install : minimal values + model path to complete
    (`model` : path of the present model chosen in the wizard, else empty ;
    `port` : listen port chosen in the wizard)."""
    return {
        "version": 2,
        "models": [
            {
                "model": model or "models/REMPLIS-MOI.basalt",
                "max-context": 8192,
                "kv": "int8",
            }
        ],
        "server": {
            "host": "127.0.0.1",
            "port": port,
        },
    }


def platform_key() -> str:
    """Platform identifier of the release archives, e.g. "linux-x64".

    Returns "" if the current platform is not covered (basalt only ships
    linux/windows archives, x64/arm64).
    """
    if sys.platform == "win32":
        osname = "windows"
    elif sys.platform.startswith("linux"):
        osname = "linux"
    else:
        return ""
    machine = platform.machine().lower()
    if machine in ("aarch64", "arm64"):
        arch = "arm64"
    elif machine in ("x86_64", "amd64"):
        arch = "x64"
    else:
        return ""
    return f"{osname}-{arch}"


# ------------------------------------------------------------ GitHub API

def _http_json(url: str, timeout: int = 10):
    req = urllib.request.Request(url, headers={"User-Agent": "basalt-o-matic"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def _fetch_latest_release(repo: str) -> dict | None:
    """Latest published release (GitHub "latest" API) ; None on failure."""
    try:
        data = _http_json(f"https://api.github.com/repos/{repo}/releases/latest")
    except (OSError, ValueError, TypeError):
        return None
    tag = data.get("tag_name")
    assets = data.get("assets")
    if not isinstance(tag, str) or not isinstance(assets, list):
        return None
    return {
        "tag": tag,
        "assets": [a for a in assets if isinstance(a, dict)],
    }


def _find_asset(release: dict, pkey: str) -> dict | None:
    """Asset matching the current platform (name "basalt-…-<pkey>.…")."""
    if not pkey:
        return None
    for a in release["assets"]:
        name = a.get("name", "")
        if isinstance(name, str) and name.startswith("basalt-") \
                and f"-{pkey}." in name \
                and a.get("browser_download_url"):
            return a
    return None


def _manifest_sha256(manifest_url: str, asset_name: str) -> str:
    """sha256 of the archive per release.json ; "" if unavailable."""
    try:
        data = _http_json(manifest_url)
    except (OSError, ValueError, TypeError):
        return ""
    for a in data.get("assets", []):
        if isinstance(a, dict) and a.get("name") == asset_name:
            sha = a.get("sha256")
            return sha if isinstance(sha, str) else ""
    return ""


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


# ------------------------------------------------------- extraction

def _extract_archive(archive: str, dest: str, asset_name: str) -> None:
    """Extract the archive (tar.gz or zip) into dest ; paths validated."""
    if asset_name.endswith((".tar.gz", ".tgz")):
        with tarfile.open(archive, "r:gz") as tf:
            tf.extractall(dest, filter="data")  # anti path traversal
    elif asset_name.endswith(".zip"):
        with zipfile.ZipFile(archive) as zf:
            for name in zf.namelist():
                parts = name.replace("\\", "/").split("/")
                if name.startswith(("/", "\\")) or ".." in parts:
                    raise ValueError(f"chemin invalide dans l'archive : {name}")
            zf.extractall(dest)
    else:
        raise ValueError(f"format d'archive non reconnu : {asset_name}")


def _release_root(extract_dir: str) -> str:
    """Root of the extracted content (single folder, e.g. basalt-v0.8.0-linux-x64)."""
    entries = os.listdir(extract_dir)
    if len(entries) == 1:
        p = os.path.join(extract_dir, entries[0])
        if os.path.isdir(p):
            return p
    return extract_dir


class BasaltUpdater(QObject):
    """Checks then applies basalt updates via release archives.

    Usage : create an instance, connect the signals, call check() then
    update(). One operation at a time (`busy` attribute).
    """

    info = Signal(object)             # UpdateInfo - check() result
    output_line = Signal(str)         # download/extraction log during update()
    update_done = Signal(bool, str)   # (success, summary message)

    def __init__(self, basalt_dir: str, repo_url: str = "",
                 parent: QObject | None = None):
        super().__init__(parent)
        self.basalt_dir = basalt_dir
        self.repo_url = repo_url   # repo URL (Settings), takes precedence
        self._thread: threading.Thread | None = None
        self._cancel_requested = False
        self._busy = False
        self._default_config = ""
        self._template_model = ""
        self._template_port = 8080

    @property
    def busy(self) -> bool:
        return self._busy

    # ------------------------------------------------------------------ API

    def check(self) -> None:
        """Compares the installed version to the latest release (thread)."""
        if self._busy:
            return
        self._busy = True
        self._cancel_requested = False
        self._thread = threading.Thread(target=self._check_thread, daemon=True)
        self._thread.start()

    def update(self, default_config: str = "", model: str = "",
               port: int = 8080) -> None:
        """Downloads, extracts and installs the release archive (thread).

        `default_config` : path of a basalt_config.json created with a
        model skeleton if it does not exist yet (fresh install) ;
        `model` : path of the present model chosen in the wizard ;
        `port` : listen port written into the config skeleton.
        """
        if self._busy:
            return
        self._busy = True
        self._cancel_requested = False
        self._default_config = default_config
        self._template_model = model
        self._template_port = port
        self._thread = threading.Thread(target=self._update_thread, daemon=True)
        self._thread.start()

    def cancel(self) -> None:
        """Requests cancellation : interrupts the download in progress."""
        self._cancel_requested = True

    # -------------------------------------------------------------- internal

    def _check_thread(self) -> None:
        try:
            info = self._collect_info()
        except subprocess.TimeoutExpired:
            info = UpdateInfo(error=_t("update_timeout"))
        except OSError as e:
            info = UpdateInfo(error=_t("update_error", err=e))
        self._busy = False
        self.info.emit(info)

    def _resolve_repo(self) -> str:
        """GitHub repo "owner/project" : configured URL (Settings)
        first, then release marker, then git remote as last fallback."""
        url = self.repo_url.strip()
        if url:
            m = _GITHUB_URL_RE.search(url)
            if m:
                return f"{m.group(1)}/{m.group(2)}"
        repo = _read_marker(self.basalt_dir).get("repo")
        if isinstance(repo, str) and repo:
            return repo
        try:
            res = _git(["remote", "get-url", "origin"], self.basalt_dir,
                       timeout=10)
        except (subprocess.TimeoutExpired, OSError):
            return ""
        if res.returncode != 0:
            return ""
        m = _GITHUB_URL_RE.search(res.stdout.strip())
        return f"{m.group(1)}/{m.group(2)}" if m else ""

    def _collect_info(self) -> UpdateInfo:
        """Installed version + latest release + platform archive."""
        d = self.basalt_dir
        if not os.path.isdir(d):
            return UpdateInfo(error=_t("update_dir_missing", dir=d))
        repo = self._resolve_repo()
        if not repo:
            return UpdateInfo(error=_t("update_repo_unknown"))
        release = _fetch_latest_release(repo)
        if release is None:
            return UpdateInfo(error=_t("update_api_err", repo=repo))

        version, source = read_installed_version(d)
        info = UpdateInfo(
            ok=True, repo=repo, describe=version, source=source,
            release=release["tag"],
            up_to_date=(version == release["tag"] and source == "release"),
        )
        asset = _find_asset(release, platform_key())
        if asset is not None:
            info.asset_name = str(asset.get("name", ""))
            info.asset_size = int(asset.get("size") or 0)
            info.asset_url = str(asset.get("browser_download_url") or "")
        rj = next((a for a in release["assets"]
                   if a.get("name") == "release.json"), None)
        if isinstance(rj, dict):
            info.manifest_url = str(rj.get("browser_download_url") or "")
        return info

    def _update_thread(self) -> None:
        d = self.basalt_dir
        tmp_archive = tmp_dir = None
        try:
            info = self._collect_info()
            if not info.ok:
                self.update_done.emit(False, info.error)
                return
            if info.up_to_date:
                self.update_done.emit(True,
                                      _t("update_up_to_date", version=info.release))
                return
            if not info.asset_url:
                self.update_done.emit(
                    False,
                    _t("update_no_asset", platform=platform_key() or "?"))
                return
            old_version = info.describe

            # 1. download of the current platform's archive
            self.output_line.emit(_t(
                "update_dl_start", name=info.asset_name,
                size=f"{info.asset_size / (1024 * 1024):.0f}"))
            fd, tmp_archive = tempfile.mkstemp(prefix="basalt-o-matic-dl-")
            os.close(fd)
            if not self._download(info.asset_url, info.asset_size, tmp_archive):
                return  # error already emitted (or cancellation in progress)
            if self._cancel_requested:
                raise _Cancelled()
            self.output_line.emit(_t("update_dl_done"))

            # 2. integrity check (sha256 from release.json, if provided)
            if info.manifest_url:
                self.output_line.emit(_t("update_verify"))
                want = _manifest_sha256(info.manifest_url, info.asset_name)
                if want and _sha256_file(tmp_archive) != want:
                    self.update_done.emit(
                        False, _t("update_sha_err", name=info.asset_name))
                    return

            # 3. extraction into a temporary directory
            self.output_line.emit(_t("update_extracting"))
            tmp_dir = tempfile.mkdtemp(prefix="basalt-o-matic-ex-")
            try:
                _extract_archive(tmp_archive, tmp_dir, info.asset_name)
            except (tarfile.TarError, zipfile.BadZipFile, ValueError,
                    OSError) as e:
                self.update_done.emit(False, _t("update_extract_err", err=e))
                return
            if self._cancel_requested:
                raise _Cancelled()

            # 4. replacement of the release-managed files
            self.output_line.emit(_t("update_installing", dir=d))
            try:
                self._install(_release_root(tmp_dir), d, info)
            except OSError as e:
                self.update_done.emit(False, _t("update_install_err", err=e))
                return

            # fresh install : default model config if absent
            cfg_path = self._default_config
            if cfg_path and not os.path.exists(cfg_path):
                try:
                    with open(cfg_path, "w", encoding="utf-8") as f:
                        json.dump(default_config_template(
                            self._template_model, self._template_port),
                            f, indent=2, ensure_ascii=False)
                        f.write("\n")
                    self.output_line.emit(
                        _t("update_config_created", path=cfg_path))
                except OSError:
                    pass

            # 5. Python dependencies of the installation (uv sync)
            self.output_line.emit(_t("update_uv_sync", dir=d))
            try:
                res = subprocess.run(["uv", "sync"], cwd=d,
                                     capture_output=True, text=True,
                                     timeout=600)
                if res.returncode != 0:
                    self.output_line.emit(
                        _t("update_uv_sync_err",
                           err=(res.stderr or res.stdout).strip()[:300]))
            except (subprocess.TimeoutExpired, OSError) as e:
                self.output_line.emit(_t("update_uv_sync_err", err=str(e)))

            new_version, _ = read_installed_version(d)
            self.update_done.emit(True, _t(
                "update_ok", old=old_version or "?",
                new=new_version or info.release))
        except _Cancelled:
            self.update_done.emit(False, _t("update_cancelled"))
        except subprocess.TimeoutExpired:
            self.update_done.emit(False, _t("update_timeout"))
        except OSError as e:
            self.update_done.emit(False, _t("update_error", err=e))
        finally:
            self._cleanup(tmp_archive, tmp_dir)
            self._busy = False

    def _download(self, url: str, expected_size: int, dest: str) -> bool:
        """Downloads the archive to dest ; False on failure (message emitted).

        Cancellation is detected between two blocks : it raises _Cancelled.
        """
        req = urllib.request.Request(url, headers={"User-Agent": "basalt-o-matic"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp, \
                    open(dest, "wb") as f:
                total = expected_size
                if not total:
                    try:
                        total = int(resp.headers.get("Content-Length") or 0)
                    except (TypeError, ValueError):
                        total = 0
                read = 0
                next_pct = 25
                while True:
                    if self._cancel_requested:
                        raise _Cancelled()
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    read += len(chunk)
                    if total:
                        pct = read * 100 // total
                        if pct >= next_pct:
                            self.output_line.emit(
                                _t("update_dl_progress", pct=min(pct, 100)))
                            next_pct = pct + 25
                if expected_size and read != expected_size:
                    self.output_line.emit(_t(
                        "update_dl_err",
                        err=f"{read}/{expected_size} octets"))
                    return False
        except _Cancelled:
            self._cleanup(dest)
            raise
        except OSError as e:  # URLError, HTTPError, dropped connection…
            self._cleanup(dest)
            self.output_line.emit(_t("update_dl_err", err=e))
            return False
        return True

    def _install(self, root: str, d: str, info: UpdateInfo) -> None:
        """Replaces in d the release-managed files by those from root.

        Existing entries bearing the name of archive entries are moved to
        a backup directory then the new tree is copied ; on error, the
        backup is restored. Personal files (basalt config, models, …)
        are left untouched.
        """
        managed = sorted(os.listdir(root))
        backup = os.path.join(d, ".release-backup")
        self._cleanup(backup)
        os.makedirs(backup, exist_ok=True)
        moved: list[str] = []
        try:
            for name in managed:
                src = os.path.join(d, name)
                if os.path.lexists(src):
                    os.rename(src, os.path.join(backup, name))
                    moved.append(name)
            shutil.copytree(root, d, symlinks=True, dirs_exist_ok=True)
            self._write_marker(d, info)
        except OSError:
            for name in moved:
                dst = os.path.join(d, name)
                try:
                    if os.path.isdir(dst) and not os.path.islink(dst):
                        shutil.rmtree(dst)
                    elif os.path.lexists(dst):
                        os.remove(dst)
                    os.rename(os.path.join(backup, name), dst)
                except OSError:
                    pass
            raise
        shutil.rmtree(backup, ignore_errors=True)

    @staticmethod
    def _write_marker(d: str, info: UpdateInfo) -> None:
        data = {
            "repo": info.repo,
            "tag": info.release,
            "asset": info.asset_name,
            "installed_at": datetime.now().isoformat(timespec="seconds"),
        }
        with open(os.path.join(d, MARKER_FILE), "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")

    @staticmethod
    def _cleanup(*paths: str | None) -> None:
        """Removes temporary files/directories, never failing."""
        for p in paths:
            if not p:
                continue
            try:
                if os.path.isdir(p):
                    shutil.rmtree(p, ignore_errors=True)
                elif os.path.isfile(p):
                    os.remove(p)
            except OSError:
                pass
