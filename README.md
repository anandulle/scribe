# Scribe

**Your private research assistant, for any topic.** Tell Scribe what you want to follow (quantum error correction, monetary policy, LLM agents, precision oncology, anything). Every day it:
1. learns what the best-known papers, journals and authors in that field are;
2. searches the literature (OpenAlex and arXiv for every field, plus PubMed and Europe PMC for biomedicine);
3. skips everything you've already seen;
4. ranks the new papers by relevance, importance, journal, lab and citations;
5. summarizes the best few with an AI model and emails you **Reader's Digest**, with the full ranked list attached.

<p align="center">
  <img src="assets/scribe-overview.svg" alt="How Scribe works: your topics go through five steps (find, keep only new, rank, summarize, deliver). The AI model runs on your laptop with Ollama, or free in the cloud with GitHub Actions and a Kaggle GPU." width="100%">
</p>

## What's new in 1.0

- **Any topic.** Not just biomedicine: prompts, sources and defaults are field-neutral (physics, economics, AI, medicine, anything).
- **Learns your field first.** Finds the best-known papers, journals and authors for each topic, then looks for new work that builds on them ([details](#learning-your-field)).
- **Research questions and your own key papers.** Ask specific questions, and add your own publications as a hint (never more than 30% of what it learns).
- **One simple setup, three ways in.** A point-and-click page that asks everything once and remembers it. It asks before changing anything that already exists.
- **Free cloud run from this one repository.** GitHub Actions plus a free Kaggle GPU (Qwen3-30B-A3B). No second repository; the list of papers you've seen lives on the `scribe-state` branch.
- **Windows fixes**, an optional OpenAlex key, and a much larger test suite.

## Pick your way in

| You are… | Do this | Needs |
|---|---|---|
| **Not technical** | Open the **web app** (`https://<owner>.github.io/scribe/`) and answer the form ([steps](#not-even-python-use-the-web-app)) | A browser and a GitHub account |
| **Comfortable with a download** | Double-click **`start.bat`** (Windows) or run `bash start.sh` (macOS/Linux) | Python 3.11+ |
| **A terminal person** | `pip install -e ".[setup]"` then `scribe setup`, or edit the files ([quick start](#quick-start-5-minutes)) | Python 3.11+ |

All three ask the same questions and end in the same place, so you can switch between them later.

## How to enter your details

Answer these once. Each line says what to type and where to get it.

| Field | What to type | Example / where to get it |
|---|---|---|
| **Topics** | One topic per line. Broad is fine, the AI writes the detailed searches. Up to 8 topics and questions together in the cloud | `quantum error correction`, `LLM agents for software engineering`, `monetary policy and inflation` |
| **Research questions** (optional) | A specific question per line | `Does retrieval augmentation reduce hallucinations in small models?` |
| **Learn each field first** | Leave ticked | Finds the field's best-known papers, journals and authors |
| **Your key publications** (optional) | DOIs, links or titles, one per line | `10.1038/s41586-021-03819-2` or the paper title |
| **How recent / top papers** | Days to look back (default 3) and papers per topic in the email (default 3) | `3` and `3` |
| **Send the digest to** | One or more addresses, comma separated | `you@gmail.com, colleague@uni.edu` |
| **Gmail address that sends it** | The Gmail account the app password belongs to | `you@gmail.com` |
| **Gmail app password** | 16 letters, spaces don't matter | [Turn on 2-step verification](https://myaccount.google.com/signinoptions/twosv), then [create an app password](https://myaccount.google.com/apppasswords) named "Scribe" |
| **Kaggle username and API key** (cloud) | From your Kaggle account | [Sign up](https://www.kaggle.com/account/login?phase=startRegisterTab), verify your phone number in [Settings](https://www.kaggle.com/settings) (needed for the GPU), then **API → Create New Token** |
| **GitHub token** (cloud) | A classic token with `repo` and `workflow` | [This link](https://github.com/settings/tokens/new?scopes=repo,workflow&description=Scribe%20setup) fills it in; press **Generate token** and copy it (starts with `ghp_`) |
| **Time, timezone, days** (cloud) | When the digest should start | `09:00`, `Asia/Kolkata`, Mon-Fri. The email arrives 20-40 minutes later |

Keys are stored encrypted on GitHub (cloud) or in the private `.env` on your computer, and are never shown again. Leave a key field blank later to keep the saved one.

---

## Easy setup (no file editing)

One repository, one page. Scribe asks every question once, remembers the answers, and (in the cloud) starts the pipeline for you.

**1. Start the setup app**

- **Windows:** download or clone this repository and double-click **`start.bat`**.
- **macOS / Linux:** `bash start.sh`

It finds Python 3.11+ ([download](https://www.python.org/downloads/) if missing), installs Scribe into a private `.venv`, and opens the setup page in your browser. (By hand: `pip install -e ".[setup]"` then `scribe setup`.)

**2. First time: answer the questions** ([what to type in each field](#how-to-enter-your-details)). Already set up: the page says **"Your settings are saved"** and offers **Run now with my saved settings** or **Change my settings** (the local page; the web app has **Change my topics** too).

**3. Choose where it runs.**

**In the cloud (recommended): free, and no computer has to stay on.** Press **▶ Save, launch and start**. Using only this one repository, Scribe then, on your behalf:

1. makes your own copy (fork) of Scribe on GitHub and switches GitHub Actions on;
2. stores your Kaggle login, Gmail password, addresses and your topics as **encrypted GitHub secrets**;
3. writes your daily time into the schedule (converted to UTC);
4. starts a short test run and shows its progress.

After that it runs by itself every day on a Kaggle GPU with **Qwen3-30B-A3B**, and GitHub emails you the digest. The list of papers you have already seen is kept on the **`scribe-state`** branch of your copy, so no second repository is needed.

> **Privacy:** a copy of a public repository is public, so the `scribe-state` branch is too. It holds paper links and titles, summaries and your topic names. It never holds passwords, keys or email addresses, and the digests themselves are only emailed. For a private history, give the workflow a `RESULTS_DEPLOY_KEY` and `RESULTS_REPO` (see [deploy/SETUP.txt](deploy/SETUP.txt)).

**On this computer:** choose the AI model (free local Ollama, or a hosted one), then **Save**, **Check everything**, **Send a test email** and **▶ Start**. Scribe runs in the background and emails you in a few minutes.

**Answered once, asked again only when you want.** Settings are stored in `configs/` and the private `.env`. If the configuration already exists, Scribe says so and asks **"Do you want to update it?"**. **No** changes nothing and goes straight on to running the pipeline; **Yes** updates only what you changed. A blank key field means "keep the saved one".

The page only listens on `127.0.0.1` and needs a one-time token, so other websites and other computers can't reach it. Press **Ctrl+C** in the terminal to close it. Prefer the terminal? Use the quick start below.

### Not even Python? Use the web app

For people with no IT background there is an optional **web app in this same repository** (the `app/` folder, published by this repository's own GitHub Pages at `https://<owner>.github.io/scribe/`). Nothing to install:

**Page 1: connect your accounts.**

1. Open the link and follow the on-page steps to create a GitHub token (one click opens GitHub with the right permissions ticked), then press **Connect**.
2. Fill in the Gmail address and app password, the Kaggle username and key, and the time you want the digest.
3. Press **Save and check**. The app makes your own copy of Scribe, stores your keys as encrypted secrets, sets the daily time and shows a ✓/✗ list of everything Scribe needs. When all are ✓, press **Continue**. (It confirms the details were saved; it cannot test that your Kaggle or Gmail details work.)

**Page 2: what to follow.** A short note explains what Scribe does. Then add your topics and research questions, and, if you like, papers you already have or like (type or paste them, or upload a `.bib`, `.ris`, `.csv`, `.json` or `.txt` list from Zotero, Mendeley, EndNote or Google Scholar; topics can be loaded from a `.txt`/`.csv`/`.json` file too). Files are read in your browser and never uploaded. Press **Save my topics and start a test run**. The daily digest is only switched on at this point.

It works entirely in your browser: it talks only to `api.github.com`, loads no third-party scripts, keeps your token in the browser tab (or on this device only if you tick *Remember*), and encrypts your keys before they leave the page. Come back any time: it shows **"Your settings are saved"** with **Run now**, **Change my topics** (only the topics change; keys, email and schedule are not touched) or **Change accounts or schedule**, and asks before it replaces anything that already exists.

*Repository owner, one time:* in **Settings → Pages**, set **Source** to **GitHub Actions**. The `pages` workflow then publishes `app/` on every change.

### Learning your field

With *Learn each field first* on, Scribe builds a **field profile** for every topic and question (refreshed monthly). It works the same for any field, because it uses OpenAlex, which covers all of them:

- **Landmark papers:** the field's most-cited recent papers (per year), plus papers the AI names from its own knowledge. Each AI-named paper is kept **only if OpenAlex finds a work with almost the same title**, so nothing invented gets in.
- **Your key publications** are added on top but capped at 30% of the landmarks, so the field always supplies the majority.
- From the landmarks Scribe learns the **core journals** and the **key authors**.
- Every day it then also looks for **new papers that cite a landmark** and **recent on-topic papers by a key author**, and ranks papers higher when they do (or appear in a core journal). The digest says why: "cites 2 landmark papers of this field".

`scribe profile` shows what was learned. `scribe profile --check` compares it with the normal search over the same days: how many of the normal search's papers the profile recognises, and how many on-topic papers it adds. Nothing in the existing search or ranking changes unless this is switched on.

> OpenAlex gives each network a free daily budget. If it runs out, searches pause until it resets. A free key (`OPENALEX_API_KEY` in `.env`, [get one](https://help.openalex.org/api/authentication/)) gives you your own.

---

## Quick start (5 minutes)

You need **Python 3.11+**, **[Ollama](https://ollama.com)** (the free app that runs the AI model on your machine) and a **Gmail app password** ([how to get one](#1-what-you-need)).

**macOS / Linux**

```bash
python3 -m venv ~/.scribe-venv && source ~/.scribe-venv/bin/activate
pip install "git+https://github.com/anandulle/scribe.git"

mkdir ~/scribe && cd ~/scribe
scribe init                 # creates configs/config.yaml and .env in this folder
                            # (or run `scribe setup` for the point-and-click page instead)
ollama pull qwen3:8b        # the AI model, one-time download (~5 GB)
```

**Windows (PowerShell)**

```powershell
py -3.11 -m venv $HOME\.scribe-venv; & $HOME\.scribe-venv\Scripts\Activate.ps1
pip install "git+https://github.com/anandulle/scribe.git"

mkdir $HOME\scribe; cd $HOME\scribe
scribe init
ollama pull qwen3:8b
```

Then fill in two files that `scribe init` created, and run it:

1. **`configs/config.yaml`**: your topics under `topics:` (broad headings are enough).
2. **`.env`**: `SCRIBE_EMAIL_TO`, `SCRIBE_EMAIL_FROM` and `SMTP_PASSWORD` (the Gmail app password).

```bash
scribe doctor               # checks everything and says exactly what is missing
scribe run                  # finds, ranks, summarizes and emails you the digest
```

That's it. To have it run by itself every weekday, see [step 5](#5-turn-on-the-weekday-mornings) (macOS/Linux), or [run it in the cloud](#run-it-in-the-cloud-no-laptop-needed) for free with no computer switched on.

---

**Nothing runs without your OK.** Weekends are off. If there's nothing new, nothing is sent. After each run the AI model is unloaded so your laptop's memory is free again.

---

## What you get

- **The email.** The top 3 papers per topic, each as a card:
  - title, journal and impact, senior author and lab;
  - relevance and importance scores;
  - a 4–6 sentence summary, key findings, methods, limitations, and why it matters;
  - links to the paper and its PDF.
- **The attachment.** A folder for the day, also kept on your computer:

```
digests/
  README.md                          index of every day, newest first
  2026/12/
    daily-digest-2026-12-08/
      README.md                      top papers per topic, with summaries
      precision-oncology.md          EVERY new paper today, ranked + journals by impact
      ai-in-histopathology.md
      cancer-multi-omics.md
      digest.html                    the email's card layout
    daily-digest-2026-12-08.zip      the same folder (attached to the email)
```

### How "best" is decided

Each new paper gets a score from five signals. The weights are adjustable in the config.

| Signal | Source | Default weight |
|---|---|---|
| Relevance to your topic | AI, all candidates compared with each other (1–10) | 35% |
| Importance of the contribution | AI (1–10) | 15% |
| Journal impact | OpenAlex 2-year citedness, toned down for young or small journals | 20% |
| Research-group strength | Senior author's h-index (OpenAlex) | 15% |
| Citations | Times cited so far | 15% |

A paper picked as a top paper for one topic is not picked again for another topic.

---

## Run it yourself

### 1. What you need

- **macOS** for the morning popups. Linux works too, but uses cron and has no popups. On
  **Windows**, `scribe run` works; schedule it with Task Scheduler, or use the cloud mode.
- **Python 3.11 or newer.**
- **[Ollama](https://ollama.com)**, a free app that runs the AI model on your machine. About 5 GB of disk space is needed for the model.
- **A Gmail account with an app password.** To get one, turn on 2-step verification, then create the password at <https://myaccount.google.com/apppasswords>. Any other SMTP mail server works too.

None of the literature sources need an API key.

### 2. Install

Either install the package directly (no clone needed, as in the quick start):

```bash
pip install "git+https://github.com/anandulle/scribe.git"
```

or clone it, if you want to change the code:

```bash
git clone https://github.com/anandulle/scribe.git
cd scribe
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\Activate.ps1
pip install -e .
```

Then download the AI model once:

```bash
ollama pull qwen3:8b
```

### 3. Configure

In the folder where you want Scribe to keep its settings, history and daily folders:

```bash
scribe init                  # creates configs/config.yaml and .env (never overwrites)
```

- In **`configs/config.yaml`**, set your topics under `topics:`. The file explains every other option.
- In **`.env`**, add your email addresses and Gmail app password:

  ```
  SCRIBE_EMAIL_TO=you@gmail.com            # several? separate them with commas
  SCRIBE_EMAIL_FROM=you@gmail.com          # the Gmail account the app password belongs to
  SMTP_PASSWORD=your-16-letter-app-password
  ```

Both files stay on your computer. They're in `.gitignore` and are never committed. Always run
`scribe` from this folder (it looks for `configs/config.yaml` here).

### 4. Check and try it

```bash
scribe doctor            # checks config, AI model, email settings, password file
scribe test-email        # sends a short test email
scribe run --dry-run     # does a full run and shows the result, saves and sends nothing
scribe run               # the real thing: saves the folder and emails you
```

The first run downloads a small embedding model, used to spot duplicates.

### 5. Turn on the weekday mornings

```bash
scribe schedule install  # macOS: installs a background job (launchd)
scribe schedule status   # is it installed? when did it last run?
scribe schedule uninstall
```

On weekdays between 10:00 and 11:00 a popup asks whether Scribe may run:
- **Start:** you get a notification, then the email a few minutes later.
- **Not today:** Scribe asks again the next weekday.
- **No answer:** the popup closes after 5 minutes and asks again 15 minutes later.

Between 17:00 and 18:00 a notice says Scribe is done for the day. On Linux, `schedule install` prints the crontab lines to add instead.

---

## Run it in the cloud (no laptop needed)

> **Easiest:** use the [web app](#not-even-python-use-the-web-app) or `scribe setup` and choose *In the cloud*. They do every step below for you. The manual steps are kept here for reference.

Scribe runs by itself on **GitHub Actions**, with the AI model (**Qwen3-30B-A3B** through vLLM) on **Kaggle's free T4 × 2 GPUs**. It costs nothing, needs no paid AI API, and no computer has to stay on. It uses only your own copy of this repository.

1. **Fork** this repository on GitHub.
2. In your fork, **Settings → Secrets and variables → Actions**, add six secrets: `KAGGLE_USERNAME`, `KAGGLE_KEY`, `SMTP_PASSWORD`, `SCRIBE_EMAIL_FROM`, `SCRIBE_EMAIL_TO`, and `SCRIBE_CONFIG` (the text of your config, see [config.kaggle.example.yaml](deploy/config.kaggle.example.yaml)). Add the variable `ENABLE_DIGEST = true`.
3. **Actions → daily-digest → Run workflow** with *smoke_test* ticked. You should get a short digest email in about 15-30 minutes.
4. From then on it starts by itself at the time in `.github/workflows/daily-digest.yml` (default Mon-Fri 03:30 UTC = 09:00 IST).

### If GitHub starts the schedule late (or not at all)

GitHub runs scheduled workflows on a best-effort basis: they can start late, or occasionally be skipped, especially on a new repository. As a safety net, `scribe watchdog` checks GitHub a little after the scheduled time and, **only if today's digest has not started**, pops up "Start it now?" (Yes starts the full digest, exactly like *Run workflow*). If everything is fine it stays silent.

```
scribe watchdog install              # Windows: a daily 10:00 check (change it with --time 10:30)
scribe watchdog                      # run the check now
scribe watchdog --dry-run            # only say what would happen
scribe watchdog status | uninstall
```

It needs the computer to be on around that time (a missed check runs as soon as the machine is next awake), and uses the token from `scribe setup` or your `gh auth login`. A line per check goes to `data/watchdog.log`. Your token is only sent to `api.github.com`.

The papers you have already seen are kept on the `scribe-state` branch of your copy. Full steps, costs and troubleshooting, including the optional private history repository: [deploy/SETUP.txt](deploy/SETUP.txt).

---

## Settings you'll most likely change

All settings are in `configs/config.yaml`.

| You want to… | Setting |
|---|---|
| Follow different topics | `topics:` (broad headings; the AI writes the specific searches) |
| Choose where to search | `search_provider:` any of `pubmed`, `europepmc`, `openalex`, `arxiv`, `rss` |
| See only recent papers | `recency.max_age_days` (default 3) |
| Change the days or time window | `schedule.days`, `schedule.time`, `schedule.until` |
| Summarize more or fewer papers | `ranking.top_n` (default 3 per topic) |
| Change what "best" means | `ranking.weights` |
| Use a different local model | `llm.model` (any model you've pulled in Ollama) |
| Use a hosted model instead | `llm.provider: openai` or `anthropic`, plus the API key in `.env` |
| Send through the Mac Mail app | `delivery_method: ["mail_app"]` (no password needed) |

After changing `schedule:`, run `scribe schedule install` again.

---

## Privacy and security

- **The AI model:** it runs on your machine. Only search terms leave it, sent to the public literature databases.
- **Secrets and personal details:** the password and your email addresses live only in `.env`, never in the config or the code. `scribe doctor` warns if other users can read that file.
- **Web pages:** they're fetched only from public internet addresses, with size limits, so a link in a feed can't reach into your home network.
- **Email:** the content is escaped and contains no scripts. Header injection is blocked.

## When something goes wrong

| Symptom | What to do |
|---|---|
| "no config found" | Run `scribe setup` (or `scribe init`) in the folder you run Scribe from |
| Setup page won't open | Open the address printed in the terminal (`http://127.0.0.1:8765/`) yourself; use `scribe setup --port 9000` if the port is busy |
| `scribe doctor` shows ✗ | It says what's missing: password, model or config |
| "Email login failed" | Create a new Gmail app password and put it in `.env` |
| The AI model isn't running | Scribe starts the Ollama app itself; otherwise open Ollama |
| No email arrived | Check `data/scribe.log`. If nothing was new, nothing is sent |
| An email failed to send | Those papers are kept and go out with the next run. Nothing is lost or sent twice |

---

## Project layout

```
src/scribe/
  cli.py            the `scribe` command (setup, profile, init, run, doctor, test-email, schedule)
  setup_ui.py       `scribe setup`: the local point-and-click setup page (templates/setup.html)
  cloud.py          the one-time cloud setup: your GitHub copy, secrets, schedule, first run
app/                the optional no-install web app (plain HTML/JS, published by GitHub Pages)
  sources/field_profile.py   learns each field's landmark papers, journals and authors
  templates/        starter config.yaml and .env, written by `scribe init`
  pipeline.py       one run: find → filter → rank → summarize → folder + email
  scheduler.py      weekday popups and the background job
  config.py         settings and their defaults
  sources/          literature sources, AI-written searches, journal/lab impact, page fetching
  processing/       duplicate detection, ranking, the AI model, summaries
  delivery/         the daily folder, the card email, sending
  storage/          the local "already seen" database
tests/              automated tests
configs/            config.example.yaml (`scribe init` writes a copy to config.yaml)
deploy/             the free cloud run: Kaggle worker, email sender, setup guide
assets/             the overview diagram (SVG, plus a 3200×1920 PNG for slides)
```

## Based on redpill

Scribe is built on **[redpill](https://github.com/Lemba13/redpill)** by Chinglemba (MIT license), and much of its foundation comes from there. redpill is an autonomous agent that searches the web daily for one topic, skips already-seen articles, summarizes new ones with a local Ollama model, and delivers a markdown or email digest.

**Kept from redpill**, with changes:
- the overall pipeline (search → extract → deduplicate → summarize → deliver);
- the SQLite "already seen" store;
- URL and semantic (embedding) deduplication;
- page and PDF text extraction;
- the Ollama client and JSON-parsing helpers;
- the commit-then-send-with-rollback delivery idea.

**New in Scribe:**

| Area | What's new |
|---|---|
| Sources | PubMed, Europe PMC (incl. bioRxiv/medRxiv), OpenAlex (all journals), arXiv and RSS, all free and needing no keys, queried in parallel with retries |
| Topics | Several topics in one run. You give only broad headings, and the AI writes the specific searches, including adjacent areas. They're cached and refreshed weekly |
| Ranking | Every new paper is ranked by AI relevance and importance (one batched call, 1–10 scale), journal impact (OpenAlex, damped for young or small journals), the senior author's h-index and citations. A paper is never the top pick in two topics |
| Summaries | Richer summaries: 4–6 sentences, key findings, methods, limitations and why it matters. Only the top 3 per topic are summarized |
| Output | A daily folder (`daily-digest-YYYY-MM-DD`) with every new paper ranked and journals by impact, zipped and attached |
| Email | The card-style "Reader's Digest" HTML email via Gmail, with the macOS Mail app as fallback |
| Schedule | Weekday-morning macOS popup (Start / Not today) through launchd, an evening "done for today" notice, and nothing on weekends. Nothing runs without permission |
| Resources | Starts Ollama when needed and unloads the model right after each run. Runs at low CPU and disk priority |
| Security | Fetches pages only from public addresses (redirects checked, size-capped). Blocks email header injection, passes text to AppleScript as arguments, and checks that `.env` is private |
| Tooling | `scribe doctor`, `scribe test-email`, `src/` package layout, and a new test suite |

**Removed from redpill** to keep Scribe lean:
- Tavily and Serper web search;
- the adaptive query planner (bandit, dimension registry);
- the feedback web service;
- term extraction;
- the knowledge-summary ("animus") and visualization tools;
- the weekly roundup.

## Development

```bash
pip install -e ".[dev]"
pytest
ruff check src tests
```

## License

MIT. See [LICENSE](LICENSE).
