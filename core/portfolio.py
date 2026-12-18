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
            out[list_key] = [str(x).strip() for x in overrides[list_key] if str(x).strip()]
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
        "projects": sections["projects"][:18],
        "education": sections["education"][:10],
        "certifications": sections["certifications"][:10],
        "target_roles": queries,
    }
    return _merge_overrides(base, overrides)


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

    def sec_block(title, lines):
        if not lines:
            return ""
        items = "".join(f"<li>{e(ln.lstrip('•-*▪ '))}</li>" for ln in lines)
        return f'<section class="card"><h2>{e(title)}</h2><ul>{items}</ul></section>'

    body_sections = (
        sec_block("Experience", portfolio.get("experience") or [])
        + sec_block("Projects", portfolio.get("projects") or [])
        + sec_block("Education", portfolio.get("education") or [])
        + sec_block("Certifications", portfolio.get("certifications") or [])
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
  main {{ position:relative; z-index:1; max-width:960px; margin:0 auto; padding:48px 20px 80px; display:grid; gap:22px; }}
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
  ul {{ margin:0; padding-left:18px; display:grid; gap:8px; color:#CBD5E1; line-height:1.55; }}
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
