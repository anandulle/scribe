/*
 * app.js - the no-install setup page for Scribe. It does in your browser what `scribe setup` (cloud mode) does
 * on a computer: it talks to GitHub with a token you paste and sets up your own copy of Scribe so that it
 * runs by itself every day. A port of src/scribe/cloud.py (launch / inspect / cron_for / cloud_config).
 *
 * Privacy: the token is only ever sent to https://api.github.com in an Authorization header. Passwords and
 * keys are encrypted in this page (sealed box, see sealedbox.js) before they are sent, and are never read
 * back. Nothing here loads a third-party script and nothing is logged to the console.
 *
 * Layout: the first half is logic (no DOM; tested with a fake GitHub in tests/test_app_static.py), the second
 * half wires it to index.html and only runs when the page's root element exists.
 */
(function (root) {
  "use strict";

  var UPSTREAM = "anandulle/scribe";                 // the repository that gets copied (forked)
  var WORKFLOW_FILE = "daily-digest.yml";
  var WORKFLOW_PATH = ".github/workflows/" + WORKFLOW_FILE;
  var STATE_BRANCH = "scribe-state";
  var API = "https://api.github.com";
  var MAX_TOPICS = 8;                                // topics + questions: the daily run is capped at about 2 hours
  var SECRET_NAMES = ["KAGGLE_USERNAME", "KAGGLE_KEY", "SMTP_PASSWORD", "SCRIBE_EMAIL_FROM", "SCRIBE_EMAIL_TO",
                      "SCRIBE_CONFIG"];
  var ANSWERS_VARIABLE = "SCRIBE_ANSWERS";           // the non-secret answers, so the page can pre-fill them

  var sleep = function (ms) { return new Promise(function (done) { setTimeout(done, ms); }); };

  function CloudError(message) { this.name = "CloudError"; this.message = message; }
  CloudError.prototype = Object.create(Error.prototype);

  // ---- small helpers -------------------------------------------------------------------------------------

  function b64enc(text) {
    var bytes = new TextEncoder().encode(text), s = "";
    for (var i = 0; i < bytes.length; i++) { s += String.fromCharCode(bytes[i]); }
    return btoa(s);
  }

  function b64dec(b64) {
    var s = atob(String(b64).replace(/\s+/g, "")), bytes = new Uint8Array(s.length);
    for (var i = 0; i < s.length; i++) { bytes[i] = s.charCodeAt(i); }
    return new TextDecoder().decode(bytes);
  }

  function queryString(params) {
    var keys = Object.keys(params || {});
    return keys.length ? "?" + keys.map(function (k) {
      return encodeURIComponent(k) + "=" + encodeURIComponent(params[k]);
    }).join("&") : "";
  }

  function normList(list) {                            // trimmed, single-spaced, no repeats (any letter case)
    var out = [], seen = {};
    (list || []).forEach(function (raw) {
      var text = String(raw).split(/\s+/).filter(Boolean).join(" ");
      if (text && !seen[text.toLowerCase()]) { seen[text.toLowerCase()] = true; out.push(text); }
    });
    return out;
  }

  function whole(value, low, high, fallback) {
    var n = Math.floor(Number(value));
    return isNaN(n) ? fallback : Math.max(low, Math.min(high, n));
  }

  // ---- what goes into the SCRIBE_CONFIG secret (JSON is valid YAML) ---------------------------------------

  function topicsAndQuestions(a) {
    var topics = normList(a.topics);
    var taken = {};
    topics.forEach(function (t) { taken[t.toLowerCase()] = true; });
    var questions = normList(a.questions).filter(function (q) { return !taken[q.toLowerCase()]; });
    return { topics: topics, questions: questions };
  }

  function buildConfig(a) {
    var tq = topicsAndQuestions(a);
    return {
      topics: tq.topics.map(function (t) { return { topic: t }; })
        .concat(tq.questions.map(function (q) { return { topic: q, question: true }; })),
      auto_queries: { enabled: true, count: 6, refresh_days: 7 },
      profile: { enabled: !!a.use_profile, landmarks: 20, my_papers: normList(a.my_papers), max_my_share: 0.3,
                 use_ai_landmarks: true, refresh_days: 30, weight: 0.2 },
      search_provider: ["pubmed", "europepmc", "openalex", "arxiv"],
      arxiv: { categories: [] },
      max_results_per_query: 10,
      recency: { max_age_days: whole(a.max_age_days, 0, 365, 3), drop_undated: false },
      delivery_method: ["markdown"],                   // Kaggle only saves; GitHub sends the email
      ranking: { top_n: whole(a.top_n, 1, 10, 3), candidates: 20, enrich: true },
      digest: { folder: "digests", attach: true },
      llm: { timeout_seconds: 600, max_output_tokens: 1500, context_chars: 12000 },
      db_path: "data/scribe.db",
      dedup_similarity_threshold: 0.85,
      embedding_model: "all-MiniLM-L6-v2"
    };
  }

  // A small YAML writer for the preview (the stored secret is the same data as JSON, which is also valid YAML).
  function toYaml(v, pad) {
    pad = pad || "";
    var q = function (x) { return /^[A-Za-z0-9_.\/ -]+$/.test(x) && !/^(true|false|null|yes|no|[0-9.]+)$/i.test(x) && x.trim() === x ? x : JSON.stringify(x); };
    if (Array.isArray(v)) {
      if (!v.length) { return "[]"; }
      return v.map(function (x) {
        if (x && typeof x === "object" && !Array.isArray(x)) {
          var lines = toYaml(x, pad + "  ").split("\n"); lines[0] = lines[0].slice(pad.length + 2);
          return pad + "- " + lines.join("\n");
        }
        return pad + "- " + (typeof x === "string" ? q(x) : String(x));
      }).join("\n");
    }
    if (v && typeof v === "object") {
      return Object.keys(v).map(function (k) {
        var x = v[k];
        if (x && typeof x === "object" && (Array.isArray(x) ? x.length : Object.keys(x).length)) { return pad + k + ":\n" + toYaml(x, pad + "  "); }
        if (x && typeof x === "object") { return pad + k + ": " + (Array.isArray(x) ? "[]" : "{}"); }
        return pad + k + ": " + (typeof x === "string" ? q(x) : String(x));
      }).join("\n");
    }
    return pad + String(v);
  }

  // ---- checking the answers, in plain words, before GitHub is touched ------------------------------------

  var EMAIL = /^[^@\s,]+@[^@\s,]+\.[^@\s,]+$/;

  /*
   * `have` = the names of the secrets already on GitHub (a blank password or key is fine when it is already
   * saved there: blank means "keep"). Pass null before GitHub has been asked.
   */
  function problems(a, have) {
    var out = [], tq = topicsAndQuestions(a), saved = have || {};
    if (!tq.topics.length && !tq.questions.length) { out.push("Add at least one topic or research question."); }
    if (tq.topics.length + tq.questions.length > MAX_TOPICS) {
      out.push("Use at most " + MAX_TOPICS + " topics and questions together: the daily cloud run has a " +
               "two-hour limit and every one takes time.");
    }
    if (tq.questions.some(function (q) { return q.length > 300; })) {
      out.push("A research question is too long (300 characters at most).");
    }
    var to = String(a.email_to || "").split(",").map(function (s) { return s.trim(); }).filter(Boolean);
    if (!to.length) { out.push("Enter the email address that should receive the digest."); }
    else if (!to.every(function (e) { return EMAIL.test(e); })) {
      out.push("One of the 'send to' email addresses doesn't look right.");
    }
    if (!EMAIL.test(String(a.email_from || "").trim())) {
      out.push("Enter your Gmail address (the one the app password belongs to).");
    }
    if (!String(a.smtp_password || "").trim() && !saved.SMTP_PASSWORD) { out.push("Fill in the Gmail app password."); }
    if (!String(a.kaggle_username || "").trim()) { out.push("Fill in your Kaggle username."); }
    if (!String(a.kaggle_key || "").trim() && !saved.KAGGLE_KEY) { out.push("Fill in your Kaggle API key."); }
    try { root.ScribeCron.cronFor(a.run_time, a.timezone, a.run_days || []); }
    catch (e) { out.push(e.message); }
    return out;
  }

  function keyProblems(a, have) {
    return problems(Object.assign({}, a, { topics: ["x"], questions: [] }), have);
  }

  // ---- saved topic sets: every change is kept as a new set; nothing is replaced or deleted ----
  var SETS_VARIABLE = "SCRIBE_TOPIC_SETS", MAX_SETS = 30;
  function setOf(a, when) {
    var tq = topicsAndQuestions(a);
    return { topics: tq.topics, questions: tq.questions, my_papers: normList(a.my_papers), use_profile: !!a.use_profile,
             max_age_days: whole(a.max_age_days, 0, 365, 3), top_n: whole(a.top_n, 1, 10, 3), saved: when || "" };
  }
  function sig(set) {
    var low = function (l) { return (l || []).map(function (x) { return String(x).toLowerCase(); }); };
    return JSON.stringify([low(set.topics), low(set.questions), low(set.my_papers), !!set.use_profile,
                           whole(set.max_age_days, 0, 365, 3), whole(set.top_n, 1, 10, 3)]);
  }
  function currentSets(info) {                        // {active, sets:{name:set}}; a saved-answers setup counts as "Default"
    if (info && info.sets && info.sets.sets) { return { active: info.sets.active || "", sets: info.sets.sets }; }
    if (info && info.answers && (info.answers.topics || []).length + (info.answers.questions || []).length) {
      var d = {}; d.Default = setOf(info.answers, ""); return { active: "Default", sets: d };
    }
    return { active: "", sets: {} };
  }
  function uniqueName(wanted, set, sets) {
    var base = String(wanted || "").replace(/\s+/g, " ").trim().slice(0, 60);
    if (!base) { base = "Set " + (Object.keys(sets).length + 1) + ": " + ((set.topics[0] || set.questions[0] || "topics").slice(0, 30)); }
    var name = base, n = 2;
    while (Object.prototype.hasOwnProperty.call(sets, name)) { name = base + " (" + n + ")"; n++; }
    return name;
  }

  function topicProblems(a) {
    return problems({ topics: a.topics, questions: a.questions, my_papers: a.my_papers, use_profile: a.use_profile,
                      email_to: "x@x.xx", email_from: "x@x.xx", smtp_password: "x", kaggle_username: "x",
                      kaggle_key: "x", run_time: "09:00", timezone: "UTC", run_days: ["mon"] }, null);
  }

  // ---- when does the schedule fire? (GitHub cron is always UTC) ----
  function dowSet(field) {
    var out = {}, parts = String(field || "*").split(",");
    parts.forEach(function (part) {
      if (part === "*") { for (var i = 0; i < 7; i++) { out[i] = true; } return; }
      var m = /^(\d)(?:-(\d))?$/.exec(part);
      if (!m) { return; }
      var a = +m[1], b = m[2] === undefined ? a : +m[2];
      for (var d = a; d <= b; d++) { out[d % 7] = true; }
    });
    return out;
  }
  function fireTime(cron, now, dir) {                // nearest firing after (dir>0) or at/before (dir<0) `now`; Date or null
    var p = String(cron || "").trim().split(/\s+/);
    if (p.length < 5 || !/^\d+$/.test(p[0]) || !/^\d+$/.test(p[1])) { return null; }
    var dows = dowSet(p[4]), base = Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate(), +p[1], +p[0]);
    for (var k = 0; k <= 8; k++) {
      var t = base + dir * k * 86400000, d = new Date(t);
      if (!dows[d.getUTCDay()]) { continue; }
      if (dir > 0 ? t > now.getTime() : t <= now.getTime()) { return d; }
    }
    return null;
  }
  // Is the most recent scheduled time more than `graceMin` minutes ago with no run started since? -> minutes late, else 0
  function minutesLate(cron, runs, now, graceMin) {
    var due = fireTime(cron, now, -1);
    if (!due) { return 0; }
    var late = (now.getTime() - due.getTime()) / 60000;
    if (late < graceMin || late > 360) { return 0; }
    var started = (runs || []).some(function (r) { return new Date(r.created_at).getTime() >= due.getTime() - 120000; });
    return started ? 0 : Math.round(late);
  }

  // ---- a small GitHub client ------------------------------------------------------------------------------

  function GitHub(token) { this.token = String(token || "").trim(); this.scopes = null; }

  GitHub.prototype.request = async function (method, path, opts) {
    opts = opts || {};
    var ok = opts.ok || [200, 201, 202, 204];
    var headers = { Authorization: "Bearer " + this.token, Accept: "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28" };
    var init = { method: method, headers: headers };
    if (opts.json !== undefined) { headers["Content-Type"] = "application/json"; init.body = JSON.stringify(opts.json); }
    var res;
    try { res = await fetch(API + path + queryString(opts.params), init); }
    catch (e) { throw new CloudError("Could not reach GitHub. Check your internet connection."); }
    var text = await res.text(), data = null;
    if (text) { try { data = JSON.parse(text); } catch (e) { data = null; } }
    if (ok.indexOf(res.status) >= 0) { return { status: res.status, headers: res.headers, data: data }; }
    var message = data && data.message ? String(data.message) : "";
    var short = path.split("?")[0];
    if (res.status === 401) {
      var bad = new CloudError("GitHub did not accept the token. Create a new one (step 1 on the page) and paste it again.");
      bad.badToken = true;
      throw bad;
    }
    if (res.status === 403 && /rate limit/i.test(message)) {
      throw new CloudError("GitHub says too many requests were made. Wait a few minutes and press the button again.");
    }
    if (res.status === 403 || res.status === 404) {
      throw new CloudError("GitHub refused " + method + " " + short + " (" + res.status + ": " +
                           (message || "not allowed") + "). The token needs the 'repo' and 'workflow' permissions.");
    }
    throw new CloudError("GitHub answered " + res.status + " to " + method + " " + short + ": " + message);
  };

  GitHub.prototype.get = function (path, opts) { return this.request("GET", path, opts); };

  GitHub.prototype.exists = async function (path) {
    return (await this.request("GET", path, { ok: [200, 404] })).status === 200;
  };

  GitHub.prototype.user = async function () {
    var r = await this.get("/user");
    var header = r.headers && r.headers.get ? r.headers.get("X-OAuth-Scopes") : null;
    this.scopes = header === null || header === undefined ? null :
      header.split(",").map(function (s) { return s.trim(); }).filter(Boolean);
    var self = this;
    if (this.scopes !== null) {
      var missing = ["repo", "workflow"].filter(function (s) { return self.scopes.indexOf(s) < 0; });
      if (missing.length) {
        throw new CloudError("The GitHub token is missing permission: " + missing.join(", ") +
                             ". Create a new token with the link on the page (it ticks them for you).");
      }
    }
    return r.data.login;
  };

  function repoName(login) {
    var up = UPSTREAM.split("/");
    return login.toLowerCase() === up[0].toLowerCase() ? UPSTREAM : login + "/" + up[1];
  }

  async function waitFor(test, seconds, what) {
    var deadline = Date.now() + seconds * 1000;
    while (Date.now() < deadline) {
      if (await test()) { return; }
      await sleep(2000);
    }
    throw new CloudError("GitHub is taking too long to " + what + ". Wait a minute and press the button again.");
  }

  // ---- looking (changes nothing) --------------------------------------------------------------------------

  // Is Scribe already set up for this user? {configured, repo, branch, cron, missing, have, answers}
  async function inspect(gh, login) {
    var repo = repoName(login);
    var info = { configured: false, repo: repo, branch: "main", cron: "", missing: [], have: {}, answers: null };
    var r = await gh.request("GET", "/repos/" + repo, { ok: [200, 404] });
    if (r.status !== 200) { info.missing.push("your copy of Scribe"); return info; }
    info.branch = (r.data && r.data.default_branch) || "main";
    info.private = !!(r.data && r.data.private);
    var secrets = (await gh.get("/repos/" + repo + "/actions/secrets", { params: { per_page: 100 } })).data;
    ((secrets && secrets.secrets) || []).forEach(function (s) { info.have[s.name] = true; });
    SECRET_NAMES.forEach(function (n) { if (!info.have[n]) { info.missing.push(n); } });
    var on = await gh.request("GET", "/repos/" + repo + "/actions/variables/ENABLE_DIGEST", { ok: [200, 404] });
    if (on.status !== 200 || !on.data || on.data.value !== "true") { info.missing.push("ENABLE_DIGEST"); }
    var wf = await gh.request("GET", "/repos/" + repo + "/contents/" + WORKFLOW_PATH,
                              { ok: [200, 404], params: { ref: info.branch } });
    if (wf.status === 200) { info.cron = root.ScribeCron.readCron(b64dec(wf.data.content)); }
    if (!info.cron) { info.missing.push("the daily schedule"); }
    var saved = await gh.request("GET", "/repos/" + repo + "/actions/variables/" + ANSWERS_VARIABLE, { ok: [200, 404] });
    if (saved.status === 200 && saved.data) { try { info.answers = JSON.parse(saved.data.value); } catch (e) { info.answers = null; } }
    var sv = await gh.request("GET", "/repos/" + repo + "/actions/variables/" + SETS_VARIABLE, { ok: [200, 404] });
    info.sets = null;
    if (sv.status === 200 && sv.data) { try { info.sets = JSON.parse(sv.data.value); } catch (e) { info.sets = null; } }
    var wr = await gh.request("GET", "/repos/" + repo + "/actions/workflows/" + WORKFLOW_FILE + "/runs",
                              { ok: [200, 404], params: { per_page: 5 } });
    info.runs = (wr.status === 200 && wr.data && wr.data.workflow_runs) || [];
    info.configured = info.missing.length === 0;
    return info;
  }

  // ---- the steps ------------------------------------------------------------------------------------------

  async function ensureFork(gh, login, log) {
    var repo = repoName(login);
    if (await gh.exists("/repos/" + repo)) { log("✓ Using your copy of Scribe: " + repo); }
    else {
      log("Making your own copy of Scribe (" + repo + ") …");
      await gh.request("POST", "/repos/" + UPSTREAM + "/forks", { json: { default_branch_only: true } });
      await waitFor(function () { return gh.exists("/repos/" + repo); }, 90, "create your copy of Scribe");
      await sleep(3000);
      log("✓ Created " + repo);
    }
    var branch = ((await gh.get("/repos/" + repo)).data || {}).default_branch || "main";
    if (repo !== UPSTREAM) {                           // bring a copy up to date (best effort)
      var sync = await gh.request("POST", "/repos/" + repo + "/merge-upstream",
                                  { json: { branch: branch }, ok: [200, 409, 422, 404] });
      log(sync.status === 200 ? "✓ Your copy is up to date with Scribe"
                              : "• Could not sync your copy with the latest Scribe (kept as it is)");
    }
    // Copies start with Actions switched off: turn them on.
    await gh.request("PUT", "/repos/" + repo + "/actions/permissions",
                     { json: { enabled: true, allowed_actions: "all" }, ok: [204, 200, 409] });
    var list = ((await gh.get("/repos/" + repo + "/actions/workflows")).data || {}).workflows || [];
    var daily = list.filter(function (w) { return w.path === WORKFLOW_PATH; })[0];
    if (!daily) { throw new CloudError("The copy " + repo + " has no " + WORKFLOW_PATH + ". Is it a copy of Scribe?"); }
    if (daily.state !== "active") {
      await gh.request("PUT", "/repos/" + repo + "/actions/workflows/" + daily.id + "/enable", { ok: [204, 200] });
    }
    log("✓ GitHub Actions is on");
    return { repo: repo, branch: branch };
  }

  async function setSecret(gh, repo, name, value) {
    var pk = (await gh.get("/repos/" + repo + "/actions/secrets/public-key")).data;
    var sealed = root.ScribeCrypto.sealedBoxBase64(pk.key, value);
    await gh.request("PUT", "/repos/" + repo + "/actions/secrets/" + name,
                     { json: { encrypted_value: sealed, key_id: pk.key_id } });
  }

  async function setVariable(gh, repo, name, value) {
    if (await gh.exists("/repos/" + repo + "/actions/variables/" + name)) {
      await gh.request("PATCH", "/repos/" + repo + "/actions/variables/" + name, { json: { name: name, value: value } });
    } else {
      await gh.request("POST", "/repos/" + repo + "/actions/variables", { json: { name: name, value: value } });
    }
  }

  async function setSchedule(gh, repo, branch, cron, log) {
    var file = (await gh.get("/repos/" + repo + "/contents/" + WORKFLOW_PATH, { params: { ref: branch } })).data;
    var current = b64dec(file.content), updated;
    try { updated = root.ScribeCron.patchWorkflow(current, cron); }
    catch (e) { throw new CloudError(e.message); }
    if (updated === current) { log("✓ The daily time is already set"); return; }
    await gh.request("PUT", "/repos/" + repo + "/contents/" + WORKFLOW_PATH, {
      json: { message: "scribe: set the daily time", branch: branch, sha: file.sha, content: b64enc(updated) } });
    log("✓ Daily time saved on GitHub (cron " + cron + " UTC)");
  }

  async function dispatch(gh, repo, branch, smoke) {
    var asked = new Date();
    await gh.request("POST", "/repos/" + repo + "/actions/workflows/" + WORKFLOW_FILE + "/dispatches", {
      json: { ref: branch, inputs: { smoke_test: smoke ? "true" : "false", resend_last: "false" } } });
    return asked;
  }

  // The newest manual run started after `since` (a Date), in plain fields; null when GitHub has not listed it yet.
  async function latestRun(gh, repo, since) {
    var runs = ((await gh.get("/repos/" + repo + "/actions/workflows/" + WORKFLOW_FILE + "/runs",
                              { params: { event: "workflow_dispatch", per_page: 5 } })).data || {}).workflow_runs || [];
    for (var i = 0; i < runs.length; i++) {
      var created = new Date(runs[i].created_at);
      if (!since || created.getTime() >= since.getTime() - 30000) {
        return { id: runs[i].id, status: runs[i].status, conclusion: runs[i].conclusion || null,
                 url: runs[i].html_url, created: runs[i].created_at };
      }
    }
    return null;
  }

  // The non-secret answers kept on GitHub so that the page can pre-fill itself next time.
  function savedAnswers(a, when) {
    var tq = topicsAndQuestions(a);
    return { topics: tq.topics, questions: tq.questions, my_papers: normList(a.my_papers), use_profile: !!a.use_profile,
             max_age_days: whole(a.max_age_days, 0, 365, 3), top_n: whole(a.top_n, 1, 10, 3),
             email_to: String(a.email_to || "").trim(), email_from: String(a.email_from || "").trim(),
             kaggle_username: String(a.kaggle_username || "").trim(), run_time: a.run_time, timezone: a.timezone,
             run_days: a.run_days || [], when: when || "" };
  }

  /*
   * The cloud setup, then a run. Settings already on GitHub are left alone unless opts.update is true:
   * then only the run starts. opts: {update, smoke, runNow}. Returns what the page should remember.
   */
  async function launch(a, opts, log) {
    opts = opts || {};
    log = log || function () {};
    var update = opts.update !== false, smoke = opts.smoke !== false;
    if (!String(a.github_token || "").trim()) { throw new CloudError("Fill in the GitHub token."); }
    var gh = new GitHub(a.github_token);
    var login = await gh.user();
    log("✓ Signed in to GitHub as " + login);
    var info = await inspect(gh, login);
    var repo = info.repo, branch = info.branch, state;

    if (opts.keysOnly) {                                           // page 1: accounts + schedule, no topics
      var kbad = keyProblems(a, info.have);
      if (kbad.length) { throw new CloudError(kbad.join(" ")); }
      var kplan;
      try { kplan = root.ScribeCron.cronFor(a.run_time, a.timezone, a.run_days); }
      catch (e) { throw new CloudError(e.message); }
      var kfork = await ensureFork(gh, login, log);
      repo = kfork.repo; branch = kfork.branch;
      var khave = repo === info.repo ? info.have : {};
      var krecipients = String(a.email_to).split(",").map(function (x) { return x.trim(); }).filter(Boolean).join(", ");
      var ksecrets = [["KAGGLE_USERNAME", String(a.kaggle_username).trim()],
                      ["KAGGLE_KEY", String(a.kaggle_key || "").trim()],
                      ["SMTP_PASSWORD", String(a.smtp_password || "").replace(/\s+/g, "")],
                      ["SCRIBE_EMAIL_FROM", String(a.email_from).trim()],
                      ["SCRIBE_EMAIL_TO", krecipients]];
      var kstored = [];
      for (var ki = 0; ki < ksecrets.length; ki++) {
        if (!ksecrets[ki][1] && khave[ksecrets[ki][0]]) { continue; }
        await setSecret(gh, repo, ksecrets[ki][0], ksecrets[ki][1]);
        kstored.push(ksecrets[ki][0]);
      }
      log("✓ Stored your account details on GitHub, encrypted: " + kstored.join(", "));
      var kans = Object.assign({ use_profile: true }, info.answers || {},
        { email_to: a.email_to, email_from: a.email_from, kaggle_username: a.kaggle_username,
          run_time: a.run_time, timezone: a.timezone, run_days: a.run_days });
      await setVariable(gh, repo, ANSWERS_VARIABLE, JSON.stringify(savedAnswers(kans, kplan.words)));
      await setSchedule(gh, repo, branch, kplan.cron, log);
      log("✓ Scheduled: " + kplan.words);
      state = { repo: repo, branch: branch, cron: kplan.cron, when: kplan.words, updated: true };
    } else if (opts.topicsOnly) {                                  // page 2: topic sets (never replaces or deletes one)
      var others = info.missing.filter(function (n) { return n !== "SCRIBE_CONFIG" && n !== "ENABLE_DIGEST"; });
      if (others.length) { throw new CloudError("Finish page 1 first: still missing " + others.join(", ") + "."); }
      var action = opts.action || "activate-new";                  // activate-new | save-only | switch
      if (action !== "save-only" && info.configured && !info.answers && !opts.replaceConfirmed) {
        throw new CloudError("Please confirm that this topic set should replace the one in use.");
      }
      var ts = currentSets(info), tsets = ts.sets, tname = "", chosen;
      if (action === "switch") {
        tname = opts.name; chosen = tsets[tname];
        if (!chosen) { throw new CloudError("That saved set was not found."); }
      } else {
        var tbad = topicProblems(a);
        if (tbad.length) { throw new CloudError(tbad.join(" ")); }
        var fresh = setOf(a, new Date().toISOString());
        var dup = Object.keys(tsets).filter(function (n) { return sig(tsets[n]) === sig(fresh); })[0];
        if (dup) { tname = dup; chosen = tsets[dup]; }
        else {
          if (Object.keys(tsets).length >= MAX_SETS) { throw new CloudError("You have " + MAX_SETS + " saved sets already, the most this page keeps."); }
          tname = uniqueName(opts.name || (action === "activate-new" && !Object.keys(tsets).length ? "Default" : ""), fresh, tsets);
          tsets[tname] = fresh; chosen = fresh;
        }
      }
      var activeName = ts.active;
      if (action !== "save-only") {
        var merged = Object.assign({}, info.answers || {}, chosen);
        await setSecret(gh, repo, "SCRIBE_CONFIG", JSON.stringify(buildConfig(merged), null, 2));
        await setVariable(gh, repo, "ENABLE_DIGEST", "true");
        await setVariable(gh, repo, ANSWERS_VARIABLE, JSON.stringify(savedAnswers(merged, (info.answers || {}).when || "")));
        activeName = tname;
        log("✓ “" + tname + "” is now the topic set the daily digest uses (encrypted). Email, Kaggle keys and schedule were not touched.");
      } else {
        log("✓ Saved as “" + tname + "”. The topics the daily digest uses were not changed.");
      }
      await setVariable(gh, repo, SETS_VARIABLE, JSON.stringify({ active: activeName, sets: tsets }));
      state = { repo: repo, branch: branch, cron: info.cron, updated: false, topics: true, set: tname,
                duplicate: !!dup && action !== "switch", active: activeName };
    } else if (info.configured && !update) {
      log("✓ Your configuration is already on GitHub (" + repo + ") - left exactly as it is");
      state = { repo: repo, branch: branch, cron: info.cron, updated: false };
    } else {
      var bad = problems(a, info.have);
      if (bad.length) { throw new CloudError(bad.join(" ")); }
      var plan;
      try { plan = root.ScribeCron.cronFor(a.run_time, a.timezone, a.run_days); }
      catch (e) { throw new CloudError(e.message); }
      var forked = await ensureFork(gh, login, log);
      repo = forked.repo; branch = forked.branch;
      if (!((await gh.get("/repos/" + repo)).data || {}).private) {
        log("• " + repo + " is public, so its `" + STATE_BRANCH + "` branch (links, titles and summaries of papers you " +
            "have seen, and your topic names; never keys, passwords or email addresses) is public too.");
      }
      var have = repo === info.repo ? info.have : {};
      var recipients = String(a.email_to).split(",").map(function (s) { return s.trim(); }).filter(Boolean).join(", ");
      var secrets = [["KAGGLE_USERNAME", String(a.kaggle_username).trim()],
                     ["KAGGLE_KEY", String(a.kaggle_key || "").trim()],
                     ["SMTP_PASSWORD", String(a.smtp_password || "").replace(/\s+/g, "")],
                     ["SCRIBE_EMAIL_FROM", String(a.email_from).trim()],
                     ["SCRIBE_EMAIL_TO", recipients],
                     ["SCRIBE_CONFIG", JSON.stringify(buildConfig(a), null, 2)]];
      var stored = [];
      for (var i = 0; i < secrets.length; i++) {
        if (!secrets[i][1] && have[secrets[i][0]]) { continue; }       // blank = keep the saved one
        await setSecret(gh, repo, secrets[i][0], secrets[i][1]);
        stored.push(secrets[i][0]);
      }
      log("✓ Stored your settings on GitHub, encrypted: " + stored.join(", "));
      await setVariable(gh, repo, "ENABLE_DIGEST", "true");
      await setVariable(gh, repo, ANSWERS_VARIABLE, JSON.stringify(savedAnswers(a, plan.words)));
      log("✓ Switched the daily digest on (what you have already seen is kept on the `" + STATE_BRANCH +
          "` branch of " + repo + ")");
      await setSchedule(gh, repo, branch, plan.cron, log);
      log("✓ Scheduled: " + plan.words);
      state = { repo: repo, branch: branch, cron: plan.cron, when: plan.words, updated: true };
    }
    state.run_url = "https://github.com/" + repo + "/actions/workflows/" + WORKFLOW_FILE;
    if (opts.runNow !== false) {
      var asked = await dispatch(gh, repo, branch, smoke);
      state.asked = asked.toISOString();
      log("✓ Started the " + (smoke ? "short test run" : "full run") + " now. You will get an email in roughly " +
          "20-40 minutes.");
    }
    return state;
  }

  async function runStatus(token, repo, since) {
    var run = await latestRun(new GitHub(token), repo, since ? new Date(since) : null);
    return run || { status: "waiting", conclusion: null, url: "https://github.com/" + repo + "/actions" };
  }

  root.ScribeApp = {
    GitHub: GitHub, CloudError: CloudError, buildConfig: buildConfig, toYaml: toYaml, problems: problems, inspect: inspect,
    launch: launch, runStatus: runStatus, savedAnswers: savedAnswers, normList: normList,
    SECRET_NAMES: SECRET_NAMES, MAX_TOPICS: MAX_TOPICS, fireTime: fireTime, minutesLate: minutesLate,
    _setSleep: function (fn) { sleep = fn; }           // tests only
  };

  // =====================================================================================================
  // The page
  // =====================================================================================================

  if (typeof document === "undefined" || !document.getElementById("app")) { return; }

  var $ = function (id) { return document.getElementById(id); };
  var DAY_BOXES = Array.prototype.slice.call(document.querySelectorAll("input[name=run_day]"));
  var TOKEN_KEY = "scribe_github_token";
  var ui = { info: null, login: "", busy: false, poll: 0, view: "setup" };

  function lines(id) { return $(id).value.split("\n").map(function (s) { return s.trim(); }).filter(Boolean); }

  function say(text, kind) {
    var ids = ui.view === "dash" ? ["dash_msg"] : ui.view === "topics" ? ["msg"] : ["msg_connect", "msg_setup"];
    ids.forEach(function (id) { var m = $(id); m.textContent = text; m.className = "msg " + (kind || ""); });
  }

  function show(id, on) { $(id).classList.toggle("hidden", !on); }

  function addLog(text) {
    var li = document.createElement("li");
    li.textContent = text;
    $("log").appendChild(li);
    show("log", true);
  }

  function setBusy(on) {
    ui.busy = on;
    ["btn_keys", "btn_next", "btn_start", "btn_load_set", "btn_use_set", "btn_full", "btn_run_saved", "btn_connect", "btn_topics", "btn_change", "dash_run", "dash_topics", "dash_accounts"].forEach(function (id) { $(id).disabled = on; });
  }

  // ---- the token: this tab only, unless "Remember on this device" is ticked ----
  // The token lives in this tab only (sessionStorage). To stay signed in on this device it is also kept LOCKED:
  // encrypted with a PIN (PBKDF2-SHA256, 600 000 rounds -> AES-256-GCM). The PIN itself is never stored, five wrong
  // PINs erase the locked copy, and Sign out only locks again, so signing back in needs the PIN, not the token.
  var VAULT_KEY = "scribe_vault_v1", PIN_TRIES = 5;
  function getToken() {
    try { return sessionStorage.getItem(TOKEN_KEY) || ""; } catch (e) { return ""; }
  }
  function hasVault() { try { return !!localStorage.getItem(VAULT_KEY); } catch (e) { return false; } }
  function b64(buf) { var a = new Uint8Array(buf), s2 = ""; for (var i = 0; i < a.length; i++) { s2 += String.fromCharCode(a[i]); } return btoa(s2); }
  function unb64(t) { var s2 = atob(t), a = new Uint8Array(s2.length); for (var i = 0; i < s2.length; i++) { a[i] = s2.charCodeAt(i); } return a; }
  async function pinKey(pin, salt, it) {
    var base = await crypto.subtle.importKey("raw", new TextEncoder().encode(pin), "PBKDF2", false, ["deriveKey"]);
    return crypto.subtle.deriveKey({ name: "PBKDF2", salt: salt, iterations: it || 600000, hash: "SHA-256" }, base,
                                   { name: "AES-GCM", length: 256 }, false, ["encrypt", "decrypt"]);
  }
  async function lockToken(token, pin) {
    var salt = crypto.getRandomValues(new Uint8Array(16)), iv = crypto.getRandomValues(new Uint8Array(12));
    var ct = await crypto.subtle.encrypt({ name: "AES-GCM", iv: iv }, await pinKey(pin, salt, 600000), new TextEncoder().encode(token));
    localStorage.setItem(VAULT_KEY, JSON.stringify({ v: 2, it: 600000, salt: b64(salt), iv: b64(iv), ct: b64(ct), left: PIN_TRIES }));
  }
  async function unlockToken(pin) {          // returns the token, or "" for a wrong PIN
    var v;
    try { v = JSON.parse(localStorage.getItem(VAULT_KEY)); } catch (e) { localStorage.removeItem(VAULT_KEY); return ""; }
    try {
      var pt = await crypto.subtle.decrypt({ name: "AES-GCM", iv: unb64(v.iv) }, await pinKey(pin, unb64(v.salt), v.it), unb64(v.ct));
      v.left = PIN_TRIES; localStorage.setItem(VAULT_KEY, JSON.stringify(v));
      return new TextDecoder().decode(pt);
    } catch (e) {
      if (e && e.name !== "OperationError") { return ""; }          // not a wrong PIN (no crypto here): do not count it
      v.left = (v.left || PIN_TRIES) - 1;
      if (v.left <= 0) { localStorage.removeItem(VAULT_KEY); } else { localStorage.setItem(VAULT_KEY, JSON.stringify(v)); }
      return "";
    }
  }
  function vaultLeft() { try { return JSON.parse(localStorage.getItem(VAULT_KEY)).left; } catch (e) { return 0; } }
  async function keepToken(token, remember, pin) {
    try {
      sessionStorage.setItem(TOKEN_KEY, token);
      localStorage.removeItem(TOKEN_KEY);               // the old plain-text copy, if an earlier version left one
      if (remember && pin) { await lockToken(token, pin); return true; }
      if (!remember) { localStorage.removeItem(VAULT_KEY); }
      return !remember;
    } catch (e) { return false; }                       // storage blocked: the token lives only until this tab closes
  }
  // Sign out: forget the session, keep the locked copy. "Forget this device" erases that too.
  function forgetToken(wipe) {
    try {
      sessionStorage.removeItem(TOKEN_KEY); localStorage.removeItem(TOKEN_KEY);
      if (wipe) { localStorage.removeItem(VAULT_KEY); }
    } catch (e) { /* nothing to do */ }
    $("token").value = ""; $("pin1").value = ""; $("remember").checked = true;
    show("token_box", true); show("btn_connect", true); show("btn_forget", false);
    headerUser("");
    clearInterval(ui.poll); ui.session = (ui.session || 0) + 1;
    ui.info = null; ui.login = "";
    fillForm(null); ["smtp_password", "kaggle_key"].forEach(function (id) { $(id).value = ""; });
    show("who", false); show("saved", false); show("form", false); show("run_box", false);
    ui.view = "setup"; setView("landing"); if (location.hash === "#dashboard" || location.hash === "#setup") { try { history.replaceState(null, "", "#top"); } catch (e) { /* file:// */ } }
    ["msg", "pin_msg", "dash_msg"].forEach(function (id) { $(id).textContent = ""; });
    heroState(); loadPapers();
    say(wipe ? "This device was forgotten. You will need your token once to sign in again."
             : "Signed out. Use Sign in and your PIN to come back; no token needed.", "ok");
  }

  // ---- the sign-in screen (PIN), the same one everywhere ----
  function openLock(why) {
    var pin = hasVault();
    $("pin_in").value = ""; $("pin_msg").textContent = "";
    $("lock_title").textContent = why ? "Sign in to read this paper" : (pin ? "Welcome back" : "Sign in");
    $("lock_why").textContent = (why ? "Papers open after you sign in (single sign-on for your own Scribe). " : "") +
      (pin ? "Enter your PIN. Your GitHub token stays locked on this device, so you never paste it again." :
             "Sign in once with your GitHub token and choose a PIN; after that you only type the PIN.");
    show("pin_part", pin); show("lock_gh", !pin); show("pin_forget", pin);
    show("lock", true);
    if (pin) { setTimeout(function () { $("pin_in").focus(); }, 60); }
  }
  $("lock_gh").onclick = function () { show("lock", false); goSetup(); setTimeout(function () { $("token").focus({ preventScroll: true }); }, 150); };
  [1, 2, 3].forEach(function (n) {
    $("rp" + n).addEventListener("click", function (ev) {
      if (ui.login) { return; }                         // signed in: the paper opens
      ev.preventDefault(); openLock(true);
    });
  });
  async function doUnlock() {
    var pin = $("pin_in").value;
    if (!pin) { return; }
    $("pin_go").disabled = true; $("pin_msg").className = "msg"; $("pin_msg").textContent = "Checking…";
    var token = "";
    try { token = await unlockToken(pin); } catch (e) { token = ""; }
    $("pin_go").disabled = false;
    if (!token) {
      $("pin_msg").className = "msg bad";
      $("pin_msg").textContent = hasVault() ? "That PIN is not right. " + vaultLeft() + " tries left." :
        "Too many wrong tries, so the locked token was erased. Paste your GitHub token once to sign in again.";
      if (!hasVault()) { show("lock", false); goSetup(); }
      return;
    }
    try { sessionStorage.setItem(TOKEN_KEY, token); } catch (e) { /* tab only */ }
    show("lock", false); $("pin_in").value = "";
    connect();
  }
  $("pin_go").onclick = doUnlock;
  $("pin_in").onkeydown = function (ev) { if (ev.key === "Enter") { doUnlock(); } };
  $("pin_close").onclick = function () { show("lock", false); };
  $("pin_forget").onclick = function () { forgetToken(true); show("lock", false); goSetup(); };

  function fillForm(a) {
    a = a || {};
    $("topics").value = (a.topics || []).join("\n");
    $("questions").value = (a.questions || []).join("\n");
    $("use_profile").checked = a.use_profile !== false;
    $("my_papers").value = (a.my_papers || []).join("\n");
    $("max_age_days").value = a.max_age_days === undefined ? 3 : a.max_age_days;
    $("top_n").value = a.top_n === undefined ? 3 : a.top_n;
    $("email_to").value = a.email_to || "";
    $("email_from").value = a.email_from || "";
    $("kaggle_username").value = a.kaggle_username || "";
    $("run_time").value = a.run_time || "09:00";
    var zone = a.timezone || "";
    if (!zone) { try { zone = Intl.DateTimeFormat().resolvedOptions().timeZone || ""; } catch (e) { zone = ""; } }
    $("timezone").value = zone;
    var days = a.run_days || ["mon", "tue", "wed", "thu", "fri"];
    DAY_BOXES.forEach(function (box) { box.checked = days.indexOf(box.value) >= 0; });
  }

  function readForm() {
    return {
      github_token: $("token").value.trim() || getToken(),
      topics: lines("topics"), questions: lines("questions"), my_papers: lines("my_papers"),
      use_profile: $("use_profile").checked, max_age_days: $("max_age_days").value, top_n: $("top_n").value,
      email_to: $("email_to").value, email_from: $("email_from").value, smtp_password: $("smtp_password").value,
      kaggle_username: $("kaggle_username").value, kaggle_key: $("kaggle_key").value,
      run_time: $("run_time").value, timezone: $("timezone").value.trim(),
      run_days: DAY_BOXES.filter(function (b) { return b.checked; }).map(function (b) { return b.value; })
    };
  }

  function summary(info) {
    var box = $("saved_summary"), a = info.answers || {}, rows = [];
    box.textContent = "";
    var topics = (a.topics || []).concat(a.questions || []);
    var tsum = currentSets(info);
    if (tsum.active) { rows.push(["Topic set in use", tsum.active + " (" + Object.keys(tsum.sets).length + " saved)"]); }
    rows.push(["Following", topics.length ? topics.join("; ") : "(see your copy of Scribe on GitHub)"]);
    rows.push(["Runs", a.when || (info.cron ? "cron " + info.cron + " (UTC)" : "on a schedule")]);
    var now = new Date(), nx = fireTime(info.cron, now, 1), fmt = { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" };
    if (nx) { rows.push(["Next scheduled run", nx.toLocaleString([], fmt) + " (your time)"]); }
    var kinds = { schedule: "scheduled", workflow_dispatch: "started by hand" }, runs = info.runs || [];
    if (runs.length) {
      var r0 = runs[0];
      rows.push(["Latest run", new Date(r0.created_at).toLocaleString([], fmt) + ", " + (kinds[r0.event] || r0.event) + ", " +
                 (r0.status === "completed" ? (r0.conclusion || "done") : r0.status)]);
    } else { rows.push(["Latest run", "none yet"]); }
    var late = minutesLate(info.cron, runs, now, 20);
    if (late) { rows.push(["⚠ Late", "Today's scheduled run has not started, " + late + " minutes after its time. GitHub sometimes delays scheduled runs; " +
                           "press Run now to start it yourself."]); }
    rows.push(["Digest goes to", a.email_to || "the address you saved"]);
    rows.push(["Your copy", info.repo]);
    rows.forEach(function (row) {
      var p = document.createElement("p");
      var b = document.createElement("b");
      b.textContent = row[0] + ": ";
      p.appendChild(b);
      p.appendChild(document.createTextNode(row[1]));
      box.appendChild(p);
    });
  }

  function markSaved(info) {
    show("pw_pill", !!info.have.SMTP_PASSWORD);
    show("kk_pill", !!info.have.KAGGLE_KEY);
  }

  // Ask the user, on the page, a yes/no question. Resolves true (yes) or false (no).
  function ask(title, text, yesLabel, noLabel) {
    return new Promise(function (resolve) {
      $("ask_title").textContent = title; $("ask_text").textContent = text;
      $("ask_yes").textContent = yesLabel; $("ask_no").textContent = noLabel;
      show("ask", true);
      $("ask").scrollIntoView({ behavior: "smooth", block: "center" });
      var done = function (v) { show("ask", false); resolve(v); };
      $("ask_yes").onclick = function () { done(true); };
      $("ask_no").onclick = function () { done(false); };
    });
  }

  // ---- header sign-in chip and scroll motion ----
  function headerUser(login) {
    show("hdr_signin", !login); show("hdr_user", !!login); show("hdr_signout", !!login);
    $("hdr_name").textContent = login || ""; $("hdr_avatar").textContent = login ? login.charAt(0) : "?";
  }
  $("hdr_signin").onclick = function () {
    if (hasVault()) { openLock(); return; }
    goSetup();
    setTimeout(function () {
      $("connect").scrollIntoView({ behavior: "smooth", block: "center" });
      var t = $("token"); if (t && !t.closest(".hidden")) { t.focus({ preventScroll: true }); }
    }, 120);
  };
  $("hdr_signout").onclick = function () { forgetToken(false); window.scrollTo({ top: 0, behavior: "smooth" }); };

  // ---- two views in one page: the landing page, and the setup (#setup) ----
  function goSetup() { if (location.hash !== "#setup") { location.hash = "#setup"; } else { route(); } }
  function setView(which) {                              // landing | setup | dash: exactly one is shown
    ui.view = which === "landing" ? "setup" : which;     // where say() writes: the setup page's boxes unless on the dashboard
    document.body.classList.toggle("dashmode", which !== "landing");
    var ready0 = !!(ui.info && ui.info.configured), shell = which === "dash" ? $("dash_shell") : $("setup_shell");
    if (which !== "landing" && shell) {                  // the same sidebar follows the user from page to page
      var sb = $("sidebar"); if (sb.parentNode !== shell) { shell.insertBefore(sb, shell.firstChild); }
      shell.classList.toggle("noside", !ready0);
    }
    markSide(which);
    if (which !== "landing") { Array.prototype.forEach.call(document.querySelectorAll("#setupview .reveal"), function (el) { el.classList.add("in"); }); }
    show("back_dash", !!(ui.info && ui.info.configured));
    show("landing", which === "landing"); show("setupview", which === "setup"); show("dashview", which === "dash");
    var navb = $("nav_setup");
    if (navb) {
      var ready = !!(ui.info && ui.info.configured);
      navb.textContent = ready ? "My dashboard" : "Set up Scribe"; navb.setAttribute("href", ready ? "#dashboard" : "#setup");
      navb.classList.toggle("hidden", which !== "landing");
    }
  }
  function markSide(which) {
    var on = which === "dash" ? "side_over" : which === "setup" ? (ui.view === "topics" ? "side_topics" : "side_accounts") : "";
    ["side_over", "side_topics", "side_accounts"].forEach(function (id) { $(id).classList.toggle("on", id === on); });
  }
  function route() {
    var h = location.hash, ready = !!(ui.info && ui.info.configured);
    var which = h === "#setup" || h === "#topics" ? "setup" : (h === "#dashboard" && ready ? "dash" : "landing");
    if (which === "setup" && ready) { which = "dash"; }          // already set up: Back/#setup lead to the dashboard
    if (which === "dash") { ui.view = "dash"; dock("dash_dock"); renderDash(); }
    setView(which);
    if (which !== "landing") { window.scrollTo(0, 0); return; }
    var target = h.length > 1 ? document.getElementById(h.slice(1)) : null;
    if (target) { target.scrollIntoView(); } else { window.scrollTo(0, 0); }
  }
  // the run progress box and log are shared: they sit under whichever page started the run
  function dock(where) {
    var to = $(where); if (!to) { return; }
    ["run_box", "log"].forEach(function (id) { to.appendChild($(id)); });
  }
  function ago(ms) {
    var m = Math.round(ms / 60000), h = Math.round(m / 60);
    return m < 1 ? "just now" : m < 90 ? m + " min" : h < 36 ? h + " h" : Math.round(h / 24) + " days";
  }
  function renderDash() {
    var info = ui.info; if (!info) { return; }
    var a = info.answers || {}, now = new Date(), runs = info.runs || [], r0 = runs[0] || null;
    var dfmt = { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" };
    var hr = now.getHours();
    $("dash_hello").textContent = (hr < 12 ? "Good morning, " : hr < 18 ? "Good afternoon, " : "Good evening, ") + ui.login;
    var active = r0 && r0.status !== "completed", failed = r0 && r0.status === "completed" && r0.conclusion === "failure";
    var late = minutesLate(info.cron, runs, now, 20);
    if (active && !ui.poll && r0.id) { watchRun(info.repo, null, r0.id); }           // a run already going: show it live
    $("dash_run").disabled = !!active;
    var pill = $("dash_pill");
    pill.className = "pill" + (active ? " run" : failed ? " bad" : late ? " warn" : "");
    pill.textContent = active ? "Running now" : failed ? "Last run failed" : late ? "Today's run is late" : "All set";
    $("dash_sub").textContent = failed && !active ? "The last run did not finish. Run it again, or open it in Run history to see why." : active ? "A digest is being made on GitHub and Kaggle. You can close this page; the email arrives anyway." :
      "Scribe runs by itself. Everything is in place.";
    var al = $("dash_alert");
    al.className = "dash-alert" + (failed ? " bad" : "");
    show("dash_alert", !!(late || failed) && !active);
    al.textContent = failed ? "The last run did not succeed. Open it in Run history to see why, or run it again." :
      late ? "Today's scheduled run has not started, " + late + " minutes after its time. GitHub sometimes delays scheduled runs. Press Run my digest now to start it yourself." : "";
    var nx = fireTime(info.cron, now, 1);
    $("side_av").textContent = ui.login.charAt(0); $("side_name").textContent = ui.login; $("side_repo").href = "https://github.com/" + info.repo;
    var left = nx ? nx - now : 0, span = 24 * 3600e3, pct = nx ? Math.max(4, Math.min(100, Math.round(100 * (1 - Math.min(left, span) / span)))) : 0;
    $("dash_ring").style.setProperty("--pct", active ? 100 : pct);
    $("dash_count").textContent = active ? "Running" : nx ? ago(left) : "\u2014";
    $("dash_count_note").textContent = active ? "on GitHub + Kaggle" : "to next digest";
    $("dt_next").textContent = nx ? nx.toLocaleString([], dfmt) : "On your schedule";
    $("dt_next_note").textContent = nx ? "in " + ago(nx - now) + " \u00b7 " + (a.when || "your chosen days") : "";
    $("dt_last").textContent = r0 ? new Date(r0.created_at).toLocaleString([], dfmt) : "No runs yet";
    $("dt_last_note").textContent = r0 ? (r0.status === "completed" ? (r0.conclusion === "success" ? "Finished and emailed" : r0.conclusion === "failure" ? "Failed" : (r0.conclusion || "done")) : "In progress") +
      " \u00b7 " + (r0.event === "schedule" ? "scheduled" : "started by hand") : "";
    var ok = runs.filter(function (r) { return r.status === "completed" && r.conclusion === "success"; }).length, fin = runs.filter(function (r) { return r.status === "completed"; });
    $("st_rate").textContent = fin.length ? ok + " of " + fin.length : "\u2014";
    $("st_rate_note").textContent = fin.length ? "of your last runs finished and emailed" : "No finished runs yet";
    var mins = fin.filter(function (r) { return r.conclusion === "success" && r.run_started_at && r.updated_at; }).map(function (r) { return (Date.parse(r.updated_at) - Date.parse(r.run_started_at)) / 60000; });
    $("st_time").textContent = mins.length ? Math.round(mins.reduce(function (x, y) { return x + y; }, 0) / mins.length) + " min" : "\u2014";
    $("st_time_note").textContent = mins.length ? "from start to the email" : "Shown after a run finishes";
    $("st_top").textContent = "Top " + (a.top_n || 3) + " papers";
    $("st_top_note").textContent = "chosen from the last " + (a.max_age_days === undefined ? 3 : a.max_age_days) + " days of new papers";
    var kv = $("dash_kv"); kv.textContent = "";
    [["Schedule", a.when || (info.cron ? "cron " + info.cron + " (UTC)" : "on a schedule")],
     ["Digest sent from", a.email_from || "your saved Gmail"], ["Digest sent to", a.email_to || "your saved address"],
     ["Topic set", currentSets(info).active || "main"], ["Learns your field", a.use_profile === false ? "off" : "on"],
     ["Your copy", info.repo]].forEach(function (row) {
      var d = document.createElement("div"), dt = document.createElement("dt"), dd = document.createElement("dd");
      dt.textContent = row[0]; dd.textContent = row[1]; d.appendChild(dt); d.appendChild(dd); kv.appendChild(d);
    });
    $("dt_to").textContent = a.email_to || "Your saved address";
    $("dt_to_note").textContent = "Reader\u2019s Digest, top papers with short summaries";
    var chips = $("dash_chips"), items = (a.topics || []).concat(a.questions || []);
    chips.textContent = "";
    items.forEach(function (t) { var i = document.createElement("i"); i.textContent = t; chips.appendChild(i); });
    var sets = currentSets(info);
    $("dash_chips_note").textContent = items.length ? (sets.active ? "Topic set: " + sets.active + " (" + Object.keys(sets.sets).length + " saved)." : "") :
      "Set earlier on GitHub. Change my topics to manage lists here.";
    var ul = $("dash_runs"); ul.textContent = "";
    runs.forEach(function (r) {
      var li = document.createElement("li"), dot = document.createElement("span"), w = document.createElement("span"), l = document.createElement("a");
      var cls = r.status !== "completed" ? "run" : r.conclusion === "success" ? "ok" : r.conclusion === "failure" ? "bad" : "";
      dot.className = "dot " + cls; w.className = "when";
      w.textContent = new Date(r.created_at).toLocaleString([], dfmt) + " \u00b7 " + (r.event === "schedule" ? "scheduled" : "by hand") + " \u00b7 " +
        (r.status === "completed" ? (r.conclusion || "done") : r.status);
      l.textContent = "Details"; l.target = "_blank"; l.rel = "noopener noreferrer";
      if (/^https:\/\/github\.com\//.test(r.html_url || "")) { l.href = r.html_url; } else { l = document.createTextNode(""); }
      li.appendChild(dot); li.appendChild(w); li.appendChild(l); ul.appendChild(li);
    });
    if (!runs.length) { var e = document.createElement("li"); e.textContent = "No runs yet. Press Run my digest now."; ul.appendChild(e); }
    $("dash_repo").href = "https://github.com/" + info.repo;
  }
  function showDash() {
    ui.view = "dash";
    if (location.hash !== "#dashboard") { location.hash = "#dashboard"; } else { route(); }
  }
  window.addEventListener("hashchange", route);
  route();

  function countUp(el) {
    var end = parseInt(el.getAttribute("data-count"), 10), t0 = null;
    if (!end) { return; }
    function tick(t) {
      if (t0 === null) { t0 = t; }
      var k = Math.min(1, (t - t0) / 1100); el.textContent = String(Math.round(end * (1 - Math.pow(1 - k, 3))));
      if (k < 1) { window.requestAnimationFrame(tick); }
    }
    window.requestAnimationFrame(tick);
  }

  (function scrollMotion() {
    var calm = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    var bar = document.documentElement, head = document.querySelector(".site"), pending = false;
    function frame() {
      pending = false;
      var y = window.scrollY || 0, max = Math.max(1, bar.scrollHeight - window.innerHeight);
      bar.style.setProperty("--p", Math.min(1, y / max).toFixed(4));
      if (!calm) { bar.style.setProperty("--sy", String(Math.min(y, 1400))); }
      if (head) { head.classList.toggle("scrolled", y > 24); }
      var tl = document.querySelector(".timeline");
      if (tl && tl.offsetParent !== null) {
        var r = tl.getBoundingClientRect(), k = (window.innerHeight * 0.6 - r.top) / Math.max(1, r.height);
        tl.style.setProperty("--tl", Math.max(0, Math.min(1, k)).toFixed(4));
      }
    }
    window.addEventListener("scroll", function () { if (!pending) { pending = true; window.requestAnimationFrame(frame); } }, { passive: true });
    frame();
    var items = Array.prototype.slice.call(document.querySelectorAll(".reveal"));
    if (!("IntersectionObserver" in window)) { items.forEach(function (el) { el.classList.add("in"); }); bar.style.setProperty("--tl", "1"); return; }
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (e) {
        if (!e.isIntersecting) { return; }
        e.target.classList.add("in"); io.unobserve(e.target);
        Array.prototype.forEach.call(e.target.querySelectorAll("[data-count]"), countUp);
      });
    }, { threshold: 0.12, rootMargin: "0px 0px -6% 0px" });
    items.forEach(function (el) { io.observe(el); });
    // app sections glide in too
    Array.prototype.forEach.call(document.querySelectorAll("main#app section"), function (el) { el.classList.add("reveal"); io.observe(el); });
  })();

  function renderSets() {
    var ts = currentSets(ui.info), names = Object.keys(ts.sets), pick = $("set_pick");
    pick.textContent = "";
    names.forEach(function (n) {
      var o = document.createElement("option");
      o.value = n; o.textContent = n + (n === ts.active ? "  (in use)" : "");
      pick.appendChild(o);
    });
    if (ts.active && ts.sets[ts.active]) { pick.value = ts.active; }
    show("sets_box", names.length > 0);
    $("btn_start").textContent = ui.info && ui.info.configured ? "Save as a new set of topics" : "▶ Save my topics and start a test run";
  }
  function loadSetIntoForm(set) {
    $("topics").value = (set.topics || []).join("\n"); $("questions").value = (set.questions || []).join("\n");
    $("my_papers").value = (set.my_papers || []).join("\n"); $("use_profile").checked = set.use_profile !== false;
    $("max_age_days").value = set.max_age_days; $("top_n").value = set.top_n; $("set_name").value = "";
  }

  function showView(name) {
    ui.view = name; setView("setup"); ui.view = name; markSide("setup"); dock("setupview_dock");
    var ready1 = !!(ui.info && ui.info.configured);
    show("connect", !ready1);
    $("start").textContent = !ready1 ? "Set up Scribe" : name === "topics" ? "My topics" : "Accounts & schedule";
    Array.prototype.forEach.call(document.querySelectorAll("#setupview .sub, #setupview .pagehead"), function (el) { el.classList.toggle("hidden", ready1); });
    show("view_setup", name === "setup"); show("view_topics", name === "topics");
    if (name === "setup") { showStep(0); }
    show("saved", false); show("form", true); show("intro", false);
    if (ui.info) { renderSets(); }
    if (typeof location !== "undefined") { try { history.replaceState(null, "", "#setup"); } catch (e) { /* file:// */ } }
    var anchor = $("start"); if (anchor && anchor.scrollIntoView) { anchor.scrollIntoView({ behavior: "smooth" }); }
  }

  var CHECKS = [["your copy of Scribe", "Your own copy of Scribe on GitHub"],
                ["KAGGLE_USERNAME", "Kaggle username saved"], ["KAGGLE_KEY", "Kaggle API key saved (encrypted)"],
                ["SMTP_PASSWORD", "Gmail app password saved (encrypted)"], ["SCRIBE_EMAIL_FROM", "Sending address saved"],
                ["SCRIBE_EMAIL_TO", "Receiving address saved"], ["the daily schedule", "Daily schedule set"]];
  function keysReady(info) {
    return info.missing.every(function (n) { return n === "SCRIBE_CONFIG" || n === "ENABLE_DIGEST"; });
  }
  function renderReady(info) {
    var ul = $("ready_list"), ok = keysReady(info);
    ul.textContent = "";
    CHECKS.forEach(function (c) {
      var li = document.createElement("li");
      var good = info.missing.indexOf(c[0]) < 0;
      li.className = good ? "ok" : "bad"; li.textContent = c[1] + (good ? "" : ": missing");
      ul.appendChild(li);
    });
    show("ready_list", true); show("btn_next", ok);
    return ok;
  }

  async function connect() {
    var token = $("token").value.trim() || getToken();
    if (!token && hasVault()) { openLock(); return; }
    if (!token) { say("Paste your GitHub token first (step 1).", "bad"); return; }
    var pin = $("pin1").value, fresh = !!$("token").value.trim();
    if (fresh && $("remember").checked && pin.length < 8) { say("Choose a PIN or passphrase of at least 8 characters, so you can sign in later without the token.", "bad"); return; }
    setBusy(true); say("Checking GitHub…", "");
    try {
      var gh = new GitHub(token);
      ui.login = await gh.user();
      var kept = fresh ? await keepToken(token, $("remember").checked, pin) : true;
      $("token").value = ""; $("pin1").value = "";
      ui.info = await inspect(gh, ui.login);
      $("who").textContent = "Signed in to GitHub as " + ui.login + "." + (kept ? "" : $("remember").checked ?
        " Your browser would not save the locked token (private window, or storage blocked), so you will be asked again next time." : "");
      show("who", true); show("token_box", false); show("btn_connect", false); show("btn_forget", true);
      headerUser(ui.login); heroState(); loadPapers();
      fillForm(ui.info.answers);
      markSaved(ui.info);
      if (ui.info.configured) {
        show("saved", false); show("form", false); show("intro", false);
        say("", ""); showDash();
      } else if (keysReady(ui.info)) {
        showView("topics");                         // accounts are done: straight to the topics page
        say("Your accounts are connected. Choose what to follow.", "");
      } else {
        say("", ""); showView("setup"); show("intro", true);
      }
    } catch (e) {
      if (e && e.badToken) { try { sessionStorage.removeItem(TOKEN_KEY); } catch (x) { /* tab only */ } }
      if (!$("landing").classList.contains("hidden")) { goSetup(); }
      say(e instanceof CloudError ? e.message : "Something went wrong: " + e.message, "bad");
      show("token_box", true); show("btn_connect", true);
    }
    setBusy(false);
  }

  // ---- the live tracker: the workflow's steps, grouped into the stages a person cares about ----
  var STAGES = [
    [/^(set up job|run actions\/|install tools|kaggle login)/i, "Warming up", "Getting the cloud machine ready and checking your Kaggle login"],
    [/seen-papers history \(the/i, "Remembering what you have read", "Loading the list of papers already sent, so nothing repeats"],
    [/upload config/i, "Sending your topics to Kaggle", "Packing your topics and settings for the GPU"],
    [/run scribe on kaggle/i, "Reading and ranking papers", "Searching four sources, removing repeats, rating and summarising the best, on a free GPU. This is the long step."],
    [/fetch the last kaggle/i, "Fetching the last result", "Re-sending: no GPU needed"],
    [/save the digest/i, "Saving your digest", "Keeping the finished digest"],
    [/email the digest/i, "Emailing it to you", "Sending the Reader's Digest from your Gmail"],
    [/save the seen-papers/i, "Remembering what was sent", "Updating the list so tomorrow brings new papers"]
  ];
  async function runById(token, repo, id) {
    var gh = new GitHub(token), r = (await gh.get("/repos/" + repo + "/actions/runs/" + id)).data || {};
    var jobs = ((await gh.get("/repos/" + repo + "/actions/runs/" + id + "/jobs")).data || {}).jobs || [];
    return { run: { id: r.id, status: r.status, conclusion: r.conclusion || null, url: r.html_url, created: r.created_at },
             steps: jobs.length ? (jobs[0].steps || []) : [] };
  }
  function groupSteps(steps) {
    var out = STAGES.map(function (st) { return { title: st[1], note: st[2], rx: st[0], items: [] }; });
    steps.forEach(function (stp) {
      if (/^(complete job|post )/i.test(stp.name)) { return; }
      for (var i = 0; i < out.length; i++) { if (out[i].rx.test(stp.name)) { out[i].items.push(stp); return; } }
      out[0].items.push(stp);
    });
    return out.filter(function (g) { return g.items.length; }).map(function (g) {
      var st = g.items.some(function (i) { return i.status === "in_progress"; }) ? "active"
        : g.items.every(function (i) { return i.conclusion === "skipped"; }) ? "skipped"
        : g.items.some(function (i) { return i.conclusion === "failure"; }) ? "failed"
        : g.items.every(function (i) { return i.status === "completed"; }) ? "done" : "wait";
      var t0 = g.items.map(function (i) { return i.started_at && Date.parse(i.started_at); }).filter(Boolean);
      var t1 = g.items.map(function (i) { return i.completed_at && Date.parse(i.completed_at); }).filter(Boolean);
      var secs = t0.length ? Math.round(((st === "active" || !t1.length ? Date.now() : Math.max.apply(null, t1)) - Math.min.apply(null, t0)) / 1000) : 0;
      return { title: g.title, note: g.note, state: st, secs: secs };
    });
  }
  function renderTracker(steps) {
    var ol = $("tracker"), groups = groupSteps(steps);
    ol.textContent = "";
    groups.forEach(function (g) {
      var li = document.createElement("li"), ic = document.createElement("span"), tx = document.createElement("span"), b = document.createElement("b"), sm = document.createElement("small");
      li.className = "tk " + g.state; ic.className = "ic";
      ic.textContent = g.state === "done" ? "\u2713" : g.state === "failed" ? "\u2717" : g.state === "skipped" ? "\u2013" : g.state === "active" ? "\u25cf" : "";
      b.textContent = g.title;
      sm.textContent = (g.state === "skipped" ? "Not needed this time" : g.note) + (g.state !== "wait" && g.state !== "skipped" && g.secs ? " \u00b7 " + (g.secs >= 90 ? Math.round(g.secs / 60) + " min" : g.secs + " s") : "");
      tx.appendChild(b); tx.appendChild(sm); li.appendChild(ic); li.appendChild(tx); ol.appendChild(li);
    });
    var live = groups.filter(function (g) { return g.state !== "skipped"; }), done = live.filter(function (g) { return g.state === "done"; }).length;
    $("tracker_bar").style.width = (live.length ? Math.round(100 * (done + (live.some(function (g) { return g.state === "active"; }) ? .5 : 0)) / live.length) : 0) + "%";
    show("tracker", groups.length > 0); show("tracker_wrap", groups.length > 0);
  }

  function watchRun(repo, since, runId) {
    clearInterval(ui.poll);
    show("run_box", true);
    var token = getToken(), session = ui.session || 0;
    var tick = async function () {
      if ((ui.session || 0) !== session) { clearInterval(ui.poll); return; }       // signed out meanwhile
      try {
        var run, steps = [];
        if (runId) { var got = await runById(token, repo, runId); run = got.run; steps = got.steps; }
        else {
          run = await runStatus(token, repo, since);
          if (run.id) { try { steps = (await runById(token, repo, run.id)).steps; } catch (e) { steps = []; } }
        }
        $("run_status").textContent = "GitHub run: " + run.status + (run.conclusion ? " (" + run.conclusion + ")" : "");
        var link = $("run_link");
        link.href = run.url || ("https://github.com/" + repo + "/actions");
        show("run_link", true);
        renderTracker(steps);
        if (run.status === "completed") {
          clearInterval(ui.poll); ui.poll = 0;
          if (run.conclusion === "success") {
            say("The run finished and the digest was sent. From now on Scribe runs by itself at the scheduled time. " +
                "You can close this page.", "ok");
          } else {
            say("The run on GitHub did not succeed (" + run.conclusion + "). Open the link to see why.", "bad");
          }
          try { ui.info = await inspect(new GitHub(token), ui.login); if (ui.view === "dash") { renderDash(); } } catch (e) { /* the page stays as it is */ }
        } else {
          say("Running on GitHub and Kaggle. This takes about 20-40 minutes; you can close this page, the email " +
              "will arrive anyway.", "");
        }
      } catch (e) {
        $("run_status").textContent = "Could not read the run's progress (" + e.message + "). It keeps running on GitHub.";
      }
    };
    tick();
    ui.poll = setInterval(tick, 8000);
  }

  async function run(options) {
    var answers = readForm();
    $("log").textContent = ""; show("run_box", false);
    setBusy(true); say("Working on it…", "");
    try {
      var state = await launch(answers, options, addLog);
      if (state.updated) { $("smtp_password").value = ""; $("kaggle_key").value = ""; }
      ui.info = await inspect(new GitHub(answers.github_token), ui.login || state.repo.split("/")[0]);
      markSaved(ui.info); renderSets(); if (ui.view === "dash") { renderDash(); }
      if (state.asked) { watchRun(state.repo, state.asked); }
    } catch (e) {
      say(e instanceof CloudError ? e.message : "Something went wrong: " + e.message, "bad");
    }
    setBusy(false);
  }

  async function onFull() {
    if (!ui.info || !ui.info.configured) { say("Set Scribe up first: fill in the form and press the launch button.", "bad"); return; }
    var yes = await ask("Run the full digest now?",
      "This uses a Kaggle GPU session (about 20-40 minutes) and emails the full digest. Your settings are not changed.",
      "Yes, run it", "No");
    if (yes) { await run({ update: false, smoke: false }); }
  }

  $("btn_connect").onclick = connect;
  $("btn_forget").onclick = function () { forgetToken(false); };
  $("btn_full").onclick = onFull;
  function confirmRun() {
    return window.confirm("Run the full digest now?\n\nThis uses a Kaggle GPU session (about 20-40 minutes) and emails the digest. Your settings are not changed.");
  }
  $("btn_run_saved").onclick = function () { if (confirmRun()) { return run({ update: false, smoke: false }); } };
  $("btn_change").onclick = function () { showView("setup"); };
  $("btn_topics").onclick = function () {
    showView("topics");
    say(ui.info && ui.info.answers ? "" : "Your setup was not made with this page, so the page cannot see its current topics. " +
        "Add the full list you want.", "");
  };
  $("back_setup").onclick = function (ev) { ev.preventDefault(); showView("setup"); };
  $("btn_next").onclick = function () { showView("topics"); };

  $("btn_keys").onclick = async function () {
    if (!ui.info) { say("Connect GitHub first (step 1).", "bad"); return; }
    var a = readForm(), bad = keyProblems(a, ui.info.have);
    if (bad.length) { say(bad.join(" "), "bad"); return; }
    $("log").textContent = ""; setBusy(true); say("Saving and checking…", "");
    try {
      await launch(a, { keysOnly: true, runNow: false }, addLog);
      $("smtp_password").value = ""; $("kaggle_key").value = "";
      ui.info = await inspect(new GitHub(a.github_token), ui.login);
      markSaved(ui.info);
      say(renderReady(ui.info) ? "Everything Scribe needs to run is in place." :
          "Something is still missing: see the list below.", renderReady(ui.info) ? "ok" : "bad");
    } catch (e) {
      say(e instanceof CloudError ? e.message : "Something went wrong: " + e.message, "bad");
    }
    setBusy(false);
  };

  async function useSet(name, why) {
    var replace = true;
    if (ui.info.configured && !ui.info.answers) {
      replace = await ask("Use “" + name + "” for the daily digest?",
        "Your current setup was not made with this page, so this page cannot read it back or keep a copy of it. " +
        "Switching replaces it with “" + name + "”. Your keys, email and schedule are not touched.",
        "Yes, switch", "No, keep what is in use");
    } else {
      replace = await ask("Use “" + name + "” for the daily digest?",
        why + " Your other saved sets stay saved and you can switch back any time.", "Yes, use it", "No, keep what is in use");
    }
    if (!replace) { return false; }
    var a = readForm();
    $("log").textContent = ""; setBusy(true); say("Switching…", "");
    try {
      await launch(a, { topicsOnly: true, action: "switch", name: name, replaceConfirmed: true, runNow: false }, addLog);
      ui.info = await inspect(new GitHub(a.github_token), ui.login);
      renderSets(); say("Done: the daily digest now uses “" + name + "”.", "ok");
    } catch (e) { say(e instanceof CloudError ? e.message : "Something went wrong: " + e.message, "bad"); }
    setBusy(false);
    return true;
  }

  $("btn_load_set").onclick = function () {
    var ts = currentSets(ui.info), set = ts.sets[$("set_pick").value];
    if (set) { loadSetIntoForm(set); say("Loaded “" + $("set_pick").value + "” into the form. Change it and save to keep the result as a new set.", ""); }
  };
  $("btn_use_set").onclick = function () {
    var name = $("set_pick").value;
    if (name) { useSet(name, "This switches the daily digest to that set."); }
  };

  $("btn_start").onclick = async function () {
    if (!ui.info) { say("Connect GitHub first (step 1).", "bad"); return; }
    var a = readForm(), bad = topicProblems(a);
    if (bad.length) { say(bad.join(" "), "bad"); return; }
    var name = $("set_name").value.trim();
    if (!ui.info.configured) {                                     // first time: this becomes the default set, in use
      await run({ topicsOnly: true, action: "activate-new", name: name || "Default", replaceConfirmed: true, smoke: true });
      return;
    }
    var ts = currentSets(ui.info), active = ts.sets[ts.active], fresh = setOf(a, "");
    if (active && sig(active) === sig(fresh)) {
      say("These are the same topics as “" + ts.active + "”, which is already in use. Nothing to save.", "ok"); return;
    }
    $("log").textContent = ""; setBusy(true); say("Saving as a new set…", "");
    var saved = null;
    try {
      saved = await launch(a, { topicsOnly: true, action: "save-only", name: name, runNow: false }, addLog);
      ui.info = await inspect(new GitHub(a.github_token), ui.login);
      renderSets(); $("set_name").value = "";
      say(saved.duplicate ? "You already have this exact set, saved as “" + saved.set + "”. Nothing new to save." :
          "Saved as “" + saved.set + "”. What the daily digest uses did not change.", "ok");
    } catch (e) { say(e instanceof CloudError ? e.message : "Something went wrong: " + e.message, "bad"); }
    setBusy(false);
    if (saved && saved.set && saved.set !== ts.active) {
      await useSet(saved.set, "Until you do, the daily digest keeps using “" + (ts.active || "your current setup") + "”.");
    }
  };

  // ---- load topics / papers from a file (read in the browser, never sent anywhere) ----
  var MAX_UPLOAD_BYTES = 2000000, MAX_PAPERS = 60;
  function cleanItem(x) { return String(x).replace(/^\s*(?:[-*\u2022]|\d+[.)])\s+/, "").replace(/\s+/g, " ").trim(); }
  function csvRows(text) {
    var rows = [], row = [], cur = "", q = false, i, c, delim = /\t/.test(text.split("\n")[0]) ? "\t" : ",";
    for (i = 0; i < text.length; i++) {
      c = text[i];
      if (q) { if (c === '"') { if (text[i + 1] === '"') { cur += '"'; i++; } else { q = false; } } else { cur += c; } }
      else if (c === '"') { q = true; }
      else if (c === delim) { row.push(cur); cur = ""; }
      else if (c === "\n" || c === "\r") { if (c === "\r" && text[i + 1] === "\n") { i++; } row.push(cur); rows.push(row); row = []; cur = ""; }
      else { cur += c; }
    }
    if (cur || row.length) { row.push(cur); rows.push(row); }
    return rows.filter(function (r) { return r.some(function (v) { return v.trim(); }); });
  }
  function jsonItems(node, kind, out) {
    if (typeof node === "string") { out.push(node); }
    else if (Array.isArray(node)) { node.forEach(function (n) { jsonItems(n, kind, out); }); }
    else if (node && typeof node === "object") {
      var keys = kind === "papers" ? ["DOI", "doi", "title", "Title"] : ["topic", "name", "title", "Topic"], k, v;
      for (k = 0; k < keys.length; k++) { v = node[keys[k]]; if (typeof v === "string" && v.trim()) { out.push(v); return; } }
      if (Array.isArray(node.items)) { jsonItems(node.items, kind, out); }
    }
  }
  function parseUpload(name, text, kind) {
    var ext = (name.split(".").pop() || "").toLowerCase(), out = [], m, re;
    text = String(text).replace(/^\ufeff/, "");
    if (ext === "json") {
      try { jsonItems(JSON.parse(text), kind, out); } catch (e) { out = []; }
    } else if (kind === "papers" && ext === "bib") {
      re = /@\w+\s*\{[^@]*?(?=\n@|$)/g;
      (text.match(re) || []).forEach(function (entry) {
        var d = /\bdoi\s*=\s*[{"]\s*([^}"]+)/i.exec(entry), t = /\btitle\s*=\s*[{"]+\s*([^"]+?)\s*[}"]+\s*,?\s*(?:\n|$)/i.exec(entry);
        if (d) { out.push(d[1]); } else if (t) { out.push(t[1].replace(/[{}]/g, "")); }
      });
    } else if (kind === "papers" && ext === "ris") {
      var doi = "", title = "";
      text.split(/\r?\n/).concat(["ER  - "]).forEach(function (line) {
        m = /^([A-Z][A-Z0-9])  - ?(.*)$/.exec(line);
        if (!m) { return; }
        if (m[1] === "DO") { doi = m[2]; } else if ((m[1] === "TI" || m[1] === "T1") && !title) { title = m[2]; }
        else if (m[1] === "ER") { if (doi || title) { out.push(doi || title); } doi = ""; title = ""; }
      });
    } else if (ext === "csv" || ext === "tsv") {
      var rows = csvRows(text), head = rows.length ? rows[0].map(function (h) { return h.trim().toLowerCase(); }) : [], col = -1, c2;
      if (kind === "papers") {
        c2 = head.indexOf("doi"); if (c2 < 0) { c2 = head.indexOf("title"); }
        if (c2 < 0) { c2 = head.indexOf("article title"); }
        col = c2;
      } else {
        c2 = head.indexOf("topic"); if (c2 < 0) { c2 = head.indexOf("name"); }
        col = c2;
      }
      var body = col >= 0 ? rows.slice(1) : rows;
      body.forEach(function (r) { var v = r[col >= 0 ? col : 0]; if (v) { out.push(v); } });
    } else {
      text.split(/\r?\n/).forEach(function (l) { out.push(l); });
    }
    return normList(out.map(cleanItem).filter(function (x) { return x && x.length <= 400; }));
  }
  function loadFile(inputId, targetId, kind) {
    var input = $(inputId), msg = $("upload_msg");
    input.addEventListener("change", function () {
      var f = input.files && input.files[0];
      if (!f) { return; }
      var say = function (t) { if (msg) { msg.textContent = t; } };
      if (f.size > MAX_UPLOAD_BYTES) { say("That file is too big (limit 2 MB)."); input.value = ""; return; }
      var rd = new FileReader();
      rd.onload = function () {
        var items = parseUpload(f.name, rd.result, kind), box = $(targetId);
        if (kind === "papers" && items.length > MAX_PAPERS) { items = items.slice(0, MAX_PAPERS); say("Used the first " + MAX_PAPERS + " entries from " + f.name + "."); }
        else { say(items.length ? "Added " + items.length + " from " + f.name + "." : "Nothing usable found in " + f.name + ". Try one item per line."); }
        if (items.length) { box.value = normList(box.value.split(/\r?\n/).concat(items)).join("\n"); }
        input.value = "";
      };
      rd.onerror = function () { say("Could not read that file."); };
      rd.readAsText(f);
    });
  }

  loadFile("file_topics", "topics", "topics");
  loadFile("file_papers", "my_papers", "papers");
  if (typeof window !== "undefined") { window.__scribeParseUpload = parseUpload; window.__scribeVault = { lock: lockToken, unlock: unlockToken, has: hasVault, left: vaultLeft }; }

  $("yaml_box").addEventListener("toggle", function () {
    if (this.open) { $("yaml_prev").textContent = "# Scribe config (saved as the secret SCRIBE_CONFIG)\n" + toYaml(buildConfig(readForm())); }
  });
  ["topics", "questions", "my_papers"].forEach(function (id) {
    $(id).addEventListener("input", function () { if ($("yaml_box").open) { $("yaml_prev").textContent = "# Scribe config (saved as the secret SCRIBE_CONFIG)\n" + toYaml(buildConfig(readForm())); } });
  });

  // ---- page 1 as a guided stepper: one question group at a time, checked before moving on ----
  var STEPS = [["Where to send", function () { return document.querySelectorAll("#view_setup > section.more")[0]; }],
               ["Kaggle (the GPU)", function () { return document.querySelectorAll("#view_setup > section.more")[1]; }],
               ["Schedule", function () { return document.querySelectorAll("#view_setup > section.more")[2]; }],
               ["Save and check", function () { return $("check"); }]];
  var stepNow = 0;
  function stepProblem(n) {
    var a = readForm(), have = (ui.info && ui.info.have) || {};
    if (n === 0) {
      var to = String(a.email_to || "").split(",").map(function (x) { return x.trim(); }).filter(Boolean);
      if (!to.length || !to.every(function (e) { return EMAIL.test(e); })) { return "Enter the email address(es) that should receive the digest."; }
      if (!EMAIL.test(String(a.email_from || "").trim())) { return "Enter your Gmail address (the one the app password belongs to)."; }
      if (!String(a.smtp_password || "").trim() && !have.SMTP_PASSWORD) { return "Fill in the Gmail app password."; }
    } else if (n === 1) {
      if (!String(a.kaggle_username || "").trim()) { return "Fill in your Kaggle username."; }
      if (!String(a.kaggle_key || "").trim() && !have.KAGGLE_KEY) { return "Fill in your Kaggle API key."; }
    } else if (n === 2) {
      try { root.ScribeCron.cronFor(a.run_time, a.timezone, a.run_days || []); } catch (e) { return e.message; }
    }
    return "";
  }
  function showStep(n) {
    stepNow = Math.max(0, Math.min(STEPS.length - 1, n));
    var bar = $("stepbar"); bar.textContent = "";
    STEPS.forEach(function (st, i) {
      var sec = st[1](); if (sec) { sec.classList.toggle("hidden", i !== stepNow); if (i === stepNow) { sec.classList.add("in"); } }
      var li = document.createElement("li"), b = document.createElement("b");
      li.className = i === stepNow ? "on" : i < stepNow ? "done" : "";
      b.textContent = i < stepNow ? "\u2713" : String(i + 1); li.appendChild(b); li.appendChild(document.createTextNode(st[0])); bar.appendChild(li);
    });
    show("step_back", stepNow > 0); show("step_next", stepNow < STEPS.length - 1);
  }
  $("step_next").onclick = function () {
    var bad = stepProblem(stepNow);
    var m = $("msg_step"); m.textContent = bad; m.className = "msg" + (bad ? " bad" : "");
    if (bad) { return; }
    showStep(stepNow + 1);
  };
  $("step_back").onclick = function () { $("msg_step").textContent = ""; showStep(stepNow - 1); };
  showStep(0);

  // ---- the hero: real, current papers, and a Run button once signed in ----
  function heroState() {
    var on = !!ui.login;
    show("hero_run", on); show("hero_setup", !on);
    $("hero_setup").textContent = hasVault() ? "Sign in" : "Set up Scribe";
  }
  $("hero_setup").onclick = function (ev) { if (hasVault() && !ui.login) { ev.preventDefault(); openLock(); } };
  $("hero_run").onclick = function () { if (ui.info && ui.info.configured) { showDash(); if (confirmRun()) { run({ update: false, smoke: false }); } } else { goSetup(); } };
  $("dash_run").onclick = function () { if (confirmRun()) { run({ update: false, smoke: false }); } };
  $("dash_topics").onclick = function () { $("btn_topics").onclick(); };
  $("dash_accounts").onclick = function () { showView("setup"); };
  $("side_topics").onclick = function () { $("btn_topics").onclick(); };
  $("side_accounts").onclick = function () { showView("setup"); };
  $("side_over").onclick = function () { showDash(); };
  $("side_runs").onclick = function () { $("runs_card").scrollIntoView({ behavior: "smooth", block: "center" }); };
  $("side_out").onclick = function () { $("hdr_signout").onclick(); };

  var papersFor = "";
  async function loadPapers() {
    var topic = "";
    try { var a = (ui.info && ui.info.answers) || {}; topic = String((a.topics || [])[0] || "").replace(/["()\[\]{}:*\\~^]/g, " ").replace(/\s+/g, " ").trim().slice(0, 80); } catch (e) { topic = ""; }
    if (papersFor === "x" + topic) { return; }
    papersFor = "x" + topic;
    var mine = (ui.papersSeq = (ui.papersSeq || 0) + 1);
    var d2 = new Date(), d1 = new Date(d2.getTime() - 30 * 86400000), iso = function (d) { return d.toISOString().slice(0, 10); };
    var q = "HAS_ABSTRACT:y AND FIRST_PDATE:[" + iso(d1) + " TO " + iso(d2) + "]" + (topic ? " AND (" + topic + ")" : " AND OPEN_ACCESS:y") + " sort_cited:y";
    try {
      var r = await fetch("https://www.ebi.ac.uk/europepmc/webservices/rest/search?format=json&resultType=lite&pageSize=3&query=" + encodeURIComponent(q));
      if (!r.ok) { throw new Error("status " + r.status); }
      var list = ((await r.json()).resultList || {}).result || [];
      if (mine !== ui.papersSeq) { return; }                      // a newer request replaced this one
      [1, 2, 3].forEach(function (n) {
        var c = $("rp" + n); c.removeAttribute("href");
        c.querySelector("small").textContent = ""; c.querySelector("b").textContent = n === 1 ? "No new papers matched just now" : ""; c.querySelector("p").textContent = ""; c.querySelector("em").textContent = "";
      });
      list.slice(0, 3).forEach(function (p, i) {
        var el = $("rp" + (i + 1)); if (!el) { return; }
        var link = p.doi ? "https://doi.org/" + p.doi : (p.pmid ? "https://pubmed.ncbi.nlm.nih.gov/" + p.pmid + "/" : "");
        if (!/^https:\/\/(doi\.org|pubmed\.ncbi\.nlm\.nih\.gov)\//.test(link)) { link = ""; }
        el.querySelector("small").textContent = (p.journalTitle || "New paper") + " \u00b7 " + (p.firstPublicationDate || p.pubYear || "");
        el.querySelector("b").textContent = String(p.title || "").replace(/\.$/, "");
        el.querySelector("p").textContent = (p.authorString || "").replace(/\.$/, "");
        el.querySelector("em").textContent = p.citedByCount ? "\u2605 cited " + p.citedByCount + " times already" : "\u2605 just published";
        if (link) { el.href = link; } else { el.removeAttribute("href"); }
      });
      $("rp_note").textContent = topic ? "Real papers on \u201c" + topic + "\u201d, live from Europe PMC" : "Real recent papers, live from Europe PMC";
    } catch (e) { $("rp_note").textContent = "Could not load live papers just now"; papersFor = ""; }
  }

  fillForm(null);
  try { var legacy = localStorage.getItem(TOKEN_KEY); if (legacy && !hasVault()) { sessionStorage.setItem(TOKEN_KEY, legacy); } localStorage.removeItem(TOKEN_KEY); } catch (e) { /* storage blocked */ }
  heroState(); loadPapers();
  if (getToken()) { connect(); } else if (hasVault()) { openLock(); }
})(typeof window !== "undefined" ? window : this);
