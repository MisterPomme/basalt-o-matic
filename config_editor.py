"""Editing of the basalt configuration file (basalt_config.json)."""
from __future__ import annotations

import json
import os
import shutil
from datetime import datetime

import requests


def read_config(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def write_config(path: str, data: dict, backup: bool = True) -> None:
    if backup and os.path.exists(path):
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        shutil.copy2(path, f"{path}.{stamp}.bak")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def get_server_url(config: dict) -> str:
    server = config.get("server", {}) or {}
    host = server.get("host", "127.0.0.1")
    port = server.get("port", 8081)
    if host in ("0.0.0.0", "::"):
        host = "127.0.0.1"
    return f"http://{host}:{port}"


def check_api(base_url: str) -> dict:
    """Checks that the basalt API answers and lists the loaded models."""
    session = requests.Session()
    session.trust_env = False
    try:
        r = session.get(f"{base_url}/v1/models", timeout=4)
        if r.status_code == 200:
            models = [m.get("id", "?") for m in r.json().get("data", [])]
            return {"ok": True, "models": models}
        return {"ok": False, "error": f"HTTP {r.status_code}"}
    except requests.RequestException as e:
        return {"ok": False, "error": str(e)}