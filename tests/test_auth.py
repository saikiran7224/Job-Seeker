"""Tests for authentication, owner data preservation, and multi-user workspace isolation."""

import sys
from pathlib import Path

from fastapi.testclient import TestClient

from conftest import SAMPLE_RESUME_LINES, make_job, make_pdf
from core import auth, storage
from web.app import create_app


def test_auth_protects_routes_preserves_owner_data_and_isolates_users(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "PROFILE_FILE", tmp_path / "no_profile.json")
    db_url = f"sqlite:///{(tmp_path / 'main.db').as_posix()}"
    eng = storage.connect(db_url, seed=False)

    # Pre-existing workspace data created BEFORE authentication existed
    storage.seed_defaults(eng, resume_path=None, seed_profile=False)
    storage.set_config(eng, "candidate", {"full_name": "Sai Kiran", "email": "sai@example.com"})
    storage.save_evaluated(eng, make_job(job_url="https://jobs.test/owner-1", title="Owner Existing Job", company="OwnerCo"))

    app = create_app(db_url=db_url, upload_dir=tmp_path / "uploads", require_auth=True)

    with TestClient(app) as anon, TestClient(app) as owner, TestClient(app) as other:
        # 1) Unauthenticated requests are blocked (401)
        st = anon.get("/api/auth/status").json()
        assert st["authenticated"] is False
        assert st["has_users"] is False
        assert st["has_existing_data"] is True
        for path in ("/api/jobs", "/api/resumes", "/api/config", "/api/portfolio", "/api/pipeline", "/api/schedules", "/api/analytics"):
            assert anon.get(path).status_code == 401

        # Static HTML shell loads cleanly (no leaked user data in HTML)
        html = anon.get("/").text
        assert 'id="authGate"' in html and "Sai Kiran" not in html and "Candidate" not in html

        # 2) First user registers -> becomes Owner and keeps ALL existing data
        reg1 = owner.post("/api/auth/register", json={
            "username": "saikiran",
            "email": "sai@example.com",
            "password": "secret-password-1",
            "display_name": "Sai Kiran",
        })
        assert reg1.status_code == 200 and reg1.json()["user"]["is_owner"] is True
        assert auth.COOKIE_NAME in owner.cookies

        owner_jobs = owner.get("/api/jobs").json()["items"]
        assert len(owner_jobs) == 1 and owner_jobs[0]["title"] == "Owner Existing Job"
        assert owner.get("/api/portfolio").json()["name"] == "Sai Kiran"

        # 3) Second user registers -> gets completely separate empty workspace
        assert other.get("/api/jobs").status_code == 401
        reg2 = other.post("/api/auth/register", json={
            "username": "bob_dev",
            "email": "bob@example.com",
            "password": "bob-password-2",
            "display_name": "Bob Dev",
        })
        assert reg2.status_code == 200
        u2 = reg2.json()["user"]
        assert u2["is_owner"] is False
        assert u2["db_path"] and u2["upload_dir"] and u2["profile_dir"]

        # Bob CANNOT see Sai Kiran's existing jobs, candidate profile, or resumes
        assert other.get("/api/jobs").json()["items"] == []
        assert other.get("/api/resumes").json() == []
        assert other.get("/api/config").json()["candidate"].get("full_name") is None
        assert other.get("/api/portfolio").json()["name"] == "Your Portfolio"

        # Bob uploads his own resume, edits his portfolio, and writes to his own DB
        bob_pdf = make_pdf(tmp_path / "bob.pdf", SAMPLE_RESUME_LINES)
        up = other.post("/api/resumes/upload", files={"file": ("bob_cv.pdf", bob_pdf.read_bytes(), "application/pdf")})
        assert up.status_code == 200
        other.put("/api/portfolio", json={"name": "Bob Custom Portfolio"})
        bob_eng = storage.connect(f"sqlite:///{Path(u2['db_path']).as_posix()}", seed=False)
        storage.save_evaluated(bob_eng, make_job(job_url="https://jobs.test/bob-1", title="Bob Private Job", company="BobCo"))

        # Strict two-way isolation verified
        assert [j["title"] for j in other.get("/api/jobs").json()["items"]] == ["Bob Private Job"]
        assert other.get("/api/portfolio").json()["name"] == "Bob Custom Portfolio"
        assert [j["title"] for j in owner.get("/api/jobs").json()["items"]] == ["Owner Existing Job"]
        assert owner.get("/api/portfolio").json()["name"] == "Sai Kiran"
        assert len(owner.get("/api/resumes").json()) == 0

        # 4) Logout + invalid login + re-login
        assert owner.post("/api/auth/logout").status_code == 200
        assert owner.get("/api/jobs").status_code == 401
        assert owner.post("/api/auth/login", json={"login": "saikiran", "password": "wrong"}).status_code == 401
        assert owner.post("/api/auth/login", json={"login": "sai@example.com", "password": "secret-password-1"}).status_code == 200
        assert owner.get("/api/jobs").json()["items"][0]["title"] == "Owner Existing Job"

        # 5) Duplicate / weak registration rejected
        assert anon.post("/api/auth/register", json={"username": "saikiran", "email": "new@example.com", "password": "password123"}).status_code == 400
        assert anon.post("/api/auth/register", json={"username": "newu", "email": "sai@example.com", "password": "password123"}).status_code == 400
        assert anon.post("/api/auth/register", json={"username": "newu", "email": "u@example.com", "password": "123"}).status_code == 400
