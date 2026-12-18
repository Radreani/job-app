"""Tailor a resume and write a cover letter for one job listing.

Usage:
    python app.py jobs/acme.txt              # generate resume + cover letter
    python app.py jobs/acme.txt --pdf        # also save PDFs (uses Microsoft Edge)
    python app.py jobs/acme.txt --dry-run    # check the profile and show prompts; no API call
    python app.py --check-profile            # validate profile/master_profile.yaml only
    python app.py --rerender output/acme     # re-render from saved JSON (no API call)

Every claim the model writes must cite a profile id. The app checks those ids,
and flags any number in the output that doesn't appear in the cited source.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml
from jinja2 import Environment, FileSystemLoader, select_autoescape
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent
PROFILE_PATH = ROOT / "profile" / "master_profile.yaml"
PROMPTS_DIR = ROOT / "prompts"
TEMPLATES_DIR = ROOT / "templates"
OUTPUT_DIR = ROOT / "output"

MODEL = "claude-opus-5-5"


# ---------------------------------------------------------------------------
# Output schemas (the model's JSON must match these exactly)
# ---------------------------------------------------------------------------

class SourcedBullet(BaseModel):
    text: str
    source_id: str


class JobSection(BaseModel):
    job_id: str
    bullets: list[SourcedBullet]


class ProjectSection(BaseModel):
    project_id: str
    bullets: list[SourcedBullet]


class ResumeContent(BaseModel):
    summary: str
    experience: list[JobSection]
    projects: list[ProjectSection]
    skills: list[str]
    keywords_matched: list[str]
    gaps: list[str]
    show_clearance: bool = False  # only for defense / government / clearance listings


class Claim(BaseModel):
    claim: str
    source_id: str


class CoverLetter(BaseModel):
    letter: str
    claims: list[Claim]


# ---------------------------------------------------------------------------
# Profile loading and checks
# ---------------------------------------------------------------------------

def load_profile() -> tuple[dict, str]:
    text = PROFILE_PATH.read_text(encoding="utf-8")
    return yaml.safe_load(text), text


def index_profile(profile: dict) -> dict[str, str]:
    """Map every citable id to its source text."""
    ids: dict[str, str] = {}

    def add(item_id, text):
        if item_id in ids:
            raise ValueError(f"Duplicate id in profile: {item_id}")
        ids[item_id] = text or ""

    for job in profile.get("experience") or []:
        add(job["id"], job.get("context", ""))
        for b in job.get("bullets") or []:
            add(b["id"], b["text"])
    for proj in profile.get("projects") or []:
        add(proj["id"], proj.get("description", ""))
        for b in proj.get("bullets") or []:
            add(b["id"], b["text"])
    for edu in profile.get("education") or []:
        add(edu["id"], f'{edu.get("degree", "")} {edu.get("school", "")} {edu.get("end", "")} '
                       + " ".join(edu.get("details") or []))
    for cert in profile.get("certifications") or []:
        add(cert["id"], f'{cert.get("name", "")} {cert.get("year", "")}')
    for story in profile.get("stories") or []:
        add(story["id"], story.get("text", ""))
    return ids


def check_profile(profile: dict, raw_text: str) -> list[str]:
    """Return human-readable warnings about the profile."""
    warnings = []
    try:
        index_profile(profile)
    except ValueError as e:
        warnings.append(str(e))
    todos = [i + 1 for i, line in enumerate(raw_text.splitlines()) if "TODO" in line]
    if todos:
        warnings.append(f"{len(todos)} TODO lines remain (lines {', '.join(map(str, todos[:15]))}"
                        f"{'...' if len(todos) > 15 else ''}). Facts behind a TODO won't be used.")
    for job in profile.get("experience") or []:
        for field in ("start", "end", "title"):
            if "TODO" in str(job.get(field, "")):
                warnings.append(f"Job '{job['id']}' has a TODO in '{field}'; it will show as blank on the resume.")
        if not job.get("bullets"):
            warnings.append(f"Job '{job['id']}' has no bullets; it will appear on the resume as a header only.")
    return warnings


# ---------------------------------------------------------------------------
# Prompting
# ---------------------------------------------------------------------------

def build_prompt(name: str, profile_text: str, listing: str) -> str:
    template = (PROMPTS_DIR / name).read_text(encoding="utf-8")
    voice_path = PROFILE_PATH.parent / "voice.md"
    voice = voice_path.read_text(encoding="utf-8") if voice_path.exists() else "(no voice guide yet)"
    return (template.replace("{{PROFILE}}", profile_text)
                    .replace("{{JOB_LISTING}}", listing)
                    .replace("{{VOICE}}", voice))


def call_claude(prompt: str, schema: type[BaseModel], effort: str) -> BaseModel:
    import anthropic  # imported here so --dry-run works without credentials

    client = anthropic.Anthropic()
    response = client.beta.messages.parse(
        model=MODEL,
        max_tokens=16000,
        output_config={"effort": effort},
        # If a safety classifier declines, the API retries on a fallback model automatically.
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_format=schema,
        messages=[{"role": "user", "content": prompt}],
    )
    if response.stop_reason == "refusal":
        raise RuntimeError(f"Claude declined the request: {response.stop_details}")
    if response.stop_reason == "max_tokens":
        raise RuntimeError("Response was cut off (max_tokens). Try again or shorten the job listing.")
    parsed = getattr(response, "parsed_output", None)
    if parsed is None:
        text = next(b.text for b in response.content if b.type == "text")
        parsed = schema.model_validate_json(text)
    u = response.usage
    print(f"  {schema.__name__}: {u.input_tokens} input / {u.output_tokens} output tokens")
    return parsed


# ---------------------------------------------------------------------------
# Accuracy checks on generated content
# ---------------------------------------------------------------------------

NUMBER_RE = re.compile(r"\d[\d,.]*")


def numbers_in(text: str) -> set[str]:
    return {n.rstrip(".,").replace(",", "") for n in NUMBER_RE.findall(text)}


def verify(resume: ResumeContent, letter: CoverLetter, profile: dict) -> list[str]:
    ids = index_profile(profile)
    job_ids = {j["id"] for j in profile.get("experience") or []}
    project_ids = {p["id"] for p in profile.get("projects") or []}
    issues = []

    def check_bullet(text, source_id, where):
        if source_id not in ids:
            issues.append(f"[{where}] cites unknown id '{source_id}': {text}")
            return
        extra = numbers_in(text) - numbers_in(ids[source_id])
        if extra:
            issues.append(f"[{where}] has numbers not in source '{source_id}' "
                          f"({', '.join(sorted(extra))}): {text}")

    for section in resume.experience:
        if section.job_id not in job_ids:
            issues.append(f"[resume] unknown job_id '{section.job_id}'")
        for b in section.bullets:
            check_bullet(b.text, b.source_id, "resume")
    for section in resume.projects:
        if section.project_id not in project_ids:
            issues.append(f"[resume] unknown project_id '{section.project_id}'")
        for b in section.bullets:
            check_bullet(b.text, b.source_id, "resume")
    for c in letter.claims:
        check_bullet(c.claim, c.source_id, "cover letter")
    return issues


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def clean(value) -> str:
    """Hide placeholder values so they never reach a rendered document."""
    s = "" if value is None else str(value)
    return "" if "TODO" in s else s


def fmt_date(value) -> str:
    s = clean(value)
    months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    m = re.fullmatch(r"(\d{4})-(\d{2})", s)
    if m:
        return f"{months[int(m.group(2)) - 1]} {m.group(1)}"
    return "Present" if s.lower() == "present" else s


def render(resume: ResumeContent, letter: CoverLetter, profile: dict, out_dir: Path) -> list[Path]:
    env = Environment(loader=FileSystemLoader(TEMPLATES_DIR), autoescape=select_autoescape(["html"]))
    env.filters["clean"] = clean
    env.filters["date"] = fmt_date

    # Every job in the profile appears (keeps the timeline continuous);
    # bullets come from the model's selection.
    chosen = {s.job_id: s.bullets for s in resume.experience}
    jobs = [{**job, "chosen": chosen.get(job["id"], [])} for job in profile.get("experience") or []
            if job.get("show_on_resume", True)]
    project_lookup = {p["id"]: p for p in profile.get("projects") or []}
    projects = [{**project_lookup[s.project_id], "chosen": s.bullets}
                for s in resume.projects if s.project_id in project_lookup and s.bullets]

    ctx = {"p": profile, "r": resume, "jobs": jobs, "projects": projects,
           "paragraphs": [x.strip() for x in letter.letter.split("\n\n") if x.strip()]}

    # Files are named after the candidate (e.g. Alex-Rivera-Resume.pdf) so recruiters can find them.
    stem = re.sub(r"[^A-Za-z0-9]+", "-", profile["contact"]["name"]).strip("-")
    paths = []
    for template_name, out_name in (("resume.html", f"{stem}-Resume.html"),
                                    ("cover_letter.html", f"{stem}-Cover-Letter.html")):
        path = out_dir / out_name
        path.write_text(env.get_template(template_name).render(**ctx), encoding="utf-8")
        paths.append(path)
    (out_dir / f"{stem}-Cover-Letter.txt").write_text(letter.letter, encoding="utf-8")
    return paths


def find_edge() -> str | None:
    candidates = [
        shutil.which("msedge"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    return next((c for c in candidates if c and Path(c).exists()), None)


def to_pdf(html_paths: list[Path]) -> None:
    edge = find_edge()
    if not edge:
        print("PDF skipped: Microsoft Edge not found. Open the .html files and print to PDF instead.")
        return
    for html in html_paths:
        pdf = html.with_suffix(".pdf").resolve()
        subprocess.run([edge, "--headless", "--disable-gpu", "--no-pdf-header-footer",
                        f"--print-to-pdf={pdf}", html.resolve().as_uri()],
                       check=False, capture_output=True, timeout=120)
        print(f"  {'saved' if pdf.exists() else 'FAILED'}: {pdf}")


def write_report(out_dir: Path, resume: ResumeContent, issues: list[str]) -> None:
    lines = ["ACCURACY CHECK", "=" * 40]
    lines += [f"- {i}" for i in issues] or ["All cited ids exist and no unsupported numbers found."]
    lines += ["", "KEYWORDS COVERED", "=" * 40] + [f"- {k}" for k in resume.keywords_matched]
    lines += ["", "GAPS (listing asks for it; profile doesn't support it)", "=" * 40]
    lines += [f"- {g}" for g in resume.gaps] or ["None"]
    (out_dir / "report.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


def finish(out_dir: Path, resume: ResumeContent, letter: CoverLetter, profile: dict, pdf: bool) -> None:
    issues = verify(resume, letter, profile)
    html_paths = render(resume, letter, profile, out_dir)
    write_report(out_dir, resume, issues)
    if pdf:
        to_pdf(html_paths)

    print(f"\nSaved to {out_dir}")
    if issues:
        print(f"\n{len(issues)} ACCURACY WARNING(S): review before sending:")
        for i in issues:
            print(f"  - {i}")
    else:
        print("Accuracy check passed: every claim cites a real profile entry.")
    if resume.gaps:
        print("\nGaps the listing asks for that your profile doesn't cover:")
        for g in resume.gaps:
            print(f"  - {g}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description="Tailor a resume and cover letter to a job listing.")
    ap.add_argument("listing", nargs="?", help="path to a job listing .txt file")
    ap.add_argument("--pdf", action="store_true", help="also save PDFs (requires Microsoft Edge)")
    ap.add_argument("--dry-run", action="store_true", help="validate and print prompts; no API call")
    ap.add_argument("--check-profile", action="store_true", help="validate the profile and exit")
    ap.add_argument("--rerender", metavar="OUTPUT_DIR", help="re-render a previous run from its saved JSON")
    ap.add_argument("--effort", default="medium", choices=["low", "medium", "high", "xhigh", "max"],
                    help="how hard Claude thinks (default: medium)")
    args = ap.parse_args()

    try:
        profile, profile_text = load_profile()
    except yaml.YAMLError as e:
        print(f"Profile is not valid YAML:\n{e}")
        return 1

    warnings = check_profile(profile, profile_text)
    if warnings:
        print("Profile notes:")
        for w in warnings:
            print(f"  - {w}")
    if args.check_profile:
        print(f"\nProfile OK: {len(index_profile(profile))} citable entries.")
        return 0

    if args.rerender:
        out_dir = Path(args.rerender)
        resume = ResumeContent.model_validate_json((out_dir / "resume.json").read_text(encoding="utf-8"))
        letter = CoverLetter.model_validate_json((out_dir / "cover_letter.json").read_text(encoding="utf-8"))
        finish(out_dir, resume, letter, profile, args.pdf)
        return 0

    if not args.listing:
        ap.error("give a job listing file, or use --check-profile / --rerender")
    listing_path = Path(args.listing)
    listing = listing_path.read_text(encoding="utf-8").strip()
    if not listing:
        print(f"{listing_path} is empty.")
        return 1

    resume_prompt = build_prompt("tailor_resume.txt", profile_text, listing)
    letter_prompt = build_prompt("cover_letter.txt", profile_text, listing)

    if args.dry_run:
        print("\n--- RESUME PROMPT (first 1500 chars) ---\n" + resume_prompt[:1500])
        print(f"\n(resume prompt: {len(resume_prompt):,} chars, cover letter prompt: {len(letter_prompt):,} chars)")
        print("Dry run: no API call made.")
        return 0

    print(f"Generating for {listing_path.name} with {MODEL} (effort: {args.effort})...")
    import anthropic
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_resume = pool.submit(call_claude, resume_prompt, ResumeContent, args.effort)
            f_letter = pool.submit(call_claude, letter_prompt, CoverLetter, args.effort)
            resume, letter = f_resume.result(), f_letter.result()
    except anthropic.AuthenticationError:
        print("Not signed in. Run `ant auth login`, or set ANTHROPIC_API_KEY.")
        return 1
    except anthropic.APIConnectionError:
        print("Couldn't reach the API. Check your internet connection.")
        return 1
    except anthropic.APIStatusError as e:
        print(f"API error ({e.status_code}): {e.message}")
        return 1
    except RuntimeError as e:
        print(e)
        return 1

    out_dir = OUTPUT_DIR / listing_path.stem
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "resume.json").write_text(resume.model_dump_json(indent=2), encoding="utf-8")
    (out_dir / "cover_letter.json").write_text(letter.model_dump_json(indent=2), encoding="utf-8")
    finish(out_dir, resume, letter, profile, args.pdf)
    return 0


if __name__ == "__main__":
    sys.exit(main())
