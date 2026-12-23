"""Live Portfolio data builder & standalone 3D HTML exporter for the currently active resume."""

import html
import re

from core import storage

_SECTION_MAP = {
    "summary": re.compile(r"^(?:professional\s+)?(?:summary|profile|objective|about(?:\s+me)?)\s*:?$", re.I),
    "experience": re.compile(r"^(?:work\s+|professional\s+)?(?:experience|employment(?:\s+history)?|career)\s*:?$", re.I),
    "projects": re.compile(r"^(?:key\s+|personal\s+|academic\s+)?projects?\s*:?$", re.I),
    "education": re.compile(r"^(?:education|academic(?:\s+background)?|qualifications?)\s*:?$", re.I),
    "certifications": re.compile(r"^(?:certifications?|licenses?|awards?|achievements?)\s*:?$", re.I),
    "skills": re.compile(r"^(?:technical\s+|core\s+)?(?:skills|competencies|technologies|tech\s+stack|tools)\s*:?$", re.I),
}


def _clean_val(val):
    s = str(val or "").strip()
    return "" if not s or s.upper().startswith("TODO") else s


_BULLET_RE = re.compile(r"^(?:[•\-\*▪◦●‣→]|(?:\d+[.)]))\s+")
_ACTION_LEAD_RE = re.compile(
    r"^(?:developed|built|implemented|utilized|supported|created|designed|engineered|managed|"
    r"integrated|trained|deployed|led|worked|used|collaborated|achieved|improved|reduced|"
    r"automated|analyzed|tested|maintained|configured|orchestrated|optimized|processed)\b",
    re.I,
)
_THIS_PROJECT_ENTRY = (
    "Job Seeker — 4D AI Job Search & Automation Suite: Full-stack FastAPI, Playwright & "
    "SQLite/MySQL platform with multi-source job scraping (LinkedIn, Naukri, Google Jobs, "
    "Indeed, Foundit, Unstop, Remotive), deterministic resume and salary matching, tailored "
    "cover letters, scheduled searches, interactive 4D skill galaxy UI, and Telegram alerts."
)


_DATE_OR_DUR_RE = re.compile(
    r"^(?:(?:19|20)\d{2}|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*[\s\-–—]+\d|"
    r"\d{1,2}[-/ ](?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|\d{1,2})[-/ ]\d{2,4}|"
    r"\d+\s*\+?\s*(?:months?|mos?|yrs?|years?)\b).*$",
    re.I,
)
_EDU_GRADE_RE = re.compile(
    r"^[—–\-•\s]*(?:(?:cgpa|gpa|sgpa|percentage|score|marks|grade)\s*[:\-–]?\s*)?\d+(?:\.\d+)?\s*(?:%|/\s*\d+)?$",
    re.I,
)
_EDU_YEAR_RE = re.compile(
    r"^(?:19|20)\d{2}(?:\s*[–\-—to]+\s*(?:(?:19|20)\d{2}|present|ongoing))?$",
    re.I,
)


def _dehyphenate(text):
    return re.sub(r"([a-z]{2,})-\s+([a-z]{2,})", r"\1\2", re.sub(r"\s+", " ", str(text or "")).strip())


def _append_bullet_line(bullets, raw_line):
    """Add or continue a bullet item, fixing soft hyphens and wrapped lines."""
    s = _dehyphenate(raw_line)
    if not s:
        return
    is_bullet = bool(_BULLET_RE.match(s))
    cleaned = _BULLET_RE.sub("", s).strip()
    if not cleaned:
        return
    if is_bullet or not bullets:
        bullets.append(cleaned)
        return
    prev = bullets[-1]
    starts_lower = cleaned[0].islower() or cleaned[0] in (",", ")", ".", ";", ":")
    prev_comma = prev.endswith((",", ";", ":", "and", "or", "with", "of", "the", "to", "in", "for"))
    prev_incomplete = len(prev) >= 24 and prev[-1] not in (".", "!", "?")
    if starts_lower or prev_comma or prev_incomplete:
        bullets[-1] = _dehyphenate(f"{prev} {cleaned}")
    else:
        bullets.append(cleaned)


def _group_resume_entries(lines, max_items=18):
    """Merge wrapped PDF continuation lines into clean, complete items/bullets."""
    items = []
    for raw in lines or []:
        _append_bullet_line(items, raw)
    return items[:max_items]


def _group_experience_entries(lines, max_items=12):
    """Group Experience section into one complete block per role: 'Role (Dates): • B1 • B2'."""
    entries = []
    cur_title = None
    cur_dur = ""
    cur_bullets = []

    def flush():
        nonlocal cur_title, cur_dur, cur_bullets
        if not cur_title and not cur_bullets:
            return
        header = cur_title or ""
        if cur_dur:
            header = f"{header} ({cur_dur})" if header else cur_dur
        body = " • ".join(b if b.endswith((".", "!", "?")) else f"{b}." for b in cur_bullets if b)
        if header and body:
            entries.append(f"{header}: • {body}")
        elif header or body:
            entries.append(header or body)
        cur_title, cur_dur, cur_bullets = None, "", []

    for raw in lines or []:
        s = _dehyphenate(raw)
        if not s:
            continue
        is_bullet = bool(_BULLET_RE.match(s))
        cleaned = _BULLET_RE.sub("", s).strip()
        if not cleaned:
            continue
        if not is_bullet and _DATE_OR_DUR_RE.match(cleaned) and len(cleaned) <= 45 and cur_title and not cur_bullets:
            cur_dur = cleaned
            continue
        is_heading = (
            not is_bullet
            and len(cleaned) <= 95
            and not cleaned.endswith(".")
            and not _ACTION_LEAD_RE.match(cleaned)
            and cleaned[0].isupper()
            and ("–" in cleaned or "—" in cleaned or "-" in cleaned or "|" in cleaned or not cur_bullets)
        )
        if is_heading:
            flush()
            cur_title = cleaned.rstrip(":")
            continue
        if is_bullet and ": " in cleaned and len(cleaned.split(": ", 1)[0]) <= 85 and (
            not cur_title or "|" in cleaned.split(": ", 1)[0]
        ):
            flush()
            head, rest = cleaned.split(": ", 1)
            cur_title = head.strip()
            _append_bullet_line(cur_bullets, rest)
            continue
        _append_bullet_line(cur_bullets, raw)

    flush()
    return entries[:max_items]


def _group_education_entries(lines, max_items=10):
    """Group Education lines (degree + grade + year) into one compact entry per degree."""
    entries = []
    cur = None

    def flush():
        nonlocal cur
        if not cur:
            return
        title = cur["title"]
        if cur["year"]:
            title = f"{title} ({cur['year']})"
        if cur["grade"]:
            entries.append(f"{title} | {cur['grade']}")
        else:
            entries.append(title)
        cur = None

    for raw in lines or []:
        s = _dehyphenate(raw)
        if not s:
            continue
        cleaned = _BULLET_RE.sub("", s).lstrip("—–- ").strip()
        if not cleaned:
            continue
        if cur and _EDU_YEAR_RE.match(cleaned):
            cur["year"] = cleaned
            continue
        if cur and _EDU_GRADE_RE.match(s):
            cur["grade"] = cleaned
            continue
        if cur and cleaned[0].islower():
            cur["title"] = f"{cur['title']} {cleaned}"
            continue
        flush()
        cur = {"title": cleaned, "grade": "", "year": ""}

    flush()
    return entries[:max_items]


def _group_project_entries(lines, max_items=8):
    """Group resume projects into one structured 'Title: • Bullet 1 • Bullet 2' entry per project."""
    entries = []
    cur_title = None
    cur_bullets = []

    def flush():
        nonlocal cur_title, cur_bullets
        if not cur_title and not cur_bullets:
            return
        title = cur_title or ""
        norm_bullets = [b if b.endswith((".", "!", "?")) else f"{b}." for b in cur_bullets if b]
        if title and len(norm_bullets) > 1:
            entries.append(f"{title}: • {' • '.join(norm_bullets)}")
        elif title and norm_bullets:
            entries.append(f"{title}: {norm_bullets[0]}")
        elif title or norm_bullets:
            entries.append(title or norm_bullets[0])
        cur_title, cur_bullets = None, []

    for raw in lines or []:
        s = _dehyphenate(raw)
        if not s:
            continue
        is_bullet = bool(_BULLET_RE.match(s))
        cleaned = _BULLET_RE.sub("", s).strip()
        if not cleaned:
            continue

        is_heading = (
            not is_bullet
            and len(cleaned) <= 85
            and not cleaned.endswith(".")
            and not _ACTION_LEAD_RE.match(cleaned)
            and cleaned[0].isupper()
        )
        if is_heading:
            flush()
            cur_title = cleaned.rstrip(":")
            continue

        _append_bullet_line(cur_bullets, raw)

    flush()
    return entries[:max_items]


def extract_resume_sections(raw_text):
    """Parse raw PDF resume text into structured portfolio sections."""
    sections = {"header": [], "summary": [], "experience": [], "projects": [],
                "education": [], "certifications": [], "skills": []}
    current = "header"
    for raw_line in (raw_text or "").splitlines():
        line = re.sub(r"\s+", " ", raw_line).strip()
        if not line:
            continue
        matched_section = None
        for sec, rx in _SECTION_MAP.items():
            if rx.match(line):
                matched_section = sec
                break
        if matched_section:
            current = matched_section
            continue
        sections[current].append(line)
    sections["experience"] = _group_experience_entries(sections["experience"], max_items=12)
    sections["projects"] = _group_project_entries(sections["projects"], max_items=10)
    sections["education"] = _group_education_entries(sections["education"], max_items=10)
    sections["certifications"] = _group_resume_entries(sections["certifications"], max_items=12)
    return sections


def _pick_headline(sections, candidate, queries, resume):
    for line in sections["header"][1:5]:
        low = line.lower()
        if "@" in line or "http" in low or re.search(r"\d{5,}", line):
            continue
        if 4 <= len(line) <= 95:
            return line
    if _clean_val(candidate.get("current_title")):
        return _clean_val(candidate.get("current_title"))
    if queries:
        return queries[0]
    skills = [s["name"] for s in ((resume or {}).get("skills") or [])[:3]]
    return " · ".join(skills) if skills else "Job Seeker"


def _merge_overrides(base, overrides):
    if not isinstance(overrides, dict) or not overrides:
        return {**base, "edited": False}
    out = {**base, "edited": True}
    for key in ("name", "headline", "summary"):
        if key in overrides and overrides[key] is not None:
            out[key] = str(overrides[key]).strip()
    if "experience_years" in overrides:
        val = overrides["experience_years"]
        out["experience_years"] = None if val in (None, "") else val
    if isinstance(overrides.get("contact"), dict):
        merged_c = {**(out.get("contact") or {})}
        for ck, cv in overrides["contact"].items():
            s = str(cv or "").strip()
            if s:
                merged_c[ck] = s
            else:
                merged_c.pop(ck, None)
        out["contact"] = merged_c
    if isinstance(overrides.get("skills"), dict):
        merged_sk = {**(out.get("skills") or {})}
        for tier in ("core", "secondary", "tools"):
            if isinstance(overrides["skills"].get(tier), list):
                merged_sk[tier] = [str(x).strip() for x in overrides["skills"][tier] if str(x).strip()]
        out["skills"] = merged_sk
    for list_key in ("experience", "projects", "education", "certifications", "target_roles"):
        if isinstance(overrides.get(list_key), list):
            items = [str(x).strip() for x in overrides[list_key] if str(x).strip()]
            has_bullets = any(_BULLET_RE.match(x) for x in items)
            if list_key == "projects" and len(items) >= 5 and has_bullets:
                grouped_p = _group_project_entries(items, max_items=9)
                if not any("job seeker" in p.lower() for p in grouped_p):
                    grouped_p.append(_THIS_PROJECT_ENTRY)
                out[list_key] = grouped_p
            elif list_key == "experience" and len(items) >= 4 and has_bullets:
                out[list_key] = _group_experience_entries(items, max_items=12)
            elif list_key == "education" and len(items) >= 4 and any(
                _EDU_YEAR_RE.match(x) or x.lstrip().startswith(("—", "–")) for x in items
            ):
                out[list_key] = _group_education_entries(items, max_items=10)
            elif list_key == "certifications" and has_bullets:
                out[list_key] = _group_resume_entries(items, max_items=12)
            else:
                out[list_key] = items
    return out


def save_portfolio_overrides(engine, data):
    """Persist manual portfolio edits and return the merged portfolio payload."""
    clean = {}
    for key in ("name", "headline", "summary"):
        if key in data and data[key] is not None:
            clean[key] = str(data[key]).strip()
    if "experience_years" in data:
        val = data["experience_years"]
        if val in (None, ""):
            clean["experience_years"] = None
        else:
            try:
                clean["experience_years"] = float(val)
            except (TypeError, ValueError):
                pass
    if isinstance(data.get("contact"), dict):
        clean["contact"] = {str(k): str(v or "").strip() for k, v in data["contact"].items()}
    if isinstance(data.get("skills"), dict):
        clean["skills"] = {
            tier: [str(x).strip() for x in (data["skills"].get(tier) or []) if str(x).strip()]
            for tier in ("core", "secondary", "tools")
        }
    for list_key in ("experience", "projects", "education", "certifications", "target_roles"):
        if isinstance(data.get(list_key), list):
            clean[list_key] = [str(x).strip() for x in data[list_key] if str(x).strip()]
    storage.set_config(engine, "portfolio", clean)
    return build_portfolio(engine)


def reset_portfolio_overrides(engine):
    """Clear manual portfolio edits so content syncs cleanly from the active resume."""
    storage.set_config(engine, "portfolio", {})
    return build_portfolio(engine)


def build_portfolio(engine):
    """Build portfolio data directly from the active resume + Auto-Fill Profile + Skills + manual edits."""
    resume = storage.active_resume(engine)
    candidate = storage.get_config(engine, "candidate", {}) or {}
    skills = storage.get_config(engine, "skills", []) or (resume.get("skills") if resume else []) or []
    search = storage.get_config(engine, "search", {}) or {}
    queries = search.get("queries") or []
    overrides = storage.get_config(engine, "portfolio", {}) or {}

    if not resume:
        base = {
            "has_resume": False,
            "name": _clean_val(candidate.get("full_name")) or "Your Portfolio",
            "headline": _clean_val(candidate.get("current_title")) or "Upload a resume or edit to build your portfolio",
            "summary": "",
            "experience_years": None,
            "contact": {
                k: v for k, v in {
                    "email": _clean_val(candidate.get("email")),
                    "phone": _clean_val(candidate.get("phone")),
                    "location": _clean_val(candidate.get("location")) or _clean_val(candidate.get("city")),
                    "linkedin": _clean_val(candidate.get("linkedin_url")),
                    "github": _clean_val(candidate.get("github_url")),
                    "portfolio": _clean_val(candidate.get("portfolio_url")),
                }.items() if v
            },
            "skills": {
                "core": [s["name"] for s in skills if int(s.get("weight", 1)) == 3],
                "secondary": [s["name"] for s in skills if int(s.get("weight", 1)) == 2],
                "tools": [s["name"] for s in skills if int(s.get("weight", 1)) == 1],
            },
            "experience": [],
            "projects": [],
            "education": [],
            "certifications": [],
            "target_roles": queries,
        }
        return _merge_overrides(base, overrides)

    rc = resume.get("contact") or {}
    sections = extract_resume_sections(resume.get("raw_text") or "")

    name = (
        _clean_val(candidate.get("full_name"))
        or _clean_val(rc.get("name"))
        or (sections["header"][0] if sections["header"] and "@" not in sections["header"][0] else "")
        or "Applicant"
    )
    contact = {
        "email": _clean_val(candidate.get("email")) or _clean_val(rc.get("email")),
        "phone": _clean_val(candidate.get("phone")) or _clean_val(rc.get("phone")),
        "location": _clean_val(candidate.get("location")) or _clean_val(candidate.get("city")),
        "linkedin": _clean_val(candidate.get("linkedin_url")) or _clean_val(rc.get("linkedin")),
        "github": _clean_val(candidate.get("github_url")) or _clean_val(rc.get("github")),
        "portfolio": _clean_val(candidate.get("portfolio_url")) or _clean_val(rc.get("portfolio")),
    }
    contact = {k: v for k, v in contact.items() if v}

    grouped = {
        "core": [s["name"] for s in skills if int(s.get("weight", 1)) == 3],
        "secondary": [s["name"] for s in skills if int(s.get("weight", 1)) == 2],
        "tools": [s["name"] for s in skills if int(s.get("weight", 1)) == 1],
    }

    summary_text = " ".join(sections["summary"]).strip()
    if not summary_text and grouped["core"]:
        exp = resume.get("experience_years")
        exp_part = f" with {exp:g}+ years of experience" if isinstance(exp, (int, float)) and exp > 0 else ""
        summary_text = f"Specialist{exp_part} focused on {', '.join(grouped['core'][:5])}."

    base = {
        "has_resume": True,
        "resume_id": resume["id"],
        "filename": resume["filename"],
        "uploaded_at": resume.get("uploaded_at"),
        "experience_years": resume.get("experience_years"),
        "name": name,
        "headline": _pick_headline(sections, candidate, queries, resume),
        "summary": summary_text,
        "contact": contact,
        "skills": grouped,
        "experience": sections["experience"][:24],
        "projects": list(sections["projects"][:9]) + (
            [] if any("job seeker" in p.lower() for p in sections["projects"]) else [_THIS_PROJECT_ENTRY]
        ),
        "education": sections["education"][:10],
        "certifications": sections["certifications"][:10],
        "target_roles": queries,
    }
    return _merge_overrides(base, overrides)


def _format_project_card_html(entry, e):
    clean = str(entry or "").lstrip("•-*▪ ").strip()
    m = re.match(r"^([^:\n]{3,110}):\s+(.+)$", clean)
    if m:
        title, body = m.group(1), m.group(2)
        if "• " in body:
            bullets = [b.strip() for b in body.split("•") if b.strip()]
            ul = "".join(f"<li>{e(b)}</li>" for b in bullets)
            return f'<div><div class="ptitle">{e(title)}</div><ul class="pbul">{ul}</ul></div>'
        return f'<div><div class="ptitle">{e(title)}</div><p>{e(body)}</p></div>'
    return f'<p>{e(clean)}</p>'


def export_portfolio_html(portfolio):
    """Generate a standalone, self-contained 3D-animated HTML portfolio page."""
    e = html.escape
    name = e(portfolio.get("name") or "Portfolio")
    headline = e(portfolio.get("headline") or "")
    summary = e(portfolio.get("summary") or "")
    exp = portfolio.get("experience_years")
    exp_badge = f'<span class="pill">{exp:g}+ Years Experience</span>' if isinstance(exp, (int, float)) and exp > 0 else ""

    c = portfolio.get("contact") or {}
    links = []
    if c.get("email"):
        links.append(f'<a class="pill" href="mailto:{e(c["email"])}">{e(c["email"])}</a>')
    if c.get("phone"):
        links.append(f'<span class="pill">{e(c["phone"])}</span>')
    if c.get("location"):
        links.append(f'<span class="pill">{e(c["location"])}</span>')
    for label, key in (("LinkedIn", "linkedin"), ("GitHub", "github"), ("Website", "portfolio")):
        if c.get(key):
            href = c[key] if str(c[key]).startswith("http") else f"https://{c[key]}"
            links.append(f'<a class="pill link" target="_blank" rel="noopener" href="{e(href)}">{label} ↗</a>')

    sk = portfolio.get("skills") or {}
    skill_html = "".join(
        f'<div class="sgroup"><div class="slabel">{title}</div><div class="chips">'
        + "".join(f'<span class="chip {cls}">{e(item)}</span>' for item in sk.get(key, []))
        + "</div></div>"
        for key, title, cls in (("core", "Core Stack", "c3"), ("secondary", "Secondary", "c2"), ("tools", "Tools", "c1"))
        if sk.get(key)
    )

    def sec_block(title, lines, grid=False):
        if not lines:
            return ""
        if grid:
            items = "".join(
                f'<div class="pitem"><span class="pnum">{idx:02d}</span>{_format_project_card_html(ln, e)}</div>'
                for idx, ln in enumerate(lines, 1)
            )
            return f'<section class="card"><h2>{e(title)}</h2><div class="pgrid">{items}</div></section>'
        items = "".join(f'<li>{_format_project_card_html(ln, e)}</li>' for ln in lines)
        return f'<section class="card"><h2>{e(title)}</h2><ul>{items}</ul></section>'

    body_sections = (
        sec_block("Experience & Impact", portfolio.get("experience") or [])
        + sec_block("Featured Projects", portfolio.get("projects") or [], grid=True)
        + sec_block("Education", portfolio.get("education") or [])
        + sec_block("Certifications & Awards", portfolio.get("certifications") or [])
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{name} — Interactive 3D Portfolio</title>
<style>
  :root {{ --bg:#060914; --surface:rgba(15,23,42,.78); --border:rgba(148,163,184,.22); --text:#F8FAFC; --muted:#94A3B8; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif; background:var(--bg); color:var(--text); min-height:100vh; overflow-x:hidden; }}
  canvas#bg {{ position:fixed; inset:0; width:100%; height:100%; pointer-events:none; z-index:0; }}
  main {{ position:relative; z-index:1; max-width:980px; margin:0 auto; padding:48px 20px 80px; display:grid; gap:22px; }}
  .hero, .card {{ background:var(--surface); border:1px solid var(--border); border-radius:20px; padding:28px; backdrop-filter:blur(16px); box-shadow:0 24px 60px -16px rgba(0,0,0,.6); transition:transform .25s ease; }}
  .hero:hover, .card:hover {{ transform:perspective(900px) translateY(-3px) rotateX(1.5deg); }}
  h1 {{ margin:0; font-size:clamp(28px,5vw,44px); background:linear-gradient(120deg,#fff,#818CF8 40%,#22D3EE 70%,#F472B6); -webkit-background-clip:text; background-clip:text; color:transparent; }}
  .sub {{ color:#A5B4FC; font-weight:600; font-size:17px; margin-top:8px; }}
  .sum {{ color:var(--muted); line-height:1.65; margin-top:14px; font-size:15px; }}
  .pills {{ display:flex; flex-wrap:wrap; gap:8px; margin-top:18px; }}
  .pill {{ padding:6px 12px; border-radius:999px; font-size:12.5px; font-weight:600; border:1px solid var(--border); background:rgba(30,41,59,.7); color:#E2E8F0; text-decoration:none; }}
  .pill.link:hover {{ border-color:#22D3EE; color:#22D3EE; }}
  h2 {{ margin:0 0 14px; font-size:17px; letter-spacing:.02em; color:#38BDF8; }}
  .sgroup + .sgroup {{ margin-top:14px; }}
  .slabel {{ font-size:11.5px; text-transform:uppercase; letter-spacing:.08em; color:var(--muted); margin-bottom:8px; }}
  .chips {{ display:flex; flex-wrap:wrap; gap:8px; }}
  .chip {{ padding:6px 13px; border-radius:999px; font-size:13px; font-weight:600; }}
  .c3 {{ background:rgba(99,102,241,.2); color:#C7D2FE; border:1px solid rgba(99,102,241,.4); }}
  .c2 {{ background:rgba(6,182,212,.18); color:#A5F3FC; border:1px solid rgba(6,182,212,.35); }}
  .c1 {{ background:rgba(244,114,182,.16); color:#FBCFE8; border:1px solid rgba(244,114,182,.35); }}
  ul {{ margin:0; padding-left:18px; display:grid; gap:10px; color:#CBD5E1; line-height:1.6; }}
  .pgrid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(260px,1fr)); gap:12px; }}
  .pitem {{ background:rgba(30,41,59,.55); border:1px solid var(--border); border-radius:14px; padding:14px 16px; display:flex; gap:12px; align-items:flex-start; }}
  .pnum {{ font:700 12px/1 ui-monospace,monospace; color:#38BDF8; background:rgba(56,189,248,.14); border:1px solid rgba(56,189,248,.3); border-radius:8px; padding:6px 8px; flex-shrink:0; }}
  .ptitle {{ font-weight:700; font-size:14.5px; color:#F8FAFC; margin-bottom:6px; }}
  .pitem p {{ margin:0; color:#CBD5E1; font-size:13.5px; line-height:1.55; }}
  .pbul {{ margin:0; padding-left:16px; display:grid; gap:5px; color:#CBD5E1; font-size:13px; line-height:1.5; }}
</style>
</head>
<body>
<canvas id="bg"></canvas>
<main>
  <header class="hero">
    <h1>{name}</h1>
    <div class="sub">{headline}</div>
    {f'<p class="sum">{summary}</p>' if summary else ''}
    <div class="pills">{exp_badge}{''.join(links)}</div>
  </header>
  {f'<section class="card"><h2>Skills</h2>{skill_html}</section>' if skill_html else ''}
  {body_sections}
</main>
<script>
(() => {{
  const c = document.getElementById("bg"), x = c.getContext("2d");
  const cols = ["#6366F1","#22D3EE","#EC4899","#10B981","#F59E0B"];
  const pts = Array.from({{length:32}},(_,i)=>({{x:Math.cos(i*.7)*1.4,y:Math.sin(i*1.1)*1.1,z:Math.sin(i*.5)*1.4,c:cols[i%cols.length]}}));
  let w=0,h=0,t=0;
  const rs = () => {{ w=c.width=innerWidth; h=c.height=innerHeight; }};
  rs(); addEventListener("resize",rs);
  (function loop(){{
    x.clearRect(0,0,w,h); t+=0.006;
    const s=Math.min(w,h)*0.45, cx=w*0.5, cy=h*0.45;
    const pr = pts.map(p=>{{
      const ca=Math.cos(t), sa=Math.sin(t), px=p.x*ca-p.z*sa, pz=p.x*sa+p.z*ca;
      const k=s/(pz+4); return {{x:cx+px*k, y:cy+p.y*k, c:p.c, r:Math.max(1.5,3*(k/(s/4)))}};
    }});
    x.lineWidth=1; x.globalAlpha=0.2;
    for(let i=0;i<pr.length;i++) for(let j=i+1;j<pr.length;j++){{
      if(Math.hypot(pr[i].x-pr[j].x,pr[i].y-pr[j].y)<140){{
        x.strokeStyle=pr[i].c; x.beginPath(); x.moveTo(pr[i].x,pr[i].y); x.lineTo(pr[j].x,pr[j].y); x.stroke();
      }}
    }}
    pr.forEach(p=>{{ x.globalAlpha=.8; x.fillStyle=p.c; x.beginPath(); x.arc(p.x,p.y,p.r,0,6.28); x.fill(); }});
    requestAnimationFrame(loop);
  }})();
}})();
</script>
</body>
</html>"""
