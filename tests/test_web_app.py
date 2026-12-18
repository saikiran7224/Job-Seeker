"""FastAPI endpoints via TestClient on a temporary SQLite DB. The scraper is faked: no browser opens."""
import io
import json

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from conftest import JAVA_SKILLS, make_job, make_pdf
from core import storage
from web.app import ScrapeManager, _wait_for_thread, create_app, highlight_segments


async def fake_run(engine, params, on_status=None, stop_event=None):
    """Stands in for scrapers.runner.run_scrape: emits the same events and saves one job."""
    run_id = storage.create_run(engine, params["sources"], params, params["total"])
    on_status("run_started", "Run started", run_id=run_id)
    on_status("source_started", "naukri: looking", source="naukri", saved=0, filtered=0)
    on_status("action_required", "[naukri] solve the CAPTCHA")
    on_status("action_cleared", "cleared")
    storage.save_evaluated(engine, make_job(job_url="https://fake/1", source="naukri", run_id=run_id))
    on_status("job_saved", "saved Java Developer", saved=1, filtered=0)
    status = "STOPPED" if stop_event.is_set() else "COMPLETED"
    storage.finish_run(engine, run_id, status, 1, 0)
    on_status("run_finished", "done", status=status, saved=1, filtered=0)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "PROFILE_FILE", tmp_path / "no_profile.json")   # ignore any local profile.json
    db_url = f"sqlite:///{(tmp_path / 'web.db').as_posix()}"
    manager = ScrapeManager(run_func=fake_run)
    app = create_app(db_url=db_url, manager=manager, upload_dir=tmp_path / "uploads", require_auth=False)
    with TestClient(app) as test_client:
        test_client.manager = manager
        test_client.engine = storage.connect(db_url)
        yield test_client


def test_index_serves_ui(client):
    res = client.get("/")
    assert res.status_code == 200 and "Job Seeker" in res.text
    for text in ("Setup &amp; Resume", "History", "Find Jobs", "More options", "Export Excel", "Advanced Settings"):
        assert text in res.text
    assert "Candidate" not in res.text                                  # Step 2 form is not in the UI


def test_fresh_install_shows_welcome_state(client):
    meta = client.get("/api/meta").json()
    assert meta["has_resume"] is False and meta["kpis"]["total"] == 0
    config = client.get("/api/config").json()
    assert config["active_resume"] is None and config["search"]["queries"] == [] and config["skills"] == []
    assert meta["has_queries"] is False
    assert client.get("/api/jobs").json()["total"] == 0 and client.get("/api/runs").json() == []
    res = client.post("/api/scrape", json={})                         # nothing to search for yet
    assert res.status_code == 400 and "upload your resume" in res.json()["detail"]
    search = config["search"]                                         # preferences can be saved without titles
    assert client.put("/api/config/search", json={"value": {**search, "location": "Pune"}}).status_code == 200


def with_queries(client, queries=("Java Developer",)):
    """A configured profile: what an uploaded resume (or the user) sets."""
    search = storage.get_config(client.engine, "search")
    storage.set_config(client.engine, "search", {**search, "queries": list(queries)})


def test_jobs_list_detail_and_update(client):
    storage.set_config(client.engine, "skills", JAVA_SKILLS)
    for i in range(55):
        storage.save_evaluated(client.engine, make_job(job_url=f"https://x/{i}", match_score=i))
    res = client.get("/api/jobs").json()
    assert res["total"] == 55 and res["pages"] == 3 and len(res["items"]) == 20      # 20 per page by default
    assert len(client.get("/api/jobs?page=3").json()["items"]) == 15
    big = client.get("/api/jobs?page_size=50&page=2").json()
    assert big["pages"] == 2 and big["page_size"] == 50 and len(big["items"]) == 5
    clamped = client.get("/api/jobs?page=9").json()                                  # never "page 9 of 3"
    assert clamped["page"] == 3 and len(clamped["items"]) == 15
    assert client.get("/api/jobs?q=nomatch").json()["total"] == 0
    assert client.get("/api/jobs?date=bad-date").status_code == 400

    job_id = res["items"][0]["id"]
    detail = client.get(f"/api/jobs/{job_id}").json()
    assert detail["description"] == "Java Spring Boot"
    assert ["Java", "Java"] in detail["segments"]                       # highlighted skill
    assert client.get("/api/jobs/99999").status_code == 404

    updated = client.patch(f"/api/jobs/{job_id}", json={"apply_status": "APPLIED"}).json()
    assert updated["apply_status"] == "APPLIED" and updated["applied_at"]
    assert client.patch(f"/api/jobs/{job_id}", json={"apply_status": "BOGUS"}).status_code == 400
    meta = client.get("/api/meta").json()
    assert meta["kpis"]["applied"] == 1 and meta["db"]["backend"] == "SQLite" and meta["db"]["healthy"]


def test_config_read_and_validated_write(client):
    config = client.get("/api/config").json()
    assert {"search", "filters", "candidate", "skills", "db", "gemini_available", "active_resume"} <= set(config)

    search = dict(config["search"], total_jobs=25, sources=["naukri"])
    assert client.put("/api/config/search", json={"value": search}).status_code == 200
    assert client.get("/api/config").json()["search"]["total_jobs"] == 25

    assert client.put("/api/config/search", json={"value": dict(search, sources=[])}).status_code == 400
    assert client.put("/api/config/skills", json={"value": [{"name": "X", "weight": 7}]}).status_code == 400
    assert client.put("/api/config/skills", json={"value": [{"name": "X", "pattern": "(", "weight": 1}]}) \
        .status_code == 400
    assert client.put("/api/config/nope", json={"value": {}}).status_code == 404

    filters = dict(config["filters"], skip_title_keywords=config["filters"]["skip_title_keywords"] + ["consultant"])
    assert client.put("/api/config/filters", json={"value": filters}).status_code == 200
    assert "consultant" in storage.get_config(client.engine, "filters")["skip_title_keywords"]


def test_resume_upload_activate_download(client, tmp_path, resume_pdf, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    pdf = resume_pdf.read_bytes()
    res = client.post("/api/resumes/upload", files={"file": ("cv.pdf", pdf, "application/pdf")},
                      data={"use_ai": "true"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["resume"]["is_active"] and body["resume"]["skills"][0]["name"] == "Java"
    assert body["suggested_queries"] and "GEMINI_API_KEY" in body["ai_note"]      # AI optional, not configured
    stored = list((tmp_path / "uploads").glob("*_cv.pdf"))
    assert len(stored) == 1 and stored[0].read_bytes() == pdf                      # file on disk, not a BLOB

    # auto-configure (default on): skills, suggested titles and experience drive the search
    config = client.get("/api/config").json()
    assert body["queries_applied"] is True and config["search"]["queries"] == body["suggested_queries"]
    assert body["configured"]["max_experience_years"] == 2 == config["search"]["max_experience_years"]
    assert config["skills"][0]["name"] == "Java" and client.get("/api/meta").json()["has_resume"] is True

    # auto_configure=false: skills still follow the resume, but the user's own titles stay
    storage.set_config(client.engine, "search", {**config["search"], "queries": ["My Own Title"]})
    second = client.post("/api/resumes/upload", files={"file": ("cv2.pdf", pdf, "application/pdf")},
                         data={"auto_configure": "false"}).json()
    assert second["queries_applied"] is False and second["configured"] == {}
    assert client.get("/api/config").json()["search"]["queries"] == ["My Own Title"]

    resumes = client.get("/api/resumes").json()
    assert len(resumes) == 2 and [r["is_active"] for r in resumes].count(True) == 1
    download = client.get(f"/api/resumes/{body['resume']['id']}/download")
    assert download.status_code == 200 and download.content == pdf

    old_id = next(r["id"] for r in resumes if not r["is_active"])
    switched = client.post(f"/api/resumes/{old_id}/activate").json()
    assert switched["resume"]["is_active"] and switched["configured"]["queries"]
    assert client.get("/api/config").json()["search"]["queries"] == switched["configured"]["queries"]
    kept = client.post(f"/api/resumes/{old_id}/activate?auto_configure=false").json()
    assert kept["configured"] == {}
    assert client.post("/api/resumes/999/activate").status_code == 404

    bad = client.post("/api/resumes/upload", files={"file": ("x.pdf", b"not a pdf", "application/pdf")})
    assert bad.status_code == 400


def test_export_respects_filters(client):
    storage.save_evaluated(client.engine, make_job(job_url="https://a/1", source="naukri"))
    storage.save_evaluated(client.engine, make_job(job_url="https://a/2", source="linkedin"))
    res = client.get("/api/export?source=naukri")
    assert res.status_code == 200 and res.headers["x-row-count"] == "1"
    assert "attachment" in res.headers["content-disposition"] and ".xlsx" in res.headers["content-disposition"]
    ws = load_workbook(io.BytesIO(res.content))["Jobs"]
    assert ws.max_row == 2 and ws.cell(2, 8).value == "naukri"
    assert client.get("/api/export").headers["x-row-count"] == "2"


def test_scrape_start_events_status_and_runs(client):
    with_queries(client)
    res =client.post("/api/scrape", json={"sources": ["naukri"], "total": 5, "days": 3})
    assert res.status_code == 200 and res.json()["params"]["total"] == 5
    _wait_for_thread(client.manager)
    status = client.get("/api/scrape/status").json()
    assert status["running"] is False and status["status"] == "COMPLETED" and status["action_required"] is None

    stream = client.get("/api/scrape/events?once=1")
    assert stream.status_code == 200 and stream.headers["content-type"].startswith("text/event-stream")
    events = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")]
    assert [e["type"] for e in events][-6:] == ["run_started", "source_started", "action_required",
                                               "action_cleared", "job_saved", "run_finished"]
    later = client.get(f"/api/scrape/events?once=1&after={events[-2]['seq']}").text
    assert later.count("data: ") == 1 and "run_finished" in later

    runs = client.get("/api/runs").json()
    assert runs[0]["status"] == "COMPLETED" and runs[0]["sources"] == ["naukri"] and runs[0]["total_saved"] == 1
    assert client.get("/api/jobs?source=naukri").json()["total"] == 1


def test_scrape_rejects_bad_params_and_second_run(client):
    with_queries(client)
    assert client.post("/api/scrape", json={"total": 0}).status_code == 400
    assert client.post("/api/scrape", json={"sources": ["myspace"]}).status_code == 400
    client.manager.state["running"] = True                    # simulate a run in progress
    assert client.post("/api/scrape", json={}).status_code == 409
    assert client.post("/api/scrape/stop").json() == {"stopping": True}
    client.manager.state["running"] = False
    assert client.post("/api/scrape/stop").json() == {"stopping": False}


def test_browser_sign_in_helper(client):
    calls = []

    async def fake_login(on_status=None):
        calls.append("opened")
        on_status("browser_opened", "Sign-in browser open")
        on_status("browser_closed", "Sign-in browser closed")

    client.manager.login_func = fake_login
    assert client.post("/api/browser/login").json() == {"opened": True}
    _wait_for_thread(client.manager)
    assert calls == ["opened"] and client.get("/api/scrape/status").json()["browser_open"] is False
    events = client.get("/api/scrape/events?once=1").text
    assert "browser_opened" in events and "browser_closed" in events


def test_sign_in_and_scrape_never_share_the_browser_profile(client):
    with_queries(client)
    client.manager.state["running"] = True                      # a scrape is running
    res = client.post("/api/browser/login")
    assert res.status_code == 409 and "scrape is running" in res.json()["detail"]
    client.manager.state["running"] = False

    client.manager.browser_open = True                          # sign-in window is open
    assert client.post("/api/browser/login").status_code == 409
    res = client.post("/api/scrape", json={"sources": ["naukri"], "total": 5})
    assert res.status_code == 409 and "sign-in browser" in res.json()["detail"]
    client.manager.browser_open = False


def test_sign_in_failure_is_reported_and_unlocks(client):
    async def broken_login(on_status=None):
        raise RuntimeError("Executable doesn't exist")

    client.manager.login_func = broken_login
    assert client.post("/api/browser/login").status_code == 200
    _wait_for_thread(client.manager)
    assert client.get("/api/scrape/status").json()["browser_open"] is False
    assert "Could not open the sign-in browser" in client.get("/api/scrape/events?once=1").text


def test_sign_in_button_is_on_setup_tab_only(client):
    html = client.get("/").text
    setup = html.split('id="tab-setup"')[1].split('id="tab-history"')[0]
    jobs = html.split('id="tab-jobs"')[1].split('id="tab-setup"')[0]
    assert "Open Browser to Sign In (LinkedIn / Naukri)" in setup and "signInBtn" not in jobs


def test_action_required_state_is_tracked():
    manager = ScrapeManager(run_func=fake_run)
    manager.push("action_required", "solve it")
    assert manager.status()["action_required"] == "solve it"
    manager.push("action_cleared", "ok")
    assert manager.status()["action_required"] is None


def test_highlight_segments():
    from core.matcher import MatchRules
    segments = highlight_segments("We use Java and Spring Boot daily.", MatchRules(skills=JAVA_SKILLS))
    assert "".join(t for t, _ in segments) == "We use Java and Spring Boot daily."
    assert ["Java", "Java"] in segments and ["Spring Boot", "Spring Boot"] in segments


SAP_RESUME = [
    "Priya Example", "SAP FICO Consultant | S/4HANA Finance", "priya@example.com",
    "Summary", "6+ years of SAP experience in FI/CO implementations and support.",
    "Technical Skills", "SAP FICO, S/4HANA, Asset Accounting, Bank Reconciliation, GST Configuration",
    "Experience", "Senior SAP FICO Consultant, Example Ltd   Jan 2021 - Present",
    "SAP FI Consultant at Sample Corp   Jun 2018 - Dec 2020", "Education", "B.Com, Example University",
]


def test_sap_resume_upload_configures_search_and_filters(client, tmp_path):
    pdf = tmp_path / "sap.pdf"
    make_pdf(pdf, SAP_RESUME)
    body = client.post("/api/resumes/upload", files={"file": ("sap.pdf", pdf.read_bytes(), "application/pdf")}).json()
    assert body["resume"]["skills"][0]["name"] == "SAP FICO"
    config = client.get("/api/config").json()
    assert config["search"]["queries"][0] == "SAP FICO Consultant"
    assert config["search"]["max_experience_years"] == 6
    assert "senior" not in config["filters"]["skip_title_keywords"]                # 6 yrs: senior roles fit
    rules = storage.load_rules(client.engine)
    from core.matcher import title_skip_reason
    assert title_skip_reason("Senior SAP FICO Consultant", rules=rules) is None    # SAP never off-stack
    assert title_skip_reason("SAP Functional Consultant - FI", rules=rules) is None
    assert title_skip_reason("Dot NET Core Developer", rules=rules)                 # other stacks still skipped


def test_strict_experience_setting_hides_unstated_experience(client):
    storage.save_evaluated(client.engine, make_job(job_url="https://s/1", experience_decision="REVIEW_UNKNOWN"))
    storage.save_evaluated(client.engine, make_job(job_url="https://s/2"))
    assert client.get("/api/jobs").json()["total"] == 2
    search = client.get("/api/config").json()["search"]
    assert client.put("/api/config/search", json={"value": {**search, "strict_experience": True}}).status_code == 200
    assert client.get("/api/jobs").json()["total"] == 1
    assert client.get("/api/export").headers["x-row-count"] == "1"
    bad = client.put("/api/config/search", json={"value": {**search, "strict_experience": "yes"}})
    assert bad.status_code == 400
