"""Search job boards for listings and rank them against your profile.

Usage:
    python search.py                 # run all queries in search_config.yaml
    python search.py --query "C++ engineer"   # one-off query instead of the config's list
    python search.py --show-all      # include listings you've already seen

Results go to jobs/inbox/: one .txt per listing (ready to tailor) plus RESULTS.md,
a ranked table. To tailor one, ask Claude Code: "Tailor my resume for jobs/inbox/<file>.txt".

Sources (both free; credentials come from environment variables):
  - Adzuna  (broad US job aggregator)    ADZUNA_APP_ID, ADZUNA_APP_KEY
  - USAJOBS (US federal government jobs) USAJOBS_API_KEY, USAJOBS_EMAIL
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "search_config.yaml"
PROFILE_PATH = ROOT / "profile" / "master_profile.yaml"
INBOX = ROOT / "jobs" / "inbox"
SEEN_PATH = INBOX / ".seen.json"


@dataclass
class Listing:
    source: str
    source_id: str
    title: str
    company: str
    location: str
    url: str
    description: str
    posted: datetime | None = None
    salary: str = ""
    truncated: bool = False
    score: int = 0
    matched: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.source}:{self.source_id}"


# ---------------------------------------------------------------------------
# HTTP + sources
# ---------------------------------------------------------------------------

def get_json(url: str, headers: dict | None = None) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def strip_html(text: str) -> str:
    text = re.sub(r"<br\s*/?>|</p>|</li>", "\n", text or "", flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"\n{3,}", "\n\n", unescape(text)).strip()


def parse_date(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        try:  # e.g. "2026-12-10T00:00:00.0000" (USAJOBS: odd fraction length, no time zone)
            d = datetime.fromisoformat(s.split(".")[0])
        except ValueError:
            return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def money(lo, hi, suffix: str = "") -> str:
    def f(x):
        try:
            return f"${float(x):,.0f}"
        except (TypeError, ValueError):
            return ""
    lo_s, hi_s = f(lo), f(hi)
    if lo_s and hi_s and lo_s != hi_s:
        return f"{lo_s}–{hi_s}{suffix}"
    return (lo_s or hi_s) + (suffix if (lo_s or hi_s) else "")


def search_adzuna(query: str, cfg: dict, src: dict) -> list[Listing]:
    app_id, app_key = env("ADZUNA_APP_ID"), env("ADZUNA_APP_KEY")
    if not (app_id and app_key):
        raise MissingCredentials("Adzuna: set ADZUNA_APP_ID and ADZUNA_APP_KEY")
    params = {
        "app_id": app_id, "app_key": app_key,
        "what": query, "where": cfg.get("location", ""),
        "results_per_page": cfg.get("results_per_query", 25),
        "sort_by": "date",
    }
    if src.get("salary_min"):
        params["salary_min"] = src["salary_min"]
    if src.get("full_time"):
        params["full_time"] = 1
    data = get_json("https://api.adzuna.com/v1/api/jobs/us/search/1?" + urllib.parse.urlencode(params))
    out = []
    for r in data.get("results", []):
        predicted = " (Adzuna estimate)" if str(r.get("salary_is_predicted")) == "1" else ""
        out.append(Listing(
            source="adzuna",
            source_id=str(r.get("id", "")),
            title=strip_html(r.get("title", "")),
            company=(r.get("company") or {}).get("display_name", ""),
            location=(r.get("location") or {}).get("display_name", ""),
            url=r.get("redirect_url", ""),
            description=strip_html(r.get("description", "")),
            posted=parse_date(r.get("created")),
            salary=money(r.get("salary_min"), r.get("salary_max"), predicted) if r.get("salary_min") else "",
            truncated=True,  # Adzuna only returns a snippet of the description
        ))
    return out


def search_usajobs(query: str, cfg: dict, src: dict) -> list[Listing]:
    key, email = env("USAJOBS_API_KEY"), env("USAJOBS_EMAIL")
    if not (key and email):
        raise MissingCredentials("USAJOBS: set USAJOBS_API_KEY and USAJOBS_EMAIL")
    params = {
        "Keyword": query,
        "ResultsPerPage": cfg.get("results_per_query", 25),
        "DatePosted": min(int(cfg.get("max_days_old", 14)), 60),
        "WhoMayApply": "public",
    }
    if cfg.get("location"):
        params["LocationName"] = cfg["location"]
        params["Radius"] = cfg.get("radius_miles", 50)
    if src.get("remote") is not None:
        params["RemoteIndicator"] = "True" if src["remote"] else "False"
    headers = {"Host": "data.usajobs.gov", "User-Agent": email, "Authorization-Key": key}
    data = get_json("https://data.usajobs.gov/api/search?" + urllib.parse.urlencode(params), headers)
    out = []
    for item in (data.get("SearchResult") or {}).get("SearchResultItems", []):
        d = item.get("MatchedObjectDescriptor", {})
        details = (d.get("UserArea") or {}).get("Details") or {}
        duties = details.get("MajorDuties") or []
        if isinstance(duties, str):
            duties = [duties]
        key_reqs = details.get("KeyRequirements") or []
        parts = [
            ("Summary", details.get("JobSummary", "")),
            ("Major duties", "\n".join(f"- {x}" for x in duties)),
            ("Qualifications", d.get("QualificationSummary", "")),
            ("Key requirements", "\n".join(f"- {x}" for x in key_reqs)),
            ("Requirements", details.get("Requirements", "")),
            ("Education", details.get("Education", "")),
        ]
        description = "\n\n".join(f"{label}:\n{strip_html(text)}" for label, text in parts if text)
        rem = (d.get("PositionRemuneration") or [{}])[0]
        interval = {"PA": "/yr", "PH": "/hr"}.get(rem.get("RateIntervalCode", ""), "")
        out.append(Listing(
            source="usajobs",
            source_id=str(d.get("PositionID") or item.get("MatchedObjectId", "")),
            title=d.get("PositionTitle", ""),
            company=" / ".join(x for x in (d.get("OrganizationName"), d.get("DepartmentName")) if x),
            location=d.get("PositionLocationDisplay", ""),
            url=d.get("PositionURI", ""),
            description=description,
            posted=parse_date(d.get("PublicationStartDate")),
            salary=money(rem.get("MinimumRange"), rem.get("MaximumRange"), interval),
        ))
    return out


class MissingCredentials(Exception):
    pass


def env(name: str) -> str | None:
    """Read a setting from the environment, or (on Windows) from the user's saved variables
    (set with `setx`), so a process started before `setx` still finds it."""
    val = os.environ.get(name)
    if val or os.name != "nt":
        return val
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
            return winreg.QueryValueEx(k, name)[0] or None
    except OSError:
        return None


SOURCES = {"adzuna": search_adzuna, "usajobs": search_usajobs}


# ---------------------------------------------------------------------------
# Scoring against the profile
# ---------------------------------------------------------------------------

# Tags too generic to say anything about technical fit.
GENERIC_TAGS = {"leadership", "teamwork", "collaboration", "communication", "delivery", "large-team",
                "team-lead", "follow-through", "customer-service", "productivity", "reuse", "research"}
LEVEL_WEIGHT = {"expert": 3, "proficient": 2, "familiar": 1}


def profile_terms(profile: dict) -> dict[str, int]:
    """Search terms from the profile, weighted by how strongly they're backed."""
    terms: dict[str, int] = {}

    def add(term: str, weight: int):
        term = term.strip().lower()
        if len(term) < 2 or term in GENERIC_TAGS:
            return
        terms[term] = max(terms.get(term, 0), weight)

    for skill in profile.get("skills") or []:
        name = re.sub(r"\(.*?\)", "", skill.get("name", ""))
        for part in re.split(r"[/,]| and ", name):
            add(part, LEVEL_WEIGHT.get(skill.get("level"), 1))
    for section in ("experience", "projects"):
        for item in profile.get(section) or []:
            for b in item.get("bullets") or []:
                for tag in b.get("tags") or []:
                    add(tag.replace("-", " "), 1)
    return terms


def term_regex(term: str) -> re.Pattern:
    return re.compile(r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9+#])", re.I)


HIGHER_CLEARANCE = re.compile(r"top secret|\bTS\b|TS/SCI|\bSCI\b|polygraph|\bpoly\b", re.I)
YEARS_RE = re.compile(r"(\d{1,2})\s*\+?\s*(?:or more\s+)?years", re.I)


REMOTE_RE = re.compile(r"\b(remote|work from home|wfh|telework)\b", re.I)
HYBRID_RE = re.compile(r"\bhybrid\b", re.I)
ONSITE_RE = re.compile(r"\b(on-?site|in-?office|in office)\b", re.I)


def score_listing(listing: Listing, terms: dict[str, int], cfg_flags: dict, prefs: dict | None = None) -> None:
    prefs = prefs or {}
    text = f"{listing.title}\n{listing.location}\n{listing.description}"
    matched = [(t, w) for t, w in terms.items() if term_regex(t).search(text)]
    listing.matched = [t for t, _ in sorted(matched, key=lambda x: -x[1])]
    listing.score = sum(w for _, w in matched)
    if term_regex("clearance").search(text) and re.search(r"secret", text, re.I):
        listing.score += 3
        listing.matched.insert(0, "clearance")

    flags = []
    # Preferences: work mode, mission, things to avoid.
    if REMOTE_RE.search(text):
        listing.score += prefs.get("boost_remote", 0)
        listing.matched.insert(0, "REMOTE")
    elif HYBRID_RE.search(text):
        listing.score += prefs.get("boost_hybrid", 0)
        listing.matched.insert(0, "HYBRID")
    elif ONSITE_RE.search(text):
        flags.append("onsite")
    impact = [t for t in prefs.get("impact_terms") or [] if term_regex(t).search(text)]
    if impact:
        listing.score += min(2 * len(impact), 8)
        listing.matched[:0] = [f"impact:{t}" for t in impact]
    avoid = [t for t in prefs.get("avoid_terms") or [] if term_regex(t).search(text)]
    if avoid:
        listing.score -= 4
        flags.append(f"mentions {', '.join(avoid)}")

    if HIGHER_CLEARANCE.search(text):
        flags.append("may need a higher clearance than Secret")
    years = [int(y) for y in YEARS_RE.findall(text)]
    limit = cfg_flags.get("max_years_required", 5)
    if years and max(years) > limit:
        flags.append(f"mentions {max(years)}+ years")
    if re.search(r"\b(senior|sr\.?|lead)\b", listing.title, re.I):
        flags.append("senior-level title")
    if listing.truncated:
        flags.append("description is a snippet; open the link for the full text")
    listing.flags = flags


# ---------------------------------------------------------------------------
# Saving
# ---------------------------------------------------------------------------

def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:50]


def filename(listing: Listing) -> str:
    return f"{listing.source}-{slug(listing.company)[:20]}-{slug(listing.title)}-{slug(listing.source_id)[:12]}.txt"


def save_listing(listing: Listing) -> Path:
    path = INBOX / filename(listing)
    header = [
        f"Title: {listing.title}",
        f"Company: {listing.company}",
        f"Location: {listing.location}",
        f"Salary: {listing.salary or 'not listed'}",
        f"Posted: {listing.posted.date() if listing.posted else 'unknown'}",
        f"Link: {listing.url}",
        f"Source: {'Adzuna' if listing.source == 'adzuna' else 'USAJOBS'}",
    ]
    note = ("\n[NOTE: Adzuna provides only a snippet. Open the link and paste the full posting below "
            "before tailoring, or ask Claude to fetch it.]\n") if listing.truncated else ""
    path.write_text("\n".join(header) + "\n" + note + "\n" + listing.description + "\n", encoding="utf-8")
    return path


def write_results(listings: list[Listing], skipped_seen: int) -> Path:
    lines = [f"# Job search results ({datetime.now():%Y-%m-%d %H:%M})", "",
             f"{len(listings)} new listings, ranked by match with your profile."
             + (f" {skipped_seen} already-seen listings hidden (use --show-all)." if skipped_seen else ""),
             "", "| Score | Title | Company | Location | Salary | Posted | Flags | File |",
             "|---:|---|---|---|---|---|---|---|"]
    for l in listings:
        cell = lambda s: (s or "").replace("|", "/")
        lines.append(f"| {l.score} | [{cell(l.title)}]({l.url}) | {cell(l.company)} | {cell(l.location)} | "
                     f"{cell(l.salary)} | {l.posted.date() if l.posted else ''} | {cell('; '.join(l.flags))} | "
                     f"`{filename(l)}` |")
    lines += ["", "## Why each listing matched", ""]
    for l in listings[:15]:
        lines.append(f"- **{l.title}** ({l.company}): {', '.join(l.matched[:12]) or 'no profile terms found'}")
    lines += ["", "Sources: [Adzuna](https://www.adzuna.com) via the Adzuna API; "
              f"[USAJOBS](https://www.usajobs.gov) (retrieved {datetime.now():%Y-%m-%d})."]
    path = INBOX / "RESULTS.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def load_seen() -> set[str]:
    try:
        return set(json.loads(SEEN_PATH.read_text(encoding="utf-8")))
    except (FileNotFoundError, ValueError):
        return set()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def run(cfg: dict, queries: list[str], show_all: bool, only: list[str] | None = None,
        as_json: bool = False) -> int:
    INBOX.mkdir(parents=True, exist_ok=True)
    profile = yaml.safe_load(PROFILE_PATH.read_text(encoding="utf-8"))
    terms = profile_terms(profile)
    cutoff = datetime.now(timezone.utc) - timedelta(days=int(cfg.get("max_days_old", 14)))
    excluded = [w.lower() for w in cfg.get("exclude_title_words") or []]

    found: dict[str, Listing] = {}
    ran_any = False
    for name, src in (cfg.get("sources") or {}).items():
        if not src or not src.get("enabled") or name not in SOURCES:
            continue
        if only and name not in only:
            continue
        for q in queries:
            try:
                results = SOURCES[name](q, cfg, src)
            except MissingCredentials as e:
                print(f"Skipping {e}", file=sys.stderr if as_json else sys.stdout)
                break
            except urllib.error.HTTPError as e:
                print(f"{name}: HTTP {e.code} for '{q}' ({e.reason}). Check your credentials.")
                break
            except (urllib.error.URLError, TimeoutError) as e:
                print(f"{name}: couldn't connect ({e}).")
                break
            ran_any = True
            print(f"{name}: {len(results):>3} results for '{q}'", file=sys.stderr if as_json else sys.stdout)
            for l in results:
                if l.posted and l.posted < cutoff:
                    continue
                if any(w in l.title.lower() for w in excluded):
                    continue
                found.setdefault(l.key, l)

    if not ran_any:
        print("\nNo sources ran. Set up at least one source's credentials (see README).",
              file=sys.stderr if as_json else sys.stdout)
        return 1

    if as_json:  # for the job watch: print results, save nothing, mark nothing as seen
        out = [{"source": l.source, "title": l.title, "company": l.company, "location": l.location,
                "salary": l.salary, "posted": l.posted.date().isoformat() if l.posted else None,
                "url": l.url, "description": l.description} for l in found.values()]
        print(json.dumps(out, indent=1))
        return 0

    seen = load_seen()
    new = [l for l in found.values() if show_all or l.key not in seen]
    for l in new:
        score_listing(l, terms, cfg.get("flags") or {}, cfg.get("preferences") or {})
        save_listing(l)
    new.sort(key=lambda l: (-l.score, len(l.flags)))
    SEEN_PATH.write_text(json.dumps(sorted(seen | set(found)), indent=0), encoding="utf-8")
    if not new:
        print(f"\nNo new listings ({len(found)} already seen; use --show-all to list them again).")
        return 0
    results_path = write_results(new, len(found) - len(new))

    print(f"\n{len(new)} new listings saved to {INBOX}")
    for l in new[:10]:
        flag = f"  [{'; '.join(f for f in l.flags if 'snippet' not in f)}]" if any("snippet" not in f for f in l.flags) else ""
        print(f"  {l.score:>3}  {l.title[:55]:<55}  {l.company[:30]}{flag}")
    print(f"\nFull ranked list: {results_path}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Search job boards and rank listings against your profile.")
    ap.add_argument("--query", action="append", help="search this instead of the config's queries (repeatable)")
    ap.add_argument("--show-all", action="store_true", help="include listings already seen in earlier runs")
    ap.add_argument("--source", action="append", choices=sorted(SOURCES), help="only search this source (repeatable)")
    ap.add_argument("--json", action="store_true", help="print results as JSON; save nothing (used by the job watch)")
    args = ap.parse_args()
    sys.stdout.reconfigure(errors="replace")  # Windows console can't print every character in job titles
    cfg = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    return run(cfg, args.query or cfg.get("queries") or [], args.show_all, args.source, args.json)


if __name__ == "__main__":
    sys.exit(main())
