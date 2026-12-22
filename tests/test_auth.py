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


def test_forgot_password_otp_email_reset_and_session_revocation(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "PROFILE_FILE", tmp_path / "no_profile.json")
    db_url = f"sqlite:///{(tmp_path / 'fp.db').as_posix()}"
    storage.connect(db_url, seed=False)
    app = create_app(db_url=db_url, upload_dir=tmp_path / "uploads", require_auth=True)

    sent_emails = []

    def fake_send_otp(to_email, otp_code, display_name=""):
        sent_emails.append((to_email, otp_code, display_name))
        return "email"

    monkeypatch.setattr(auth, "send_otp_email", fake_send_otp)

    with TestClient(app) as client, TestClient(app) as other_session:
        reg = client.post("/api/auth/register", json={
            "username": "alice", "email": "alice@example.com",
            "password": "oldpassword123", "display_name": "Alice",
        })
        assert reg.status_code == 200
        assert client.get("/api/jobs").status_code == 200

        # Unknown email fails
        assert other_session.post("/api/auth/forgot-password", json={"email": "nobody@example.com"}).status_code == 400

        # Valid OTP request delivers 6-digit OTP to registered email (not leaked in HTTP response)
        req = other_session.post("/api/auth/forgot-password", json={"email": "alice@example.com"})
        assert req.status_code == 200
        body = req.json()
        assert body["sent"] is True and body["delivery"] == "email" and body["masked_email"] == "a***e@example.com"
        assert len(sent_emails) == 1
        to_addr, otp_code, _ = sent_emails[0]
        assert to_addr == "alice@example.com" and otp_code.isdigit() and len(otp_code) == 6
        assert otp_code not in req.text

        # Too many wrong OTP attempts lock out that OTP
        for _ in range(5):
            assert other_session.post("/api/auth/reset-password", json={
                "email": "alice@example.com", "otp": "000000", "new_password": "newpassword123",
            }).status_code == 400
        assert other_session.post("/api/auth/reset-password", json={
            "email": "alice@example.com", "otp": otp_code, "new_password": "newpassword123",
        }).status_code == 400

        # Fresh OTP succeeds, revokes existing sessions, and logs in with new password
        other_session.post("/api/auth/forgot-password", json={"email": "alice"})
        otp2 = sent_emails[-1][1]
        res = other_session.post("/api/auth/reset-password", json={
            "email": "alice@example.com", "otp": otp2, "new_password": "newpassword999",
        })
        assert res.status_code == 200 and res.json()["reset"] is True
        assert client.get("/api/jobs").status_code == 401
        assert client.post("/api/auth/login", json={"login": "alice", "password": "oldpassword123"}).status_code == 401
        assert client.post("/api/auth/login", json={"login": "alice", "password": "newpassword999"}).status_code == 200

        html = client.get("/").text
        for marker in ('id="forgotPassLink"', 'id="authForgotForm"', 'id="afOtp"',
                       'id="afNewPass"', 'data-pw-toggle="alPass"', 'data-pw-toggle="arPass"',
                       'data-pw-toggle="afNewPass"', 'id="ownerUsersCard"', 'id="ownerUsersRows"'):
            assert marker in html


def test_owner_sees_others_activity_while_non_owners_cannot_see_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "PROFILE_FILE", tmp_path / "no_profile.json")
    db_url = f"sqlite:///{(tmp_path / 'adm.db').as_posix()}"
    storage.connect(db_url, seed=False)
    app = create_app(db_url=db_url, upload_dir=tmp_path / "uploads", require_auth=True)

    with TestClient(app) as anon, TestClient(app) as owner, TestClient(app) as user2:
        assert anon.get("/api/admin/users").status_code == 401
        owner.post("/api/auth/register", json={
            "username": "main_owner", "email": "owner_secret@example.com",
            "password": "ownerpass123", "display_name": "Main Owner",
        })
        reg2 = user2.post("/api/auth/register", json={
            "username": "guest_user", "email": "guest@example.com",
            "password": "guestpass123", "display_name": "Guest",
        })
        bob_id = reg2.json()["user"]["id"]

        # Owner can view all users' usernames, emails & active session count
        adm = owner.get("/api/admin/users")
        assert adm.status_code == 200
        users = adm.json()["users"]
        assert [(u["username"], u["email"]) for u in users] == [
            ("main_owner", "owner_secret@example.com"),
            ("guest_user", "guest@example.com"),
        ]
        assert all(u["active_sessions"] == 1 for u in users)

        # Non-owner gets 403 and NEVER sees owner's email or username anywhere
        for res in (user2.get("/api/admin/users"), user2.post(f"/api/admin/users/{users[0]['id']}/revoke")):
            assert res.status_code == 403
            assert "owner_secret@example.com" not in res.text
            assert "main_owner" not in res.text
        for path in ("/api/auth/status", "/api/config", "/api/portfolio", "/api/jobs", "/"):
            txt = user2.get(path).text
            assert "owner_secret@example.com" not in txt and "main_owner" not in txt

        # Owner can revoke guest_user's active sessions
        rev = owner.post(f"/api/admin/users/{bob_id}/revoke")
        assert rev.status_code == 200 and rev.json()["revoked"] >= 1
        assert user2.get("/api/jobs").status_code == 401
