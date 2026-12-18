"""Resume tailoring & cover-letter generator (100% offline by default, optional Gemini polish)."""

import json
import os
import re
from datetime import datetime
from urllib.parse import quote

import httpx

from core import resume_parser, storage

TONES = ("professional", "concise", "enthusiastic")
_GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _extract_jd_skills(text):
    """Find every SKILL_LEXICON skill mentioned in a job title + description, ordered by weight & hits."""
    found = []
    for name, pattern, weight in resume_parser.SKILL_LEXICON:
        hits = len(re.findall(pattern, text or "", re.IGNORECASE))
        if hits:
            found.append({"name": name, "weight": weight, "hits": hits})
    found.sort(key=lambda s: (-s["weight"], -s["hits"], s["name"]))
    return found


def analyze_job_resume(job, resume=None, configured_skills=None):
    """Compare a job against the candidate's resume/skills -> matched, missing, ats_score, suggestions."""
    jd_text = f"{job.get('title') or ''}\n{job.get('description') or ''}"
    jd_skills = _extract_jd_skills(jd_text)

    resume_skills = (resume or {}).get("skills") or configured_skills or []
    resume_names = {s["name"].lower() for s in resume_skills if s.get("name")}
    raw_text = ((resume or {}).get("raw_text") or "").lower()

    matched, missing = [], []
    for item in jd_skills:
        in_list = item["name"].lower() in resume_names
        in_raw = False
        if not in_list and raw_text:
            lex = next((p for n, p, _ in resume_parser.SKILL_LEXICON if n == item["name"]), None)
            in_raw = bool(lex and re.search(lex, raw_text, re.IGNORECASE))
        if in_list or in_raw:
            matched.append(item["name"])
        else:
            missing.append(item["name"])

    # Fall back to stored matched_skills on the job if JD had few lexicon matches
    if not matched and job.get("matched_skills"):
        matched = [s.strip() for s in job["matched_skills"].split(",") if s.strip()]

    total_w = sum(s["weight"] for s in jd_skills) or 1
    matched_set = {m.lower() for m in matched}
    matched_w = sum(s["weight"] for s in jd_skills if s["name"].lower() in matched_set)
    ats_score = round(100 * matched_w / total_w) if jd_skills else int(job.get("match_score") or 0)

    suggestions = []
    if missing:
        top_missing = ", ".join(missing[:6])
        suggestions.append(
            f"Add or highlight these JD keywords if you have hands-on experience with them: {top_missing}."
        )
    if matched:
        suggestions.append(
            f"Lead your summary and top project bullets with your strongest overlapping skills: {', '.join(matched[:5])}."
        )
    title = (job.get("title") or "").strip()
    if title:
        suggestions.append(
            f"Mirror the target role phrasing (\"{title}\") in your resume headline/summary for ATS alignment."
        )
    if job.get("experience_evidence") and job.get("experience_decision") == "REVIEW_UNKNOWN":
        suggestions.append("Verify years-of-experience expectations in the JD and surface total years near the top.")
    suggestions.append("Quantify impact in bullets (latency reduced, throughput, uptime, revenue, or team size).")

    return {
        "matched_skills": matched,
        "missing_skills": missing[:12],
        "ats_score": max(0, min(100, ats_score)),
        "suggestions": suggestions,
    }


def _resume_highlights(raw_text, matched_skills, limit=5):
    """Pick the highest-signal bullet/experience lines from the candidate's resume text."""
    lines = [re.sub(r"^[\s•\-\*▪◦]+", "", ln).strip() for ln in (raw_text or "").splitlines()]
    candidates = [ln for ln in lines if 30 <= len(ln) <= 240 and not ln.lower().startswith(("email", "phone", "http"))]
    skill_terms = [s.lower() for s in matched_skills]
    scored = []
    for ln in candidates:
        low = ln.lower()
        hits = sum(1 for term in skill_terms if term in low)
        has_metric = 1 if re.search(r"\b\d+%|\b\d+x\b|\b\d+\+", low) else 0
        scored.append((hits * 3 + has_metric, len(ln), ln))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    seen, picked = set(), []
    for _, _, ln in scored:
        key = ln[:60].lower()
        if key not in seen:
            seen.add(key)
            picked.append(ln)
        if len(picked) >= limit:
            break
    return picked


def build_offline_package(job, resume=None, candidate=None, configured_skills=None, tone="professional"):
    """Generate ATS analysis, tailored resume summary + bullets, and cover letter completely offline."""
    tone = tone if tone in TONES else "professional"
    candidate = candidate or {}
    contact = {**((resume or {}).get("contact") or {}), **{k: v for k, v in candidate.items() if v and not str(v).startswith("TODO")}}
    analysis = analyze_job_resume(job, resume, configured_skills)

    title = (job.get("title") or "the open role").strip()
    company = (job.get("company") or "your team").strip()
    exp = (resume or {}).get("experience_years")
    exp_phrase = f" with {exp:g}+ years of experience" if isinstance(exp, (int, float)) and exp > 0 else ""
    top_skills = analysis["matched_skills"][:5] or [s["name"] for s in (configured_skills or [])[:4]]
    skills_phrase = ", ".join(top_skills) if top_skills else "software engineering and problem solving"

    resume_summary = (
        f"Results-driven {title} candidate{exp_phrase}, specializing in {skills_phrase}. "
        f"Proven track record of delivering reliable, scalable solutions aligned with {company}'s technical goals."
    )

    highlights = _resume_highlights((resume or {}).get("raw_text") or "", analysis["matched_skills"], limit=4)
    tailored_bullets = list(highlights)
    if len(tailored_bullets) < 3 and top_skills:
        tailored_bullets.append(
            f"Architected and delivered production features using {', '.join(top_skills[:3])}, focusing on maintainability and performance."
        )
    if analysis["missing_skills"] and len(tailored_bullets) < 5:
        tailored_bullets.append(
            f"[Optional — tailor if applicable] Highlight practical exposure to {', '.join(analysis['missing_skills'][:3])}."
        )

    name = contact.get("full_name") or contact.get("name") or "Applicant"
    header_parts = [p for p in (
        name,
        contact.get("email"),
        contact.get("phone"),
        contact.get("location") or contact.get("city"),
        contact.get("linkedin_url") or contact.get("linkedin"),
    ) if p and not str(p).upper().startswith("TODO")]
    header = " | ".join(header_parts)

    if tone == "concise":
        body = (
            f"Dear {company} Hiring Team,\n\n"
            f"I am applying for the {title} role at {company}. My background{exp_phrase} centers on {skills_phrase}.\n\n"
            + (f"Key highlights:\n" + "\n".join(f"- {b}" for b in highlights[:3]) + "\n\n" if highlights else "")
            + f"I would welcome the opportunity to discuss how my skills can contribute immediately to {company}.\n\n"
            f"Best regards,\n{name}"
        )
    elif tone == "enthusiastic":
        body = (
            f"Dear {company} Hiring Team,\n\n"
            f"I am excited to apply for the {title} position at {company}. With hands-on experience in {skills_phrase}"
            f"{exp_phrase}, this role aligns closely with the work I enjoy most and where I deliver my strongest impact.\n\n"
            + (f"In my recent work, I have:\n" + "\n".join(f"- {b}" for b in highlights[:3]) + "\n\n" if highlights else "")
            + f"I am eager to bring this energy and technical depth to {company} and help your team ship great outcomes. "
            f"Thank you for your time and consideration!\n\nWarm regards,\n{name}"
        )
    else:
        body = (
            f"Dear {company} Hiring Team,\n\n"
            f"I am writing to express my strong interest in the {title} position at {company}. "
            f"As a professional{exp_phrase} with deep experience in {skills_phrase}, I am confident in my ability to add immediate value to your team.\n\n"
            + (f"Highlights from my background include:\n" + "\n".join(f"- {b}" for b in highlights[:3]) + "\n\n" if highlights else "")
            + f"I am particularly drawn to {company}'s focus on quality and engineering impact, and I welcome the opportunity "
            f"to discuss how my background aligns with your requirements.\n\n"
            f"Sincerely,\n{name}"
        )

    cover_letter = f"{header}\n\n{body}" if header else body
    return {
        "title": f"{title} @ {company}",
        "tone": tone,
        "ats_score": analysis["ats_score"],
        "matched_skills": analysis["matched_skills"],
        "missing_skills": analysis["missing_skills"],
        "suggestions": analysis["suggestions"],
        "resume_summary": resume_summary,
        "tailored_bullets": tailored_bullets,
        "cover_letter": cover_letter,
        "ai_used": False,
        "ai_note": None,
    }


def polish_with_gemini(package, job, resume_text="", tone="professional"):
    """Optionally polish summary, bullets, and cover letter with Gemini; falls back safely on error."""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        return {**package, "ai_used": False, "ai_note": "GEMINI_API_KEY is not configured; used offline tailoring."}
    prompt = (
        "You are an expert career coach. Return strict JSON with keys: "
        "resume_summary (string, 2-3 sentences), tailored_bullets (array of 4 concise impact bullets), "
        "cover_letter (string, 3 short paragraphs, tone=" + tone + "). "
        "Do NOT invent fake companies or degrees; only use facts from the resume.\n\n"
        f"JOB TITLE: {job.get('title')}\nCOMPANY: {job.get('company')}\n"
        f"JOB DESCRIPTION:\n{(job.get('description') or '')[:3500]}\n\n"
        f"RESUME EXCERPT:\n{(resume_text or '')[:3500]}\n\n"
        f"MATCHED SKILLS: {', '.join(package['matched_skills'])}\n"
    )
    try:
        resp = httpx.post(
            _GEMINI_URL,
            params={"key": api_key},
            json={"contents": [{"parts": [{"text": prompt}]}],
                  "generationConfig": {"responseMimeType": "application/json"}},
            timeout=25.0,
        )
        resp.raise_for_status()
        raw = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
        data = json.loads(raw)
        return {
            **package,
            "resume_summary": data.get("resume_summary") or package["resume_summary"],
            "tailored_bullets": data.get("tailored_bullets") or package["tailored_bullets"],
            "cover_letter": data.get("cover_letter") or package["cover_letter"],
            "ai_used": True,
            "ai_note": "Polished with Gemini.",
        }
    except Exception as exc:  # noqa: BLE001 - optional AI never blocks
        return {**package, "ai_used": False, "ai_note": f"Gemini tailoring failed ({exc}); used offline draft."}


def generate_and_save(engine, job_id, resume_id=None, tone="professional", use_ai=False):
    """Generate tailored resume suggestions + cover letter for `job_id` and store in tailored_docs."""
    job = storage.get_job(engine, job_id)
    if not job:
        return None
    resume = storage.get_resume(engine, resume_id) if resume_id else storage.active_resume(engine)
    candidate = storage.get_config(engine, "candidate", {}) or {}
    skills = storage.get_config(engine, "skills", []) or []

    pkg = build_offline_package(job, resume, candidate, skills, tone=tone)
    if use_ai:
        pkg = polish_with_gemini(pkg, job, (resume or {}).get("raw_text") or "", tone=pkg["tone"])

    now = _now()
    _, doc_id = engine.execute(
        "INSERT INTO tailored_docs (job_id, resume_id, doc_type, title, tone, cover_letter, resume_summary, "
        "tailored_bullets_json, matched_skills_json, missing_skills_json, suggestions_json, ats_score, "
        "created_at, updated_at) VALUES (?, ?, 'package', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            job_id,
            resume["id"] if resume else None,
            pkg["title"][:255],
            pkg["tone"],
            pkg["cover_letter"],
            pkg["resume_summary"],
            json.dumps(pkg["tailored_bullets"], ensure_ascii=False),
            json.dumps(pkg["matched_skills"], ensure_ascii=False),
            json.dumps(pkg["missing_skills"], ensure_ascii=False),
            json.dumps(pkg["suggestions"], ensure_ascii=False),
            int(pkg["ats_score"]),
            now,
            now,
        ),
    )
    doc = get_tailored_doc(engine, doc_id)
    doc["ai_used"] = pkg["ai_used"]
    doc["ai_note"] = pkg["ai_note"]
    return doc


def _doc_dict(row):
    if not row:
        return None
    item = dict(row)
    item["tailored_bullets"] = json.loads(item.pop("tailored_bullets_json") or "[]")
    item["matched_skills"] = json.loads(item.pop("matched_skills_json") or "[]")
    item["missing_skills"] = json.loads(item.pop("missing_skills_json") or "[]")
    item["suggestions"] = json.loads(item.pop("suggestions_json") or "[]")
    return item


def get_tailored_doc(engine, doc_id):
    return _doc_dict(engine.fetchone("SELECT * FROM tailored_docs WHERE id = ?", (doc_id,)))


def list_tailored_for_job(engine, job_id):
    rows = engine.fetchall(
        "SELECT * FROM tailored_docs WHERE job_id = ? ORDER BY updated_at DESC, id DESC",
        (job_id,),
    )
    return [_doc_dict(r) for r in rows]


def update_tailored_doc(engine, doc_id, cover_letter=None, resume_summary=None, tailored_bullets=None):
    existing = get_tailored_doc(engine, doc_id)
    if not existing:
        return None
    values = {"updated_at": _now()}
    if cover_letter is not None:
        values["cover_letter"] = cover_letter
    if resume_summary is not None:
        values["resume_summary"] = resume_summary
    if tailored_bullets is not None:
        values["tailored_bullets_json"] = json.dumps(list(tailored_bullets), ensure_ascii=False)
    assignments = ", ".join(f"{col} = ?" for col in values)
    engine.execute(f"UPDATE tailored_docs SET {assignments} WHERE id = ?", [*values.values(), doc_id])
    return get_tailored_doc(engine, doc_id)


def export_tailored_txt(doc):
    bullets = "\n".join(f"• {b}" for b in doc.get("tailored_bullets") or [])
    return (
        f"{doc.get('title') or 'Tailored Application Package'}\n"
        f"{'=' * 60}\n\n"
        f"TAILORED RESUME SUMMARY\n{doc.get('resume_summary') or ''}\n\n"
        f"TAILORED RESUME BULLETS\n{bullets}\n\n"
        f"COVER LETTER\n{'-' * 60}\n{doc.get('cover_letter') or ''}\n"
    ).encode("utf-8")


def export_tailored_pdf(doc):
    """Render a clean PDF cover letter (+ summary) using PyMuPDF (`fitz`)."""
    import fitz

    pdf = fitz.open()
    page = pdf.new_page(width=595, height=842)  # A4
    margin = 54
    rect = fitz.Rect(margin, margin, 595 - margin, 842 - margin)
    text = (doc.get("cover_letter") or "").strip()
    if not text:
        text = doc.get("resume_summary") or doc.get("title") or "Cover Letter"
    page.insert_textbox(rect, text, fontsize=10.5, fontname="helv", lineheight=1.45, color=(0.1, 0.12, 0.16))
    return pdf.tobytes()


def export_tailored_resume_pdf(doc, resume=None, candidate=None):
    """Render a clean 1-page Tailored Resume PDF using PyMuPDF (`fitz`)."""
    import fitz

    candidate = candidate or {}
    contact = {**((resume or {}).get("contact") or {}), **{k: v for k, v in candidate.items() if v and not str(v).startswith("TODO")}}
    name = contact.get("full_name") or contact.get("name") or "Resume"
    contact_line = " | ".join(
        p for p in (
            contact.get("email"), contact.get("phone"),
            contact.get("location") or contact.get("city"),
            contact.get("linkedin_url") or contact.get("linkedin"),
            contact.get("github_url") or contact.get("github"),
        ) if p and not str(p).upper().startswith("TODO")
    )
    matched = ", ".join(doc.get("matched_skills") or [])
    extra_skills = ", ".join(
        s["name"] for s in ((resume or {}).get("skills") or [])
        if s.get("name") and s["name"] not in (doc.get("matched_skills") or [])
    )
    bullets = "\n".join(f"• {b}" for b in (doc.get("tailored_bullets") or []))
    sections = [
        name.upper(),
        contact_line,
        "",
        f"TARGET ROLE: {doc.get('title') or ''}",
        "",
        "PROFESSIONAL SUMMARY",
        doc.get("resume_summary") or "",
        "",
        "KEY ALIGNED SKILLS",
        ", ".join(p for p in (matched, extra_skills) if p) or "See resume details",
        "",
        "RELEVANT HIGHLIGHTS & IMPACT",
        bullets or "• Delivered production software aligned with team goals.",
    ]
    raw_lines = [ln.strip() for ln in ((resume or {}).get("raw_text") or "").splitlines() if ln.strip()]
    exp_excerpt = [ln for ln in raw_lines if len(ln) > 15][:12]
    if exp_excerpt:
        sections.extend(["", "EXPERIENCE & BACKGROUND EXCERPT", *exp_excerpt])

    pdf = fitz.open()
    page = pdf.new_page(width=595, height=842)
    rect = fitz.Rect(46, 42, 549, 800)
    page.insert_textbox(rect, "\n".join(sections).strip(), fontsize=10, fontname="helv",
                        lineheight=1.35, color=(0.08, 0.1, 0.15))
    return pdf.tobytes()


def generate_interview_prep(engine, job_id, use_ai=False):
    """Generate role-specific technical questions, STAR behavioral prompts, and prep checklist."""
    job = storage.get_job(engine, job_id)
    if not job:
        return None
    resume = storage.active_resume(engine)
    skills = storage.get_config(engine, "skills", []) or []
    analysis = analyze_job_resume(job, resume, skills)
    title = (job.get("title") or "this role").strip()
    company = (job.get("company") or "the company").strip()

    tech_qs = []
    for sk in analysis["matched_skills"][:4]:
        tech_qs.append(
            f"Explain a production system or feature you built with {sk}: architecture choices, trade-offs, and performance."
        )
    for sk in analysis["missing_skills"][:3]:
        tech_qs.append(
            f"[Gap prep — {sk}] Be ready to explain fundamentals of {sk} and how your closest experience transfers to it."
        )
    if not tech_qs:
        tech_qs.append(f"Walk through the end-to-end architecture of a recent {title} project you led or shipped.")

    behavioral_qs = [
        f"Why {company}, and why this {title} role right now?",
        "Tell me about a time you debugged a tricky production issue or bottleneck under time pressure (STAR).",
        "Describe a disagreement with a teammate or stakeholder on a technical/product decision and how you resolved it.",
        "Share an achievement where you measurably improved reliability, latency, or team velocity.",
    ]
    checklist = [
        f"Review core matched topics: {', '.join(analysis['matched_skills'][:6]) or title}.",
        f"Prepare 2 concise stories with metrics (%, latency, scale) matching {company}'s JD.",
        *(
            [f"Brush up basics on missing JD skills: {', '.join(analysis['missing_skills'][:4])}."]
            if analysis["missing_skills"] else []
        ),
        "Prepare 2-3 thoughtful questions for the interviewer about team roadmap, code review/testing, and success in the first 90 days.",
    ]
    elevator_pitch = (
        f"I'm a {title} specialist focused on {', '.join(analysis['matched_skills'][:4]) or 'scalable software'}. "
        f"I've delivered production systems with strong reliability and measurable impact, and I'm excited to bring that to {company}."
    )
    questions_to_ask = [
        f"What does success look like in the first 90 days for this {title} role at {company}?",
        "How does the engineering team balance new feature velocity with reliability and code quality?",
        "What are the biggest technical challenges the team expects to tackle this quarter?",
    ]
    prep = {
        "job_id": job_id,
        "title": title,
        "company": company,
        "elevator_pitch": elevator_pitch,
        "matched_skills": analysis["matched_skills"],
        "missing_skills": analysis["missing_skills"],
        "technical_questions": tech_qs,
        "behavioral_questions": behavioral_qs,
        "questions_to_ask": questions_to_ask,
        "checklist": checklist,
        "ai_used": False,
        "ai_note": None,
    }
    if use_ai and os.environ.get("GEMINI_API_KEY"):
        try:
            prompt = (
                "Return strict JSON with keys technical_questions (array of 5 strings), "
                "behavioral_questions (array of 4 strings), checklist (array of 4 strings) for:\n"
                f"Role: {title} at {company}\nJD:\n{(job.get('description') or '')[:3000]}"
            )
            resp = httpx.post(
                _GEMINI_URL,
                params={"key": os.environ["GEMINI_API_KEY"]},
                json={"contents": [{"parts": [{"text": prompt}]}],
                      "generationConfig": {"responseMimeType": "application/json"}},
                timeout=25.0,
            )
            resp.raise_for_status()
            data = json.loads(resp.json()["candidates"][0]["content"]["parts"][0]["text"])
            prep["technical_questions"] = data.get("technical_questions") or prep["technical_questions"]
            prep["behavioral_questions"] = data.get("behavioral_questions") or prep["behavioral_questions"]
            prep["checklist"] = data.get("checklist") or prep["checklist"]
            prep["ai_used"] = True
            prep["ai_note"] = "Enhanced with Gemini."
        except Exception as exc:  # noqa: BLE001
            prep["ai_note"] = f"Gemini interview prep failed ({exc}); used offline pack."
    return prep


def generate_post_outreach(engine, post_id, tone="professional", use_ai=False):
    """Draft a tailored cold email & short DM for a LinkedIn Hiring Post."""
    post = storage.get_post(engine, post_id)
    if not post:
        return None
    resume = storage.active_resume(engine)
    candidate = storage.get_config(engine, "candidate", {}) or {}
    contact = {**((resume or {}).get("contact") or {}), **{k: v for k, v in candidate.items() if v and not str(v).startswith("TODO")}}
    name = contact.get("full_name") or contact.get("name") or "Applicant"
    author = (post.get("author_name") or "Hiring Team").split()[0]
    role = (post.get("detected_role") or "the open role").strip()
    skills = [s.strip() for s in (post.get("matched_skills") or "").split(",") if s.strip()][:5]
    if not skills and resume:
        skills = [s["name"] for s in resume.get("skills", [])[:4]]
    skills_txt = ", ".join(skills) or "software engineering"
    exp = (resume or {}).get("experience_years")
    exp_txt = f" ({exp:g}+ yrs experience)" if isinstance(exp, (int, float)) and exp > 0 else ""

    subject = f"Application for {role} — {name}"
    links = " | ".join(
        p for p in (
            contact.get("phone"),
            contact.get("linkedin_url") or contact.get("linkedin"),
            contact.get("github_url") or contact.get("github"),
        ) if p and not str(p).upper().startswith("TODO")
    )
    if tone == "concise":
        email_body = (
            f"Hi {author},\n\n"
            f"I saw your LinkedIn post hiring for {role}. With background{exp_txt} in {skills_txt}, "
            f"I'd love to share my resume for consideration.\n\n"
            + (f"Links: {links}\n\n" if links else "")
            + f"Thanks,\n{name}"
        )
    else:
        email_body = (
            f"Hi {author},\n\n"
            f"I came across your LinkedIn post about the {role} opening and wanted to reach out directly. "
            f"I have hands-on experience{exp_txt} in {skills_txt} and believe my background aligns closely with what your team is looking for.\n\n"
            f"I've attached my resume for your review and would welcome a brief conversation.\n\n"
            + (f"Contact & Links: {links}\n\n" if links else "")
            + f"Best regards,\n{name}"
        )
    dm_message = (
        f"Hi {author}, saw your post hiring for {role}! I have experience{exp_txt} with {skills_txt} "
        f"and would love to apply or share my resume. Thanks! — {name}"
    )
    if use_ai and os.environ.get("GEMINI_API_KEY"):
        try:
            prompt = (
                "Return strict JSON with keys subject, email_body, dm_message (short <300 chars) for a cold outreach "
                f"to {post.get('author_name')} about role '{role}'. Candidate: {name}, skills: {skills_txt}.\n"
                f"Post text:\n{(post.get('post_text') or '')[:2000]}"
            )
            resp = httpx.post(
                _GEMINI_URL,
                params={"key": os.environ["GEMINI_API_KEY"]},
                json={"contents": [{"parts": [{"text": prompt}]}],
                      "generationConfig": {"responseMimeType": "application/json"}},
                timeout=20.0,
            )
            resp.raise_for_status()
            data = json.loads(resp.json()["candidates"][0]["content"]["parts"][0]["text"])
            subject = data.get("subject") or subject
            email_body = data.get("email_body") or email_body
            dm_message = data.get("dm_message") or dm_message
        except Exception:  # noqa: BLE001
            pass

    primary_email = (post.get("primary_email") or "").strip()
    mailto_url = (
        f"mailto:{primary_email}?subject={quote(subject)}&body={quote(email_body)}"
        if primary_email else ""
    )
    return {
        "post_id": post_id,
        "role": role,
        "primary_email": primary_email,
        "primary_phone": post.get("primary_phone") or "",
        "subject": subject,
        "email_body": email_body,
        "dm_message": dm_message,
        "mailto_url": mailto_url,
    }
