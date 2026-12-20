"""
save_result.py - what Scribe keeps between daily runs (runs in GitHub Actions).

    python deploy/save_result.py out/                  save today's digest: scribe/daily-digest-<day>[-smoke]/
    python deploy/save_result.py --load-state state/   the seen-papers history -> state/data/ (before the run)
    python deploy/save_result.py --save-state out/     out/data/ -> the history (after the digest was delivered)

Two ways to keep things, chosen by what is set:

  * Same repository (the default; no deploy key): only the seen-papers history is kept, on the branch
    `scribe-state` of the Scribe repository itself, pushed with the workflow's own $GITHUB_TOKEN. The digest is not
    stored; the email step sends it. In a public repository that branch is public (paper URLs, titles,
    summaries and your topic names; never keys, passwords or email addresses).
  * A separate PRIVATE results repository: $RESULTS_REPO (owner/name; default <owner>/research-results), written
    with the deploy key in $RESULTS_DEPLOY_KEY, which can reach that one repository only. It holds the history AND
    each digest, and its publisher locks the digest and emails a link and a one-time code, so the digest is
    emailed from here only if saving fails.

$GITHUB_OUTPUT gets saved=true|false for the next step: the email step runs unless saved=true.
"""

import argparse
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

RESULTS_REPO = None          # tests point this at a local repository
STATE = "state/scribe/data"  # the seen-papers history, inside the results repository
SAME_REPO = False            # set by main(): no deploy key, history kept on a branch of the Scribe repository
SAME_REPO_BRANCH = "scribe-state"
SAME_REPO_STATE = "data"     # the history's folder on that branch


def same_repo_possible() -> bool:
    """In Actions with a token for this repository, and no separate results repository configured."""
    return bool(os.environ.get("GITHUB_TOKEN") and os.environ.get("GITHUB_REPOSITORY")
                and not os.environ.get("RESULTS_REPO") and not RESULTS_REPO)


def state_dir() -> str:
    return SAME_REPO_STATE if SAME_REPO else STATE


def results_url() -> str:
    if RESULTS_REPO:
        return RESULTS_REPO
    if SAME_REPO:
        return f"https://x-access-token:{os.environ['GITHUB_TOKEN']}@github.com/{os.environ['GITHUB_REPOSITORY']}.git"
    repo = os.environ.get("RESULTS_REPO") or f"{os.environ.get('GITHUB_REPOSITORY_OWNER', '')}/research-results"
    return f"git@github.com:{repo}.git"


def known_hosts(path: Path) -> str:
    """GitHub's SSH host keys, read from its API over verified HTTPS: a push can only ever reach GitHub."""
    import urllib.request
    keys = json.loads(urllib.request.urlopen("https://api.github.com/meta", timeout=30).read())["ssh_keys"]
    path.write_text("".join(f"github.com {k}\n" for k in keys), encoding="utf-8")
    return f"-o StrictHostKeyChecking=yes -o UserKnownHostsFile={path}"


@contextlib.contextmanager
def checkout(key: str):
    """A fresh shallow clone of the results repository (or the history branch), and a git() for it."""
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ)
        if key.strip():
            key_file = Path(tmp) / "key"
            key_file.write_text(key.strip() + "\n", encoding="utf-8")
            key_file.chmod(0o600)
            env["GIT_SSH_COMMAND"] = f"ssh -i {key_file} -o IdentitiesOnly=yes {known_hosts(Path(tmp) / 'known_hosts')}"
        repo = Path(tmp) / "repo"

        def git(*a, check=True):
            return subprocess.run(["git", "-C", str(repo), *a], env=env, check=check, capture_output=True, text=True)
        if SAME_REPO:        # the history branch; the first run has none yet, so start an empty one
            cloned = subprocess.run(["git", "clone", "-q", "--depth", "1", "--branch", SAME_REPO_BRANCH,
                                     results_url(), str(repo)], env=env, capture_output=True, text=True)
            if cloned.returncode != 0:
                subprocess.run(["git", "clone", "-q", "--depth", "1", results_url(), str(repo)], env=env,
                               check=True, capture_output=True, text=True)
                git("checkout", "-q", "--orphan", SAME_REPO_BRANCH)
                git("rm", "-rfq", ".", check=False)
        else:
            subprocess.run(["git", "clone", "-q", "--depth", "1", results_url(), str(repo)], env=env, check=True,
                           capture_output=True, text=True)
        git("config", "user.name", "research-bot")
        git("config", "user.email", "research-bot@users.noreply.github.com")
        yield repo, git


def commit_and_push(git, paths: list[str], message: str, attempts: int = 3) -> bool:
    """True if pushed, False if there was nothing to commit."""
    git("add", "-A", *paths)
    if git("diff", "--cached", "--quiet", check=False).returncode == 0:
        return False
    git("commit", "-q", "-m", message)
    for i in range(attempts):
        if git("push", "-q", "origin", "HEAD", check=False).returncode == 0:
            return True
        if i + 1 < attempts:                          # someone else pushed first: replay on top and retry
            time.sleep(3 * (i + 1))
            if git("pull", "-q", "--rebase", "origin", "HEAD", check=False).returncode != 0:
                git("rebase", "--abort", check=False)
                break
    raise RuntimeError("could not push to the results repository")


# ---- the digest -------------------------------------------------------------------------------------------

def result_folder(out: Path, dest: Path, smoke: bool) -> Path | None:
    """The day's digest as it is kept, or None when nothing was sent (no new papers)."""
    email_file = out / "email.json"
    if not email_file.is_file():
        return None
    mail = json.loads(email_file.read_text(encoding="utf-8"))
    dest.mkdir(parents=True, exist_ok=True)
    if mail.get("html"):
        (dest / "email.html").write_text(mail["html"], encoding="utf-8")
    days = sorted((out / "digests").glob("*/*/daily-digest-*"), key=lambda p: p.name)
    day = next((d for d in reversed(days) if d.is_dir()), None)
    if day is not None:
        for f in sorted(day.iterdir()):
            if f.is_file() and f.suffix in {".md", ".html"} and f.name != "digest.html":
                shutil.copy(f, dest / f.name)
    if mail.get("zip") and (out / mail["zip"]).is_file():
        shutil.copy(out / mail["zip"], dest / mail["zip"])
    (dest / "meta.json").write_text(json.dumps({
        "project": "scribe", "subject": mail.get("subject", ""), "smoke": smoke, "status": "done",
        "run_id": os.environ.get("GITHUB_RUN_ID", ""), "day": day.name if day else "",
        "finished": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, indent=1), encoding="utf-8")
    return dest


def _same_digest(saved: Path, new: Path) -> bool:
    """Is this the same digest again (re-saved after a retry), not a different run of the same day?"""
    try:
        return (saved / "email.html").read_bytes() == (new / "email.html").read_bytes()
    except OSError:
        return False


def save(folder: Path, where: str, key: str, message: str) -> str:
    """Save folder at <where> (a second digest of the same day gets -2, -3 ...); returns where it went."""
    with checkout(key) as (repo, git):
        target, n = repo / where, 2
        while target.exists() and not _same_digest(target, folder):
            target, n = repo / f"{where}-{n}", n + 1
        where = target.relative_to(repo).as_posix()
        shutil.rmtree(target, ignore_errors=True)
        shutil.copytree(folder, target)
        commit_and_push(git, [where], message)
    return where


def check_result(out: Path) -> str | None:
    """Why this output must not be saved (a failed or stale Kaggle run), or None when it is this run's and fine."""
    try:
        result = json.loads((out / "result.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "the Kaggle run left no result.json (it did not finish)"
    expected = os.environ.get("TOKEN", "")
    if expected and result.get("token") != expected:
        return "the Kaggle output is from an earlier run, not this one"
    if result.get("status") != "ok":
        return f"the Kaggle run failed (exit {result.get('exit_code')})"
    return None


def save_digest(out: Path, key: str) -> bool:
    problem = check_result(out)
    if problem:
        raise RuntimeError(problem)
    smoke = os.environ.get("SMOKE", "") == "true"
    with tempfile.TemporaryDirectory() as tmp:
        folder = result_folder(out, Path(tmp) / "digest", smoke)
        if folder is None:
            print("No new papers today: nothing to save or send.")
            return True                                # nothing to deliver is not a failure
        day = json.loads((folder / "meta.json").read_text(encoding="utf-8"))["day"] or time.strftime("daily-digest-%Y-%m-%d")
        where = save(folder, f"scribe/{day}{'-smoke' if smoke else ''}", key, "scribe: digest")
    print(f"Saved the digest ({where}); the publisher emails the link and code.")
    return True



# ---- the seen-papers history ------------------------------------------------------------------------------

def load_state(dest: Path, key: str) -> int:
    """Copy the saved history into dest/data (an empty start if there is none yet)."""
    (dest / "data").mkdir(parents=True, exist_ok=True)
    with checkout(key) as (repo, _git):
        src = repo / state_dir()
        files = [f for f in src.glob("*") if f.is_file()] if src.is_dir() else []
        for f in files:
            shutil.copy(f, dest / "data" / f.name)
    print(f"Loaded the seen-papers history ({len(files)} files)." if files else "No history yet: a fresh start.")
    return 0


def save_state(out: Path, key: str) -> int:
    files = [f for f in (out / "data").glob("*") if f.is_file() and f.suffix != ".log"] if (out / "data").is_dir() else []
    if not files:
        print("No history to save.")
        return 0
    with checkout(key) as (repo, git):
        shutil.rmtree(repo / state_dir(), ignore_errors=True)
        (repo / state_dir()).mkdir(parents=True)
        for f in files:
            shutil.copy(f, repo / state_dir() / f.name)
        commit_and_push(git, [state_dir()], "scribe: seen-papers history")
    print(f"Saved the seen-papers history ({len(files)} files).")
    return 0


# ---- the command -------------------------------------------------------------------------------------------

def _output(name: str, value: str) -> None:
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(f"{name}={value}\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("folder", type=Path)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--load-state", action="store_true")
    mode.add_argument("--save-state", action="store_true")
    args = ap.parse_args(argv)
    global SAME_REPO
    key = os.environ.get("RESULTS_DEPLOY_KEY", "")
    if not key.strip() and same_repo_possible():
        SAME_REPO = True
    elif not key.strip() and not RESULTS_REPO:
        print("No place to keep the history: set RESULTS_DEPLOY_KEY (private results repository), or run in "
              "GitHub Actions with a GITHUB_TOKEN (see deploy/SETUP.txt).", file=sys.stderr)
        _output("saved", "false")
        return 1 if (args.load_state or args.save_state) else 0
    if args.load_state:
        return load_state(args.folder, key)
    if args.save_state:
        return save_state(args.folder, key)
    problem = check_result(args.folder)
    if problem:                                   # nothing to deliver: fail loudly (no green run without a digest)
        print(f"ERROR: {problem}.", file=sys.stderr)
        _output("saved", "true")                  # do not email an old or failed output as today's
        return 1
    if SAME_REPO:                                 # the history is kept in this repository; the digest is emailed
        sent = (args.folder / "email.json").is_file()
        print("Digests are not stored in the Scribe repository: the email carries it." if sent
              else "No new papers today: nothing to save or send.")
        _output("saved", "false" if sent else "true")
        return 0
    try:
        saved = save_digest(args.folder, key)
    except Exception as exc:  # noqa: BLE001 - the next step emails the digest instead
        print(f"Could not save the digest ({type(exc).__name__}); it will be emailed instead.")
        saved = False
    _output("saved", "true" if saved else "false")
    return 0


if __name__ == "__main__":
    sys.exit(main())
