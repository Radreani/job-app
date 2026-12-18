r"""Local web front end for the job-app project.

Run:  .\.venv\Scripts\python.exe webapp.py
Then open http://127.0.0.1:5000 (it opens automatically).

Everything runs on this computer only. Pages:
  Dashboard     newest job-watch finds and application counts
  Tracker       every listing found; change status and notes
  Inbox         saved job listings, ready to tailor
  Applications  tailored resumes and cover letters: preview, edit, re-create PDFs
  Job watch     usage log of the scheduled job-watch task
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from difflib import SequenceMatcher
from datetime import datetime
import webbrowser
from pathlib import Path

import markdown
import yaml
from markupsafe import Markup, escape
from flask import Flask, abort, flash, jsonify, redirect, render_template, request, send_from_directory, url_for

import app as core  # the existing resume engine (app.py)

ROOT = Path(__file__).resolve().parent
JOBS = ROOT / "jobs"
INBOX = JOBS / "inbox"
OUTPUT = ROOT / "output"
TRACKER = JOBS / "TRACKER.md"
NEW_LISTINGS = JOBS / "NEW_LISTINGS.md"
USAGE = JOBS / "watch_usage.md"

STATUSES = ["new", "applying", "applied", "interviewing", "offer", "skipped", "closed"]
TRACKER_COLUMNS = ["Found", "Status", "Company", "Role", "Remote?", "Link", "Notes"]

web = Flask(__name__, template_folder="web/templates", static_folder="web/static")
web.secret_key = "local-only"  # flash messages only; the app is bound to 127.0.0.1


# ---------------------------------------------------------------------------
# Tracker (markdown table) read / write
# ---------------------------------------------------------------------------

def _split_row(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def read_tracker() -> tuple[list[str], list[dict]]:
    """Return (intro lines before the table, rows)."""
    if not TRACKER.exists():
        return [], []
    lines = TRACKER.read_text(encoding="utf-8").splitlines()
    intro, rows, in_table = [], [], False
    for line in lines:
        if line.startswith("| Found"):
            in_table = True
            continue
        if in_table and line.startswith("|---"):
            continue
        if in_table and line.startswith("|"):
            cells = _split_row(line)
            cells += [""] * (len(TRACKER_COLUMNS) - len(cells))
            rows.append(dict(zip(TRACKER_COLUMNS, cells[:len(TRACKER_COLUMNS)])))
        elif not in_table:
            intro.append(line)
    return intro, rows


def write_tracker(intro: list[str], rows: list[dict]) -> None:
    clean = lambda s: (s or "").replace("|", "/").replace("\n", " ").strip()
    out = list(intro)
    while out and not out[-1].strip():
        out.pop()
    out += ["", "| " + " | ".join(TRACKER_COLUMNS) + " |", "|" + "---|" * len(TRACKER_COLUMNS)]
    out += ["| " + " | ".join(clean(r.get(c, "")) for c in TRACKER_COLUMNS) + " |" for r in rows]
    TRACKER.write_text("\n".join(out) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Inbox and applications
# ---------------------------------------------------------------------------

def listing_header(path: Path) -> dict:
    head = {"file": path.name}
    for line in path.read_text(encoding="utf-8").splitlines()[:10]:
        m = re.match(r"(Title|Company|Location|Salary|Posted|Link|Source):\s*(.*)", line)
        if m:
            head[m.group(1).lower()] = m.group(2)
    return head


def tracker_status_for(head: dict, rows: list[dict]) -> str:
    link = head.get("link", "")
    company = head.get("company", "").lower()
    for r in rows:
        if link and r["Link"] == link:
            return r["Status"]
    for r in rows:
        first_word = (r["Company"].lower().split() or [""])[0]
        if first_word and first_word in company:
            return r["Status"]
    return ""


def safe_child(base: Path, name: str) -> Path:
    """Resolve name inside base, refusing anything that escapes it."""
    p = (base / name).resolve()
    if base.resolve() not in p.parents and p != base.resolve():
        abort(404)
    return p


def output_dir_for(row: dict, inbox_by_link: dict) -> str | None:
    """Find the output folder holding a tracker row's resume and cover letter."""
    m = re.search(r"output/([A-Za-z0-9_\-]+)", row.get("Notes", ""))
    candidates = [m.group(1)] if m else []
    if row.get("Link") in inbox_by_link:
        candidates.append(Path(inbox_by_link[row["Link"]]).stem)
    for name in candidates:
        if (OUTPUT / name / "resume.json").exists():
            return name
    return None


def inbox_links() -> dict:
    out = {}
    for f in INBOX.glob("*.txt"):
        link = listing_header(f).get("link", "")
        if link:
            out[link] = f.name
    return out



def heard_from(source: str) -> tuple[str, str]:
    """(short 'found via' label, suggested answer for "How did you hear about us?")."""
    s = (source or "").lower()
    if "adzuna" in s:
        return "Adzuna", "Adzuna (job search site). Pick \"Job board\" or \"Other\" and type Adzuna."
    if "tech jobs for good" in s or "techjobsforgood" in s:
        return "Tech Jobs for Good", "techjobsforgood.com"
    if "usajobs" in s:
        return "USAJOBS", "USAJOBS"
    named = {"hacker news": ("Hacker News", "Hacker News (\"Who is hiring?\" thread)"),
             "work at a startup": ("Work at a Startup", "Y Combinator's Work at a Startup"),
             "80,000 hours": ("80,000 Hours", "80,000 Hours job board"),
             "idealist": ("Idealist", "Idealist.org"), "climatebase": ("Climatebase", "Climatebase")}
    for key, val in named.items():
        if key in s:
            return val
    for board in ("linkedin", "indeed", "builtin", "built in", "wildlabs", "ecoroles", "conservation careers"):
        if board in s:
            name = source.split("(")[0].strip()
            return name, name
    if "careers page" in s:
        via = " (found through a web search)" if "web search" in s else ""
        return "Company careers page", "Company website / careers page" + via
    if "web search" in s:
        return "Web search", "Online search, then the company's careers page"
    short = (source or "").split("(")[0].strip()
    return (short or "unknown"), (short or "Not recorded")


def listing_for(row_or_name, links: dict | None = None) -> dict | None:
    """The saved listing's header for a tracker row (by link) or an output folder name (by file stem)."""
    if isinstance(row_or_name, dict):
        name = (links or inbox_links()).get(row_or_name.get("Link", ""))
    else:
        name = f"{row_or_name}.txt" if (INBOX / f"{row_or_name}.txt").exists() else None
    return listing_header(INBOX / name) if name else None



# ---------------------------------------------------------------------------
# Salary recommendations
# ---------------------------------------------------------------------------

def my_years() -> int:
    """Professional years of experience, from the profile (preferences.years_experience)."""
    profile, _ = core.load_profile()
    return int((profile.get("preferences") or {}).get("years_experience", 2))


def _parse_pay(text: str) -> tuple[float, float, bool] | None:
    """(low, high, hourly) from a salary line like '$80,000 - $120,000' or '$55.00 - $65.00/hr'."""
    if not text or re.search(r"estimat|not listed|not stated", text, re.I):
        return None
    nums = []
    for m in re.finditer(r"\$?\s*(\d[\d,]*(?:\.\d+)?)\s*([kK])?", text):
        v = float(m.group(1).replace(",", ""))
        if m.group(2):
            v *= 1000
        if v >= 10:
            nums.append(v)
    if not nums:
        return None
    low, high = min(nums[:2]), max(nums[:2])
    hourly = high < 500 or bool(re.search(r"/\s*hr|per hour|hourly", text, re.I))
    return low, high, hourly


def short_pay(text: str) -> str:
    """Compact range for tables: '$115K–$180K' or '$55–$65/hr'."""
    pay = _parse_pay(text)
    if not pay:
        return "est." if re.search(r"estimat", text or "", re.I) else ""
    low, high, hourly = pay
    if hourly:
        return f"${low:,.0f}–${high:,.0f}/hr" if low != high else f"${low:,.0f}/hr"
    k = lambda v: f"${v / 1000:,.0f}K" if v % 1000 < 50 else f"${v / 1000:,.1f}K"
    return f"{k(low)}–{k(high)}" if low != high else k(low)


def estimate_salary(listing_text: str, salary_line: str) -> dict | None:
    """Rough, rule-based recommendation for listings Claude hasn't reviewed yet."""
    pay = _parse_pay(salary_line)
    if not pay:
        return None
    low, high, hourly = pay
    years = [int(y) for y in re.findall(r"(\d{1,2})\s*\+?\s*(?:or more\s+)?years", listing_text, re.I) if int(y) < 20]
    asked = max(years) if years else None
    if re.search(r"new grad|entry[- ]level|junior", listing_text, re.I) or (asked is not None and asked <= my_years()):
        pos = 0.6
    elif asked is None:
        pos = 0.45
    elif asked <= 3:
        pos = 0.3
    elif asked <= 5:
        pos = 0.15
    else:
        pos = 0.05
    if re.search(r"\bsenior\b|\bsr\.?\b", listing_text.split("\n", 1)[0], re.I):
        pos -= 0.1
    if re.search(r"clearance", listing_text, re.I):
        pos += 0.05
    pos = max(0.0, min(pos, 0.8))
    rec = low + pos * (high - low)
    step = 1 if hourly else 1000
    rnd = lambda v: round(v / step) * step
    lo, hi = max(low, rnd(rec - (high - low) * 0.08)), min(high, rnd(rec + (high - low) * 0.08))
    fmt = (lambda v: f"${v:,.0f}/hr") if hourly else (lambda v: f"${v:,.0f}")
    return {"recommended": fmt(rnd(rec)), "form_answer": f"{fmt(lo)}–{fmt(hi)}".replace("/hr–", "–"),
            "pay_type": "hourly" if hourly else "annual", "rough": True,
            "basis": (f"Rough estimate: asks {asked}+ years" if asked else "Rough estimate: no years stated")
                     + f" vs your ~{my_years()}. Ask Claude to tailor this one for a considered number."}


def salary_for(output_name: str | None, listing_file: Path | None) -> dict | None:
    """Claude's considered recommendation if one exists, else a rough estimate from the listing."""
    if output_name and (OUTPUT / output_name / "salary.json").exists():
        return json.loads((OUTPUT / output_name / "salary.json").read_text(encoding="utf-8"))
    if listing_file and listing_file.exists():
        text = listing_file.read_text(encoding="utf-8")
        return estimate_salary(text, listing_header(listing_file).get("salary", ""))
    return None



# ---------------------------------------------------------------------------
# Source ideas (suggested by the job watch): add to watchlist.yaml or decline
# ---------------------------------------------------------------------------

IDEAS = JOBS / "source_ideas.yaml"
WATCHLIST = ROOT / "watchlist.yaml"


def read_ideas() -> dict:
    if not IDEAS.exists():
        return {"ideas": []}
    data = yaml.safe_load(IDEAS.read_text(encoding="utf-8")) or {}
    data.setdefault("ideas", [])
    return data


def write_ideas(data: dict) -> None:
    head = ("# Source ideas suggested by the job watch (or Claude). Managed from the Job App's Sources tab.\n"
            "# status: pending (waiting for you) | added (written into watchlist.yaml) | declined (never suggest again)\n")
    IDEAS.write_text(head + yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=110), encoding="utf-8")


def _yaml_str(s: str) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def add_to_watchlist(idea: dict) -> None:
    """Insert the idea at the end of its section in watchlist.yaml, keeping the file's comments."""
    kind = idea.get("type")
    if kind == "company":
        block = [f"  - name: {_yaml_str(idea['name'])}", f"    why: {_yaml_str(idea.get('why', ''))}"]
        block.append(f"    careers: {idea['url']}" if idea.get("url") else
                     f"    find: {_yaml_str(idea.get('find') or idea['name'] + ' careers')}")
        section = "companies"
    elif kind == "board":
        block = [f"  - name: {_yaml_str(idea['name'])}"]
        block.append(f"    url: {idea['url']}" if idea.get("url") else f"    find: {_yaml_str(idea.get('find') or idea['name'])}")
        section = "boards"
    elif kind == "search":
        block = [f"  - {_yaml_str(idea.get('query') or idea['name'])}"]
        section = "searches"
    else:
        raise ValueError(f"Unknown idea type: {kind}")

    lines = WATCHLIST.read_text(encoding="utf-8").split("\n")
    start = next(i for i, l in enumerate(lines) if l.startswith(f"{section}:"))
    end = next((i for i in range(start + 1, len(lines))
                if lines[i] and not lines[i].startswith((" ", "#"))), len(lines))
    while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].startswith("#")):
        end -= 1  # insert after the last entry, before blank lines/comments that lead into the next section
    new_lines = lines[:end] + [f"  # added {datetime.now():%Y-%m-%d} from Source ideas"] + block + lines[end:]
    candidate = "\n".join(new_lines)
    yaml.safe_load(candidate)  # refuse to write a broken file
    WATCHLIST.write_text(candidate, encoding="utf-8")



# ---------------------------------------------------------------------------
# Follow-up reminders for applied jobs
# ---------------------------------------------------------------------------

FOLLOWUPS = JOBS / "followups.yaml"
FOLLOWUP_PROMPT = ROOT / "prompts" / "followup_note.txt"
FOLLOWUP_DAYS = 14
MAX_FOLLOWUPS = 2


def read_followups() -> dict:
    if not FOLLOWUPS.exists():
        return {}
    return (yaml.safe_load(FOLLOWUPS.read_text(encoding="utf-8")) or {}).get("applications", {}) or {}


def write_followups(data: dict) -> None:
    head = "# Applied dates and follow-ups per application (keyed by posting link). Managed by the Job App.\n"
    FOLLOWUPS.write_text(head + yaml.safe_dump({"applications": data}, sort_keys=False, allow_unicode=True),
                         encoding="utf-8")


def _row_key(r: dict) -> str:
    return r.get("Link") or f'{r["Company"]}|{r["Role"]}'


def _parse_day(s: str):
    for fmt in ("%Y-%m-%d", "%b %d %Y", "%B %d %Y"):
        try:
            return datetime.strptime(s.strip(), fmt).date()
        except (ValueError, AttributeError):
            pass
    return None


def applied_on(r: dict, fu: dict):
    rec = fu.get(_row_key(r), {})
    if rec.get("applied"):
        return _parse_day(str(rec["applied"]))
    m = re.search(r"Applied ([A-Z][a-z]{2,8} \d{1,2} \d{4})", r.get("Notes", ""))
    return _parse_day(m.group(1)) if m else _parse_day(r.get("Found", ""))


def _skip_holidays(d):
    """Hiring mostly pauses Dec 22 - Jan 4; push reminders in that window to Jan 5."""
    from datetime import date
    if (d.month == 12 and d.day >= 22) or (d.month == 1 and d.day <= 4):
        return date(d.year + 1 if d.month == 12 else d.year, 1, 5)
    return d


def followup_info(r: dict, fu: dict) -> dict | None:
    if r.get("Status") != "applied":
        return None
    from datetime import date, timedelta
    rec = fu.get(_row_key(r), {})
    applied = applied_on(r, fu)
    if not applied:
        return None
    done = [d for d in (_parse_day(str(x)) for x in rec.get("followups", [])) if d]
    last = max([applied] + done)
    info = {"applied": applied, "count": len(done), "last": done[-1] if done else None}
    if len(done) >= MAX_FOLLOWUPS:
        info.update(state="finished", label=f"Followed up {len(done)}×. If still no reply, consider marking it closed.")
        return info
    due = _skip_holidays(last + timedelta(days=FOLLOWUP_DAYS))
    today = date.today()
    info["due"] = due
    if today >= due:
        info.update(state="due", label="Follow-up due now" if len(done) == 0 else "Second follow-up due now")
    else:
        info.update(state="waiting", label=f"Follow up on {due:%b} {due.day}")
    return info


def followups_due() -> list[dict]:
    _, rows = read_tracker()
    fu, links = read_followups(), inbox_links()
    out = []
    for r in rows:
        info = followup_info(r, fu)
        if info and info["state"] == "due":
            out.append({**r, "_fu": info, "_folder": output_dir_for(r, links)})
    return out


def note_state(folder: str | None) -> str:
    """'none' | 'drafting' | 'ready' for an application's follow-up note."""
    if not folder:
        return "none"
    d = OUTPUT / folder
    if (d / "followup_note.md").exists():
        return "ready"
    flag = d / "followup_note.drafting"
    if flag.exists():
        pid = flag.read_text(encoding="utf-8").strip()
        proc = _current.get("notes", {}).get(folder)
        if proc is not None and proc.poll() is None:
            return "drafting"
        flag.unlink(missing_ok=True)  # finished (or failed) without writing a note
    return "none"


def start_followup_draft(r: dict, folder: str, info: dict) -> None:
    claude = find_claude()
    if not claude:
        raise RuntimeError("Claude Code CLI not found.")
    d = OUTPUT / folder
    listing = next((n for n in [f"{folder}.txt"] if (INBOX / n).exists()), "")
    prompt = (FOLLOWUP_PROMPT.read_text(encoding="utf-8")
              .replace("{{COMPANY}}", r["Company"]).replace("{{ROLE}}", r["Role"])
              .replace("{{APPLIED}}", f"{info['applied']:%B} {info['applied'].day}")
              .replace("{{FOLDER}}", folder)
              .replace("{{LISTING}}", f"jobs/inbox/{listing}" if listing else "(no saved listing)")
              .replace("{{COUNT}}", "first" if info["count"] == 0 else "second"))
    log = open(d / "followup_note.log", "w", encoding="utf-8")
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    proc = subprocess.Popen([claude, "-p", "--allowedTools", "Read", "Glob", "Grep",
                             f"Edit(./output/{folder}/followup_note.md)", f"Write(./output/{folder}/followup_note.md)"],
                            cwd=ROOT, stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", creationflags=flags)
    proc.stdin.write(prompt)
    proc.stdin.close()
    _current.setdefault("notes", {})[folder] = proc
    (d / "followup_note.drafting").write_text(str(proc.pid), encoding="utf-8")


def app_dirs() -> list[Path]:
    if not OUTPUT.exists():
        return []
    return sorted((d for d in OUTPUT.iterdir() if (d / "resume.json").exists()),
                  key=lambda d: d.stat().st_mtime, reverse=True)


def named_files(d: Path) -> dict:
    files = {"resume_html": None, "resume_pdf": None, "letter_html": None, "letter_pdf": None}
    for f in d.iterdir():
        n = f.name.lower()
        if n.endswith("resume.html"): files["resume_html"] = f.name
        elif n.endswith("resume.pdf"): files["resume_pdf"] = f.name
        elif n.endswith("cover-letter.html") or n == "cover_letter.html": files["letter_html"] = f.name
        elif n.endswith("cover-letter.pdf") or n == "cover_letter.pdf": files["letter_pdf"] = f.name
    return files


# ---------------------------------------------------------------------------
# Review tracking: only lines never approved before need a look
# ---------------------------------------------------------------------------

SEEN_RATIO = 0.97  # wording this close to an approved line counts as already reviewed


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def resume_lines(resume: dict) -> list[dict]:
    """Every reviewable line in a resume: summary, bullets, skills."""
    lines = [{"kind": "summary", "key": "summary", "text": resume.get("summary", "")}]
    for job in resume.get("experience", []):
        for b in job.get("bullets", []):
            lines.append({"kind": "bullet", "key": b["source_id"], "text": b["text"]})
    for proj in resume.get("projects", []):
        for b in proj.get("bullets", []):
            lines.append({"kind": "bullet", "key": b["source_id"], "text": b["text"]})
    for s in resume.get("skills", []):
        lines.append({"kind": "skill", "key": s, "text": s})
    return lines


def approved_library(exclude: str | None = None) -> dict:
    """All text from resumes you have marked reviewed."""
    lib = {"texts": [], "entries": [], "skills": set(), "clearance": False}
    for d in app_dirs():
        snap = d / "reviewed.json"
        if not snap.exists() or d.name == exclude:
            continue
        r = json.loads(snap.read_text(encoding="utf-8")).get("resume", {})
        for line in resume_lines(r):
            if line["kind"] == "skill":
                lib["skills"].add(_norm(line["text"]))
            else:
                lib["texts"].append(_norm(line["text"]))
                lib["entries"].append({**line, "app": d.name})
        lib["clearance"] |= bool(r.get("show_clearance"))
    return lib


def word_diff(old: str, new: str) -> Markup:
    """Inline word diff: removed words struck through, added words highlighted.
    Heavy rewrites (under half the words kept) show old and new as separate blocks instead."""
    a, b = (old or "").split(), (new or "").split()
    sm = SequenceMatcher(None, a, b, autojunk=False)
    if sm.ratio() < 0.5:
        return (Markup('<div><del>') + escape(old) + Markup('</del></div><div style="margin-top:.3rem"><ins>')
                + escape(new) + Markup('</ins></div>'))
    out = []
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "equal":
            out.append(escape(" ".join(a[i1:i2])))
        else:
            if op in ("delete", "replace"):
                out.append(Markup("<del>") + escape(" ".join(a[i1:i2])) + Markup("</del>"))
            if op in ("insert", "replace"):
                out.append(Markup("<ins>") + escape(" ".join(b[j1:j2])) + Markup("</ins>"))
    return Markup(" ").join(out)


def compare_base(line: dict, lib: dict, sources: dict) -> tuple[str, str]:
    """What a new line should be compared against: the closest approved wording, else the profile's text."""
    pool = [e for e in lib["entries"] if e["kind"] == line["kind"] and
            (line["kind"] == "summary" or e["key"] == line["key"])]
    if pool:
        best = max(pool, key=lambda e: SequenceMatcher(None, _norm(e["text"]), _norm(line["text"])).ratio())
        pretty = best["app"].replace("-", " ").title()
        return best["text"], f"your approved wording on {pretty}"
    if line["kind"] == "bullet" and line["key"] in sources:
        return sources[line["key"]], f"the original text in your profile ({line['key']})"
    return "", ""


def review_status(d: Path) -> dict:
    """How much of this application is new compared with everything already approved."""
    resume = json.loads((d / "resume.json").read_text(encoding="utf-8"))
    letter = json.loads((d / "cover_letter.json").read_text(encoding="utf-8"))
    snap_path = d / "reviewed.json"
    snap = json.loads(snap_path.read_text(encoding="utf-8")) if snap_path.exists() else None
    if snap and snap.get("resume") == resume and snap.get("letter") == letter:
        return {"level": "reviewed", "label": "Reviewed", "new": [], "letter_new": False, "date": snap.get("date")}

    lib = approved_library()
    new = []
    for line in resume_lines(resume):
        n = _norm(line["text"])
        if line["kind"] == "skill":
            if n not in lib["skills"]:
                new.append(line)
        elif not any(n == s or SequenceMatcher(None, n, s).ratio() >= SEEN_RATIO for s in lib["texts"]):
            new.append(line)
    profile, _ = core.load_profile()
    sources = core.index_profile(profile)
    for line in new:
        if line["kind"] in ("bullet", "summary"):
            base, label = compare_base(line, lib, sources)
            line["base_label"] = label
            line["diff"] = word_diff(base, line["text"]) if base else None
            line["same"] = bool(base) and _norm(base) == _norm(line["text"])
    if resume.get("show_clearance") and not lib["clearance"]:
        new.append({"kind": "clearance", "key": "clearance", "text": "Clearance line shown under your name"})
    letter_new = not (snap and snap.get("letter") == letter)

    n_text = sum(1 for x in new if x["kind"] != "skill")
    if not lib["texts"]:
        level, label = "unknown", "Not reviewed yet"
    elif n_text == 0:
        level, label = "minor", "Resume: nothing new" + (" (new skills only)" if new else "")
    elif n_text <= 3:
        level, label = "quick", f"Quick check: {n_text} new line{'s' if n_text != 1 else ''}"
    else:
        level, label = "review", f"Review: {n_text} new lines"
    if snap:
        label += " · changed since you reviewed"
    return {"level": level, "label": label, "new": new, "letter_new": letter_new, "date": None}


def mark_reviewed(d: Path) -> None:
    snap = {"date": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "resume": json.loads((d / "resume.json").read_text(encoding="utf-8")),
            "letter": json.loads((d / "cover_letter.json").read_text(encoding="utf-8"))}
    (d / "reviewed.json").write_text(json.dumps(snap, indent=2), encoding="utf-8")


def report_issues(d: Path) -> list[str]:
    report = d / "report.txt"
    if not report.exists():
        return []
    text = report.read_text(encoding="utf-8")
    section = text.split("KEYWORDS COVERED")[0]
    return [l[2:] for l in section.splitlines() if l.startswith("- ")]


def rebuild(d: Path, pdf: bool = True) -> list[str]:
    """Re-render HTML (and PDFs) from the saved JSON; return accuracy issues."""
    profile, _ = core.load_profile()
    resume = core.ResumeContent.model_validate_json((d / "resume.json").read_text(encoding="utf-8"))
    letter = core.CoverLetter.model_validate_json((d / "cover_letter.json").read_text(encoding="utf-8"))
    issues = core.verify(resume, letter, profile)
    paths = core.render(resume, letter, profile, d)
    core.write_report(d, resume, issues)
    if pdf:
        core.to_pdf(paths)
    return issues



# ---------------------------------------------------------------------------
# "Tailor all new": runs Claude Code headless (uses your Claude subscription)
# ---------------------------------------------------------------------------

RUNS = JOBS / "tailor_runs"
TAILOR_PROMPT = ROOT / "prompts" / "tailor_all_new.txt"
ALLOWED_TOOLS = ["Read", "Write", "Edit", "Glob", "Grep",
                 "Bash(.venv/Scripts/python.exe app.py --rerender:*)",
                 "Bash(.venv/Scripts/python.exe -c:*)"]
_current = {"proc": None, "state": None}


def find_claude() -> str | None:
    for c in (shutil.which("claude"), str(Path.home() / ".local" / "bin" / "claude.exe")):
        if c and Path(c).exists():
            return c
    return None


def new_listings() -> tuple[list[tuple[dict, str]], list[dict]]:
    """Tracker rows with status `new`: (row, inbox file) pairs, plus rows with no saved posting."""
    _, rows = read_tracker()
    files = {}
    for f in INBOX.glob("*.txt"):
        link = listing_header(f).get("link", "")
        if link:
            files[link] = f.name
    found, missing = [], []
    for r in rows:
        if r["Status"] != "new":
            continue
        name = files.get(r["Link"])
        (found.append((r, name)) if name else missing.append(r))
    return found, missing


def run_state() -> dict | None:
    """Latest run's state, with 'running' worked out."""
    states = sorted(RUNS.glob("*.json")) if RUNS.exists() else []
    if not states:
        return None
    state = json.loads(states[-1].read_text(encoding="utf-8"))
    proc = _current["proc"]
    if state.get("finished"):
        state["running"] = False
    elif proc is not None and _current["state"] and _current["state"]["id"] == state["id"]:
        state["running"] = proc.poll() is None
    else:
        state["running"] = None  # started by an earlier server session; can't tell
    log = Path(state["log"])
    state["log_tail"] = log.read_text(encoding="utf-8", errors="replace")[-4000:] if log.exists() else ""
    return state


def start_tailor_run(listings: list[tuple[dict, str]]) -> dict:
    claude = find_claude()
    if not claude:
        raise RuntimeError("Claude Code CLI not found.")
    RUNS.mkdir(parents=True, exist_ok=True)
    run_id = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    log_path = RUNS / f"{run_id}.log"
    state_path = RUNS / f"{run_id}.json"
    lines = "\n".join(f"- jobs/inbox/{name}  ({r['Company']}: {r['Role']})" for r, name in listings)
    prompt = TAILOR_PROMPT.read_text(encoding="utf-8").replace("{{LISTINGS}}", lines)
    state = {"id": run_id, "started": datetime.now().strftime("%Y-%m-%d %H:%M"),
             "listings": [f"{r['Company']}: {r['Role']}" for r, _ in listings], "log": str(log_path)}
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")

    log = open(log_path, "w", encoding="utf-8")
    log.write(f"Started {state['started']} for {len(listings)} listing(s)\n\n")
    log.flush()
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    proc = subprocess.Popen([claude, "-p", "--allowedTools", *ALLOWED_TOOLS], cwd=ROOT,
                            stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", creationflags=flags)
    proc.stdin.write(prompt)
    proc.stdin.close()
    _current.update(proc=proc, state=state)

    def wait():
        code = proc.wait()
        log.write(f"\n\nFinished {datetime.now():%Y-%m-%d %H:%M} (exit code {code})\n")
        log.close()
        state["finished"] = datetime.now().strftime("%Y-%m-%d %H:%M")
        state["exit_code"] = code
        state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
    threading.Thread(target=wait, daemon=True).start()
    return state


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

@web.context_processor
def nav_counts():
    _, rows = read_tracker()
    pending_ideas = sum(1 for i in read_ideas()["ideas"] if i.get("status", "pending") == "pending")
    return {"nav_new": sum(1 for r in rows if r["Status"] == "new"), "tailor_run": run_state(),
            "nav_ideas": pending_ideas}


@web.route("/")
def dashboard():
    _, rows = read_tracker()
    counts = {s: sum(1 for r in rows if r["Status"] == s) for s in STATUSES}
    latest_html = ""
    if NEW_LISTINGS.exists():
        text = NEW_LISTINGS.read_text(encoding="utf-8")
        sections = re.split(r"(?m)^## ", text)
        if len(sections) > 1:
            latest_html = markdown.markdown("## " + sections[1])
    active = [r for r in rows if r["Status"] in ("applied", "interviewing", "offer", "applying")]
    return render_template("dashboard.html", counts=counts, latest_html=latest_html, active=active,
                           due=followups_due())


@web.route("/tracker", methods=["GET", "POST"])
def tracker():
    intro, rows = read_tracker()
    if request.method == "POST":
        fu = read_followups()
        for i, r in enumerate(rows):
            status = request.form.get(f"status-{i}")
            if status in STATUSES:
                if status == "applied" and r["Status"] != "applied":
                    fu.setdefault(_row_key(r), {})["applied"] = datetime.now().strftime("%Y-%m-%d")
                r["Status"] = status
            notes = request.form.get(f"notes-{i}")
            if notes is not None:
                r["Notes"] = notes
        write_tracker(intro, rows)
        write_followups(fu)
        flash("Tracker saved.")
        return redirect(url_for("tracker", show=request.args.get("show", "open")))
    show = request.args.get("show", "open")
    links = inbox_links()
    fu_data = read_followups()
    for r in rows:
        r["_folder"] = output_dir_for(r, links)
        r["_review"] = review_status(OUTPUT / r["_folder"]) if r["_folder"] else None
        head = listing_for(r, links)
        r["_via"], r["_heard"] = heard_from(head.get("source", "")) if head else ("", "")
        r["_salary"] = short_pay((head or {}).get("salary", ""))
        lf = INBOX / links[r["Link"]] if r.get("Link") in links else None
        r["_rec"] = salary_for(r["_folder"], lf)
        r["_fu"] = followup_info(r, fu_data)
        r["_note"] = note_state(r["_folder"]) if r["_fu"] else "none"
    indexed = list(enumerate(rows))
    stages = [
        ("New", "Found by the job watch or a search. Not reviewed yet.", ["new"], True),
        ("Applying", "Resume and cover letter drafted. Review them, then apply.", ["applying"], False),
        ("Applied", "Waiting to hear back.", ["applied"], True),
        ("Interviewing & offers", "", ["interviewing", "offer"], False),
        ("Skipped & closed", "", ["skipped", "closed"], False),
    ]
    groups = []
    for title, hint, statuses, always in stages:
        if title == "Skipped & closed" and show == "open":
            continue
        items = [(i, r) for i, r in indexed if r["Status"] in statuses]
        if items or always:
            groups.append({"title": title, "hint": hint, "rows": items})
    hidden = sum(1 for r in rows if r["Status"] in ("skipped", "closed"))
    profile, _ = core.load_profile()
    linkedin = next((l["url"] for l in (profile.get("contact", {}).get("links") or [])
                     if "linkedin" in l.get("url", "").lower()), "")
    return render_template("tracker.html", groups=groups, statuses=STATUSES, show=show, total=len(rows),
                           hidden=hidden, linkedin=linkedin)


@web.route("/inbox")
def inbox():
    _, rows = read_tracker()
    items = []
    for f in sorted(INBOX.glob("*.txt"), key=lambda p: p.stat().st_mtime, reverse=True):
        head = listing_header(f)
        head["status"] = tracker_status_for(head, rows)
        items.append(head)
    hide = request.args.get("all") != "1"
    if hide:
        items = [i for i in items if i["status"] not in ("skipped", "closed")]
    return render_template("inbox.html", items=items, show_all=not hide)


@web.route("/inbox/<path:name>")
def inbox_item(name):
    f = safe_child(INBOX, name)
    if not f.exists():
        abort(404)
    text = f.read_text(encoding="utf-8")
    head = listing_header(f)
    stem = f.stem
    tailored = (OUTPUT / stem / "resume.json").exists()
    rec = salary_for(stem if tailored else None, f)
    return render_template("inbox_item.html", head=head, text=text, name=name, stem=stem, tailored=tailored, rec=rec)


def folder_statuses() -> dict:
    """Map each application folder to its tracker status."""
    _, rows = read_tracker()
    links = inbox_links()
    out = {}
    for r in rows:
        f = output_dir_for(r, links)
        if f:
            out[f] = r["Status"]
    return out


@web.route("/applications")
def applications():
    statuses = folder_statuses()
    show_all = request.args.get("all") == "1"
    items, hidden = [], 0
    for d in app_dirs():
        status = statuses.get(d.name, "")
        if status in ("skipped", "closed") and not show_all:
            hidden += 1
            continue
        issues = report_issues(d)
        items.append({"name": d.name, "files": named_files(d), "issues": len(issues),
                      "answers": (d / "application_answers.txt").exists(), "review": review_status(d),
                      "status": status})
    return render_template("applications.html", items=items, hidden=hidden, show_all=show_all)


@web.route("/applications/<name>", methods=["GET", "POST"])
def application(name):
    d = safe_child(OUTPUT, name)
    if not (d / "resume.json").exists():
        abort(404)
    resume_path, letter_path = d / "resume.json", d / "cover_letter.json"
    resume = json.loads(resume_path.read_text(encoding="utf-8"))
    letter = json.loads(letter_path.read_text(encoding="utf-8"))

    if request.method == "POST":
        resume["summary"] = request.form.get("summary", resume["summary"]).strip()
        resume["show_clearance"] = request.form.get("show_clearance") == "on"
        for ji, job in enumerate(resume["experience"]):
            for bi, b in enumerate(job["bullets"]):
                val = request.form.get(f"bullet-{ji}-{bi}")
                if val is not None:
                    b["text"] = val.strip()
            job["bullets"] = [b for b in job["bullets"] if b["text"]]  # empty text = remove bullet
        for pi, proj in enumerate(resume.get("projects", [])):
            for bi, b in enumerate(proj["bullets"]):
                val = request.form.get(f"pbullet-{pi}-{bi}")
                if val is not None:
                    b["text"] = val.strip()
            proj["bullets"] = [b for b in proj["bullets"] if b["text"]]
        skills = request.form.get("skills")
        if skills is not None:
            resume["skills"] = [s.strip() for s in skills.split("\n") if s.strip()]
        new_letter = request.form.get("letter")
        if new_letter is not None:
            letter["letter"] = new_letter.replace("\r\n", "\n").strip()
        resume_path.write_text(json.dumps(resume, indent=2), encoding="utf-8")
        letter_path.write_text(json.dumps(letter, indent=2), encoding="utf-8")
        issues = rebuild(d, pdf=request.form.get("pdf") == "on")
        flash("Saved and rebuilt." + (f" {len(issues)} accuracy warning(s): see below." if issues else " Accuracy check passed."))
        return redirect(url_for("application", name=name))

    profile, _ = core.load_profile()
    jobs = {j["id"]: j for j in profile.get("experience") or []}
    projects = {p["id"]: p for p in profile.get("projects") or []}
    ids = core.index_profile(profile)
    report = (d / "report.txt").read_text(encoding="utf-8") if (d / "report.txt").exists() else ""
    answers = (d / "application_answers.txt").read_text(encoding="utf-8") if (d / "application_answers.txt").exists() else ""
    review = review_status(d)
    new_keys = {x["key"] for x in review["new"]}
    diffs = {x["key"]: x for x in review["new"] if x.get("diff") is not None}
    head = listing_for(name)
    via, heard = heard_from(head.get("source", "")) if head else ("", "")
    rec = salary_for(name, INBOX / f"{name}.txt")
    return render_template("application.html", name=name, resume=resume, letter=letter, jobs=jobs,
                           review=review, new_keys=new_keys, diffs=diffs, rec=rec, via=via, heard=heard, listing=head,
                           projects=projects, sources=ids, files=named_files(d), issues=report_issues(d),
                           report=report, answers=answers)



@web.route("/open-folder/<name>", methods=["POST"])
def open_folder(name):
    """Open an application's output folder in Windows File Explorer."""
    d = safe_child(OUTPUT, name)
    if not d.is_dir():
        abort(404)
    if os.name == "nt":
        os.startfile(d)  # noqa: S606 (local-only app, path confined to output/)
    return ("", 204)



@web.route("/applications/<name>/reviewed", methods=["POST"])
def application_reviewed(name):
    d = safe_child(OUTPUT, name)
    if not (d / "resume.json").exists():
        abort(404)
    mark_reviewed(d)
    flash("Marked as reviewed. Its wording now counts as approved for future resumes.")
    return redirect(request.referrer or url_for("application", name=name))


@web.route("/files/<name>/<path:filename>")
def output_file(name, filename):
    d = safe_child(OUTPUT, name)
    f = safe_child(d, filename)
    if not f.exists():
        abort(404)
    return send_from_directory(d, filename)


@web.route("/tailor-new", methods=["POST"])
def tailor_new():
    state = run_state()
    if state and state.get("running"):
        flash("A tailoring run is already going. Wait for it to finish.")
        return redirect(request.referrer or url_for("dashboard"))
    found, missing = new_listings()
    if not found:
        msg = "Nothing to tailor: no listings have status 'new'."
        if missing:
            msg = f"{len(missing)} 'new' listing(s) have no saved posting in the inbox, so there's nothing to tailor from."
        flash(msg)
        return redirect(request.referrer or url_for("dashboard"))
    try:
        start_tailor_run(found)
    except RuntimeError as e:
        flash(str(e))
        return redirect(request.referrer or url_for("dashboard"))
    extra = f" ({len(missing)} skipped: no saved posting)" if missing else ""
    flash(f"Started tailoring {len(found)} listing(s){extra}. It usually takes a few minutes per listing. "
          "Results appear under Applications.")
    return redirect(url_for("tailor_status"))


@web.route("/tailor-status")
def tailor_status():
    found, missing = new_listings()
    return render_template("tailor_status.html", state=run_state(), pending=found, missing=missing,
                           claude=find_claude())



@web.route("/api/new-listings")
def api_new_listings():
    """Listings with status `new`, polled by every page to alert you about fresh finds."""
    _, rows = read_tracker()
    return jsonify([{"id": r["Link"] or f'{r["Company"]}|{r["Role"]}', "company": r["Company"], "role": r["Role"]}
                    for r in rows if r["Status"] == "new"])



@web.route("/sources")
def sources():
    data = read_ideas()
    pending = [i for i in data["ideas"] if i.get("status", "pending") == "pending"]
    done = [i for i in data["ideas"] if i.get("status") in ("added", "declined")]
    wl = yaml.safe_load(WATCHLIST.read_text(encoding="utf-8"))
    counts = {k: len(wl.get(k) or []) for k in ("companies", "boards", "searches")}
    return render_template("sources.html", pending=pending, done=list(reversed(done))[:30], counts=counts)


@web.route("/sources/<idea_id>/<action>", methods=["POST"])
def source_action(idea_id, action):
    if action not in ("add", "decline"):
        abort(404)
    data = read_ideas()
    idea = next((i for i in data["ideas"] if str(i.get("id")) == idea_id), None)
    if not idea:
        abort(404)
    if action == "add":
        if idea.get("type") == "search" and request.form.get("query"):
            idea["query"] = request.form["query"].strip()
        try:
            add_to_watchlist(idea)
        except Exception as e:  # noqa: BLE001 (show the problem instead of a server error)
            flash(f"Couldn't add it: {e}")
            return redirect(url_for("sources"))
        idea["status"] = "added"
        flash(f"Added \"{idea['name']}\" to the watch list. The next job watch will check it.")
    else:
        idea["status"] = "declined"
        flash(f"Declined \"{idea['name']}\". It won't be suggested again.")
    idea["decided"] = datetime.now().strftime("%Y-%m-%d")
    write_ideas(data)
    return redirect(url_for("sources"))



def _row_by_key(key: str):
    _, rows = read_tracker()
    return next((r for r in rows if _row_key(r) == key), None)


@web.route("/followup/done", methods=["POST"])
def followup_done():
    key = request.form.get("key", "")
    r = _row_by_key(key)
    if not r:
        abort(404)
    fu = read_followups()
    rec = fu.setdefault(key, {})
    if not rec.get("applied"):
        a = applied_on(r, fu)
        rec["applied"] = a.isoformat() if a else datetime.now().strftime("%Y-%m-%d")
    rec.setdefault("followups", []).append(datetime.now().strftime("%Y-%m-%d"))
    write_followups(fu)
    folder = output_dir_for(r, inbox_links())
    if folder:  # the next follow-up gets a fresh note
        note = OUTPUT / folder / "followup_note.md"
        if note.exists():
            note.rename(OUTPUT / folder / f"followup_note_sent_{datetime.now():%Y-%m-%d}.md")
    flash(f"Logged a follow-up for {r['Company']}. The next reminder is in {FOLLOWUP_DAYS} days.")
    return redirect(request.referrer or url_for("tracker"))


@web.route("/followup/draft", methods=["POST"])
def followup_draft():
    key = request.form.get("key", "")
    r = _row_by_key(key)
    if not r:
        abort(404)
    folder = output_dir_for(r, inbox_links())
    info = followup_info(r, read_followups())
    if not folder or not info:
        flash("There's no application folder for this job, so there's nothing to base a note on.")
        return redirect(request.referrer or url_for("tracker"))
    try:
        start_followup_draft(r, folder, info)
    except RuntimeError as e:
        flash(str(e))
        return redirect(request.referrer or url_for("tracker"))
    flash(f"Drafting a follow-up note for {r['Company']}. It takes about a minute; refresh to see it.")
    return redirect(request.referrer or url_for("tracker"))


@web.route("/followup/<name>")
def followup_note(name):
    d = safe_child(OUTPUT, name)
    note = d / "followup_note.md"
    if not note.exists():
        abort(404)
    _, rows = read_tracker()
    links = inbox_links()
    r = next((x for x in rows if output_dir_for(x, links) == name), None)
    return render_template("followup.html", name=name, row=r, key=_row_key(r) if r else "",
                           note_html=markdown.markdown(note.read_text(encoding="utf-8")),
                           note_text=note.read_text(encoding="utf-8"))


@web.route("/usage")
def usage():
    html = markdown.markdown(USAGE.read_text(encoding="utf-8"), extensions=["tables"]) if USAGE.exists() else ""
    return render_template("usage.html", usage_html=html)


if __name__ == "__main__":
    import socket
    import sys
    url = "http://127.0.0.1:5000"
    with socket.socket() as s:  # already running? just open it
        if s.connect_ex(("127.0.0.1", 5000)) == 0:
            print(f"Job App is already running at {url}")
            webbrowser.open(url)
            sys.exit(0)
    if "--no-browser" not in sys.argv:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    print(f"Job app running at {url}  (press Ctrl+C to stop)")
    web.run(host="127.0.0.1", port=5000, debug=False)
