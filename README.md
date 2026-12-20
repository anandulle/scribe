# Scribe

**Your private research assistant.** Every weekday morning Scribe asks whether it may look for new research on your topics. If you click **Start**, it:
1. searches the biomedical and AI literature;
2. skips everything you've already seen;
3. ranks the new papers;
4. summarizes the best few with an AI model running on your own laptop;
5. emails you **Reader's Digest**, with the full ranked list attached.

<p align="center">
  <img src="assets/scribe-overview.svg" alt="How Scribe works: your topics go through five steps (find, keep only new, rank, summarize, deliver). The AI model runs on your laptop with Ollama, or free in the cloud with GitHub Actions and a Kaggle GPU." width="100%">
</p>

## Quick start (5 minutes)

You need **Python 3.11+**, **[Ollama](https://ollama.com)** (the free app that runs the AI model on your machine) and a **Gmail app password** ([how to get one](#1-what-you-need)).

**macOS / Linux**

```bash
python3 -m venv ~/.scribe-venv && source ~/.scribe-venv/bin/activate
pip install "git+https://github.com/anandulle/scribe.git"

mkdir ~/scribe && cd ~/scribe
scribe init                 # creates configs/config.yaml and .env in this folder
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

Scribe can run by itself every weekday from **GitHub Actions**, with the AI model
(**Qwen3-30B-A3B** through vLLM) on **Kaggle's free T4 × 2 GPUs**, and the same email sent from
GitHub. It costs nothing, needs no paid AI API, and no computer has to stay switched on.

1. Fork this repository.
2. Add six secrets in GitHub (Settings → Secrets and variables → Actions): `KAGGLE_USERNAME`,
   `KAGGLE_KEY`, `SMTP_PASSWORD`, `SCRIBE_EMAIL_FROM`, `SCRIBE_EMAIL_TO` and `SCRIBE_CONFIG`
   (the text of your `config.yaml`). Then add the variable `ENABLE_DIGEST = true`.
3. Actions tab → **build-cache** → Run workflow (one time: saves the model on Kaggle, no GPU time).
4. Actions tab → **daily-digest** → Run workflow with *smoke_test* ticked. You should get a short
   digest email in about 15 minutes.

From then on it starts by itself Mon–Fri at 09:00 IST. To start a run yourself, or see how the last ones
went, from your phone or any browser: **[Research Runner](https://anandulle.github.io/research-runner/)**
(one tap; it uses a GitHub token kept only in your browser). Full steps, costs and troubleshooting:
[deploy/SETUP.txt](deploy/SETUP.txt).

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
| "no config found" | Run `scribe init` in the folder you run Scribe from |
| `scribe doctor` shows ✗ | It says what's missing: password, model or config |
| "Email login failed" | Create a new Gmail app password and put it in `.env` |
| The AI model isn't running | Scribe starts the Ollama app itself; otherwise open Ollama |
| No email arrived | Check `data/scribe.log`. If nothing was new, nothing is sent |
| An email failed to send | Those papers are kept and go out with the next run. Nothing is lost or sent twice |

---

## Project layout

```
src/scribe/
  cli.py            the `scribe` command (init, run, doctor, test-email, schedule)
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
