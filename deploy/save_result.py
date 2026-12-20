"""
save_result.py — after the email went out, save the day's digest to the PRIVATE repository
anandulle/research-results, where Research Runner shows it (runs in GitHub Actions).

    python deploy/save_result.py out/

Writes scribe/daily-digest-YYYY-MM-DD[-smoke]/ with:
    email.html    the email exactly as sent (card layout)
    *.md          the day's folder: README (top papers) and every new paper ranked, per topic
    <zip>         the same folder zipped (what the email attaches)
    meta.json     date, subject, smoke test or not

Uses the deploy key in $RESULTS_DEPLOY_KEY (it can write to that one repository only). Without it, or if
anything fails, it only says so: the email already went out, so the digest is never lost.
Exit code is always 0 (saving to the website must not stop the seen-papers database from being saved).
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

RESULTS_REPO = "git@github.com:anandulle/research-results.git"


def result_folder(out: Path, dest: Path, smoke: bool) -> Path | None:
    """The day's digest as Research Runner shows it, or None when nothing was sent (no new papers)."""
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
        "day": day.name if day else "", "finished": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
        indent=1), encoding="utf-8")
    return dest


def _same_digest(saved: Path, new: Path) -> bool:
    """Is this the same digest again (re-saved after a retry), not a different run of the same day?"""
    try:
        return (saved / "email.html").read_bytes() == (new / "email.html").read_bytes()
    except OSError:
        return False


def save(folder: Path, where: str, key: str, message: str, attempts: int = 3) -> None:
    """Push folder to <where> in research-results (rebase and retry: EnGuru-lite may push at the same time)."""
    with tempfile.TemporaryDirectory() as tmp:
        key_file = Path(tmp) / "key"
        key_file.write_text(key.strip() + "\n", encoding="utf-8")
        key_file.chmod(0o600)
        env = {**os.environ, "GIT_SSH_COMMAND": f"ssh -i {key_file} -o IdentitiesOnly=yes "
                                                "-o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=/dev/null"}
        repo = Path(tmp) / "repo"

        def git(*a, check=True):
            return subprocess.run(["git", "-C", str(repo), *a], env=env, check=check, capture_output=True, text=True)
        subprocess.run(["git", "clone", "-q", "--depth", "1", RESULTS_REPO, str(repo)], env=env, check=True,
                       capture_output=True, text=True)
        git("config", "user.name", "research-bot")
        git("config", "user.email", "research-bot@users.noreply.github.com")
        target = repo / where
        n = 2
        while target.exists() and not _same_digest(target, folder):   # another run of the same day: keep both
            target = repo / f"{where}-{n}"
            n += 1
        where = target.relative_to(repo).as_posix()
        shutil.rmtree(target, ignore_errors=True)
        shutil.copytree(folder, target)
        git("add", "-A", where)
        if git("diff", "--cached", "--quiet", check=False).returncode == 0:
            return                                    # identical to what is saved already
        git("commit", "-q", "-m", message)
        for i in range(attempts):
            if git("push", "-q", "origin", "HEAD", check=False).returncode == 0:
                return
            if i + 1 < attempts:                      # someone else pushed first: replay on top and retry
                time.sleep(3 * (i + 1))
                if git("pull", "-q", "--rebase", "origin", "HEAD", check=False).returncode != 0:
                    git("rebase", "--abort", check=False)
                    break
        raise RuntimeError("could not push to research-results")


def main(out: Path) -> int:
    key = os.environ.get("RESULTS_DEPLOY_KEY", "")
    if not key.strip():
        print("No RESULTS_DEPLOY_KEY: not saved to Research Runner (the email went out).")
        return 0
    smoke = os.environ.get("SMOKE", "") == "true"
    with tempfile.TemporaryDirectory() as tmp:
        folder = result_folder(out, Path(tmp) / "digest", smoke)
        if folder is None:
            print("Nothing was sent today (no new papers): nothing to save.")
            return 0
        day = json.loads((folder / "meta.json").read_text(encoding="utf-8"))["day"] or time.strftime("daily-digest-%Y-%m-%d")
        name = day + ("-smoke" if smoke else "")
        try:
            save(folder, f"scribe/{name}", key, f"scribe: {name}")
        except Exception as exc:  # noqa: BLE001 - the email is the delivery; this is a copy
            print(f"Could not save to research-results ({type(exc).__name__}); the email went out.")
            return 0
    print(f"Saved to research-results: scribe/{name} (Research Runner → Results)")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1] if len(sys.argv) > 1 else "out")))
