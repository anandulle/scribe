"""
kaggle_run.py — runs on Kaggle (GPU notebook), started by the GitHub Actions workflow.

It installs Ollama and Scribe, loads the model, runs one normal `scribe run`, and leaves
the results in /kaggle/working/out:

    out/result.json    {"status": "ok" | "failed", "exit_code": N, "model": "..."}
    out/data/          the updated "papers already seen" database (+ auto_queries.json)
    out/digests/       the day's digest folder, .zip and index

It never sends email and never sees your Gmail password: GitHub Actions does that.
The config (topics, model) arrives in the private Kaggle dataset "scribe-state".
"""

import glob
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

REPO = "https://github.com/anandulle/scribe.git"
SRC = Path("/tmp/scribe-src")
RUN = Path("/kaggle/working/run")          # Scribe's working root: configs/, data/, digests/
OUT = Path("/kaggle/working/out")
OLLAMA = "http://127.0.0.1:11434"


def sh(cmd: str, check: bool = True, **kw) -> subprocess.CompletedProcess:
    print(f"$ {cmd}", flush=True)
    return subprocess.run(cmd, shell=True, check=check, **kw)


def finish(status: str, code: int, model: str = "") -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "result.json").write_text(json.dumps(
        {"status": status, "exit_code": code, "model": model}), encoding="utf-8")
    print(f"== {status} (exit {code}) ==", flush=True)


def find_input(name: str) -> Path | None:
    hits = glob.glob(f"/kaggle/input/**/{name}", recursive=True)
    return Path(hits[0]) if hits else None


def prepare_inputs(cfg_file: Path) -> None:
    """Dataset files -> Scribe's working root: config.yaml to configs/, the rest to data/."""
    (RUN / "configs").mkdir(parents=True, exist_ok=True)
    (RUN / "data").mkdir(parents=True, exist_ok=True)
    shutil.copy(cfg_file, RUN / "configs" / "config.yaml")
    for f in cfg_file.parent.iterdir():            # every other top-level file is "data"
        if f.is_file() and f.name not in {"config.yaml", "dataset-metadata.json"}:
            shutil.copy(f, RUN / "data" / f.name)


def collect_outputs() -> None:
    """Working root -> /kaggle/working/out: the saved state and the digest folder."""
    for sub in ("data", "digests"):
        if (RUN / sub).exists():
            shutil.copytree(RUN / sub, OUT / sub, dirs_exist_ok=True)
    for log in (OUT / "data").glob("*.log"):       # logs stay out of the saved state
        log.unlink()


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    sh("nvidia-smi -L || echo 'NO GPU VISIBLE'", check=False)

    # ---- inputs from the private dataset -------------------------------------------------
    cfg_file = find_input("config.yaml")
    if not cfg_file:
        finish("failed", 2)
        print("config.yaml missing from the scribe-state dataset", file=sys.stderr)
        return 0
    prepare_inputs(cfg_file)

    # ---- Scribe ---------------------------------------------------------------------------
    if not SRC.exists():
        sh(f"git clone --depth 1 {REPO} {SRC}")
    sh(f"{sys.executable} -m pip install -q -e {SRC}")

    # ---- Ollama ---------------------------------------------------------------------------
    sh("apt-get install -y -qq zstd >/dev/null 2>&1 || true", check=False)
    sh("curl -fsSL https://ollama.com/install.sh | sh")
    env = {**os.environ, "OLLAMA_MODELS": "/tmp/ollama-models", "OLLAMA_HOST": "127.0.0.1:11434"}
    subprocess.Popen(["ollama", "serve"], env=env,
                     stdout=open("/tmp/ollama.log", "w"), stderr=subprocess.STDOUT)
    for _ in range(60):
        try:
            urllib.request.urlopen(OLLAMA + "/api/version", timeout=2)
            break
        except OSError:
            time.sleep(2)
    else:
        finish("failed", 3)
        return 0

    import yaml                                     # installed with Scribe
    model = (yaml.safe_load(cfg_file.read_text(encoding="utf-8")).get("llm") or {}).get(
        "model") or "qwen3:30b"
    sh(f"ollama pull {model}", env=env)

    # ---- the normal Scribe run (delivery_method is "markdown": it only saves the folder) --
    # run_capture.py = `scribe run`, but the finished email is saved to out/email.json
    # (GitHub Actions sends it) instead of being sent from here.
    result = subprocess.run([sys.executable, str(SRC / "deploy" / "run_capture.py")],
                            cwd=RUN, env={**env, "SCRIBE_OUT": str(OUT)})
    sh("ollama ps || true", check=False, env=env)

    # ---- collect results ------------------------------------------------------------------
    collect_outputs()
    finish("ok" if result.returncode == 0 else "failed", result.returncode, model)
    return 0


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:                        # always leave a result.json behind
        print(f"ERROR: {exc}", file=sys.stderr)
        finish("failed", 1)
