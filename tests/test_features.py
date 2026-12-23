"""Comprehensive unit & API tests for all 7 new features."""

import json
import threading
import time
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from apply import assistant
from conftest import JAVA_SKILLS, make_job
from core import analytics, browser, notifications, pipeline, portfolio, scheduler, storage, tailoring
from core.matcher import MatchRules
from scrapers import ScrapeContext, SearchOptions, foundit, indeed, remotive, runner, unstop
from test_web_app import fake_run
from web.app import ScrapeManager, _wait_for_thread, create_app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "PROFILE_FILE", tmp_path / "no_profile.json")
    db_url = f"sqlite:///{(tmp_path / 'feat.db').as_posix()}"

    async def fake_apply(engine, jobs, profile, auto_submit, bridge):
        job = jobs[0]
        bridge.emit("apply_job_started", f"Assisting {job['title']}", current=1, total=len(jobs), job=job)
        reply = bridge.request_prompt("question", "What is your notice period?",
                                      question="What is your notice period?", job=job)
        if reply.get("save_rule") and reply.get("answer"):
            bridge.save_qa_rule(r"notice\s*period", reply["answer"])
        storage.set_apply_status(engine, job["id"], "APPLIED", f"Answered {reply.get('answer')}")
        bridge.emit("apply_job_done", f"{job['title']} -> APPLIED", job_id=job["id"], job_status="APPLIED")
        return {"APPLIED": 1}

    manager = ScrapeManager(run_func=fake_run, apply_func=fake_apply)
    app = create_app(db_url=db_url, manager=manager, upload_dir=tmp_path / "uploads", require_auth=False)
    with TestClient(app) as tc:
        tc.manager = manager
        tc.engine = storage.connect(db_url)
        yield tc


# ============================================================
# 1. MORE JOB SOURCES (Indeed, Foundit, Remotive)
# ============================================================

def test_indeed_and_foundit_helpers(engine):
    ctx = ScrapeContext(engine=engine, opts=SearchOptions(days=3, exp=2, location="Bengaluru"),
                        rules=MatchRules(skills=JAVA_SKILLS), seen=storage.SeenCache())
    url_in = indeed.search_url("Java Developer", ctx.opts, page_number=2)
    assert "in.indeed.com/jobs" in url_in and "fromage=3" in url_in and "start=10" in url_in
    url_us = indeed.search_url("Java Developer", SearchOptions(location="Remote USA"))
    assert "www.indeed.com/jobs" in url_us
    assert indeed.canonical_job_url("https://in.indeed.com/rc/clk?jk=abc123&fccid=99") == \
        "https://in.indeed.com/viewjob?jk=abc123"

    assert indeed.card_skip_reason(ctx, {"title": "Senior Java Developer", "job_url": "https://x"}) is not None
    assert indeed.card_skip_reason(ctx, {"title": "Java Developer", "job_url": "https://in.indeed.com/viewjob?jk=1",
                                         "snippet": "5-8 years experience"}) is not None
    assert indeed.card_skip_reason(ctx, {"title": "Java Developer", "job_url": "https://in.indeed.com/viewjob?jk=1",
                                         "snippet": "1-2 years experience"}) is None

    f_url = foundit.search_url("Java Developer", ctx.opts, page_number=2)
    assert "foundit.in/srp/results" in f_url and "start=20" in f_url and "jobFreshness=3" in f_url
    assert foundit.card_skip_reason(ctx, {"title": "Java Developer", "job_url": "https://f/1",
                                          "experience": "4-7 Yrs"}) is not None
    assert foundit.card_skip_reason(ctx, {"title": "Java Developer", "job_url": "https://f/1",
                                          "experience": "0-2 Yrs"}) is None


def test_remotive_api_scraper_saves_and_filters(engine):
    storage.seed_defaults(engine)
    storage.set_config(engine, "skills", JAVA_SKILLS)
    now_iso = datetime.now(timezone.utc).isoformat()
    old_iso = (datetime.now(timezone.utc) - timedelta(days=20)).isoformat()
    payload = {
        "jobs": [
            {
                "title": "Java Backend Developer",
                "company_name": "RemoteCo",
                "candidate_required_location": "Worldwide",
                "url": "https://remotive.com/remote-jobs/101",
                "publication_date": now_iso,
                "tags": ["Java", "Spring Boot", "Microservices", "Docker"],
                "salary": "$90k",
                "description": "<p>Build <b>Java</b> and <b>Spring Boot</b> microservices. 1-2 years experience.</p>",
            },
            {
                "title": "Senior Java Architect",
                "company_name": "BigCo",
                "url": "https://remotive.com/remote-jobs/102",
                "publication_date": now_iso,
                "description": "10+ years",
            },
            {
                "title": "Java Developer Old",
                "company_name": "OldCo",
                "url": "https://remotive.com/remote-jobs/103",
                "publication_date": old_iso,
                "description": "1 year",
            },
        ]
    }
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=payload))

    async def _run():
        ctx = ScrapeContext(engine=engine, opts=SearchOptions(days=3, exp=2),
                            rules=storage.load_rules(engine), seen=storage.SeenCache.load(engine))
        async with httpx.AsyncClient(transport=transport) as http:
            return await remotive.scrape(None, ctx, ["Java Developer"], 5, client=http)

    import asyncio
    saved = asyncio.run(_run())
    assert saved == 1
    rows = storage.query_jobs(engine, {"view": "all"})["items"]
    assert len(rows) == 1 and rows[0]["source"] == "remotive" and rows[0]["salary_text"] == "$90k"


def test_runner_supports_new_sources(engine, monkeypatch):
    assert {"linkedin", "naukri", "google", "indeed", "foundit", "unstop", "remotive"} <= set(runner.SOURCES)
    # Remotive-only run should not invoke Playwright at all
    storage.seed_defaults(engine)
    storage.set_config(engine, "skills", JAVA_SKILLS)

    async def fake_remotive(page, ctx, queries, limit):
        assert page is None
        return 0

    monkeypatch.setattr("scrapers.remotive.scrape", fake_remotive)
    import asyncio
    summary = asyncio.run(runner.run_scrape(engine, {
        "sources": ["remotive"], "queries": ["Java Developer"],
        "total": 5, "days": 1, "exp": 2, "location": "Remote",
    }))
    assert summary["status"] == "COMPLETED" and summary["by_source"] == {"remotive": 0}


def test_unstop_helpers_and_concurrent_multi_tab_scrape(engine, monkeypatch):
    import asyncio
    storage.seed_defaults(engine)
    storage.set_config(engine, "skills", JAVA_SKILLS)

    ctx = ScrapeContext(engine=engine, opts=SearchOptions(days=3, exp=2),
                        rules=MatchRules(skills=JAVA_SKILLS), seen=storage.SeenCache())
    assert "searchTerm=Java+Developer" in unstop.search_url("Java Developer", ctx.opts, page_number=2)
    card = unstop.parse_api_item({
        "id": 99,
        "title": "Java Backend Engineer",
        "seo_url": "jobs/java-backend-99",
        "organisation": {"name": "UnstopCorp"},
        "job_detail": {"locations": ["Bengaluru"], "min_experience": 0, "max_experience": 2},
        "required_skills": [{"skill_name": "Java"}, {"skill_name": "Spring Boot"}],
        "details": "<p>Build Java microservices.</p>",
    })
    assert card["job_url"] == "https://unstop.com/jobs/java-backend-99"
    assert unstop.card_skip_reason(ctx, card) is None
    assert unstop.card_skip_reason(ctx, {**card, "title": "Senior Java Engineer"}) is not None

    # Concurrent multi-tab launch: 3 browser sources -> 3 separate page objects & all 3 run
    class FakePage:
        def __init__(self, idx):
            self.idx = idx

    class FakeCtx:
        def __init__(self):
            self.pages = [FakePage(0)]
            self.closed = False

        async def new_page(self):
            p = FakePage(len(self.pages))
            self.pages.append(p)
            return p

        async def close(self):
            self.closed = True

    fake_ctx = FakeCtx()

    async def fake_launch(_pw):
        return fake_ctx, fake_ctx.pages[0]

    seen_pages = {}

    async def make_stub(name):
        async def _stub(page, run_ctx, queries, quota):
            seen_pages.setdefault(name, []).append(page.idx)
            if name == "naukri":
                # Simulate saving up to quota
                for i in range(quota):
                    run_ctx.save(make_job(job_url=f"https://naukri/{len(seen_pages[name])}/{i}", source="naukri"))
                return quota
            if name == "unstop":
                run_ctx.save(make_job(job_url="https://unstop/1", source="unstop"))
                return 1
            return 0
        return _stub

    async def _run():
        monkeypatch.setattr("scrapers.linkedin.scrape", await make_stub("linkedin"))
        monkeypatch.setattr("scrapers.naukri.scrape", await make_stub("naukri"))
        monkeypatch.setattr("scrapers.unstop.scrape", await make_stub("unstop"))
        return await runner.run_scrape(engine, {
            "sources": ["linkedin", "naukri", "unstop"],
            "queries": ["Java Developer"],
            "total": 6, "days": 1, "exp": 2, "location": "India",
        }, launch=fake_launch)

    summary = asyncio.run(_run())
    assert len(fake_ctx.pages) == 3 and fake_ctx.closed is True
    assert set(seen_pages) == {"linkedin", "naukri", "unstop"}
    assert len({idxs[0] for idxs in seen_pages.values()}) == 3
    assert summary["saved"] == 6 and summary["by_source"]["naukri"] == 5 and summary["by_source"]["unstop"] == 1


# ============================================================
# 2 & 7. JOB PIPELINE DASHBOARD + REMINDERS
# ============================================================

def test_pipeline_stages_and_reminders_api(client):
    storage.save_evaluated(client.engine, make_job(job_url="https://pipe/1", title="Java Dev", company="Acme"))
    job_id = client.get("/api/jobs").json()["items"][0]["id"]

    # Move to SHORTLISTED -> INTERVIEW -> REJECTED
    res = client.patch(f"/api/jobs/{job_id}/pipeline", json={
        "pipeline_stage": "SHORTLISTED", "notes": "Great team", "salary_text": "12 LPA", "contact_person": "Priya"
    })
    assert res.status_code == 200
    assert res.json()["pipeline_stage"] == "SHORTLISTED" and res.json()["apply_status"] == "NEW"

    res2 = client.patch(f"/api/jobs/{job_id}/pipeline", json={"pipeline_stage": "INTERVIEW"})
    assert res2.status_code == 200
    assert res2.json()["pipeline_stage"] == "INTERVIEW" and res2.json()["apply_status"] == "APPLIED"
    assert res2.json()["applied_at"] is not None

    board = client.get("/api/pipeline").json()
    assert board["counts"]["INTERVIEW"] == 1 and board["items"][0]["contact_person"] == "Priya"

    # Reminders: create due-today, snooze, mark done, delete
    today_due = f"{date.today().isoformat()} 10:00"
    rem = client.post("/api/reminders", json={
        "title": "Follow up with Priya", "due_at": today_due, "job_id": job_id, "reminder_type": "interview"
    }).json()
    assert rem["job_id"] == job_id and rem["is_done"] is False
    assert client.get("/api/meta").json()["due_reminders"] == 1

    board2 = client.get("/api/pipeline").json()
    assert board2["items"][0]["next_reminder"]["id"] == rem["id"]

    snoozed = client.patch(f"/api/reminders/{rem['id']}", json={"snooze_days": 5}).json()
    assert snoozed["due_at"][:10] > date.today().isoformat()

    done = client.patch(f"/api/reminders/{rem['id']}", json={"is_done": True}).json()
    assert done["is_done"] is True and done["completed_at"] is not None
    assert client.get("/api/reminders").json() == []
    assert len(client.get("/api/reminders?include_done=true").json()) == 1

    assert client.delete(f"/api/reminders/{rem['id']}").json()["deleted"] is True
    assert client.patch(f"/api/jobs/{job_id}/pipeline", json={"pipeline_stage": "BOGUS"}).status_code == 400


# ============================================================
# 3. RESUME & COVER-LETTER TAILORING
# ============================================================

def test_tailoring_generate_edit_and_export(client, resume_pdf):
    pdf = resume_pdf.read_bytes()
    client.post("/api/resumes/upload", files={"file": ("cv.pdf", pdf, "application/pdf")})
    client.put("/api/config/candidate", json={"value": {"full_name": "Jane Doe", "email": "jane@example.com"}})
    storage.save_evaluated(client.engine, make_job(
        job_url="https://tailor/1",
        title="Java Spring Boot Developer",
        company="CloudScale",
        description="Looking for Java, Spring Boot, Microservices, Kubernetes, and GraphQL experience.",
    ))
    job_id = client.get("/api/jobs").json()["items"][0]["id"]

    doc = client.post(f"/api/jobs/{job_id}/tailor", json={"tone": "concise", "use_ai": False}).json()
    assert doc["ats_score"] > 0
    assert "Java" in doc["matched_skills"] and "Spring Boot" in doc["matched_skills"]
    assert "Kubernetes" in doc["missing_skills"]
    assert "CloudScale" in doc["cover_letter"] and "Jane Doe" in doc["cover_letter"]
    assert len(doc["suggestions"]) >= 2

    edited = client.put(f"/api/tailored/{doc['id']}", json={"cover_letter": "Custom Cover Letter Body"}).json()
    assert edited["cover_letter"] == "Custom Cover Letter Body"
    assert len(client.get(f"/api/jobs/{job_id}/tailored").json()) == 1

    pdf_res = client.get(f"/api/tailored/{doc['id']}/download?format=pdf")
    assert pdf_res.status_code == 200 and pdf_res.content.startswith(b"%PDF")
    txt_res = client.get(f"/api/tailored/{doc['id']}/download?format=txt")
    assert txt_res.status_code == 200 and b"Custom Cover Letter Body" in txt_res.content


# ============================================================
# 4. SCHEDULED JOB SEARCHES
# ============================================================

def test_schedules_crud_and_scheduler_tick(client):
    search = storage.get_config(client.engine, "search")
    storage.set_config(client.engine, "search", {**search, "queries": ["Java Developer"]})

    now = datetime(2026, 12, 10, 8, 30, 0)
    nxt = scheduler.compute_next_run("daily", "09:00", now=now)
    assert nxt == "2026-12-10 09:00:00"
    nxt_week = scheduler.compute_next_run("weekly", "09:00", day_of_week=0, now=now)
    assert nxt_week > "2026-12-10 09:00:00"

    created = client.post("/api/schedules", json={
        "name": "Morning Sweep", "kind": "jobs", "frequency": "daily",
        "time_of_day": "09:00", "params": {"sources": ["naukri"], "total": 10}, "enabled": True,
    }).json()
    assert created["enabled"] is True and created["next_run_at"]

    paused = client.patch(f"/api/schedules/{created['id']}", json={"enabled": False}).json()
    assert paused["enabled"] is False and paused["next_run_at"] is None

    resumed = client.patch(f"/api/schedules/{created['id']}", json={"enabled": True}).json()
    assert resumed["enabled"] is True and resumed["next_run_at"] is not None

    edited = client.patch(f"/api/schedules/{created['id']}", json={
        "name": "Evening Unstop Sweep",
        "frequency": "every_6h",
        "params": {"sources": ["unstop", "naukri"], "total": 25, "days": 3, "queries": ["Backend Engineer"]},
    }).json()
    assert edited["name"] == "Evening Unstop Sweep" and edited["frequency"] == "every_6h"
    assert edited["params"]["sources"] == ["unstop", "naukri"] and edited["params"]["total"] == 25
    assert 'id="cancelSchedEditBtn"' in client.get("/").text and 'data-sedit=' in client.get("/").text

    # Force next_run_at into the past and tick SearchScheduler
    client.engine.execute("UPDATE schedules SET next_run_at = '2026-01-01 00:00:00' WHERE id = ?", (created["id"],))
    sched = scheduler.SearchScheduler(lambda: client.engine, client.manager)
    triggered = sched.tick()
    assert triggered == created["id"]
    _wait_for_thread(client.manager)
    assert client.get("/api/jobs").json()["total"] == 1

    # Manual Run Now
    run_now = client.post(f"/api/schedules/{created['id']}/run")
    assert run_now.status_code == 200 and run_now.json()["started"] is True
    _wait_for_thread(client.manager)

    assert client.delete(f"/api/schedules/{created['id']}").json()["deleted"] is True


# ============================================================
# 5. WEB APPLICATION ASSISTANT
# ============================================================

def test_web_application_assistant_interactive_flow(client, resume_pdf):
    client.post("/api/resumes/upload", files={"file": ("cv.pdf", resume_pdf.read_bytes(), "application/pdf")})
    storage.save_evaluated(client.engine, make_job(job_url="https://apply/1", source="naukri", title="Java Dev"))
    job_id = client.get("/api/jobs").json()["items"][0]["id"]

    res = client.post("/api/apply/start", json={"job_ids": [job_id]})
    assert res.status_code == 200 and res.json()["count"] == 1

    # Wait briefly for fake_apply to emit the question prompt
    deadline = time.time() + 5
    st = {}
    while time.time() < deadline:
        st = client.get("/api/apply/status").json()
        if st.get("apply_prompt"):
            break
        time.sleep(0.05)
    assert st["apply_prompt"]["kind"] == "question"
    assert "notice period" in st["apply_prompt"]["question"].lower()

    rep = client.post("/api/apply/respond", json={"answer": "30 days", "save_rule": True})
    assert rep.status_code == 200 and rep.json()["accepted"] is True
    _wait_for_thread(client.manager)

    job = client.get(f"/api/jobs/{job_id}").json()
    assert job["apply_status"] == "APPLIED" and "30 days" in (job["notes"] or "")
    rules = client.get("/api/config").json()["qa_rules"]
    assert any(r["answer"] == "30 days" for r in rules)


# ============================================================
# 6. ANALYTICS & UI PARITY
# ============================================================

def test_analytics_endpoint_and_ui_elements(client):
    storage.save_evaluated(client.engine, make_job(job_url="https://an/1", source="linkedin", match_score=90))
    storage.save_evaluated(client.engine, make_job(job_url="https://an/2", source="remotive", match_score=75,
                                                   resume_fit="GOOD_MATCH"))
    j1 = client.get("/api/jobs").json()["items"][0]["id"]
    client.patch(f"/api/jobs/{j1}/pipeline", json={"pipeline_stage": "INTERVIEW"})

    an = client.get("/api/analytics?days=30").json()
    assert an["summary"]["total_jobs"] == 2
    assert an["summary"]["applied"] == 1
    assert an["summary"]["interview"] == 1
    assert an["summary"]["response_rate"] == 100.0
    assert {r["source"] for r in an["by_source"]} == {"linkedin", "remotive"}
    assert len(an["daily_activity"]) == 30
    assert len(an["score_buckets"]) == 4

    html = client.get("/").text
    assert "Candidate" not in html
    for marker in ('data-tab="pipeline"', 'data-tab="schedules"', 'data-tab="analytics"',
                   'value="indeed"', 'value="foundit"', 'value="unstop"', 'value="remotive"',
                   'id="applyModal"', 'id="remModal"', 'id="dTailor"', 'id="signInAccounts"'):
        assert marker in html


def test_browser_accounts_follow_search_preferences(client, monkeypatch, tmp_path):
    from core import browser

    pages = browser.sign_in_pages_for_sources(["linkedin", "indeed", "foundit", "google", "unstop", "remotive"])
    assert list(pages) == ["LinkedIn", "Indeed", "Foundit", "Google Jobs", "Unstop"]
    assert pages["Indeed"] == "https://secure.indeed.com/auth"
    assert pages["Foundit"] == "https://www.foundit.in/rio/login"
    assert pages["Google Jobs"] == "https://accounts.google.com/"
    assert pages["Unstop"] == "https://unstop.com/auth/login"

    # Native launch with custom sources uses those exact URLs
    monkeypatch.setattr(browser, "PROFILE_DIR", tmp_path / "bp")
    launched = []

    class DoneProc:
        def wait(self, timeout=None):
            return 0

    import asyncio
    asyncio.run(browser.open_sign_in_browser(
        timeout_s=5,
        find_browser=lambda: "/usr/bin/google-chrome",
        popen=lambda cmd, **kw: launched.append(cmd) or DoneProc(),
        sources=["indeed", "foundit"],
    ))
    assert launched[0][-2:] == ["https://secure.indeed.com/auth", "https://www.foundit.in/rio/login"]

    # API passes explicit sources or falls back to saved search preferences
    seen_sources = []

    async def fake_login(on_status=None, sources=None):
        seen_sources.append(sources)

    client.manager.login_func = fake_login
    search = storage.get_config(client.engine, "search")
    storage.set_config(client.engine, "search", {**search, "sources": ["linkedin", "indeed"]})
    assert client.post("/api/browser/login").json() == {"opened": True}
    _wait_for_thread(client.manager)
    assert client.post("/api/browser/login", json={"sources": ["foundit"]}).json() == {"opened": True}
    _wait_for_thread(client.manager)
    assert seen_sources == [["linkedin", "indeed"], ["foundit"]]


# ============================================================
# 7. V2 UPGRADES: BULK, OUTREACH, PREP, PORTFOLIO, 4D & ALERTS
# ============================================================

def test_bulk_jobs_and_pipeline_export(client):
    storage.save_evaluated(client.engine, make_job(job_url="https://bulk/1", title="Java Engineer"))
    storage.save_evaluated(client.engine, make_job(job_url="https://bulk/2", title="Backend Dev"))
    ids = [j["id"] for j in client.get("/api/jobs").json()["items"]]

    res = client.post("/api/jobs/bulk", json={"job_ids": ids, "pipeline_stage": "INTERVIEW"})
    assert res.status_code == 200 and res.json()["updated"] == 2
    assert client.get("/api/jobs").json()["items"][0]["apply_status"] == "APPLIED"

    exp = client.get("/api/pipeline/export")
    assert exp.status_code == 200 and exp.content.startswith(b"PK")
    assert exp.headers["X-Row-Count"] == "2"


def test_tailor_resume_pdf_and_interview_prep(client, resume_pdf):
    client.post("/api/resumes/upload", files={"file": ("cv.pdf", resume_pdf.read_bytes(), "application/pdf")})
    client.put("/api/config/candidate", json={"value": {"full_name": "Alex Rao", "email": "alex@example.com"}})
    storage.save_evaluated(client.engine, make_job(
        job_url="https://prep/1", title="Java Backend Engineer", company="FinCore",
        description="Needs Java, Spring Boot, Microservices, Docker, Kafka experience.",
    ))
    job_id = client.get("/api/jobs").json()["items"][0]["id"]
    doc = client.post(f"/api/jobs/{job_id}/tailor", json={"tone": "professional"}).json()

    rpdf = client.get(f"/api/tailored/{doc['id']}/download?format=resume_pdf")
    assert rpdf.status_code == 200 and rpdf.content.startswith(b"%PDF")

    prep = client.post(f"/api/jobs/{job_id}/interview-prep", json={"use_ai": False})
    assert prep.status_code == 200
    body = prep.json()
    assert "FinCore" in body["elevator_pitch"]
    assert len(body["technical_questions"]) >= 3
    assert len(body["behavioral_questions"]) >= 3
    assert len(body["checklist"]) >= 3


def test_hiring_post_outreach_and_fuzzy_dedup(client):
    storage.save_post(client.engine, {
        "post_url": "https://linkedin.com/posts/hr-1",
        "author_name": "Riya Sharma",
        "author_headline": "Tech Recruiter at CloudNine",
        "detected_role": "Backend Java Developer",
        "all_emails": "riya@cloudnine.io",
        "primary_email": "riya@cloudnine.io",
        "matched_skills": "Java, Spring Boot",
        "match_score": 88,
        "resume_fit": "STRONG_MATCH",
        "post_text": "Hiring Java developer! Email riya@cloudnine.io",
        "scraped_date": date.today().isoformat(),
    })
    post_id = client.get("/api/posts").json()["items"][0]["id"]
    out = client.post(f"/api/posts/{post_id}/outreach", json={"tone": "professional"})
    assert out.status_code == 200
    data = out.json()
    assert "Backend Java Developer" in data["subject"]
    assert "riya@cloudnine.io" in (data["mailto_url"] or "")
    assert "Riya" in data["dm_message"]

    # Cross-source fuzzy deduplication
    storage.save_evaluated(client.engine, make_job(
        job_url="https://linkedin.com/jobs/1", source="linkedin",
        title="Backend Developer", company="Acme Pvt Ltd",
    ))
    seen = storage.SeenCache.load(client.engine)
    assert seen.has_title_company("Backend Developer - Remote", "Acme India")
    assert seen.has_title_company("Backend Developer (2-4 yrs)", "Acme Solutions")
    assert not seen.has_title_company("Frontend React Lead", "OtherCorp")


def test_apply_queue_min_score_and_unstop_handler(client, resume_pdf):
    assert "unstop" in assistant.HANDLERS
    client.post("/api/resumes/upload", files={"file": ("cv.pdf", resume_pdf.read_bytes(), "application/pdf")})
    storage.save_evaluated(client.engine, make_job(job_url="https://unstop.com/j1", source="unstop", title="Low Match", match_score=50))
    storage.save_evaluated(client.engine, make_job(job_url="https://unstop.com/j2", source="unstop", title="High Match", match_score=82))

    q = storage.apply_queue(client.engine, sources=["unstop"], min_score=70)
    assert len(q) == 1 and q[0]["title"] == "High Match"

    res_none = client.post("/api/apply/start", json={"sources": ["unstop"], "min_score": 95})
    assert res_none.status_code == 400

    res_ok = client.post("/api/apply/start", json={"sources": ["unstop"], "min_score": 70, "limit": 5})
    assert res_ok.status_code == 200 and res_ok.json()["count"] == 1
    _wait_for_thread(client.manager)


def test_portfolio_notifications_browser_status_and_4d_ui(client, resume_pdf, tmp_path, monkeypatch):
    client.post("/api/resumes/upload", files={"file": ("cv.pdf", resume_pdf.read_bytes(), "application/pdf")})
    client.put("/api/config/candidate", json={"value": {"full_name": "Meera Nair", "current_title": "Java Engineer", "email": "meera@dev.io"}})

    port = client.get("/api/portfolio")
    assert port.status_code == 200
    pdata = port.json()
    assert pdata["name"] == "Meera Nair" and "core" in pdata["skills"]

    html_port = client.get("/api/portfolio/export")
    assert html_port.status_code == 200 and "Meera Nair" in html_port.text and '<canvas id="bg"></canvas>' in html_port.text

    # Edit & reset portfolio persistence
    edited = client.put("/api/portfolio", json={
        "name": "Meera N. Custom",
        "headline": "Principal Backend Architect",
        "projects": ["Distributed Job Crawler", "Realtime 4D Telemetry"],
        "skills": {"core": ["Java", "Kafka"], "secondary": ["Docker"], "tools": ["Git"]},
    })
    assert edited.status_code == 200
    edata = edited.json()
    assert edata["edited"] is True and edata["name"] == "Meera N. Custom"
    assert "Distributed Job Crawler" in edata["projects"]
    assert "Meera N. Custom" in client.get("/api/portfolio/export").text

    reset = client.delete("/api/portfolio")
    assert reset.status_code == 200 and reset.json()["edited"] is False and reset.json()["name"] == "Meera Nair"

    monkeypatch.setattr(browser, "PROFILE_DIR", tmp_path / "no_cookies")
    bstat = client.get("/api/browser/status")
    assert bstat.status_code == 200 and "unstop" in bstat.json()["sessions"]

    # Notification config & mocked external transport
    client.put("/api/config/notifications", json={"value": {
        "desktop_strong_match": True, "desktop_reminders": True,
        "min_alert_score": 80, "webhook_url": "https://hooks.test/abc",
    }})
    posted = []

    def fake_handler(request):
        posted.append((str(request.url), json.loads(request.content.decode())))
        return httpx.Response(200, json={"ok": True})

    sent = notifications.send_alert(client.engine, "Strong Match", "Java Engineer (88%)",
                                    transport=httpx.MockTransport(fake_handler))
    assert sent == {"webhook": True}
    assert posted[0][0] == "https://hooks.test/abc"

    html = client.get("/").text
    assert "Candidate" not in html
    for marker in ('data-tab="portfolio"', 'id="skillGalaxy3d"', 'id="timeScrub4d"',
                   'id="bulkBar"', 'id="applyLaunchBox"', 'id="notifWebhook"', 'id="pipeExportBtn"',
                   'id="animModal"', 'id="animLightGrid"', 'id="animDarkGrid"', 'data-anim-open',
                   'id="portEditBtn"', 'id="portfolioEditor"', 'id="galaxyHud"', 'id="galaxyResetBtn"',
                   'id="telegramCard"', 'id="notifTgOnRun"', 'id="notifDetectTgBtn"'):
        assert marker in html


def test_telegram_run_summary_and_chat_detection(client):
    # Empty token fails fast
    bad = client.post("/api/notifications/telegram/detect", json={"bot_token": ""})
    assert bad.status_code == 400

    # Mock getUpdates + sendMessage transport
    calls = []

    def tg_handler(request):
        url = str(request.url)
        if "getUpdates" in url:
            return httpx.Response(200, json={
                "ok": True,
                "result": [{"message": {"chat": {"id": 99887766, "first_name": "Kiran", "username": "kiran_dev"}}}],
            })
        payload = json.loads(request.content.decode())
        calls.append((url, payload))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    detected = notifications.detect_telegram_chat_id("123:TESTTOKEN", transport=httpx.MockTransport(tg_handler))
    assert detected["chat_id"] == "99887766" and detected["name"] == "Kiran"

    storage.set_config(client.engine, "notifications", {
        "desktop_strong_match": True,
        "desktop_reminders": True,
        "telegram_on_run_end": True,
        "min_alert_score": 80,
        "webhook_url": "",
        "telegram_bot_token": "123:TESTTOKEN",
        "telegram_chat_id": "99887766",
    })
    run_id = storage.create_run(client.engine, ["linkedin", "unstop"], {"queries": ["Java Developer"]}, 10)
    storage.save_evaluated(client.engine, make_job(
        run_id=run_id, source="unstop", job_url="https://unstop.com/jobs/1",
        title="Java Spring Boot Developer", company="FinCore", match_score=91,
    ))
    sent = notifications.notify_run_finished(
        client.engine, "jobs",
        {"run_id": run_id, "status": "COMPLETED", "saved": 1, "filtered": 2, "target": 10, "by_source": {"unstop": 1}},
        params={"queries": ["Java Developer"], "location": "Bengaluru"},
        transport=httpx.MockTransport(tg_handler),
    )
    assert sent == {"telegram": True}
    assert len(calls) == 1
    msg_text = calls[0][1]["text"]
    assert "1/10 new jobs" in msg_text
    assert "Java Spring Boot Developer @ FinCore" in msg_text
    assert "91%" in msg_text and "https://unstop.com/jobs/1" in msg_text


def test_quick_role_salary_location_search_and_filtering(client):
    from core import matcher
    from scrapers import ScrapeContext, SearchOptions

    # Salary extraction formats
    disp, lo, hi = matcher.extract_salary_info("Compensation: ₹6 - 10 LPA for Bengaluru role")
    assert disp == "6-10 LPA" and lo == 6.0 and hi == 10.0
    disp2, _, hi2 = matcher.extract_salary_info("Pay ₹45,000 per month + benefits")
    assert hi2 == 5.4 and "45,000" in disp2
    disp3, lo3, hi3 = matcher.extract_salary_info("Remote USD $100k - $120k")
    assert disp3 == "$100k-$120k" and lo3 == 85.0 and hi3 == 102.0

    # Basic search mode works WITHOUT an uploaded resume
    empty_rules = matcher.MatchRules.from_config([], {})
    opts = SearchOptions(days=3, exp=2, location="Bengaluru", min_salary=6.0,
                         search_mode="basic", queries=("Python Developer",))
    ctx = ScrapeContext(engine=client.engine, opts=opts, rules=empty_rules)

    good_job = matcher.evaluate_job({
        "source": "naukri", "title": "Python Developer", "company": "DataNest",
        "location": "Bengaluru", "job_url": "https://naukri.com/job/901",
        "search_query": "Python Developer",
        "description": "1-2 years experience building APIs. Salary 8 - 12 LPA.",
    }, max_years=opts.exp, rules=empty_rules)
    assert ctx.save(good_job) is True
    assert good_job["resume_fit"] == "STRONG_MATCH"
    assert good_job["salary_text"] == "8-12 LPA"

    low_pay_job = matcher.evaluate_job({
        "source": "unstop", "title": "Python Developer", "company": "LowPay Co",
        "location": "Bengaluru", "job_url": "https://unstop.com/job/902",
        "search_query": "Python Developer",
        "description": "0-2 years experience. Compensation 3 - 4 LPA.",
    }, max_years=opts.exp, rules=empty_rules)
    assert ctx.save(low_pay_job) is False
    assert low_pay_job["resume_fit"] == "LOW_MATCH"

    # Unstated salary remains eligible in basic search
    nodisclose_job = matcher.evaluate_job({
        "source": "linkedin", "title": "Python Developer", "company": "CloudPeak",
        "location": "Bengaluru", "job_url": "https://linkedin.com/jobs/view/903",
        "search_query": "Python Developer",
        "description": "1-2 years experience in Python backend services.",
    }, max_years=opts.exp, rules=empty_rules)
    assert ctx.save(nodisclose_job) is True

    # GET /api/jobs?min_salary=... filters strictly by stated LPA
    res_all = client.get("/api/jobs").json()
    assert res_all["total"] == 2
    res_sal = client.get("/api/jobs", params={"min_salary": 7}).json()
    assert res_sal["total"] == 1 and res_sal["items"][0]["company"] == "DataNest"

    # Search config validation + POST /api/scrape with multi-platform basic mode
    cfg = client.get("/api/config").json()["search"]
    assert client.put("/api/config/search", json={"value": {**cfg, "min_salary": -1}}).status_code == 400
    assert client.put("/api/config/search", json={"value": {**cfg, "search_mode": "invalid"}}).status_code == 400
    assert client.put("/api/config/search", json={"value": {**cfg, "min_salary": 6, "search_mode": "basic"}}).status_code == 200

    # Even with saved resume queries in DB, basic mode MUST fail 400 unless all 4 custom details are given
    storage.set_config(client.engine, "search", {**cfg, "queries": ["Saved Title"], "min_salary": 0, "search_mode": "resume"})
    bad_basic = client.post("/api/scrape", json={
        "sources": ["linkedin", "naukri"],
        "search_mode": "basic",
        "queries": ["Python Developer"],
        "exp": 2,
        "location": "Pune",
    })
    assert bad_basic.status_code == 400
    bad_basic_empty = client.post("/api/scrape", json={"sources": ["linkedin"], "search_mode": "basic"})
    assert bad_basic_empty.status_code == 400

    res_run = client.post("/api/scrape", json={
        "sources": ["linkedin", "naukri", "google", "unstop"],
        "queries": ["Python Developer"],
        "exp": 2,
        "location": "Pune",
        "min_salary": 8,
        "search_mode": "basic",
    })
    assert res_run.status_code == 200
    p = res_run.json()["params"]
    assert p["min_salary"] == 8.0 and p["search_mode"] == "basic"
    assert set(p["sources"]) == {"linkedin", "naukri", "google", "unstop"}
    _wait_for_thread(client.manager)

    html = client.get("/").text
    assert "Candidate" not in html
    for marker in ('id="searchModeSeg"', 'id="resumeModePanel"', 'id="basicModePanel"',
                   'id="bRole"', 'id="bExp"', 'id="bLoc"', 'id="sSalary"',
                   'id="basicReqStatus"', 'id="selectAllSourcesBtn"', 'id="fMinSalary"', 'id="cSalary"'):
        assert marker in html


def test_portfolio_section_grouping_and_structured_export():
    from core import portfolio

    raw_resume = """
    Aarav Sharma
    Backend & ML Engineer
    Experience
    • Software Engineer | Acme Labs (2023 - Present): Built FastAPI microservices
      and distributed Kafka consumers handling 50k events/sec.
    • Intern | NovaTech: Automated ETL pipelines in Python.
    Projects
    Vision Filter App
    • Developed a real-time webcam app using OpenCV and MediaPipe.
    • Implemented double-hand gestures for video capture.
    Virtual Mouse
    • Built cursor control via hand-landmark tracking.
    Student Manager
    • Created a console app with OOP, validation, and incor- porating file storage.
    Education
    • B.Tech in Computer Science — NIT Warangal (2022)
    """
    secs = portfolio.extract_resume_sections(raw_resume)
    assert len(secs["experience"]) == 2
    assert "Software Engineer | Acme Labs (2023 - Present):" in secs["experience"][0]
    assert "50k events/sec" in secs["experience"][0]
    assert len(secs["projects"]) == 3
    assert secs["projects"][0].startswith("Vision Filter App: • Developed a real-time webcam app")
    assert "MediaPipe" in secs["projects"][0] and "double-hand gestures" in secs["projects"][0]
    assert "incorporating file storage" in secs["projects"][2]
    assert len(secs["education"]) == 1 and "B.Tech in Computer Science" in secs["education"][0]

    exported = portfolio.export_portfolio_html({
        "name": "Aarav Sharma",
        "headline": "Backend Engineer",
        "projects": secs["projects"] + [portfolio._THIS_PROJECT_ENTRY],
        "experience": secs["experience"],
        "skills": {"core": ["Python", "FastAPI"], "secondary": [], "tools": []},
        "contact": {},
    })
    assert "pgrid" in exported and "pnum" in exported and "ptitle" in exported
    assert "Vision Filter App" in exported and "Job Seeker" in exported




