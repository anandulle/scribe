"""The web app's browser-side sealed box (app/sealedbox.js) must be byte-compatible with libsodium.

A headless Chromium-family browser (Edge or Chrome) seals messages under a PyNaCl public key; PyNaCl opens them.
Skipped when no such browser is installed (set SCRIBE_BROWSER to its path to force one).
"""

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

nacl_public = pytest.importorskip("nacl.public")

APP = Path(__file__).resolve().parent.parent / "app"


def find_browser() -> str | None:
    if os.environ.get("SCRIBE_BROWSER") and Path(os.environ["SCRIBE_BROWSER"]).exists():
        return os.environ["SCRIBE_BROWSER"]
    for name in ("msedge", "microsoft-edge", "google-chrome", "chrome", "chromium", "chromium-browser"):
        if shutil.which(name):
            return shutil.which(name)
    roots = [os.environ.get(v, "") for v in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA")]
    for root in filter(None, roots):
        for rel in ("Microsoft/Edge/Application/msedge.exe", "Google/Chrome/Application/chrome.exe"):
            if (Path(root) / rel).exists():
                return str(Path(root) / rel)
    for path in ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                 "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"):
        if Path(path).exists():
            return path
    return None


BROWSER = find_browser()
pytestmark = pytest.mark.skipif(BROWSER is None, reason="no Edge/Chrome found (set SCRIBE_BROWSER)")

PAGE = """<!doctype html><meta charset="utf-8"><pre id="out">pending</pre>
<script src="{app}/vendor/nacl-fast.min.js"></script>
<script src="{app}/vendor/blake2b-browser.js"></script>
<script src="{app}/sealedbox.js"></script>
<script>
var cases = {cases};
var out = {{ sealed: [], again: null, errors: [] }};
try {{
  cases.messages.forEach(function (m) {{ out.sealed.push(ScribeCrypto.sealedBoxBase64(cases.pk, m)); }});
  out.again = [ScribeCrypto.sealedBoxBase64(cases.pk, 'same'), ScribeCrypto.sealedBoxBase64(cases.pk, 'same')];
  cases.badKeys.forEach(function (k) {{
    try {{ ScribeCrypto.sealedBoxBase64(k, 'x'); out.errors.push('NO ERROR'); }}
    catch (e) {{ out.errors.push(String(e.message)); }}
  }});
}} catch (e) {{ out.fatal = String(e && e.stack || e); }}
document.getElementById('out').textContent = JSON.stringify(out);
</script>"""


def run_in_browser(cases: dict) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        page = Path(tmp) / "t.html"
        page.write_text(PAGE.format(app=APP.as_uri(), cases=json.dumps(cases)), encoding="utf-8")
        cmd = [BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
               f"--user-data-dir={Path(tmp) / 'profile'}", "--virtual-time-budget=8000", "--dump-dom", page.as_uri()]
        if sys.platform != "win32":                      # CI runners are Linux containers: Chrome needs these there
            cmd[1:1] = ["--no-sandbox", "--disable-dev-shm-usage"]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
        try:
            dom, _ = proc.communicate(timeout=90)
        finally:
            if proc.poll() is None:                      # never leave a browser running
                if sys.platform == "win32":
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
                else:
                    proc.kill()
                proc.wait(timeout=15)
    start = dom.index('<pre id="out">') + len('<pre id="out">')
    text = dom[start:dom.index("</pre>", start)]
    text = text.replace("&quot;", '"').replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    return json.loads(text)


MESSAGES = ["hello", "ñ—é ünïcødé 日本語", "", "x" * 5000, 'quotes " and \\ and \n newline']


@pytest.fixture(scope="module")
def browser_result():
    sk = nacl_public.PrivateKey.generate()
    pk_b64 = base64.b64encode(bytes(sk.public_key)).decode()
    bad = [base64.b64encode(b"short").decode(), base64.b64encode(b"x" * 64).decode(), "not base64 !!!"]
    result = run_in_browser({"pk": pk_b64, "messages": MESSAGES, "badKeys": bad})
    assert "fatal" not in result, result.get("fatal")
    return sk, result


def test_libsodium_opens_what_the_browser_sealed(browser_result):
    sk, result = browser_result
    box = nacl_public.SealedBox(sk)
    assert len(result["sealed"]) == len(MESSAGES)
    for message, sealed in zip(MESSAGES, result["sealed"], strict=True):
        assert box.decrypt(base64.b64decode(sealed)).decode("utf-8") == message


def test_every_seal_is_different_even_for_the_same_message(browser_result):
    sk, result = browser_result
    a, b = result["again"]
    assert a != b
    box = nacl_public.SealedBox(sk)
    assert box.decrypt(base64.b64decode(a)) == box.decrypt(base64.b64decode(b)) == b"same"


def test_a_bad_public_key_is_refused_with_a_clear_message(browser_result):
    _sk, result = browser_result
    assert all(e != "NO ERROR" for e in result["errors"])
    assert "32 bytes" in result["errors"][0] and "32 bytes" in result["errors"][1]
    assert "base64" in result["errors"][2]


def test_a_different_key_cannot_open_it(browser_result):
    _sk, result = browser_result
    other = nacl_public.SealedBox(nacl_public.PrivateKey.generate())
    with pytest.raises(Exception):  # noqa: B017 - nacl raises CryptoError
        other.decrypt(base64.b64decode(result["sealed"][0]))


def test_no_network_calls_in_the_app_crypto_files():
    forbidden = ("fetch(", "XMLHttpRequest", "import(", "WebSocket", "sendBeacon", "http://", "https://")
    files = [APP / "sealedbox.js", APP / "vendor" / "blake2b-browser.js", APP / "vendor" / "nacl-fast.min.js"]
    for f in files:
        text = f.read_text(encoding="utf-8")
        for needle in forbidden:
            if needle in text:
                # comments and licence URLs are fine; a real call is not: show the offending line
                lines = [ln.strip() for ln in text.splitlines() if needle in ln]
                assert all(ln.startswith(("*", "/*", "//")) for ln in lines), f"{f.name}: {needle}: {lines[:2]}"
