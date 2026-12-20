"""
kaggle_cache.py — one-time (CPU-only, no GPU quota) Kaggle notebook that saves what every daily run
would otherwise download again, as this notebook's output:

    kind "model":  the model's files from Hugging Face   -> /kaggle/working/model/   (~17 GB)
    kind "wheels": vLLM + Scribe's dependencies (wheels) -> /kaggle/working/wheels/

Each output also gets scribe-cache.json describing it. The daily notebook (kaggle_run.py) attaches
these outputs, checks scribe-cache.json, and uses them; if anything is missing or does not match
(other model, other vLLM version, a file of the wrong size) it simply downloads as before.

Started by .github/workflows/build-cache.yml, which replaces CACHE_JOB below. Kaggle keeps at most
20 GB of a notebook's output, which is why the model and the wheels are two separate notebooks.
"""

import json
import os
import shutil
import subprocess
import sys
import time
import tomllib
import urllib.request
from pathlib import Path

CACHE_JOB = {}                         # replaced by the workflow: {"kind": ..., ...}
WORK = Path(os.environ.get("SCRIBE_WORKING", "/kaggle/working"))
MAX_OUTPUT_BYTES = 19_500_000_000      # Kaggle saves at most 20 GB of /kaggle/working
STARTED = time.monotonic()


def log(message: str) -> None:
    print(f"[{(time.monotonic() - STARTED) / 60:5.1f} min] {message}", flush=True)


def folder_files(root: Path) -> dict[str, int]:
    return {p.relative_to(root).as_posix(): p.stat().st_size for p in sorted(root.rglob("*")) if p.is_file()}


def build_model(name: str, revision: str = "main") -> dict:
    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "huggingface_hub"], check=True)
        from huggingface_hub import snapshot_download

    target = WORK / "model"
    log(f"Downloading {name} ({revision}) from Hugging Face")
    snapshot_download(repo_id=name, revision=revision, local_dir=target)
    shutil.rmtree(target / ".cache", ignore_errors=True)       # download bookkeeping, not model files
    info = json.loads(urllib.request.urlopen(
        f"https://huggingface.co/api/models/{name}/revision/{revision}", timeout=60).read())
    return {"kind": "model", "name": name, "revision": info.get("sha", revision),
            "files": folder_files(target)}


def scribe_requirements(repo: Path) -> list[str]:
    data = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    return list(data["project"]["dependencies"])


def build_wheels(vllm_version: str, repo_url: str, sha: str = "") -> dict:
    src = Path("/tmp/scribe-src")
    if not src.exists():
        subprocess.run(["git", "clone", "-q", repo_url, str(src)], check=True)
    if sha:
        subprocess.run(["git", "-C", str(src), "checkout", "-q", sha], check=True)
    requirements = [f"vllm=={vllm_version}", *scribe_requirements(src)]
    target = WORK / "wheels"
    log("Downloading wheels: " + " ".join(requirements))
    subprocess.run([sys.executable, "-m", "pip", "download", "-q", "-d", str(target), *requirements],
                   check=True)
    return {"kind": "wheels", "vllm_version": vllm_version, "requirements": requirements,
            "python": f"{sys.version_info.major}.{sys.version_info.minor}", "files": folder_files(target)}


def main() -> None:
    WORK.mkdir(parents=True, exist_ok=True)
    kind = CACHE_JOB.get("kind")
    if kind == "model":
        marker = build_model(CACHE_JOB["model"], CACHE_JOB.get("revision", "main"))
    elif kind == "wheels":
        marker = build_wheels(CACHE_JOB["vllm_version"], CACHE_JOB["repo"], CACHE_JOB.get("sha", ""))
    else:
        raise SystemExit(f"CACHE_JOB has no known kind: {CACHE_JOB!r}")
    total = sum(marker["files"].values())
    log(f"{len(marker['files'])} files, {total / 1e9:.2f} GB")
    if total > MAX_OUTPUT_BYTES:
        raise SystemExit(f"{total / 1e9:.2f} GB is more than Kaggle keeps as notebook output (20 GB)")
    (WORK / "scribe-cache.json").write_text(json.dumps(marker, indent=1), encoding="utf-8")
    log("Cache ready")


if __name__ == "__main__":
    main()
