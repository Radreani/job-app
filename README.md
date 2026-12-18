# Job App: an accuracy-first job search assistant

A local tool that finds job listings, tailors a resume and cover letter to each one, and tracks
applications through to follow-up. It's built around one rule: **every claim in a generated resume or
cover letter must trace back to a fact you wrote yourself**, so nothing gets invented or inflated.

Designed and directed by **Ryan Adreani**; the code was written with **Claude Code** as an AI coding agent.
(See [How it was built](#how-it-was-built).)

> The profile, voice guide and watch list in this repo describe a **fictional sample person**.
> Replace them with your own.

## What it does

| | |
|---|---|
| **Job watch** | A scheduled Claude task searches company careers pages, mission-focused job boards, USAJOBS and web searches every weekday, verifies each listing is still open on the employer's own site, ranks matches against your priorities, and saves the best ones. |
| **Tailoring** | One click writes a one-page resume and a cover letter for every new listing, choosing and rewording bullets from your profile and writing in your own voice. |
| **Accuracy check** | Every bullet and claim cites a profile entry. The app flags unknown sources and any number that doesn't appear in the cited fact. |
| **Review that shrinks over time** | Only lines you've never approved are highlighted, with a word-level diff against the closest approved wording or the original profile text. |
| **Tracker** | Every listing by stage (New, Applying, Applied, Interviewing), with salary ranges, an honest recommended salary, where it was found, and one-click "open folder". |
| **Follow-ups** | Reminders 14 days after applying (holiday-aware), plus drafted LinkedIn/email follow-up notes in your voice. |
| **Sources** | The job watch suggests new boards, companies and searches; accept or decline them with a click. |
| **Alerts** | The open page chimes and shows a notification when a new role is found. |

## How accuracy works

1. **`profile/master_profile.yaml`** holds every fact about you, more than any single resume. Each bullet has an id.
2. Generated resumes and cover letters are JSON where **every bullet/claim has a `source_id`**.
3. `app.py` checks every `source_id` exists and that every number in the generated text appears in the cited
   source, then renders HTML/PDF from templates. Placeholders marked `TODO` never reach a document.
4. `accuracy_rules` in the profile and a **voice guide** (`profile/voice.md`) constrain wording; internal codenames
   in a `glossary` are replaced with public descriptions.

## Project layout

```
app.py                  render + accuracy check (also a CLI; can call the Claude API directly)
webapp.py               local Flask front end (127.0.0.1 only)
search.py               Adzuna / USAJOBS API search (USAJOBS used by the job watch)
watchlist.yaml          where the job watch looks + fit rules + ranking
search_config.yaml      search.py settings
profile/                master profile (facts) + voice guide
prompts/                prompts for tailoring, cover letters, "tailor all new", follow-up notes
templates/              resume and cover letter HTML templates
web/                    front-end templates and CSS
jobs/                   tracker, inbox of saved listings, job-watch log, source ideas, follow-ups
output/<listing>/       generated resume.json, cover_letter.json, PDFs, report (git-ignored)
docs/job_watch_prompt.md   the scheduled job-watch task prompt
```

## Setup (Windows)

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

- Edit `profile/master_profile.yaml`, `profile/voice.md`, `watchlist.yaml` and `search_config.yaml` for yourself.
- **Generating** resumes and notes uses [Claude Code](https://claude.com/claude-code) (the Tailor and Draft buttons run
  it headless with your Claude subscription), or `app.py` with an Anthropic API key.
- **Optional:** a free USAJOBS API key: `setx USAJOBS_API_KEY "..."` and `setx USAJOBS_EMAIL "..."`.
- **PDFs** are printed with Microsoft Edge in headless mode.
- **Job watch:** create a scheduled task in the Claude desktop app with the prompt in `docs/job_watch_prompt.md`.

Start the front end by double-clicking **`Start Job App.bat`** (opens http://127.0.0.1:5000).

## How it was built

This project was built by directing Claude Code rather than hand-writing the code. My part was the product and
engineering decisions, for example:

- making **traceability** the core design: structured JSON with a cited source for every claim, plus an automatic check;
- a **review system that only surfaces new wording**, with diffs against approved text, so review time drops as the
  approved library grows;
- **honest salary recommendations** placed where experience actually fits in a posted range;
- a **voice guide** built from my own writing and refined letter by letter (e.g. banning stock phrases, requiring
  every example in a letter to tie back to a requirement in the listing);
- running a **scheduled agent** that ranks all matches instead of keeping the first few, and suggests new sources;
- testing every feature and pushing back on output that didn't meet the bar.

## License

[MIT](LICENSE)
