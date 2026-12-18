"""Persistent configuration of Basalt-O-Matic itself.

File : ~/.config/basalt-o-matic/config.json (JSON, read/written on demand).
Sections :
  services : basalt paths and port
  models_dir : folder of downloaded/to-load models
  behaviour : close (✖) behaviour, monitoring intervals
  ui : display options
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, field

CONFIG_DIR = os.path.join(
    os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")),
    "basalt-o-matic",
)
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")

HOME = os.path.expanduser("~")
DEFAULT_BASALT_DIR = os.path.join(HOME, "basalt")
DEFAULT_BASALT_PORT = 8080


@dataclass
class ServicePaths:
    """Paths of a managed service."""

    binary: str = ""            # executable (empty = built-in default)
    config_file: str = ""       # config file (basalt only)
    env: dict = field(default_factory=dict)  # environment variables
    port: int = 0               # port (0 = default)
    extra_args: list = field(default_factory=list)  # extra arguments


@dataclass
class AppConfig:
    basalt: ServicePaths = field(default_factory=ServicePaths)

    # models
    models_dir: str = ""               # models folder (empty = <basalt_dir>/models)

    # behaviour
    close_behavior: str = "minimize"   # "minimize" | "quit" | "ask"
    monitor_interval_s: float = 5.0    # service health
    stats_interval_s: float = 2.0      # Monitor tab
    autostart_download_check: bool = False
    hf_search_limit: int = 100        # HF search result limit (Models tab)
    autostart_app: bool = False      # start Basalt-O-Matic with the session
    autostart_basalt: bool = False   # start basalt when the app starts
    update_url: str = "https://github.com/jesdga95/basalt"  # updates repository

    # ui
    tray_enabled: bool = True
    log_max_lines: int = 5000

    # ------------------------------------------------------------- I/O

    @staticmethod
    def load() -> "AppConfig":
        cfg = AppConfig()
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            return cfg
        fields = set(ServicePaths.__dataclass_fields__)
        for key in ("basalt",):
            if key in data and isinstance(data[key], dict):
                # filter unknown keys (config written by another version)
                known = {k: v for k, v in data[key].items() if k in fields}
                setattr(cfg, key, ServicePaths(**known))
        for key in ("close_behavior", "monitor_interval_s", "stats_interval_s",
                    "autostart_download_check", "autostart_app",
                    "autostart_basalt", "tray_enabled", "log_max_lines",
                    "models_dir", "update_url", "hf_search_limit"):
            if key in data:
                setattr(cfg, key, data[key])
        # migration : the old combined « autostart_services » option feeds
        # only the basalt checkbox ; the app one stays unchecked by default
        if "autostart_basalt" not in data:
            old = data.get("autostart_services")
            if isinstance(old, bool):
                cfg.autostart_basalt = old
        return cfg

    # ---------------------------------------------------------- autostart

    @staticmethod
    def autostart_path() -> str:
        return os.path.join(
            os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")),
            "autostart", "basalt-o-matic.desktop",
        )

    def write_autostart(self, enabled: bool) -> None:
        """Create or remove the ~/.config/autostart/basalt-o-matic.desktop file."""
        path = self.autostart_path()
        if not enabled:
            try:
                os.remove(path)
            except OSError:
                pass
            return
        # start the app minimized to the tray (no window at boot)
        if getattr(sys, "frozen", False):
            # AppImage/frozen binary : stable executable path
            # ($APPIMAGE is set by the AppImage runtime) ; icon by name.
            exe = os.environ.get("APPIMAGE") or sys.executable
            exec_line = f"Exec={exe} --minimized"
            icon_line = "Icon=basalt-o-matic"
        else:
            main_py = os.path.join(os.path.dirname(os.path.abspath(__file__)), "main.py")
            exec_line = f"Exec=/usr/bin/python3 {main_py} --minimized"
            icon_line = "Icon=" + os.path.join(
                os.path.dirname(os.path.abspath(__file__)),
                "icons", "basalt-o-matic.svg")
        content = (
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=Basalt-O-Matic\n"
            "Comment=Démarrer Basalt-O-Matic avec la session\n"
            f"{exec_line}\n"
            f"{icon_line}\n"
            "Terminal=false\n"
            "X-GNOME-Autostart-enabled=true\n"
        )
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)

    def save(self) -> None:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(asdict(self), f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, CONFIG_PATH)

    # ------------------------------------------------------------ defaults

    def models_dir_resolved(self, basalt_dir: str) -> str:
        """Models folder : the one chosen by the user, otherwise
        <basalt_dir>/models (the historical location)."""
        return self.models_dir or os.path.join(basalt_dir, "models")

    def basalt_defaults(self) -> dict:
        return {
            "binary": os.path.join(DEFAULT_BASALT_DIR, "bin", "basalt"),
            "config_file": os.path.join(DEFAULT_BASALT_DIR, "basalt_config.json"),
            "port": DEFAULT_BASALT_PORT,
        }
