"""Checks on the no-install web app (app/): static safety rules, JS syntax, and behaviour in a headless browser.

* index.html / app.js are checked as text: strict CSP, no external scripts, no unsafe DOM writes, every element
  id the script uses exists, scripts load in the right order.
* cron.js must give the same cron line as scribe.cloud.cron_for / patch_workflow.
* app.js's launch() is run against a fake GitHub (a stub fetch) so no network is used: first-time setup stores
  six secrets, two variables, the schedule and starts a run; an existing configuration is left untouched.
* buildConfig() must agree with the local setup page's config for the same answers.

Browser-based tests are skipped when no Edge/Chrome is installed (set SCRIBE_BROWSER to force one).
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from scribe import cloud, setup_ui

APP = Path(__file__).resolve().parent.parent / "app"
HTML = (APP / "index.html").read_text(encoding="utf-8")
APP_JS = (APP / "app.js").read_text(encoding="utf-8")
CRON_JS = (APP / "cron.js").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------------------------------------
# Static checks
# ---------------------------------------------------------------------------------------------------------

def test_html_has_a_strict_content_security_policy():
    m = re.search(r'http-equiv="Content-Security-Policy"\s+content="([^"]+)"', HTML)
    assert m, "no CSP meta tag"
    csp = m.group(1)
    assert "default-src 'none'" in csp
    assert "script-src 'self'" in csp and "unsafe-inline" not in csp.split("style-src")[0]
    assert "connect-src https://api.github.com" in csp
    assert "unsafe-eval" not in csp


def test_html_loads_nothing_from_the_network_and_has_no_inline_script():
    for tag in re.findall(r"<script\b[^>]*>", HTML):
        src = re.search(r'src="([^"]+)"', tag)
        assert src, f"inline script: {tag}"
        assert not re.match(r"(?i)(https?:)?//", src.group(1)), f"external script: {tag}"
    assert not re.search(r"<link\b[^>]*\bhref=", HTML, re.I)
    assert not re.search(r"\son[a-z]+\s*=", HTML, re.I), "inline event handler"
    for tag in re.findall(r"<a\b[^>]*>", HTML):
        if 'target="_blank"' in tag:
            assert "noopener" in tag and "noreferrer" in tag, tag


def test_scripts_load_in_dependency_order():
    srcs = re.findall(r'<script src="([^"]+)"', HTML)
    assert srcs == ["vendor/nacl-fast.min.js", "vendor/blake2b-browser.js", "sealedbox.js", "cron.js", "app.js"]
    for src in srcs:
        assert (APP / src).is_file(), src


@pytest.mark.parametrize("name", ["app.js", "cron.js"])
def test_no_unsafe_dom_or_logging(name):
    text = (APP / name).read_text(encoding="utf-8")
    for bad in (".innerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert bad not in text, f"{name} uses {bad}"
    assert not re.search(r"console\.\w+\(", text), f"{name} writes to the console"
    assert "http://" not in text
    assert set(re.findall(r"https://[\w.-]+", text)) <= {"https://api.github.com", "https://github.com", "https://www.ebi.ac.uk", "https://doi.org", "https://pubmed.ncbi.nlm.nih.gov"}


def test_every_id_the_script_uses_exists_in_the_page():
    used = set(re.findall(r'\$\("([\w-]+)"\)', APP_JS)) | set(re.findall(r'getElementById\("([\w-]+)"\)', APP_JS))
    present = set(re.findall(r'\bid="([\w-]+)"', HTML))
    assert used, "found no ids (pattern out of date?)"
    assert used <= present, f"missing from index.html: {sorted(used - present)}"
    assert len(re.findall(r'\bid="([\w-]+)"', HTML)) == len(present), "duplicate ids"


def test_all_seven_day_boxes_exist():
    days = re.findall(r'name="run_day" id="day_\w+" value="(\w+)"', HTML)
    assert days == ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


@pytest.mark.parametrize("name", ["app.js", "cron.js"])
def test_javascript_parses(name):
    esprima = pytest.importorskip("esprima")
    esprima.parseScript((APP / name).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------------------------------------
# A headless browser
# ---------------------------------------------------------------------------------------------------------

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
needs_browser = pytest.mark.skipif(BROWSER is None, reason="no Edge/Chrome found (set SCRIBE_BROWSER)")

PAGE = """<!doctype html><meta charset="utf-8"><pre id="out">pending</pre>
<script src="{app}/cron.js"></script>
<script src="{app}/app.js"></script>
<script>
var OUT = {{}};
(async function () {{
  try {{
{body}
  }} catch (e) {{ OUT.fatal = String(e && e.stack || e); }}
  document.getElementById('out').textContent = JSON.stringify(OUT);
}})();
</script>"""


def run_in_browser(body: str) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        page = Path(tmp) / "t.html"
        page.write_text(PAGE.format(app=APP.as_uri(), body=body), encoding="utf-8")
        cmd = [BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
               f"--user-data-dir={Path(tmp) / 'profile'}", "--virtual-time-budget=20000", "--dump-dom", page.as_uri()]
        if sys.platform != "win32":                      # CI runners are Linux containers: Chrome needs these there
            cmd[1:1] = ["--no-sandbox", "--disable-dev-shm-usage"]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
        try:
            dom, _ = proc.communicate(timeout=120)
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
    result = json.loads(text)
    assert "fatal" not in result, result.get("fatal")
    return result


# ---------------------------------------------------------------------------------------------------------
# cron.js == cloud.cron_for
# ---------------------------------------------------------------------------------------------------------

def _instant(tz: str, y: int, mo: int, d: int) -> datetime:
    return datetime(y, mo, d, 12, 0, tzinfo=ZoneInfo(tz))


CRON_CASES = [
    ("09:00", "Asia/Kolkata", ["mon", "tue", "wed", "thu", "fri"], (2026, 1, 15)),
    ("03:00", "Asia/Kolkata", ["mon", "fri"], (2026, 1, 15)),          # UTC falls on the previous weekday
    ("06:30", "Asia/Kathmandu", ["sun"], (2026, 6, 1)),                # UTC+5:45
    ("23:30", "America/New_York", ["mon", "sat"], (2026, 1, 15)),      # UTC falls on the next weekday
    ("23:30", "America/New_York", ["mon", "sat"], (2026, 7, 15)),      # daylight saving
    ("08:15", "Europe/London", ["sat", "sun", "mon"], (2026, 7, 15)),
    ("00:05", "Pacific/Auckland", ["mon", "tue", "wed", "thu", "fri", "sat", "sun"], (2026, 12, 1)),
    ("7:00", "Australia/Adelaide", ["thu"], (2026, 3, 10)),             # UTC+10:30 (summer time)
    ("09:00", "UTC", ["wed"], (2026, 5, 5)),
]


@needs_browser
def test_cron_js_gives_the_same_answers_as_python():
    expected, args = [], []
    for time_text, tz, days, (y, mo, d) in CRON_CASES:
        cron, words = cloud.cron_for(time_text, tz, days, today=_instant(tz, y, mo, d))
        expected.append({"cron": cron, "words": words})
        args.append([time_text, tz, days, _instant(tz, y, mo, d).timestamp() * 1000])
    body = f"""
    var cases = {json.dumps(args)};
    OUT.got = cases.map(function (c) {{ return ScribeCron.cronFor(c[0], c[1], c[2], c[3]); }});
    OUT.errors = [
      ['25:00', 'UTC', ['mon']], ['09:00', 'Mars/Base', ['mon']], ['09:00', 'UTC', []], ['9am', 'UTC', ['mon']]
    ].map(function (c) {{ try {{ ScribeCron.cronFor(c[0], c[1], c[2]); return 'NO ERROR'; }} catch (e) {{ return e.message; }} }});
    var wf = 'on:\\n  schedule:\\n    - cron: "30 3 * * 1-5"   # c\\n  other: 1\\n';
    OUT.patched = ScribeCron.patchWorkflow(wf, '5 4 * * 0');
    OUT.read = ScribeCron.readCron(wf);
    try {{ ScribeCron.patchWorkflow('on: push', '1 1 * * *'); OUT.nosched = 'NO ERROR'; }}
    catch (e) {{ OUT.nosched = e.message; }}
    """
    out = run_in_browser(body)
    assert out["got"] == expected
    for message, probe in zip(out["errors"], [("25:00", "UTC", ["mon"]), ("09:00", "Mars/Base", ["mon"]),
                                              ("09:00", "UTC", []), ("9am", "UTC", ["mon"])], strict=True):
        with pytest.raises(cloud.CloudError) as err:
            cloud.cron_for(*probe)
        assert message == str(err.value)
    wf = 'on:\n  schedule:\n    - cron: "30 3 * * 1-5"   # c\n  other: 1\n'
    assert out["patched"] == cloud.patch_workflow(wf, "5 4 * * 0")
    assert out["read"] == "30 3 * * 1-5"
    assert "no schedule line" in out["nosched"]


# ---------------------------------------------------------------------------------------------------------
# launch() against a fake GitHub
# ---------------------------------------------------------------------------------------------------------

FAKE_GITHUB = r"""
var WF = 'on:\n  schedule:\n    - cron: "30 3 * * 1-5"      # old\n  workflow_dispatch:\n';
function makeGitHub(preconfigured) {
  var st = { repo: preconfigured, secrets: preconfigured ? ['KAGGLE_USERNAME','KAGGLE_KEY','SMTP_PASSWORD',
             'SCRIBE_EMAIL_FROM','SCRIBE_EMAIL_TO','SCRIBE_CONFIG'] : [], vars: preconfigured ? {ENABLE_DIGEST: 'true'} : {},
             wf: WF, log: [], sealed: {}, dispatched: null, wfPut: null };
  var up = 'anandulle/scribe', me = 'alice/scribe';
  function res(status, data, headers) {
    return { status: status, headers: { get: function (k) { return (headers || {})[k] || null; } },
             text: function () { return Promise.resolve(data === undefined ? '' : JSON.stringify(data)); } };
  }
  st.fetch = function (url, init) {
    var method = (init && init.method) || 'GET', u = new URL(url), path = u.pathname, body = init && init.body ? JSON.parse(init.body) : null;
    st.log.push(method + ' ' + path);
    if (url.indexOf('https://api.github.com/') !== 0) { throw new Error('call outside api.github.com: ' + url); }
    if (init.headers.Authorization !== 'Bearer tok123') { return Promise.resolve(res(401, {message: 'Bad credentials'})); }
    var m;
    if (path === '/user') { return Promise.resolve(res(200, {login: 'alice'}, {'X-OAuth-Scopes': 'repo, workflow'})); }
    if (path === '/repos/' + me) { return Promise.resolve(st.repo ? res(200, {default_branch: 'main', private: false}) : res(404, {message: 'Not Found'})); }
    if (path === '/repos/' + up + '/forks') { st.repo = true; return Promise.resolve(res(202, {})); }
    if (path === '/repos/' + me + '/merge-upstream') { return Promise.resolve(res(200, {})); }
    if (path === '/repos/' + me + '/actions/permissions') { return Promise.resolve(res(204)); }
    if (path === '/repos/' + me + '/actions/workflows') {
      return Promise.resolve(res(200, {workflows: [{id: 7, path: '.github/workflows/daily-digest.yml', state: 'active'}]})); }
    if (path === '/repos/' + me + '/actions/secrets/public-key') { return Promise.resolve(res(200, {key: 'QUJD', key_id: 'kid1'})); }
    if (path === '/repos/' + me + '/actions/secrets') {
      return Promise.resolve(res(200, {secrets: st.secrets.map(function (n) { return {name: n}; })})); }
    if ((m = /\/actions\/secrets\/(\w+)$/.exec(path)) && method === 'PUT') {
      if (body.key_id !== 'kid1') { return Promise.resolve(res(422, {message: 'bad key id'})); }
      st.sealed[m[1]] = body.encrypted_value; if (st.secrets.indexOf(m[1]) < 0) { st.secrets.push(m[1]); }
      return Promise.resolve(res(201)); }
    if ((m = /\/actions\/variables\/(\w+)$/.exec(path))) {
      if (method === 'GET') { return Promise.resolve(m[1] in st.vars ? res(200, {name: m[1], value: st.vars[m[1]]}) : res(404, {message: 'Not Found'})); }
      if (method === 'PATCH') { st.vars[m[1]] = body.value; return Promise.resolve(res(204)); } }
    if (path === '/repos/' + me + '/actions/variables' && method === 'POST') { st.vars[body.name] = body.value; return Promise.resolve(res(201)); }
    if (path === '/repos/' + me + '/contents/.github/workflows/daily-digest.yml') {
      if (method === 'GET') { return Promise.resolve(res(200, {content: btoa(st.wf), sha: 'sha1'})); }
      if (method === 'PUT') { st.wfPut = body; st.wf = new TextDecoder().decode(Uint8Array.from(atob(body.content), function (c) { return c.charCodeAt(0); })); return Promise.resolve(res(200, {})); } }
    if (path === '/repos/' + me + '/actions/workflows/daily-digest.yml/dispatches') { st.dispatched = body; return Promise.resolve(res(204)); }
    return Promise.resolve(res(404, {message: 'unexpected ' + method + ' ' + path}));
  };
  return st;
}
var ANSWERS = { github_token: 'tok123', topics: ['quantum error correction', ' LLM  agents for software engineering '],
  questions: ['Does retrieval augmentation reduce hallucinations in small models?'], my_papers: ['10.1038/s41586-019-1666-5'],
  use_profile: true, max_age_days: 5, top_n: 2, email_to: 'me@example.com, you@example.com', email_from: 'me@gmail.com',
  smtp_password: 'abcd efgh ijkl mnop', kaggle_username: 'alice', kaggle_key: 'KGAT_secret',
  run_time: '09:00', timezone: 'Asia/Kolkata', run_days: ['mon','tue','wed','thu','fri'] };
window.ScribeCrypto = { sealedBoxBase64: function (k, v) { if (k !== 'QUJD') { throw new Error('wrong public key ' + k); } return 'SEALED(' + v + ')'; } };
ScribeApp._setSleep(function () { return Promise.resolve(); });
window.fetch = null;
"""


def _fake_github_body(scenario: str) -> str:
    return FAKE_GITHUB + scenario


@needs_browser
def test_first_launch_sets_everything_up_and_starts_a_test_run():
    out = run_in_browser(_fake_github_body(r"""
    var gh = makeGitHub(false); window.fetch = gh.fetch;
    var lines = [];
    var state = await ScribeApp.launch(ANSWERS, {update: true, smoke: true}, function (l) { lines.push(l); });
    OUT.state = state; OUT.lines = lines; OUT.log = gh.log; OUT.secrets = gh.secrets; OUT.sealed = gh.sealed;
    OUT.vars = gh.vars; OUT.wfPut = gh.wfPut && {branch: gh.wfPut.branch, sha: gh.wfPut.sha}; OUT.wf = gh.wf; OUT.dispatched = gh.dispatched;
    """))
    assert out["state"]["repo"] == "alice/scribe" and out["state"]["updated"] is True
    assert out["log"].count("POST /repos/anandulle/scribe/forks") == 1
    assert sorted(out["sealed"]) == sorted(cloud.SECRET_NAMES)
    assert out["sealed"]["SMTP_PASSWORD"] == "SEALED(abcdefghijklmnop)"          # spaces removed
    assert out["sealed"]["SCRIBE_EMAIL_TO"] == "SEALED(me@example.com, you@example.com)"
    assert out["sealed"]["KAGGLE_KEY"] == "SEALED(KGAT_secret)"
    assert out["vars"]["ENABLE_DIGEST"] == "true"
    saved = json.loads(out["vars"]["SCRIBE_ANSWERS"])
    assert saved["topics"] == ["quantum error correction", "LLM agents for software engineering"]
    assert "kaggle_key" not in saved and "smtp_password" not in saved and "github_token" not in saved
    assert 'cron: "30 3 * * 1,2,3,4,5"' in out["wf"] and "# old" in out["wf"]
    assert out["wfPut"] == {"branch": "main", "sha": "sha1"}
    assert out["dispatched"] == {"ref": "main", "inputs": {"smoke_test": "true", "resend_last": "false"}}
    assert "tok123" not in json.dumps(out["vars"]) and "tok123" not in json.dumps(out["sealed"])
    assert all("tok123" not in line and "KGAT_secret" not in line and "abcd" not in line for line in out["lines"])
    config = json.loads(out["sealed"]["SCRIBE_CONFIG"][len("SEALED("):-1])
    assert config["topics"][-1] == {"topic": "Does retrieval augmentation reduce hallucinations in small models?",
                                    "question": True}


@needs_browser
def test_existing_configuration_is_left_alone_unless_the_user_says_yes():
    out = run_in_browser(_fake_github_body(r"""
    var gh = makeGitHub(true); window.fetch = gh.fetch;
    var lines = [];
    var blank = Object.assign({}, ANSWERS, {smtp_password: '', kaggle_key: '', topics: ['something else']});
    var state = await ScribeApp.launch(blank, {update: false, smoke: false}, function (l) { lines.push(l); });
    OUT.state = state; OUT.lines = lines; OUT.log = gh.log; OUT.dispatched = gh.dispatched;
    OUT.sealed = gh.sealed; OUT.vars = gh.vars; OUT.wf = gh.wf;
    // an update with blank password/key keeps the saved ones and only re-sends the other four
    var gh2 = makeGitHub(true); window.fetch = gh2.fetch;
    var s2 = await ScribeApp.launch(blank, {update: true, smoke: true, runNow: false}, function () {});
    OUT.kept = Object.keys(gh2.sealed); OUT.dispatched2 = gh2.dispatched;
    // a first-time setup cannot skip the password
    var gh3 = makeGitHub(false); window.fetch = gh3.fetch;
    try { await ScribeApp.launch(blank, {update: true}, function () {}); OUT.blankFirst = 'NO ERROR'; }
    catch (e) { OUT.blankFirst = e.message; }
    OUT.blankFirstCalls = gh3.log.filter(function (l) { return /^(PUT|POST|PATCH)/.test(l); });
    """))
    writes = [line for line in out["log"] if line.split()[0] in ("PUT", "POST", "PATCH", "DELETE")]
    assert writes == ["POST /repos/alice/scribe/actions/workflows/daily-digest.yml/dispatches"]
    assert out["state"]["updated"] is False and out["state"]["cron"] == "30 3 * * 1-5"
    assert out["sealed"] == {} and "SCRIBE_ANSWERS" not in out["vars"] and "# old" in out["wf"]
    assert out["dispatched"]["inputs"]["smoke_test"] == "false"
    assert any("already on GitHub" in line for line in out["lines"])
    assert sorted(out["kept"]) == sorted(["KAGGLE_USERNAME", "SCRIBE_EMAIL_FROM", "SCRIBE_EMAIL_TO", "SCRIBE_CONFIG"])
    assert out["dispatched2"] is None
    assert "app password" in out["blankFirst"] and out["blankFirstCalls"] == []


@needs_browser
def test_a_wrong_token_gets_a_plain_message():
    out = run_in_browser(_fake_github_body(r"""
    var gh = makeGitHub(false); window.fetch = gh.fetch;
    try { await ScribeApp.launch(Object.assign({}, ANSWERS, {github_token: 'nope'}), {}, function () {}); OUT.err = 'NO ERROR'; }
    catch (e) { OUT.err = e.message; }
    """))
    assert "did not accept the token" in out["err"]


# ---------------------------------------------------------------------------------------------------------
# buildConfig() == the local page's config
# ---------------------------------------------------------------------------------------------------------

@needs_browser
def test_browser_config_matches_the_local_setup_page(tmp_path):
    answers = {"topics": ["quantum error correction", "LLM agents"], "questions": ["Does X beat Y?"],
               "my_papers": ["10.1/abc"], "use_profile": True, "max_age_days": 4, "top_n": 2}
    body = f"OUT.cfg = ScribeApp.buildConfig({json.dumps(answers)});"
    js = run_in_browser(body)["cfg"]

    data = {**answers, "email_to": "a@b.co", "email_from": "a@b.co", "llm_provider": "ollama"}
    text, _env = setup_ui._build(data, tmp_path / "config.yaml")
    py = yaml.safe_load(cloud.cloud_config(text))

    assert js["topics"] == [{"topic": "quantum error correction"}, {"topic": "LLM agents"},
                            {"topic": "Does X beat Y?", "question": True}]
    assert [t["topic"] for t in py["topics"]] == [t["topic"] for t in js["topics"]]
    assert [bool(t.get("question")) for t in py["topics"]] == [bool(t.get("question")) for t in js["topics"]]
    assert js["recency"]["max_age_days"] == py["recency"]["max_age_days"] == 4
    assert js["ranking"]["top_n"] == py["ranking"]["top_n"] == 2
    assert js["profile"]["enabled"] is True and py["profile"]["enabled"] is True
    assert js["profile"]["my_papers"] == py["profile"]["my_papers"] == ["10.1/abc"]
    assert js["delivery_method"] == py["delivery_method"] == ["markdown"]
    assert js["llm"] == py["llm"]
    assert yaml.safe_load(json.dumps(js)) == js                       # JSON is valid YAML for SCRIBE_CONFIG
    assert set(js) <= set(py) | {"auto_queries"}, set(js) - set(py)
    cloud.cloud_config(json.dumps(js))                                # the cloud run accepts it as-is


@needs_browser
def test_topics_only_update_touches_nothing_but_the_topics():
    out = run_in_browser(_fake_github_body(r"""
    var gh = makeGitHub(true); window.fetch = gh.fetch;
    gh.vars.SCRIBE_ANSWERS = JSON.stringify({topics: ['old'], questions: [], my_papers: [], use_profile: true,
      max_age_days: 3, top_n: 3, email_to: 'me@example.com', email_from: 'me@gmail.com', kaggle_username: 'alice',
      run_time: '09:00', timezone: 'Asia/Kolkata', run_days: ['mon'], when: 'Mon 09:00'});
    var only = {github_token: 'tok123', topics: ['quantum error correction'], questions: [], my_papers: ['10.1000/abc123'],
                use_profile: true, max_age_days: 3, top_n: 3};
    var saved0 = JSON.parse(gh.vars.SCRIBE_ANSWERS);
    var state = await ScribeApp.launch(Object.assign({}, saved0, only), {topicsOnly: true, runNow: false}, function () {});
    OUT.state = state; OUT.log = gh.log; OUT.sealed = Object.keys(gh.sealed); OUT.vars = gh.vars; OUT.wfPut = gh.wfPut;
    OUT.cfg = JSON.parse(gh.sealed.SCRIBE_CONFIG.slice(7, -1));
    // an account the page did not set up (no saved answers) needs an explicit yes
    var gh2 = makeGitHub(true); window.fetch = gh2.fetch;
    try { await ScribeApp.launch(only, {topicsOnly: true, runNow: false}, function () {}); OUT.noConfirm = 'NO ERROR'; }
    catch (e) { OUT.noConfirm = e.message; }
    OUT.noConfirmWrites = gh2.log.filter(function (l) { return /^(PUT|POST|PATCH)/.test(l); });
    """))
    assert out["sealed"] == ["SCRIBE_CONFIG"] and out["wfPut"] is None
    assert [x for x in out["log"] if x.startswith(("POST", "DELETE"))] == ["POST /repos/alice/scribe/actions/variables"]
    assert out["cfg"]["topics"] == [{"topic": "quantum error correction"}]
    assert out["cfg"]["profile"]["my_papers"] == ["10.1000/abc123"]
    saved = json.loads(out["vars"]["SCRIBE_ANSWERS"])
    assert saved["topics"] == ["quantum error correction"] and saved["email_to"] == "me@example.com"
    assert saved["run_time"] == "09:00" and saved["when"] == "Mon 09:00"
    assert "confirm" in out["noConfirm"] and out["noConfirmWrites"] == []


@needs_browser
def test_two_page_flow_accounts_first_then_topics():
    out = run_in_browser(_fake_github_body(r"""
    var gh = makeGitHub(false); window.fetch = gh.fetch;
    var keys = Object.assign({}, ANSWERS, {topics: [], questions: [], my_papers: []});
    await ScribeApp.launch(keys, {keysOnly: true, runNow: false}, function () {});
    OUT.afterKeys = {sealed: Object.keys(gh.sealed).sort(), vars: Object.keys(gh.vars).sort(), dispatched: gh.dispatched,
                     wf: gh.wf};
    // page 2 needs the accounts done first, and a missing topic is refused with no writes
    var gh0 = makeGitHub(false); window.fetch = gh0.fetch;
    try { await ScribeApp.launch(ANSWERS, {topicsOnly: true, runNow: false}, function () {}); OUT.early = 'NO ERROR'; }
    catch (e) { OUT.early = e.message; }
    OUT.earlyWrites = gh0.log.filter(function (l) { return /^(PUT|POST|PATCH)/.test(l); });
    window.fetch = gh.fetch;
    var st = await ScribeApp.launch(ANSWERS, {topicsOnly: true, smoke: true}, function () {});
    OUT.afterTopics = {sealed: Object.keys(gh.sealed).sort(), enable: gh.vars.ENABLE_DIGEST, dispatched: gh.dispatched};
    OUT.answers = JSON.parse(gh.vars.SCRIBE_ANSWERS);
    """))
    secrets = sorted(["KAGGLE_USERNAME", "KAGGLE_KEY", "SMTP_PASSWORD", "SCRIBE_EMAIL_FROM", "SCRIBE_EMAIL_TO"])
    assert out["afterKeys"]["sealed"] == secrets            # no SCRIBE_CONFIG yet
    assert "ENABLE_DIGEST" not in out["afterKeys"]["vars"]  # the daily run is not switched on without topics
    assert out["afterKeys"]["dispatched"] is None and 'cron: "30 3 * * 1,2,3,4,5"' in out["afterKeys"]["wf"]
    assert "Finish page 1" in out["early"] and out["earlyWrites"] == []
    assert out["afterTopics"]["sealed"] == sorted(secrets + ["SCRIBE_CONFIG"])
    assert out["afterTopics"]["enable"] == "true" and out["afterTopics"]["dispatched"]["inputs"]["smoke_test"] == "true"
    assert out["answers"]["topics"] == ["quantum error correction", "LLM agents for software engineering"]
    assert out["answers"]["email_to"] == "me@example.com, you@example.com"


@needs_browser
def test_topic_changes_are_saved_as_new_sets_and_never_replace_or_delete():
    out = run_in_browser(_fake_github_body(r"""
    var gh = makeGitHub(true); window.fetch = gh.fetch;
    gh.vars.SCRIBE_ANSWERS = JSON.stringify({topics: ['precision oncology'], questions: [], my_papers: [], use_profile: true,
      max_age_days: 3, top_n: 3, email_to: 'me@example.com', email_from: 'me@gmail.com', kaggle_username: 'alice',
      run_time: '09:00', timezone: 'Asia/Kolkata', run_days: ['mon'], when: 'Mon 09:00'});
    var mk = function (t) { return {github_token: 'tok123', topics: t, questions: [], my_papers: [], use_profile: true, max_age_days: 3, top_n: 3}; };
    var quiet = function () {};
    // 1. a different list is saved as a new set: the secret and the default set are untouched
    var s1 = await ScribeApp.launch(mk(['quantum error correction']), {topicsOnly: true, action: 'save-only', name: 'Quantum'}, quiet);
    OUT.sealedAfterSave = Object.keys(gh.sealed);
    OUT.sets1 = JSON.parse(gh.vars.SCRIBE_TOPIC_SETS);
    // 2. the same name again never overwrites: it gets a number
    var s2 = await ScribeApp.launch(mk(['LLM agents']), {topicsOnly: true, action: 'save-only', name: 'Quantum'}, quiet);
    OUT.names2 = Object.keys(JSON.parse(gh.vars.SCRIBE_TOPIC_SETS).sets);
    // 3. the same topics again are not saved twice
    var s3 = await ScribeApp.launch(mk(['quantum error correction']), {topicsOnly: true, action: 'save-only'}, quiet);
    OUT.dup = [s3.duplicate, s3.set, Object.keys(JSON.parse(gh.vars.SCRIBE_TOPIC_SETS).sets).length];
    // 4. switching uses a saved set; every set stays
    var s4 = await ScribeApp.launch(mk([]), {topicsOnly: true, action: 'switch', name: 'Quantum'}, quiet);
    OUT.afterSwitch = JSON.parse(gh.vars.SCRIBE_TOPIC_SETS).active;
    OUT.cfg = JSON.parse(gh.sealed.SCRIBE_CONFIG.slice(7, -1)).topics;
    OUT.names4 = Object.keys(JSON.parse(gh.vars.SCRIBE_TOPIC_SETS).sets);
    OUT.deletes = gh.log.filter(function (l) { return l.indexOf('DELETE') === 0; });
    """))
    assert out["sealedAfterSave"] == []                                 # saving never touches the config in use
    assert out["sets1"]["active"] == "Default" and sorted(out["sets1"]["sets"]) == ["Default", "Quantum"]
    assert out["sets1"]["sets"]["Default"]["topics"] == ["precision oncology"]
    assert out["names2"] == ["Default", "Quantum", "Quantum (2)"]
    assert out["dup"] == [True, "Quantum", 3]
    assert out["afterSwitch"] == "Quantum" and out["cfg"] == [{"topic": "quantum error correction"}]
    assert out["names4"] == ["Default", "Quantum", "Quantum (2)"] and out["deletes"] == []


@needs_browser
def test_schedule_status_next_run_and_late_warning():
    out = run_in_browser(r"""
    var f = ScribeApp.fireTime, late = ScribeApp.minutesLate, cron = '30 3 * * 1-5';
    var d = function (s) { return new Date(s); };
    OUT.nextMonMorning = f(cron, d('2026-12-21T03:56:00Z'), 1).toISOString();   // Mon, after the time: next is Tue
    OUT.nextSun = f(cron, d('2026-12-20T20:00:00Z'), 1).toISOString();          // Sun night: Monday
    OUT.prev = f(cron, d('2026-12-21T03:56:00Z'), -1).toISOString();
    OUT.list = f('0 5 * * 1,2,3', d('2026-12-23T06:00:00Z'), 1).toISOString();  // Wed after 05:00: next Monday
    OUT.lateNoRun = late(cron, [], d('2026-12-21T03:56:00Z'), 20);              // 26 minutes late, nothing started
    OUT.onTime = late(cron, [], d('2026-12-21T03:40:00Z'), 20);                 // only 10 minutes: still within grace
    OUT.started = late(cron, [{created_at: '2026-12-21T03:41:00Z'}], d('2026-12-21T03:56:00Z'), 20);
    OUT.yesterdayOnly = late(cron, [{created_at: '2026-12-20T16:57:00Z'}], d('2026-12-21T03:56:00Z'), 20);
    OUT.weekend = late(cron, [], d('2026-12-20T05:00:00Z'), 20);                // Sunday morning: Friday's slot is long past
    """)
    assert out["nextMonMorning"] == "2026-12-22T03:30:00.000Z"
    assert out["nextSun"] == "2026-12-21T03:30:00.000Z"
    assert out["prev"] == "2026-12-21T03:30:00.000Z"
    assert out["list"] == "2026-12-28T05:00:00.000Z"
    assert out["lateNoRun"] == 26 and out["onTime"] == 0 and out["started"] == 0
    assert out["yesterdayOnly"] == 26 and out["weekend"] == 0
