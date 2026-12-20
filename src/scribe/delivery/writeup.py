"""
writeup.py — The daily digest folder (markdown) and the email that goes with it.

Folder layout (``digest.folder``, default ``digests/``)::

    digests/
      README.md                               index of every day, newest first
      2026/12/
        daily-digest-2026-12-07/
          README.md                           top 3 per topic, with summaries
          precision-oncology.md               every new paper today, ranked
          ai-in-histopathology.md
          cancer-multi-omics.md
        daily-digest-2026-12-07.zip           the same folder, attached to the email

The email body shows only the top 3 per topic; everything else is in the
attached folder.
"""

from __future__ import annotations

import html
import re
import zipfile
from datetime import date as _date
from pathlib import Path

NAME = "Reader's Digest"   # sender name, subject, headings

_SOURCE_LABELS = {"arxiv": "arXiv", "openalex": "OpenAlex", "pubmed": "PubMed",
                  "europepmc": "Europe PMC", "rss": "RSS"}
_DAY_DIR = re.compile(r"^daily-digest-(\d{4}-\d{2}-\d{2})(-\d+)?$")
_RANKING_NOTE = (
    "_Ranked by relevance and importance (rated by the AI, 1–5), journal impact (the "
    "journal's 2-year mean citations, toned down for young or small journals with a short "
    "track record — Nature Communications ≈ 21), research-group strength (senior "
    "author's h-index) and citations. Brand-new papers rarely have citations yet._"
)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _clean(text: object) -> str:
    """One line of LLM/scraped text, safe to put in markdown."""
    s = html.unescape(str(text or ""))
    s = " ".join(s.split())
    return s.replace("|", "/").replace("<", "‹").replace(">", "›")


def _url(value: object) -> str:
    u = str(value or "").strip()
    ok = u.lower().startswith(("http://", "https://")) and not any(c in u for c in "<> \n")
    return u if ok else ""


def _link(label: str, url: object) -> str:
    u = _url(url)
    return f"[{label}](<{u}>)" if u else ""


def _anchor(heading: str) -> str:
    """GitHub / VS Code style heading anchor."""
    s = re.sub(r"[^\w\- ]", "", heading.lower()).strip()
    return re.sub(r"\s", "-", s)


def topic_file(topic: str) -> str:
    return (re.sub(r"[^a-z0-9]+", "-", topic.lower()).strip("-") or "topic") + ".md"


def _dots(score: object) -> str:
    try:
        n = max(1, min(5, int(score)))
    except (TypeError, ValueError):
        return "–"
    return "●" * n + "○" * (5 - n) + f" {n}/5"


def _long_date(iso: str) -> str:
    d = _date.fromisoformat(iso)
    return f"{d:%A}, {d.day} {d:%B %Y}"


def _short_date(iso: str) -> str:
    d = _date.fromisoformat(iso)
    return f"{d.day} {d:%b %Y}"


def _n(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def _venue(item: dict) -> str:
    return _clean(item.get("venue")) or _SOURCE_LABELS.get(str(item.get("source") or ""), "")


def _who(item: dict) -> str:
    who = _clean(item.get("senior_author"))
    if who and item.get("institutions"):
        who += ", " + "; ".join(_clean(i) for i in item["institutions"][:2])
    return who


# ---------------------------------------------------------------------------
# README.md — the top papers
# ---------------------------------------------------------------------------

def _paper(rank: int, item: dict) -> str:
    title = _clean(item.get("title")) or "(untitled)"
    lines = [f"### {rank}. {title}", ""]
    where = [f"**{_venue(item)}**"] if _venue(item) else []
    if _who(item):
        where.append(_who(item))
    published = str(item.get("published_date") or "")[:10]
    if published:
        where.append(published)
    if where:
        lines += [" · ".join(where), ""]

    cited, impact, h = item.get("citations"), item.get("venue_impact"), item.get("senior_h_index")
    lines += [
        "| Relevance | Importance | Journal impact | Lab (h-index) | Cited by |",
        "|:--|:--|:--:|:--:|:--:|",
        f"| {_dots(item.get('relevance_score'))} | {_dots(item.get('importance_score'))} "
        f"| {impact if impact is not None else '–'} | {h if h is not None else '–'} "
        f"| {cited if cited is not None else '–'} |",
        "",
    ]
    signals = [s for s in (item.get("field_signals") or []) if _clean(s)]
    if signals:
        lines += ["**Why it stands out in this field.** " + "; ".join(_clean(s) for s in signals), ""]
    if _clean(item.get("summary")):
        lines += ["**In short.** " + _clean(item.get("summary")), ""]
    findings = [f for f in (item.get("key_findings") or []) if _clean(f)]
    if findings:
        lines += ["**Key findings**", ""] + [f"- {_clean(f)}" for f in findings] + [""]
    if _clean(item.get("methods")):
        lines += ["**How they did it.** " + _clean(item.get("methods")), ""]
    if _clean(item.get("key_insight")):
        lines += [f"> **Why it matters:** {_clean(item.get('key_insight'))}", ""]
    if _clean(item.get("limitations")):
        lines += ["**Limitations.** " + _clean(item.get("limitations")), ""]
    links = [x for x in (_link("Read the paper", item.get("url")), _link("PDF", item.get("pdf_url")),
                         _link("Code", item.get("code_url"))) if x]
    if links:
        lines += [" · ".join(links), ""]
    return "\n".join(lines)


def render_readme(sections: list[dict], date: str, model: str = "") -> str:
    """Day README: top papers per topic. *sections*: [{"topic", "items", "all", "queries"}]."""
    shown = sum(len(s["items"]) for s in sections)
    total = sum(len(s.get("all") or s["items"]) for s in sections)
    stats = [_n(len(sections), "topic"), f"top {shown} of {_n(total, 'new paper')}"]
    if model:
        stats.append(f"summarized by {model}")

    out = [f"# {NAME} — {_long_date(date)}", "", "> " + " · ".join(stats), ""]
    out += ["| Topic | Top picks | All new papers today |", "|:--|:--:|:--|"]
    for s in sections:
        title = s["topic"].capitalize()
        n_all = len(s.get("all") or s["items"])
        out.append(f"| [{title}](#{_anchor(title)}) | {len(s['items'])} "
                   f"| [{_n(n_all, 'paper')}, ranked]({topic_file(s['topic'])}) |")
    out.append("")
    for s in sections:
        title = s["topic"].capitalize()
        out += ["---", "", f"## {title}", ""]
        if s.get("queries"):
            out += ["<sub>Searched for: " + " · ".join(_clean(q) for q in s["queries"]) + "</sub>", ""]
        for rank, item in enumerate(s["items"], 1):
            out.append(_paper(rank, item))
        n_all = len(s.get("all") or s["items"])
        out += [f"➜ **[All {_n(n_all, 'new paper')} on {s['topic']}, ranked]"
                f"({topic_file(s['topic'])})**", ""]
    out += ["---", "", _RANKING_NOTE, ""]
    return "\n".join(out)


# ---------------------------------------------------------------------------
# <topic>.md — every new paper, ranked, plus the journals
# ---------------------------------------------------------------------------

def render_topic_list(section: dict, date: str) -> str:
    papers = section.get("all") or section["items"]
    top = {i.get("url") for i in section["items"]}
    out = [f"# {section['topic'].capitalize()} — all new papers", "",
           f"> {_long_date(date)} · {_n(len(papers), 'paper')}, best first · "
           "⭐ = summarized in the [README](README.md)", ""]
    out += ["| # | Paper | Journal | Journal impact | Lab (h-index) | Cited | Published |",
            "|--:|:--|:--|:--:|:--:|:--:|:--:|"]
    for n, it in enumerate(papers, 1):
        title = _clean(it.get("title")) or "(untitled)"
        if len(title) > 150:
            title = title[:147] + "…"
        link = _url(it.get("url"))
        cell = f"[{title}](<{link}>)" if link else title
        if it.get("url") in top:
            cell = "⭐ " + cell
        imp, h, c = it.get("venue_impact"), it.get("senior_h_index"), it.get("citations")
        out.append(
            f"| {n} | {cell} | {_venue(it)[:45]} | {imp if imp is not None else ''} "
            f"| {h if h is not None else ''} | {c if c else ''} "
            f"| {str(it.get('published_date') or '')[:10]} |"
        )
    out += ["", _journal_table(papers), "", _RANKING_NOTE, ""]
    return "\n".join(out)


def journal_key(name: str) -> str:
    """Same journal despite case/punctuation: 'The Lancet. Oncology' == 'Lancet oncology'."""
    words = re.sub(r"[^\w&]+", " ", name.casefold()).split()
    if words and words[0] == "the":
        words = words[1:]
    return " ".join(w if w != "and" else "&" for w in words)


def _journal_table(papers: list[dict]) -> str:
    """Journals that published today's papers, highest impact first."""
    journals: dict[str, dict] = {}
    for it in papers:
        name = _venue(it)
        if not name:
            continue
        j = journals.setdefault(journal_key(name), {"n": 0, "impact": None, "names": {}})
        j["n"] += 1
        j["names"][name] = j["names"].get(name, 0) + 1
        if it.get("venue_impact") is not None:
            j["impact"] = max(j["impact"] or 0, float(it["venue_impact"]))
    if not journals:
        return ""
    for j in journals.values():   # show the most common spelling, preferring Title Case
        j["name"] = max(j["names"], key=lambda n: (j["names"][n], sum(c.isupper() for c in n)))
    rows = sorted(((j["name"], j) for j in journals.values()),
                  key=lambda kv: (-(kv[1]["impact"] or -1), -kv[1]["n"], kv[0].lower()))
    out = ["## Journals today, by impact", "", "| # | Journal | Impact | Papers |",
           "|--:|:--|:--:|:--:|"]
    for n, (name, j) in enumerate(rows, 1):
        imp = "" if j["impact"] is None else f"{j['impact']:.1f}"
        out.append(f"| {n} | {name} | {imp} | {j['n']} |")
    return "\n".join(out)


# ---------------------------------------------------------------------------
# The email (top 3 per topic only)
# ---------------------------------------------------------------------------

_RULE = "━" * 34
_THIN = "─" * 34
_NUM = "①②③④⑤⑥⑦⑧⑨⑩"


def _pretty_date(value: object) -> str:
    raw = str(value or "")[:10]
    try:
        return _short_date(raw)
    except ValueError:
        return raw


def _email_paper(rank: int, item: dict) -> list[str]:
    num = _NUM[rank - 1] if rank <= len(_NUM) else f"{rank}."
    out = [f"{num}  {_clean(item.get('title')) or '(untitled)'}", ""]

    facts = []
    venue = _venue(item)
    if venue:
        imp = item.get("venue_impact")
        facts.append(("Journal", venue + (f"  (impact {imp})" if imp is not None else "")))
    who = _who(item)
    if who:
        h = item.get("senior_h_index")
        facts.append(("Lab", who + (f"  (h-index {h})" if h is not None else "")))
    when = _pretty_date(item.get("published_date"))
    cited = item.get("citations")
    if when or cited:
        facts.append(("Published", when + (f"  ·  cited {cited}×" if cited else "")))
    facts.append(("Scores", f"relevance {_dots(item.get('relevance_score'))}  ·  "
                            f"importance {_dots(item.get('importance_score'))}"))
    out += [f"   {label}: {value}" for label, value in facts] + [""]

    def block(heading: str, text: str) -> None:
        if text:
            out.extend([f"   {heading}", f"   {text}", ""])

    block("IN SHORT", _clean(item.get("summary")))
    findings = [f for f in (item.get("key_findings") or []) if _clean(f)]
    if findings:
        out.append("   KEY FINDINGS")
        out += [f"   •  {_clean(f)}" for f in findings]
        out.append("")
    block("HOW THEY DID IT", _clean(item.get("methods")))
    block("WHY IT MATTERS", _clean(item.get("key_insight")))
    block("LIMITATIONS", _clean(item.get("limitations")))

    links = [(label, _url(item.get(key))) for label, key in
             (("Read", "url"), ("PDF", "pdf_url"), ("Code", "code_url"))]
    out += [f"   {label}: {u}" for label, u in links if u]
    out.append("")
    return out


def render_email(sections: list[dict], date: str, folder: Path | None, attached: bool) -> str:
    """Plain-text email: a contents list, then the top papers per topic in full."""
    shown = sum(len(s["items"]) for s in sections)
    total = sum(len(s.get("all") or s["items"]) for s in sections)
    out = [NAME.upper(), _long_date(date),
           f"Top {shown} of {_n(total, 'new paper')} today", "", _RULE, "", "IN THIS EMAIL"]
    for s in sections:
        n_all = len(s.get("all") or s["items"])
        out.append(f"   •  {s['topic'].capitalize()} — top {len(s['items'])} of {n_all}")
    out.append("")
    for s in sections:
        out += [_RULE, s["topic"].upper(), _RULE, ""]
        for rank, item in enumerate(s["items"], 1):
            out += _email_paper(rank, item)
            out += [_THIN, ""]
    rest = total - shown
    out += [_RULE, "THE FULL LIST", ""]
    msg = f"All {_n(total, 'new paper')}"
    if rest > 0:
        msg += f" ({rest} more than shown here)"
    msg += " are ranked by topic, with the journals they appeared in"
    where = []
    if attached:
        where.append("in the attached files (README.md + one list per topic)")
    if folder:
        where.append(f"on your Mac in {folder}")
    out += [msg + (" — " + " and ".join(where) if where else "") + "."]
    return "\n".join(out) + "\n"


def email_subject(sections: list[dict], date: str) -> str:
    total = sum(len(s.get("all") or s["items"]) for s in sections)
    shown = sum(len(s["items"]) for s in sections)
    return f"{NAME} · {_short_date(date)} — top {shown} of {_n(total, 'new paper')}"


# ---------------------------------------------------------------------------
# Saving: the day folder, its zip, and the index
# ---------------------------------------------------------------------------

def save_daily_folder(sections: list[dict], date: str, root: str | Path,
                      model: str = "") -> tuple[Path, Path]:
    """Write the day folder and its zip. Returns (folder, zip_path)."""
    d = _date.fromisoformat(date)
    month_dir = Path(root) / f"{d:%Y}" / f"{d:%m}"
    name = f"daily-digest-{date}"
    folder = month_dir / name
    n = 2
    while folder.exists():
        folder = month_dir / f"{name}-{n}"
        n += 1
    folder.mkdir(parents=True)
    (folder / "README.md").write_text(render_readme(sections, date, model), encoding="utf-8")
    for s in sections:
        (folder / topic_file(s["topic"])).write_text(render_topic_list(s, date), encoding="utf-8")
    (folder / "digest.html").write_text(render_html(sections, date), encoding="utf-8")

    zip_path = folder.with_suffix(".zip")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(folder.iterdir()):
            zf.write(f, f"{folder.name}/{f.name}")
    update_index(root)
    return folder.resolve(), zip_path.resolve()


def update_index(root: str | Path) -> Path:
    """Rewrite ``<root>/README.md``: every day, newest first, grouped by month."""
    root = Path(root)
    entries = []
    for p in root.glob("*/*/daily-digest-*"):
        m = _DAY_DIR.match(p.name)
        if not m or not p.is_dir():
            continue
        stats = ""
        readme = p / "README.md"
        if readme.exists():
            for line in readme.read_text(encoding="utf-8").splitlines()[:6]:
                if line.startswith("> "):
                    stats = line[2:].strip()
                    break
        entries.append((m.group(1), m.group(2) or "", p, stats))
    entries.sort(key=lambda e: (e[0], len(e[1]), e[1]), reverse=True)

    out = ["# Daily digests", "",
           "Newest first. Each day: the top papers per topic, and every new paper ranked.", ""]
    month = None
    for iso, suffix, p, stats in entries:
        d = _date.fromisoformat(iso)
        if (d.year, d.month) != month:
            month = (d.year, d.month)
            out += ["", f"## {d:%B %Y}", ""]
        label = f"{d:%a} {d.day} {d:%b}" + (f" (run {suffix[1:]})" if suffix else "")
        out.append(f"- [{label}]({p.relative_to(root).as_posix()}/README.md)"
                   + (f" — {stats}" if stats else ""))
    root.mkdir(parents=True, exist_ok=True)
    index = root / "README.md"
    index.write_text("\n".join(out).strip() + "\n", encoding="utf-8")
    return index


# ---------------------------------------------------------------------------
# HTML version (cards) — email-safe: tables + inline styles, works in Gmail
# ---------------------------------------------------------------------------

_ACCENTS = ["#4f46e5", "#0d9488", "#db2777", "#d97706", "#2563eb", "#7c3aed"]
_FONT = ("-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif")


def _h(text: object) -> str:
    return html.escape(" ".join(html.unescape(str(text or "")).split()), quote=True)


def _chip(text: str, bg: str = "#f1f5f9", fg: str = "#334155") -> str:
    return (f'<span style="display:inline-block;margin:0 6px 6px 0;padding:4px 10px;'
            f'border-radius:999px;background:{bg};color:{fg};font-size:12px;'
            f'line-height:16px;white-space:nowrap">{text}</span>')


def _html_dots(score: object, color: str) -> str:
    try:
        n = max(1, min(5, int(score)))
    except (TypeError, ValueError):
        return '<span style="color:#94a3b8">–</span>'
    return (f'<span style="color:{color};letter-spacing:2px">{"●" * n}</span>'
            f'<span style="color:#cbd5e1;letter-spacing:2px">{"●" * (5 - n)}</span>')


def _label(text: str, color: str = "#64748b") -> str:
    return (f'<div style="margin:16px 0 6px;font-size:11px;font-weight:700;letter-spacing:1px;'
            f'text-transform:uppercase;color:{color}">{text}</div>')


def _button(label: str, url: str, color: str, solid: bool) -> str:
    style = (f"background:{color};color:#ffffff;border:1px solid {color}" if solid
             else f"background:#ffffff;color:{color};border:1px solid {color}")
    return (f'<a href="{_h(url)}" style="display:inline-block;margin:0 8px 0 0;padding:9px 16px;'
            f'border-radius:8px;{style};font-size:13px;font-weight:600;text-decoration:none">'
            f'{label}</a>')


def _html_card(rank: int, item: dict, accent: str) -> str:
    title = _h(_clean(item.get("title")) or "(untitled)")
    url = _url(item.get("url"))
    title_html = (f'<a href="{_h(url)}" style="color:#0f172a;text-decoration:none">{title}</a>'
                  if url else title)

    chips = []
    venue = _venue(item)
    if venue:
        imp = item.get("venue_impact")
        chips.append(_chip("📰 " + _h(venue) + (f" · impact {imp}" if imp is not None else ""),
                           "#eef2ff", "#3730a3"))
    who = _who(item)
    if who:
        h = item.get("senior_h_index")
        chips.append(_chip("🔬 " + _h(who) + (f" · h-index {h}" if h is not None else ""),
                           "#ecfdf5", "#065f46"))
    when = _pretty_date(item.get("published_date"))
    if when:
        chips.append(_chip("📅 " + _h(when)))
    if item.get("citations"):
        chips.append(_chip(f"❝ cited {int(item['citations'])}×"))
    for signal in (item.get("field_signals") or [])[:2]:      # why the field profile liked it
        chips.append(_chip("⭐ " + _h(signal), "#fffbeb", "#92400e"))

    body = []
    if _clean(item.get("summary")):
        body.append(_label("In short") + f'<p style="margin:0;font-size:15px;line-height:23px;'
                    f'color:#1e293b">{_h(item.get("summary"))}</p>')
    findings = [f for f in (item.get("key_findings") or []) if _clean(f)]
    if findings:
        lis = "".join(f'<li style="margin:0 0 6px">{_h(f)}</li>' for f in findings)
        body.append(_label("Key findings") + f'<ul style="margin:0;padding-left:20px;font-size:14px;'
                    f'line-height:21px;color:#1e293b">{lis}</ul>')
    if _clean(item.get("methods")):
        body.append(_label("How they did it") + f'<p style="margin:0;font-size:14px;line-height:21px;'
                    f'color:#334155">{_h(item.get("methods"))}</p>')
    if _clean(item.get("key_insight")):
        body.append(
            f'<div style="margin:16px 0 0;padding:12px 14px;border-left:4px solid {accent};'
            f'background:#f8fafc;border-radius:0 8px 8px 0">'
            f'<div style="font-size:11px;font-weight:700;letter-spacing:1px;text-transform:uppercase;'
            f'color:{accent};margin-bottom:4px">Why it matters</div>'
            f'<div style="font-size:14px;line-height:21px;color:#0f172a">{_h(item.get("key_insight"))}</div></div>')
    if _clean(item.get("limitations")):
        body.append(_label("Limitations", "#94a3b8") + f'<p style="margin:0;font-size:13px;'
                    f'line-height:20px;color:#64748b">{_h(item.get("limitations"))}</p>')

    buttons = []
    if url:
        buttons.append(_button("Read the paper", url, accent, True))
    for label, key in (("PDF", "pdf_url"), ("Code", "code_url")):
        if _url(item.get(key)):
            buttons.append(_button(label, _url(item.get(key)), accent, False))

    scores = (f'<div style="margin:4px 0 0;font-size:12px;color:#64748b">Relevance '
              f'{_html_dots(item.get("relevance_score"), accent)} &nbsp;&nbsp; Importance '
              f'{_html_dots(item.get("importance_score"), accent)}</div>')

    return f'''
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 16px;background:#ffffff;border:1px solid #e2e8f0;border-radius:14px;border-collapse:separate">
<tr><td style="padding:20px 22px">
  <table role="presentation" cellpadding="0" cellspacing="0" width="100%"><tr>
    <td width="40" valign="top"><div style="width:32px;height:32px;border-radius:16px;background:{accent};color:#ffffff;font-size:15px;font-weight:700;line-height:32px;text-align:center">{rank}</div></td>
    <td valign="top"><div style="font-size:18px;line-height:25px;font-weight:700;color:#0f172a">{title_html}</div>{scores}</td>
  </tr></table>
  <div style="margin:14px 0 0">{"".join(chips)}</div>
  {"".join(body)}
  {f'<div style="margin:18px 0 0">{"".join(buttons)}</div>' if buttons else ""}
</td></tr></table>'''


def render_html(sections: list[dict], date: str, folder: Path | None = None,
                attached: bool = False) -> str:
    """The digest as a card-style HTML page / email body."""
    shown = sum(len(s["items"]) for s in sections)
    total = sum(len(s.get("all") or s["items"]) for s in sections)
    toc = "".join(
        f'<a href="#t{i}" style="text-decoration:none">'
        + _chip(f'{_h(s["topic"].capitalize())} · {len(s["items"])} of {len(s.get("all") or s["items"])}',
                "#ffffff", _ACCENTS[i % len(_ACCENTS)]) + "</a>"
        for i, s in enumerate(sections))
    parts = [f'''<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_h(NAME)} — {_h(_long_date(date))}</title></head>
<body style="margin:0;padding:0;background:#f1f5f9;font-family:{_FONT}">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f1f5f9"><tr><td align="center" style="padding:24px 12px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:680px">
<tr><td style="padding:28px 26px;background:#0f172a;border-radius:16px">
  <div style="font-size:12px;font-weight:700;letter-spacing:2px;text-transform:uppercase;color:#a5b4fc">{_h(NAME)}</div>
  <div style="margin:6px 0 4px;font-size:26px;line-height:32px;font-weight:800;color:#ffffff">{_h(_long_date(date))}</div>
  <div style="font-size:14px;color:#cbd5e1">Top {shown} of {_n(total, "new paper")} today</div>
  <div style="margin:16px 0 0">{toc}</div>
</td></tr>''']
    for i, s in enumerate(sections):
        accent = _ACCENTS[i % len(_ACCENTS)]
        n_all = len(s.get("all") or s["items"])
        parts.append(f'''<tr><td style="padding:28px 4px 12px" id="t{i}">
  <div style="font-size:13px;font-weight:800;letter-spacing:1.5px;text-transform:uppercase;color:{accent}">{_h(s["topic"])}</div>
  <div style="font-size:13px;color:#64748b;margin-top:2px">Top {len(s["items"])} of {_n(n_all, "new paper")}</div>
</td></tr><tr><td>''')
        parts += [_html_card(r, it, accent) for r, it in enumerate(s["items"], 1)]
        parts.append("</td></tr>")
    rest = total - shown
    where = []
    if attached:
        where.append("in the attached files")
    if folder:
        where.append(f"on your Mac in <code>{_h(folder)}</code>")
    parts.append(f'''<tr><td style="padding:12px 22px 8px;font-size:13px;line-height:20px;color:#64748b;text-align:center">
  All {_n(total, "new paper")}{f" ({rest} more than shown here)" if rest > 0 else ""} are ranked by topic, with the journals they appeared in{(" — " + " and ".join(where)) if where else ""}.<br>
  Ranked by relevance, importance, journal impact, research-group strength and citations.
</td></tr></table></td></tr></table></body></html>''')
    return "\n".join(parts)
