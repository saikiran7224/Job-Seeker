"""/api/posts* endpoints via TestClient on a temporary SQLite DB. Scrapers are faked: no browser opens."""
import io
import json
import threading

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from core import storage
from test_posts import make_post
from test_web_app import fake_run
from web.app import ScrapeManager, _wait_for_thread, create_app


async def fake_posts_run(engine, params, on_status=None, stop_event=None):
    """Stands in for scrapers.runner.run_posts_scrape: one run row (type posts) + one saved post."""
    run_id = storage.create_run(engine, ["linkedin_posts"], params, params["total"], run_type="posts")
    on_status("run_started", "Hiring posts run started", run_id=run_id)
    on_status("action_required", "LinkedIn Posts: sign in to LinkedIn")
    on_status("action_cleared", "signed in")
    storage.save_post(engine, make_post(7, run_id=run_id))
    on_status("job_saved", "[LinkedIn Posts] Saved: Java Developer", saved=1, filtered=0)
    storage.finish_run(engine, run_id, "COMPLETED", 1, 0)
    on_status("run_finished", "done", status="COMPLETED", saved=1, filtered=0, run_type="posts")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "PROFILE_FILE", tmp_path / "no_profile.json")
    db_url = f"sqlite:///{(tmp_path / 'web.db').as_posix()}"
    manager = ScrapeManager(run_func=fake_run, posts_func=fake_posts_run)
    app = create_app(db_url=db_url, manager=manager, upload_dir=tmp_path / "uploads", require_auth=False)
    with TestClient(app) as test_client:
        test_client.manager = manager
        test_client.engine = storage.connect(db_url)
        yield test_client


def set_queries(client, queries=("Java Developer",)):
    search = storage.get_config(client.engine, "search")
    storage.set_config(client.engine, "search", {**search, "queries": list(queries)})


@pytest.fixture
def stored(client):
    storage.save_post(client.engine, make_post(1))
    storage.save_post(client.engine, make_post(2, primary_email="", all_emails="", has_email=False,
                                               primary_phone="+919876543210", all_phones="+919876543210",
                                               has_phone=True, match_score=90))
    storage.save_post(client.engine, make_post(3, status="FILTERED"))
    return client


def test_ui_has_hiring_posts_tab(client):
    html = client.get("/").text
    for text in ("Hiring Posts", "Find Hiring Posts", "Export JSON", "To Contact (NEW)", "Has Email or Phone",
                 "With Phone", "Contacted"):
        assert text in html
    assert html.index('data-tab="jobs"') < html.index('data-tab="posts"') < html.index('data-tab="setup"')


def test_list_filter_detail_and_update(stored):
    data = stored.get("/api/posts").json()
    assert data["total"] == 2 and [p["author_name"] for p in data["items"]] == ["Recruiter 2", "Recruiter 1"]
    assert data["items"][0]["has_phone"] is True and "snippet" in data["items"][0]
    assert stored.get("/api/posts", params={"contact": "has_email"}).json()["total"] == 1
    assert stored.get("/api/posts", params={"q": "98765"}).json()["items"][0]["author_name"] == "Recruiter 2"
    assert stored.get("/api/posts", params={"view": "all"}).json()["total"] == 3
    assert stored.get("/api/posts", params={"contact": "fax"}).status_code == 400

    post_id = data["items"][1]["id"]
    detail = stored.get(f"/api/posts/{post_id}").json()
    assert detail["post_text"].startswith("We are hiring") and detail["primary_email"] == "hr1@example-tech.in"
    updated = stored.patch(f"/api/posts/{post_id}", json={"status": "CONTACTED", "notes": "emailed"}).json()
    assert updated["status"] == "CONTACTED" and updated["notes"] == "emailed"
    assert stored.patch(f"/api/posts/{post_id}", json={"status": "APPLIED"}).status_code == 400
    assert stored.get("/api/posts/9999").status_code == 404
    assert stored.patch("/api/posts/9999", json={"status": "SKIPPED"}).status_code == 404

    meta = stored.get("/api/posts/meta").json()
    assert meta["kpis"] == {"today_posts": 2, "with_email": 1, "with_phone": 1, "contacted": 1, "total": 2}
    assert meta["default_total"] == 30 and isinstance(meta["ocr"], bool)


def test_export_excel_and_json(stored):
    res = stored.get("/api/posts/export", params={"format": "xlsx", "contact": "has_any"})
    assert res.status_code == 200 and res.headers["x-row-count"] == "2"
    assert "hiring_posts_" in res.headers["content-disposition"]
    ws = load_workbook(io.BytesIO(res.content))["Hiring_Posts"]
    assert ws.max_column == 18 and ws["F1"].value == "Primary Email" and ws["H2"].value == "+919876543210"

    res = stored.get("/api/posts/export", params={"format": "json"})
    records = json.loads(res.content)
    assert res.headers["content-type"].startswith("application/json") and len(records) == 2
    assert records[0]["all_phones"] == ["+919876543210"] and records[1]["primary_email"] == "hr1@example-tech.in"
    assert stored.get("/api/posts/export", params={"format": "csv"}).status_code == 400


def test_posts_scrape_needs_queries_then_runs(client):
    res = client.post("/api/posts/scrape", json={})
    assert res.status_code == 400 and "upload your resume" in res.json()["detail"]
    assert client.post("/api/posts/scrape", json={"queries": ["QA Engineer"], "total": 0}).status_code == 400

    set_queries(client)
    res = client.post("/api/posts/scrape", json={"total": 5, "days": 7})
    assert res.status_code == 200
    assert res.json()["params"] == {"queries": ["Java Developer"], "total": 5, "days": 7, "exp": 2,
                                    "allow_intern": False, "strict_experience": False}
    _wait_for_thread(client.manager)
    status = client.get("/api/scrape/status").json()
    assert status["kind"] == "posts" and status["status"] == "COMPLETED" and status["action_required"] is None
    stream = client.get("/api/scrape/events", params={"once": 1}).text
    events = [json.loads(line[6:])["type"] for line in stream.splitlines() if line.startswith("data: ")]
    assert "action_required" in events and events[-1] == "run_finished"
    assert client.get("/api/posts").json()["total"] == 1
    runs = client.get("/api/runs").json()
    assert runs[0]["run_type"] == "posts" and runs[0]["sources"] == ["linkedin_posts"]


def test_jobs_posts_and_sign_in_share_one_browser_lock(client):
    set_queries(client)
    release = threading.Event()

    async def blocking_run(engine, params, on_status=None, stop_event=None):
        release.wait(5)

    client.manager.run_func = blocking_run
    client.manager.posts_func = blocking_run
    assert client.post("/api/scrape", json={"total": 1}).status_code == 200          # a job search is running
    res = client.post("/api/posts/scrape", json={"total": 1})
    assert res.status_code == 409 and "job search is already running" in res.json()["detail"]
    assert client.post("/api/browser/login").status_code == 409
    release.set()
    _wait_for_thread(client.manager)

    release.clear()
    assert client.post("/api/posts/scrape", json={"total": 1}).status_code == 200    # now posts run
    res = client.post("/api/scrape", json={"total": 1})
    assert res.status_code == 409 and "hiring posts search" in res.json()["detail"]
    assert client.get("/api/scrape/status").json()["kind"] == "posts"
    release.set()
    _wait_for_thread(client.manager)
