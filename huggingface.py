"""Search for basalt-optimized models on the Hugging Face Hub."""
from __future__ import annotations

import requests

HF_API = "https://huggingface.co/api/models"


def search_basalt_models(query: str = "", limit: int = 100) -> list[dict]:
    """Search model repos whose name or tag contains 'basalt'.

    Returns a list of dicts : id, author, downloads, likes, updated, private,
    storage_bytes (sum of the .basalt file sizes in the repo, if available).
    """
    # no sort=downloads : it would cut recent repos (low downloads) out
    # of the limit ; the API relevance ranking keeps them
    params = {
        "limit": limit,
        "full": "true",
    }
    q = (query or "basalt").strip()
    if q:
        # text filter + guarantee we are looking at basalt models
        params["search"] = q
        params["query"] = q
    # Filter client-side to keep only "basalt" ones
    try:
        r = requests.get(HF_API, params=params, timeout=15)
        r.raise_for_status()
        data = r.json()
    except requests.RequestException:
        return []

    results = []
    for item in data:
        model_id = item.get("id", "")
        tags = item.get("tags", []) or []
        blob = (model_id + " " + " ".join(tags)).lower()
        if "basalt" not in blob:
            continue
        results.append({
            "id": model_id,
            "author": item.get("author", model_id.split("/")[0] if "/" in model_id else ""),
            "downloads": item.get("downloads", 0),
            "likes": item.get("likes", 0),
            "updated": item.get("lastModified", ""),
            "private": item.get("private", False),
            "gated": item.get("gated", False),
            "pipeline": item.get("pipeline_tag", ""),
            "sizes": _basalt_file_sizes(model_id),
        })
    return results


def _basalt_file_sizes(repo_id: str) -> list[tuple[str, int | None]] | None:
    """Sizes of a repo's .basalt files : [(name, bytes|None), ...].

    None if the repo is unreachable ; empty list if no .basalt.
    One request per repo : best-effort, fails silently (None).
    """
    try:
        r = requests.get(
            f"{HF_API}/{repo_id}", params={"blobs": "true"}, timeout=10,
        )
        r.raise_for_status()
        data = r.json()
    except requests.RequestException:
        return None
    out = []
    for s in data.get("siblings", []) or []:
        name = s.get("rfilename", "")
        if name.lower().endswith(".basalt"):
            size = s.get("size") or (s.get("lfs") or {}).get("size")
            out.append((name, int(size) if size else None))
    return out


def list_basalt_files(repo_id: str) -> list[tuple[str, int | None]]:
    """List a HF repo's .basalt files : (name, size in bytes or None)."""
    try:
        r = requests.get(f"{HF_API}/{repo_id}", params={"blobs": "true"}, timeout=15)
        r.raise_for_status()
        data = r.json()
    except requests.RequestException:
        return []
    siblings = data.get("siblings", []) or []
    out = []
    for s in siblings:
        name = s.get("rfilename", "")
        if name.lower().endswith(".basalt"):
            size = s.get("size") or (s.get("lfs") or {}).get("size")
            out.append((name, int(size) if size else None))
    return out