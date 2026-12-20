"""
kaggle_run.py — runs on Kaggle (GPU T4 x2), started by the GitHub Actions workflow.

Serve the model with vLLM (the recipe EnGuru-lite already proved on Kaggle: Qwen3-30B-A3B GPTQ-Int4,
tensor-parallel over both T4s), run one normal `scribe run` against it, and leave the results in
/kaggle/working (everything there is downloaded by the workflow):

    result.json   {"status": "ok" | "failed", "exit_code": N, "model": "...", "minutes": M}
    email.json    the exact email Scribe built (+ its .zip): saved to the private results repository by
                  deploy/save_result.py (emailed from GitHub Actions only if saving fails or on a re-send)
    data/         the updated "papers already seen" database (+ auto_queries.json)
    digests/      the day's digest folder and index
    vllm.log.txt  the tail of the model server's log, for debugging

It never sends email and never sees your Gmail password. Standard library only until the install
step. The job (token, git commit, models, vLLM version, time limit) and the config arrive in the
private dataset "scribe-state"; TOKEN below is replaced by the workflow so a stale dataset version
is detected instead of silently used.

Rehearsal without a GPU:  SCRIBE_DRY_RUN_SERVER=http://127.0.0.1:8000/v1 SCRIBE_SRC=<repo> \
    SCRIBE_INPUT=<dataset dir> SCRIBE_WORKING=<out dir> SCRIBE_RUN=<scratch dir> python kaggle_run.py
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

TOKEN = "__TOKEN__"                    # replaced per run by the workflow
INPUT = Path(os.environ.get("SCRIBE_INPUT", "/kaggle/input"))
WORK = Path(os.environ.get("SCRIBE_WORKING", "/kaggle/working"))
RUN = Path(os.environ.get("SCRIBE_RUN", "/tmp/scribe-run"))     # Scribe's root: configs/, data/, digests/
SRC = Path(os.environ.get("SCRIBE_SRC", "/tmp/scribe-src"))
VLLM_LOG = Path(os.environ.get("SCRIBE_VLLM_LOG", "/tmp/vllm.log"))
DRY_RUN_SERVER = os.environ.get("SCRIBE_DRY_RUN_SERVER", "")
API = "http://127.0.0.1:8000/v1"
STARTED = time.monotonic()
NO_THINKING = {"chat_template_kwargs": {"enable_thinking": False}}

# Best first; the first one that fits the GPUs and answers a test request is used (from EnGuru-lite).
DEFAULT_MODELS = [
    {"name": "Qwen/Qwen3-30B-A3B-GPTQ-Int4", "min_gpu_mib": 28000, "max_model_len": 32768, "concurrency": 6},
    {"name": "Qwen/Qwen3-32B-AWQ", "min_gpu_mib": 28000, "max_model_len": 16384, "concurrency": 2},
    {"name": "Qwen/Qwen3-14B-AWQ", "min_gpu_mib": 14000, "max_model_len": 32768, "concurrency": 4},
]


def minutes() -> float:
    return round((time.monotonic() - STARTED) / 60, 1)


def log(message: str) -> None:
    print(f"[{minutes():5.1f} min] {message}", flush=True)


def on_kaggle() -> bool:
    return Path("/kaggle").exists() and not DRY_RUN_SERVER


def save_result(status: str, code: int = 0, **extra) -> None:
    WORK.mkdir(parents=True, exist_ok=True)
    (WORK / "result.json").write_text(json.dumps(
        {"status": status, "exit_code": code, "minutes": minutes(), "token": TOKEN, **extra}), encoding="utf-8")
    print(f"== {status} (exit {code}) ==", flush=True)


# ---- the job and its files ------------------------------------------------------------------------

def find_job() -> tuple[Path, dict] | None:
    """The dataset folder holding THIS run's job.json (matching TOKEN), or None."""
    for f in sorted(INPUT.rglob("job.json")):
        try:
            job = json.loads(f.read_text(encoding="utf-8"))
        except ValueError:
            continue
        if TOKEN == "__TOKEN__" or job.get("token") == TOKEN:
            return f.parent, job
    return None


def prepare_inputs(job_dir: Path) -> None:
    """Dataset files -> Scribe's working root: config.yaml to configs/, every other file to data/."""
    (RUN / "configs").mkdir(parents=True, exist_ok=True)
    (RUN / "data").mkdir(parents=True, exist_ok=True)
    shutil.copy(job_dir / "config.yaml", RUN / "configs" / "config.yaml")
    for f in job_dir.iterdir():
        if f.is_file() and f.name not in {"config.yaml", "job.json", "dataset-metadata.json"}:
            shutil.copy(f, RUN / "data" / f.name)


def collect_outputs() -> None:
    """Working root -> /kaggle/working: the saved state and the digest folder."""
    for sub in ("data", "digests"):
        if (RUN / sub).exists():
            shutil.copytree(RUN / sub, WORK / sub, dirs_exist_ok=True)
    for log_file in (WORK / "data").glob("*.log"):      # logs stay out of the saved state
        log_file.unlink()


def runtime_config(model: dict, base_url: str) -> None:
    """Point Scribe's own config at the model server that actually started."""
    import yaml
    path = RUN / "configs" / "config.yaml"
    cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
    cfg["delivery_method"] = ["markdown"]
    llm = {k: v for k, v in (cfg.get("llm") or {}).items()
           if k not in {"think", "keep_alive", "unload_after_run", "num_ctx"}}
    llm.update(provider="openai", base_url=base_url, model=model["name"],
               api_key_env="SCRIBE_LLM_KEY", extra_body=NO_THINKING)
    llm.setdefault("timeout_seconds", 600)
    cfg["llm"] = llm
    path.write_text(yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True), encoding="utf-8")


# ---- GPUs and the model server (adapted from EnGuru-lite's worker) --------------------------------

def list_gpus() -> list[dict]:
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total,compute_cap",
                              "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    gpus = []
    for line in out.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        try:
            gpus.append({"name": parts[0], "mib": int(float(parts[1])), "cc": float(parts[2])})
        except (ValueError, IndexError):
            continue
    return gpus


# ---- the saved downloads (built once by kaggle_cache.py, attached as notebook outputs) -------------

def find_cache(kind: str) -> tuple[Path, dict] | None:
    """An attached cache of this kind (model files or wheels), from its scribe-cache.json, or None."""
    for f in sorted(INPUT.rglob("scribe-cache.json")):
        try:
            marker = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if marker.get("kind") == kind:
            return f.parent, marker
    return None


def complete(folder: Path, files: dict) -> bool:
    """Every file the cache recorded is there with the same size (a cut-off save must not be used)."""
    if not files:
        return False
    for name, size in files.items():
        path = folder / name
        if not path.is_file() or path.stat().st_size != size:
            return False
    return True


def local_model(model: dict) -> str | None:
    """Folder of the attached model files when they are exactly this model, else None (download)."""
    found = find_cache("model")
    if not found:
        return None
    folder, marker = found
    if marker.get("name") != model["name"]:
        return None
    if not complete(folder / "model", marker.get("files", {})):
        log(f"Saved copy of {model['name']} is incomplete: downloading it instead")
        return None
    return str(folder / "model")


def vllm_command(model: dict, gpus: list[dict], path: str | None = None) -> list[str]:
    cmd = [sys.executable, "-m", "vllm.entrypoints.openai.api_server", "--model", path or model["name"],
           "--served-model-name", model["name"], "--max-model-len", str(model["max_model_len"]),
           "--gpu-memory-utilization", "0.90", "--host", "127.0.0.1", "--port", "8000",
           "--tensor-parallel-size", str(len(gpus)),
           "--max-num-seqs", str(max(4, 2 * model.get("concurrency", 4)))]
    if min(g["cc"] for g in gpus) < 8.0:                    # T4: no bfloat16
        cmd += ["--dtype", "half"]
    return cmd


def smoke_test(model: str) -> str | None:
    body = json.dumps({"model": model, "temperature": 0, "max_tokens": 50, **NO_THINKING,
                       "messages": [{"role": "user",
                                     "content": 'Answer with exactly this JSON: {"ok": true}'}]})
    req = urllib.request.Request(API + "/chat/completions", data=body.encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        answer = json.loads(urllib.request.urlopen(req, timeout=300).read())["choices"][0]["message"]["content"]
    except Exception as exc:  # noqa: BLE001
        return f"test request failed: {exc}"
    return None if "ok" in answer.lower() else f"unexpected answer: {answer[:200]}"


def stop_server(server) -> None:
    if server is not None and server.poll() is None:
        for sig, grace in ((signal.SIGTERM, 30), (signal.SIGKILL, 5)):
            try:
                os.killpg(server.pid, sig)
                server.wait(timeout=grace)
                break
            except (ProcessLookupError, PermissionError):
                break
            except subprocess.TimeoutExpired:
                continue
    if on_kaggle():
        for pattern in ("vllm.entrypoints", "VllmWorker", "ray::"):
            subprocess.run(["pkill", "-9", "-f", pattern], check=False, capture_output=True)


def start_server(model: dict, gpus: list[dict]):
    path = local_model(model)
    where = "from the saved copy" if path else "downloads the weights"
    log(f"Starting vLLM with {model['name']} on {len(gpus)} GPU(s) ({where})")
    server = subprocess.Popen(vllm_command(model, gpus, path), stdout=VLLM_LOG.open("w"),
                              stderr=subprocess.STDOUT, start_new_session=True)
    deadline = time.monotonic() + 40 * 60
    while time.monotonic() < deadline:
        if server.poll() is not None:
            raise RuntimeError("vLLM stopped while starting:\n" + VLLM_LOG.read_text()[-3000:])
        try:
            urllib.request.urlopen(API + "/models", timeout=5)
        except OSError:
            time.sleep(10)
            continue
        problem = smoke_test(model["name"])
        if problem:
            stop_server(server)
            raise RuntimeError(problem)
        log(f"Model ready: {model['name']}")
        return server
    stop_server(server)
    raise RuntimeError("vLLM did not become ready within 40 minutes")


def serve_best(models: list[dict], gpus: list[dict]):
    errors = []
    for model in models:
        try:
            return start_server(model, gpus), model
        except RuntimeError as exc:
            errors.append(f"{model['name']}: {str(exc)[-600:]}")
            log(f"{model['name']} could not run here; trying the next one. {str(exc)[-300:]}")
            stop_server(None)
            time.sleep(15)
            cache = Path(os.environ.get("HF_HOME", Path.home() / ".cache/huggingface")) / "hub"
            for folder in cache.glob(f"models--{model['name'].replace('/', '--')}"):
                shutil.rmtree(folder, ignore_errors=True)       # free the disk for the next model
    raise RuntimeError("No model could run on this GPU:\n" + "\n".join(errors))


# ---- the run ---------------------------------------------------------------------------------------

def run_scribe(limit_minutes: float) -> int:
    """`scribe run`, with the finished email captured to $SCRIBE_OUT/email.json instead of sent."""
    log(f"Running Scribe (time limit {limit_minutes:.0f} min)")
    env = {**os.environ, "SCRIBE_OUT": str(WORK), "SCRIBE_LLM_KEY": "local",
           "CUDA_VISIBLE_DEVICES": "",                         # embeddings on CPU: the GPUs belong to vLLM
           "HF_HOME": os.environ.get("HF_HOME", "/tmp/hf")}
    try:
        return subprocess.run([sys.executable, str(SRC / "deploy" / "run_capture.py")], cwd=RUN, env=env,
                              timeout=max(60, limit_minutes * 60)).returncode
    except subprocess.TimeoutExpired:
        log("Time limit reached: stopping")
        return 3


def install(job: dict) -> None:
    if not SRC.exists():
        subprocess.run(["git", "clone", job["repo"], str(SRC)], check=True)   # this repository (set by the workflow)
    if job.get("sha"):
        subprocess.run(["git", "-C", str(SRC), "checkout", "-q", job["sha"]], check=True)
    found = find_cache("wheels")
    if found and found[1].get("vllm_version") == job["vllm_version"]:
        import tomllib                       # today's requirements: a wheel missing -> download instead
        deps = tomllib.loads((SRC / "pyproject.toml").read_text(encoding="utf-8"))["project"]["dependencies"]
        log(f"Installing vLLM {job['vllm_version']} and Scribe from the saved wheels")
        offline = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--no-index",
                                  "--find-links", str(found[0] / "wheels"),
                                  f"vllm=={job['vllm_version']}", *deps])
        if offline.returncode == 0:
            subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--no-deps", "-e", str(SRC)],
                           check=True)
            return
        log("The saved wheels did not install here: downloading instead")
    log(f"Installing vLLM {job['vllm_version']} and Scribe (a few minutes)")
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", f"vllm=={job['vllm_version']}",
                    "-e", str(SRC)], check=True)


def main() -> None:
    WORK.mkdir(parents=True, exist_ok=True)
    found = find_job()
    if found is None:
        save_result("failed", 2, error="no job.json for this run's token: Kaggle gave this session an "
                                       "older dataset version; run the workflow again")
        return
    job_dir, job = found
    prepare_inputs(job_dir)
    max_minutes = float(job.get("max_minutes", 100))
    server = None
    try:
        if DRY_RUN_SERVER:                                      # rehearsal: no GPU, no vLLM, no install
            model, base_url = {"name": os.environ.get("SCRIBE_DRY_RUN_MODEL", "dry-run")}, DRY_RUN_SERVER
        else:
            gpus = list_gpus()
            total = sum(g["mib"] for g in gpus)
            models = [m for m in job.get("models") or DEFAULT_MODELS if total >= m.get("min_gpu_mib", 0)]
            if not models:
                got = ", ".join(f"{g['name']} ({g['mib']} MiB)" for g in gpus) or "no GPU"
                raise RuntimeError(f"Kaggle gave this session {got}: too small. It needs 'GPU T4 x2'.")
            log("GPUs: " + "; ".join(f"{g['name']} {g['mib']} MiB" for g in gpus))
            install(job)
            log("Installed")
            server, model = serve_best(models, gpus)
            base_url = API
        runtime_config(model, base_url)
        code = run_scribe(max_minutes - minutes() - 5)
    finally:
        stop_server(server)
    collect_outputs()
    save_result("ok" if code == 0 else "failed", code, model=model["name"])


def finish() -> None:
    if VLLM_LOG.exists():
        (WORK / "vllm.log.txt").write_text(VLLM_LOG.read_text(errors="replace")[-20000:], encoding="utf-8")
    if on_kaggle():
        stop_server(None)
        log("Ending the Kaggle session (frees the GPUs)")
        sys.stdout.flush()
        os._exit(0)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:                                    # always leave a result.json behind
        print(f"ERROR: {exc}", file=sys.stderr)
        save_result("failed", 1, error=str(exc)[-2000:])
    finally:
        finish()
