# Job Seeker

A simple, local job-search portal. Upload your resume, click **Find Jobs**, and get fresh openings from
**LinkedIn**, **Naukri** and **Google Jobs**, ranked against your own skills, in one clean list you can filter by date
and export to Excel.

Everything runs on your computer: one Python process, a SQLite database (or MySQL), and a real Chromium window.
No AI is needed, and nothing is sent to any service except the job sites themselves (unless you opt in to
Gemini for resume parsing or poster OCR).

## Features

- **Resume-driven matching, for any role**: skills, experience and job titles are read from your PDF offline
  (single- or multi-column; developer, SAP/ERP, Salesforce, QA/SDET, data/BI, DevOps, BA/design...) and
  applied to your search settings automatically; every job gets a match score and a Strong / Good / Partial fit.
- **Fast, targeted scraping**: pick sources, number of jobs and freshness (24h / 3 / 7 days); senior, off-stack,
  trainer and spam-board postings are filtered before they are opened, and jobs you have already seen are skipped.
- **Live progress**: progress bar, log and a Stop button. If a site asks you to sign in or solve a check,
  a banner tells you and the search waits for you; checks are never bypassed.
- **Job list**: filter by date, source, status, fit or keyword; mark jobs Applied / Skipped; read the job
  description with your skills highlighted; export the current view to Excel.
- **Hiring Posts** (LinkedIn): collect recruiter posts that say "we are hiring" for your job titles, with the
  email / phone / WhatsApp numbers separated into clean columns (also read from hiring-poster images when
  Tesseract or a Gemini key is available). Mark posts Contacted / Skipped and export an agent-ready Excel
  (`Hiring_Posts` sheet) or JSON file for cold-email or WhatsApp outreach tools.
- **History**: every search with its settings and results.

## Quick start (One Command)

**Windows** (auto-installs Python 3.12 if missing, creates `venv`, installs dependencies + Chromium, and opens the UI):

```powershell
git clone https://github.com/saikiran7224/Job-Tracker.git && cd Job-Tracker && .\start.bat
```

**Mac / Linux**:

```bash
git clone https://github.com/saikiran7224/Job-Tracker.git && cd Job-Tracker && bash start.sh
```

Next time you want to start it, just double-click `start.bat` (or run `.\start.bat` / `bash start.sh`).
Then upload your resume under **Setup & Resume** and click **Find Jobs**.
See **[SETUP.md](SETUP.md)** for manual steps, MySQL, and optional Gemini parsing.

## Project layout

```text
main.py              CLI: ui, scrape, export, posts, export-posts, status (+ apply, Step 2)
core/                database (stdlib sqlite3 / PyMySQL, no compiled extensions), storage, matcher, resume parser, browser helpers
scrapers/            LinkedIn, Naukri, Google Jobs, LinkedIn hiring posts + shared run logic
web/                 FastAPI server and the single-page UI (web/static/index.html)
apply/               assisted apply (Step 2, CLI only; uses profile.json from profile.example.json)
tests/               pytest suite (uses temporary databases and generated PDFs)
```

## Safe Usage Rules (Strongly Recommended)

Job boards actively monitor automated browsing and form submissions. To protect your accounts (especially **LinkedIn**) from checkpoints, temporary cooldowns, or bans:

1. **Keep LinkedIn runs small and infrequent:** Set **Jobs = `20–30`** when LinkedIn is enabled and run at most **1–2 searches per day** (never put LinkedIn on an **Hourly** schedule).
2. **Avoid back-to-back LinkedIn actions:** Space out **Job Search**, **Hiring Posts**, and **Easy Apply** runs on LinkedIn rather than running them consecutively in the same hour.
3. **Prefer manual review on LinkedIn Auto-Apply:** Keep **Auto-submit** unchecked for LinkedIn; reserve selective auto-apply testing (`Min match ≥ 70%`, `Max jobs ≤ 5–10`) for lower-risk boards or manual confirmation.
4. **Stay on one IP/network:** Do not switch VPNs mid-session while logged in.
5. **Know the risk by source:**
   - **Remotive** uses an official public API (0% account risk, no login).
   - **Google Jobs** works without signing into your personal Google account (may show a temporary CAPTCHA if over-queried).
   - **Naukri, Unstop, Foundit & Indeed** are lower risk for search-only runs (mainly CAPTCHA / rate-limit walls if pushed hard), while automated form submissions still require small daily batches.
   - **LinkedIn** requires your personal login cookie (`li_at`) for every run and carries the highest restriction sensitivity.
6. **Never bypass checkpoints or CAPTCHAs:** If any site shows a security check or *"Verify you are human"* / *"Unusual activity"* notice, solve it manually or click **Stop**, pause LinkedIn scraping for **3–7 days**, and lower batch sizes afterward.

## Notes

- Use it for your own job search and respect each site's terms of use. Searches run at a human pace.
- Local data (`output/`, `uploads/`, `browser_profile/`, `.env`, `profile.json`) is git-ignored.
