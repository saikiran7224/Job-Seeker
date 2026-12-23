"""FastAPI server for the local job portal (Step 1).

Run with `python main.py ui` (uvicorn on 127.0.0.1:8000).

  GET  /                          single-page UI (web/static/index.html)
  GET  /api/jobs                  paginated, filtered jobs (date/source/fit/status/q/view)
  GET  /api/jobs/{id}             one job + JD split into highlighted skill segments
  PATCH /api/jobs/{id}            set apply_status / notes
  GET  /api/meta                  KPI cards, sources, dates, DB info
  GET  /api/export                single-sheet "Jobs" .xlsx for the current filters
  GET/PUT /api/config[/{key}]     search / filters / skills (+ candidate, kept for Step 2)
  GET  /api/resumes, POST /api/resumes/upload, POST /api/resumes/{id}/activate,
  GET  /api/resumes/{id}/download
  POST /api/scrape, POST /api/scrape/stop, GET /api/scrape/status, GET /api/scrape/events (SSE)
  POST /api/browser/login         open the browser profile on LinkedIn + Naukri sign-in pages
  GET  /api/posts, GET/PATCH /api/posts/{id}, GET /api/posts/meta, GET /api/posts/export?format=xlsx|json,
  POST /api/posts/scrape          LinkedIn hiring posts (same one-browser lock as job scrapes)
  GET  /api/runs                  scrape history
"""

import asyncio
import inspect
import json
import re
import sys
import threading
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import date, datetime
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

from apply import assistant
from core import analytics, auth, browser, contacts, db, notifications, pipeline, portfolio, resume_parser, scheduler, storage, tailoring
from scrapers import runner

STATIC_DIR = Path(__file__).resolve().parent / "static"
CONFIG_KEYS = ("search", "filters", "candidate", "skills", "qa_rules", "notifications")
MAX_UPLOAD_BYTES = 10 * 1024 * 1024


# ============================================================
# SCRAPE MANAGER (one run at a time, in a worker thread)
# ============================================================

class ScrapeManager:
    """Runs scrapes in a background thread and buffers their events for SSE.

    Playwright needs a Proactor event loop on Windows, so each run gets its own
    loop in its own thread (independent of uvicorn's loop). Only one browser task at
    a time (a scrape OR the sign-in browser): the persistent profile allows one browser.
    """

    def __init__(self, run_func=None, keep_events=500, login_func=None, posts_func=None, apply_func=None, profile_dir=None):
        self.run_func = run_func or runner.run_scrape
        self.posts_func = posts_func or runner.run_posts_scrape
        self.login_func = login_func or browser.open_sign_in_browser
        self.apply_func = apply_func
        self.profile_dir = profile_dir
        self.apply_bridge = None
        self.browser_open = False
        self.keep_events = keep_events
        self.lock = threading.Lock()
        self.events = []
        self.seq = 0
        self.thread = None
        self.stop_event = threading.Event()
        self.state = self._idle_state()

    @staticmethod
    def _idle_state():
        return {"running": False, "run_id": None, "source": None, "saved": 0, "filtered": 0,
                "target": 0, "action_required": None, "status": None, "params": None, "kind": None,
                "apply_prompt": None, "current_job": None}

    def push(self, event, message, **data):
        """Status callback given to the scrapers / apply assistant (thread-safe)."""
        with self.lock:
            self.seq += 1
            item = {"seq": self.seq, "type": event, "message": message, "time": datetime.now().strftime("%H:%M:%S"),
                    **{k: v for k, v in data.items() if isinstance(v, (str, int, float, bool, dict, list, type(None)))}}
            self.events = (self.events + [item])[-self.keep_events:]
            state = self.state
            for key in ("saved", "filtered", "source", "run_id"):
                if key in data:
                    state[key] = data[key]
            if event == "action_required":
                state["action_required"] = message
            elif event in ("action_cleared", "run_finished"):
                state["action_required"] = None
            if event == "apply_prompt":
                state["apply_prompt"] = data.get("prompt")
            elif event in ("apply_prompt_cleared", "run_finished"):
                state["apply_prompt"] = None
            if event == "apply_job_started":
                state["current_job"] = data.get("job")
            if event == "apply_job_done":
                if data.get("job_status") == "APPLIED":
                    state["saved"] = (state.get("saved") or 0) + 1
                else:
                    state["filtered"] = (state.get("filtered") or 0) + 1
            if event == "run_finished":
                state["status"] = data.get("status")
                state["current_job"] = None

    def events_after(self, seq):
        with self.lock:
            return [e for e in self.events if e["seq"] > seq]

    def status(self):
        with self.lock:
            return {**self.state, "last_seq": self.seq, "browser_open": self.browser_open,
                    "stop_requested": self.stop_event.is_set() and self.state["running"]}

    def start(self, engine, params, kind="jobs"):
        """Start a job scrape (kind='jobs') or a hiring-posts run (kind='posts'); one at a time."""
        with self.lock:
            if self.state["running"]:
                what = {"posts": "hiring posts search", "apply": "application assistant"}.get(
                    self.state.get("kind"), "job search"
                )
                raise RuntimeError(f"A {what} is already running: wait for it or click Stop")
            if self.browser_open:
                raise RuntimeError("Close the sign-in browser window first, then start the search")
            self.stop_event = threading.Event()
            self.state = {**self._idle_state(), "running": True, "target": params["total"], "params": params,
                          "kind": kind}
        func = self.posts_func if kind == "posts" else self.run_func
        self.thread = threading.Thread(target=self._worker, args=(engine, params, func), daemon=True)
        self.thread.start()

    def start_apply(self, engine, jobs, profile, auto_submit=False):
        """Start the interactive Web Application Assistant in a worker thread (one browser task at a time)."""
        with self.lock:
            if self.state["running"]:
                raise RuntimeError("Another browser task is already running: wait for it or click Stop")
            if self.browser_open:
                raise RuntimeError("Close the sign-in browser window first")
            self.stop_event = threading.Event()
            self.apply_bridge = assistant.WebApplyBridge(engine, on_status=self.push, stop_event=self.stop_event)
            self.state = {**self._idle_state(), "running": True, "target": len(jobs), "kind": "apply",
                          "params": {"total": len(jobs), "auto_submit": bool(auto_submit)}}
        self.thread = threading.Thread(
            target=self._apply_worker,
            args=(engine, jobs, profile, auto_submit, self.apply_bridge),
            daemon=True,
        )
        self.thread.start()

    def respond_apply(self, payload):
        bridge = self.apply_bridge
        if not bridge or not self.state.get("running"):
            raise RuntimeError("No application assistant session is waiting for input")
        if not bridge.submit_reply(payload):
            raise RuntimeError("The assistant is not currently waiting for a response")
        return True

    def stop(self):
        self.stop_event.set()
        if self.state.get("kind") == "apply":
            self.push("stopping", "Stop requested: finishing current step, then closing...")
        else:
            self.push("stopping", "Stop requested: finishing the current job, then saving progress...")

    def open_sign_in(self, sources=None):
        """Open the browser profile on the sign-in pages (no scrape may be running)."""
        with self.lock:
            if self.state["running"]:
                raise RuntimeError("A scrape is running: wait for it to finish or click Stop first")
            if self.browser_open:
                raise RuntimeError("The sign-in browser is already open")
            self.browser_open = True
        self.thread = threading.Thread(target=self._login_worker, args=(sources,), daemon=True)
        self.thread.start()

    @staticmethod
    def _run_in_new_loop(coroutine_factory):
        loop = asyncio.ProactorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            loop.run_until_complete(coroutine_factory())
        finally:
            loop.close()

    def _worker(self, engine, params, func=None):
        func = func or self.run_func
        try:
            kwargs = {"on_status": self.push, "stop_event": self.stop_event}
            if self.profile_dir and "profile_dir" in inspect.signature(func).parameters:
                kwargs["profile_dir"] = self.profile_dir
            self._run_in_new_loop(lambda: func(engine, params, **kwargs))
        except Exception as exc:  # noqa: BLE001 - surfaced to the UI
            self.push("run_finished", f"Run failed: {exc}", status="FAILED")
        finally:
            with self.lock:
                self.state["running"] = False

    def _apply_worker(self, engine, jobs, profile, auto_submit, bridge):
        async def _default_apply():
            from playwright.async_api import async_playwright

            async with async_playwright() as playwright:
                context, page = await browser.launch_context(playwright, profile_dir=self.profile_dir)
                try:
                    return await assistant.run(page, engine, jobs, profile, auto_submit=auto_submit, bridge=bridge)
                finally:
                    await context.close()

        runner_coro = (lambda: self.apply_func(engine, jobs, profile, auto_submit, bridge)) if self.apply_func else _default_apply
        try:
            self.push("run_started", f"Application assistant started for {len(jobs)} job(s)", kind="apply")
            summary = self._run_in_new_loop_return(runner_coro)
            status = "STOPPED" if self.stop_event.is_set() else "COMPLETED"
            self.push("run_finished", f"Application assistant {status.lower()}: {summary}",
                      status=status, summary=summary)
            try:
                notifications.notify_run_finished(engine, "apply", {"status": status, "summary": summary})
            except Exception:  # noqa: BLE001
                pass
        except Exception as exc:  # noqa: BLE001 - surfaced to the UI
            self.push("run_finished", f"Application assistant failed: {exc}", status="FAILED")
        finally:
            with self.lock:
                self.state["running"] = False
                self.state["apply_prompt"] = None
                self.apply_bridge = None

    @staticmethod
    def _run_in_new_loop_return(coroutine_factory):
        loop = asyncio.ProactorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            return loop.run_until_complete(coroutine_factory())
        finally:
            loop.close()

    def _login_worker(self, sources=None):
        try:
            kwargs = {"on_status": self.push}
            sig_params = inspect.signature(self.login_func).parameters
            if sources and "sources" in sig_params:
                kwargs["sources"] = sources
            if self.profile_dir and "profile_dir" in sig_params:
                kwargs["profile_dir"] = self.profile_dir
            self._run_in_new_loop(lambda: self.login_func(**kwargs))
        except Exception as exc:  # noqa: BLE001 - surfaced to the UI
            self.push("error", f"Could not open the sign-in browser: {exc}")
        finally:
            with self.lock:
                self.browser_open = False


# ============================================================
# HELPERS
# ============================================================

def highlight_segments(text, rules):
    """Split a JD into [[text, skill_name_or_null], ...] using the configured skill regexes."""
    spans = []
    for name, regex, _ in rules.skills:
        spans.extend((m.start(), m.end(), name) for m in regex.finditer(text or "") if m.end() > m.start())
    spans.sort()
    segments, pos = [], 0
    for start, end, name in spans:
        if start < pos:
            continue
        if start > pos:
            segments.append([text[pos:start], None])
        segments.append([text[start:end], name])
        pos = end
    if pos < len(text or ""):
        segments.append([text[pos:], None])
    return segments


def _filters(date_: str, source: str, fit: str, status: str, q: str, view: str,
             strict: bool = False, min_salary: float = 0):
    return {"date": date_, "source": source, "fit": fit, "status": status, "q": q, "view": view,
            "strict": strict, "min_salary": min_salary}


def _strict(eng):
    """The "Strict experience" search setting."""
    return bool((storage.get_config(eng, "search", {}) or {}).get("strict_experience"))


def _validate_config(key, value):
    if key == "qa_rules":
        if not isinstance(value, list):
            raise ValueError("qa_rules must be a list")
        for rule in value:
            if not isinstance(rule, dict) or not str(rule.get("pattern", "")).strip():
                raise ValueError("each rule needs a pattern")
            re.compile(rule["pattern"])
            if "answer" not in rule:
                raise ValueError("each rule needs an answer")
    elif key == "skills":
        if not isinstance(value, list):
            raise ValueError("skills must be a list")
        for skill in value:
            if not isinstance(skill, dict) or not str(skill.get("name", "")).strip():
                raise ValueError("each skill needs a name")
            skill["weight"] = int(skill.get("weight", 1))
            if skill["weight"] not in (1, 2, 3):
                raise ValueError(f"weight for {skill['name']!r} must be 1, 2 or 3")
            if skill.get("pattern"):
                re.compile(skill["pattern"])
    elif not isinstance(value, dict):
        raise ValueError(f"{key} must be an object")
    if key == "filters":
        for name in ("skip_title_keywords", "off_stack_keywords", "stack_title_keywords", "ignored_google_boards"):
            items = value.get(name, [])
            if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
                raise ValueError(f"{name} must be a list of strings")
    if key == "search":
        # resolve_params treats empty values as "use the default", so check the saved defaults directly
        if not [s for s in value.get("sources") or [] if s in runner.SOURCES]:
            raise ValueError("Select at least one source")
        # queries may be empty until a resume is uploaded; Find Jobs asks for them (resolve_params)
        if not isinstance(value.get("queries", []), list):
            raise ValueError("queries must be a list")
        if not isinstance(value.get("strict_experience", False), bool):
            raise ValueError("strict_experience must be true or false")
        min_sal = value.get("min_salary", 0)
        if isinstance(min_sal, bool) or not isinstance(min_sal, (int, float)) or min_sal < 0:
            raise ValueError("min_salary must be 0 or greater")
        mode = value.get("search_mode", "resume")
        if mode not in ("resume", "basic"):
            raise ValueError("search_mode must be resume or basic")
        for name in ("total_jobs", "freshness_days", "max_experience_years"):
            if not isinstance(value.get(name), int) or value[name] < (0 if name == "max_experience_years" else 1):
                raise ValueError(f"{name} must be a whole number")
        checked = {k: value.get(k2) for k, k2 in (
            ("sources", "sources"), ("total", "total_jobs"), ("days", "freshness_days"),
            ("exp", "max_experience_years"), ("location", "location"),
            ("min_salary", "min_salary"), ("search_mode", "search_mode"))}
        runner.resolve_params(None, {**checked, "queries": ["(checked at Find Jobs)"]})
    elif key == "notifications":
        score = value.get("min_alert_score", 75)
        if not isinstance(score, int) or isinstance(score, bool) or not (0 <= score <= 100):
            raise ValueError("min_alert_score must be an integer between 0 and 100")
    return value


class JobUpdate(BaseModel):
    apply_status: str | None = None
    notes: str | None = None


class PostUpdate(BaseModel):
    status: str | None = None
    notes: str | None = None


class PostsScrapeRequest(BaseModel):
    total: int | None = None
    days: int | None = None
    queries: list[str] | None = None


def _post_filters(date_: str, contact: str, status: str, q: str, view: str):
    return {"date": date_, "contact": contact, "status": status, "q": q, "view": view}


class ConfigValue(BaseModel):
    value: object


class ScrapeRequest(BaseModel):
    sources: list[str] | None = None
    total: int | None = None
    days: int | None = None
    exp: int | None = None
    location: str | None = None
    queries: list[str] | None = None
    min_salary: float | None = None
    search_mode: str | None = None


class PipelineUpdate(BaseModel):
    pipeline_stage: str | None = None
    notes: str | None = None
    follow_up_at: str | None = None
    interview_at: str | None = None
    salary_text: str | None = None
    contact_person: str | None = None


class ReminderCreate(BaseModel):
    title: str
    due_at: str
    job_id: int | None = None
    post_id: int | None = None
    reminder_type: str = "follow_up"
    notes: str | None = None


class ReminderUpdate(BaseModel):
    is_done: bool | None = None
    due_at: str | None = None
    title: str | None = None
    reminder_type: str | None = None
    notes: str | None = None
    snooze_days: int | None = None


class TailorRequest(BaseModel):
    resume_id: int | None = None
    tone: str = "professional"
    use_ai: bool = False


class TailorUpdate(BaseModel):
    cover_letter: str | None = None
    resume_summary: str | None = None
    tailored_bullets: list[str] | None = None


class ScheduleCreate(BaseModel):
    name: str
    kind: str = "jobs"
    frequency: str = "daily"
    time_of_day: str = "09:00"
    day_of_week: int = 0
    interval_minutes: int = 1440
    params: dict | None = None
    enabled: bool = True


class ScheduleUpdate(BaseModel):
    name: str | None = None
    kind: str | None = None
    frequency: str | None = None
    time_of_day: str | None = None
    day_of_week: int | None = None
    interval_minutes: int | None = None
    params: dict | None = None
    enabled: bool | None = None


class ApplyStartRequest(BaseModel):
    job_ids: list[int] | None = None
    sources: list[str] | None = None
    limit: int = 10
    min_score: int = 0
    auto_submit: bool = False


class BulkJobUpdate(BaseModel):
    job_ids: list[int]
    apply_status: str | None = None
    pipeline_stage: str | None = None


class InterviewPrepRequest(BaseModel):
    use_ai: bool = False


class OutreachRequest(BaseModel):
    tone: str = "professional"
    use_ai: bool = False


class NotificationTestRequest(BaseModel):
    title: str = "Job Seeker Test Alert"
    message: str = "Notifications are connected and working!"


class TelegramDetectRequest(BaseModel):
    bot_token: str


class PortfolioUpdateRequest(BaseModel):
    name: str | None = None
    headline: str | None = None
    summary: str | None = None
    experience_years: float | str | None = None
    contact: dict[str, str] | None = None
    skills: dict[str, list[str]] | None = None
    experience: list[str] | None = None
    projects: list[str] | None = None
    education: list[str] | None = None
    certifications: list[str] | None = None
    target_roles: list[str] | None = None


class ApplyRespondRequest(BaseModel):
    answer: str | None = None
    save_rule: bool = False
    action: str | None = None
    note: str | None = None


class BrowserLoginRequest(BaseModel):
    sources: list[str] | None = None


class AuthRegisterRequest(BaseModel):
    username: str
    email: str
    password: str
    display_name: str = ""


class AuthLoginRequest(BaseModel):
    login: str
    password: str


class ForgotPasswordRequest(BaseModel):
    email: str


class ResetPasswordRequest(BaseModel):
    email: str
    otp: str
    new_password: str


# ============================================================
# APP
# ============================================================

def create_app(db_url=None, manager=None, upload_dir=None, start_scheduler=False, require_auth=True):
    mgr = manager or ScrapeManager()
    engine_lock = threading.Lock()
    state_holder = {"engine": None}
    scope_lock = threading.Lock()
    user_scopes = {}
    _scope_var: ContextVar = ContextVar("job_seeker_scope", default=None)

    def primary_engine():
        with engine_lock:
            if state_holder["engine"] is None:
                state_holder["engine"] = storage.connect(db_url)
                if not mgr.status()["running"]:
                    storage.mark_stale_runs(state_holder["engine"])
                app.state.engine = state_holder["engine"]
        return state_holder["engine"]

    primary_upload_dir = Path(upload_dir) if upload_dir else resume_parser.UPLOAD_DIR
    search_scheduler = scheduler.SearchScheduler(primary_engine, mgr)

    def _default_scope(user=None):
        return {
            "user": user,
            "engine": primary_engine(),
            "manager": mgr,
            "upload_dir": primary_upload_dir,
            "profile_dir": None,
            "scheduler": search_scheduler,
        }

    def _scope_for_user(user):
        if not user or user.get("is_owner") or not user.get("db_path"):
            return _default_scope(user=user)
        uid = user["id"]
        with scope_lock:
            if uid not in user_scopes:
                u_eng = storage.connect(f"sqlite:///{Path(user['db_path']).as_posix()}", seed=False)
                u_prof = Path(user["profile_dir"]) if user.get("profile_dir") else None
                u_mgr = ScrapeManager(profile_dir=u_prof)
                u_sched = scheduler.SearchScheduler(lambda e=u_eng: e, u_mgr)
                if start_scheduler:
                    u_sched.start()
                user_scopes[uid] = {
                    "user": user,
                    "engine": u_eng,
                    "manager": u_mgr,
                    "upload_dir": Path(user["upload_dir"]),
                    "profile_dir": u_prof,
                    "scheduler": u_sched,
                }
            return user_scopes[uid]

    def engine():
        scope = _scope_var.get()
        return scope["engine"] if scope is not None else primary_engine()

    def current_user():
        scope = _scope_var.get()
        return scope.get("user") if scope is not None else None

    def current_manager():
        scope = _scope_var.get()
        return scope["manager"] if scope is not None else mgr

    def current_upload_dir():
        scope = _scope_var.get()
        return scope["upload_dir"] if scope is not None else primary_upload_dir

    def current_profile_dir():
        scope = _scope_var.get()
        return scope["profile_dir"] if scope is not None else None

    async def _bind_auth_scope(request: Request):
        path = request.url.path
        if not path.startswith("/api/") or path.startswith("/api/auth/") or not require_auth:
            _scope_var.set(_default_scope())
            return
        token = request.cookies.get(auth.COOKIE_NAME)
        user = auth.get_user_by_token(primary_engine(), token)
        if not user:
            raise HTTPException(401, "Authentication required")
        _scope_var.set(_scope_for_user(user))

    @asynccontextmanager
    async def lifespan(_app):
        if start_scheduler:
            search_scheduler.start()
        try:
            yield
        finally:
            search_scheduler.stop()
            for sc in list(user_scopes.values()):
                try:
                    sc["scheduler"].stop()
                except Exception:  # noqa: BLE001
                    pass

    app = FastAPI(title="Job Seeker Workspace", lifespan=lifespan, dependencies=[Depends(_bind_auth_scope)])
    app.state.engine = None
    app.state.manager = mgr
    app.state.scheduler = search_scheduler
    app.state.upload_dir = primary_upload_dir

    # ---------------------------------------------------------------- authentication & pages
    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/auth/status")
    def auth_status(request: Request):
        eng = primary_engine()
        token = request.cookies.get(auth.COOKIE_NAME)
        user = auth.get_user_by_token(eng, token) if require_auth else (auth.get_user_by_token(eng, token) or {
            "id": 0, "username": "local", "display_name": "Local Workspace", "is_owner": True
        })
        return {
            "authenticated": bool(user) if require_auth else True,
            "require_auth": require_auth,
            "user": user,
            "has_users": auth.has_users(eng),
            "has_existing_data": auth.has_existing_workspace_data(eng),
        }

    @app.post("/api/auth/register")
    def auth_register(body: AuthRegisterRequest):
        eng = primary_engine()
        try:
            user = auth.register_user(
                eng, body.username, body.email, body.password, body.display_name,
                users_root=auth.default_users_root(eng, upload_root=upload_dir),
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        token = auth.create_session(eng, user["id"])
        resp = JSONResponse({"user": user})
        resp.set_cookie(auth.COOKIE_NAME, token, httponly=True, samesite="lax", max_age=30 * 86400)
        return resp

    @app.post("/api/auth/login")
    def auth_login(body: AuthLoginRequest):
        eng = primary_engine()
        user = auth.authenticate_user(eng, body.login, body.password)
        if not user:
            raise HTTPException(401, "Invalid username/email or password")
        token = auth.create_session(eng, user["id"])
        resp = JSONResponse({"user": user})
        resp.set_cookie(auth.COOKIE_NAME, token, httponly=True, samesite="lax", max_age=30 * 86400)
        return resp

    @app.post("/api/auth/logout")
    def auth_logout(request: Request):
        token = request.cookies.get(auth.COOKIE_NAME)
        if token:
            auth.delete_session(primary_engine(), token)
        resp = JSONResponse({"logged_out": True})
        resp.delete_cookie(auth.COOKIE_NAME)
        return resp

    @app.post("/api/auth/forgot-password")
    def auth_forgot_password(body: ForgotPasswordRequest):
        eng = primary_engine()
        try:
            return auth.request_password_reset(eng, body.email)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except RuntimeError as exc:
            raise HTTPException(502, str(exc))

    @app.post("/api/auth/reset-password")
    def auth_reset_password(body: ResetPasswordRequest):
        eng = primary_engine()
        try:
            auth.reset_password_with_otp(eng, body.email, body.otp, body.new_password)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return {"reset": True, "message": "Password reset successfully. You can now sign in."}

    @app.get("/api/admin/users")
    def admin_list_users():
        u = current_user()
        if not u or not u.get("is_owner"):
            raise HTTPException(403, "Owner access required")
        return {"users": auth.list_users_with_activity(primary_engine())}

    @app.post("/api/admin/users/{user_id}/revoke")
    def admin_revoke_user(user_id: int):
        u = current_user()
        if not u or not u.get("is_owner"):
            raise HTTPException(403, "Owner access required")
        if user_id == u.get("id"):
            raise HTTPException(400, "Use Sign Out to end your own session")
        target = auth.get_user(primary_engine(), user_id)
        if not target:
            raise HTTPException(404, "User not found")
        revoked = auth.revoke_user_sessions(primary_engine(), user_id)
        return {"revoked": revoked, "user_id": user_id}

    # ---------------------------------------------------------------- jobs
    @app.get("/api/jobs")
    def list_jobs(date: str = Query("all"), source: str = "", fit: str = "", status: str = "",
                  q: str = "", view: str = "actionable", min_salary: float = 0,
                  page: int = 1, page_size: int = storage.PAGE_SIZE):
        try:
            eng = engine()
            return storage.query_jobs(eng, _filters(date, source, fit, status, q, view, _strict(eng), min_salary),
                                      page, page_size)
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @app.get("/api/jobs/{job_id}")
    def job_detail(job_id: int):
        job = storage.get_job(engine(), job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        job["segments"] = highlight_segments(job.get("description") or "", storage.load_rules(engine()))
        return job

    @app.patch("/api/jobs/{job_id}")
    def edit_job(job_id: int, update: JobUpdate):
        try:
            job = storage.update_job(engine(), job_id, update.apply_status, update.notes)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        if not job:
            raise HTTPException(404, "Job not found")
        job.pop("description", None)
        return job

    @app.post("/api/jobs/bulk")
    def bulk_edit_jobs(body: BulkJobUpdate):
        try:
            updated = storage.bulk_update_jobs(engine(), body.job_ids, body.apply_status, body.pipeline_stage)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return {"updated": updated}

    @app.get("/api/meta")
    def meta():
        eng = engine()
        return {"kpis": storage.kpis(eng), "sources": storage.list_sources(eng),
                "dates": storage.list_dates(eng), "today": date.today().isoformat(), "db": db.describe(eng),
                "has_resume": storage.active_resume(eng) is not None,
                "has_queries": bool((storage.get_config(eng, "search", {}) or {}).get("queries")),
                "due_reminders": pipeline.due_reminders_count(eng)}

    @app.get("/api/export")
    def export(date: str = Query("all"), source: str = "", fit: str = "", status: str = "", q: str = "",
               view: str = "actionable"):
        try:
            eng = engine()
            data, rows = storage.export_excel_bytes(eng, _filters(date, source, fit, status, q, view, _strict(eng)))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        name = f"jobs_{datetime.now():%Y%m%d_%H%M}.xlsx"
        return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="{name}"', "X-Row-Count": str(rows)})

    # ---------------------------------------------------------------- config
    @app.get("/api/config")
    def get_config():
        eng = engine()
        config = storage.get_all_config(eng)
        config["db"] = db.describe(eng)
        config["gemini_available"] = resume_parser.gemini_available()
        resume = storage.active_resume(eng)
        if resume:
            resume.pop("raw_text", None)
        config["active_resume"] = resume
        return config

    @app.put("/api/config/{key}")
    def put_config(key: str, body: ConfigValue):
        if key not in CONFIG_KEYS:
            raise HTTPException(404, f"Unknown config key: {key}")
        try:
            value = _validate_config(key, body.value)
        except (ValueError, re.error, TypeError) as exc:
            raise HTTPException(400, str(exc))
        return {"key": key, "value": storage.set_config(engine(), key, value)}

    # ---------------------------------------------------------------- resumes
    @app.get("/api/resumes")
    def resumes():
        return storage.list_resumes(engine())

    @app.post("/api/resumes/upload")
    async def upload_resume(file: UploadFile = File(...), use_ai: bool = Form(False),
                            auto_configure: bool = Form(True)):
        data = await file.read()
        if not data.startswith(b"%PDF"):
            raise HTTPException(400, "Please upload a PDF file")
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(400, "PDF is larger than 10 MB")
        path = resume_parser.save_upload(data, file.filename, current_upload_dir())
        try:
            parsed = resume_parser.parse_resume(path)
        except Exception as exc:  # noqa: BLE001 - unreadable PDF
            path.unlink(missing_ok=True)
            raise HTTPException(400, f"Could not read this PDF: {exc}")
        ai_note = None
        if use_ai:
            if not resume_parser.gemini_available():
                ai_note = "GEMINI_API_KEY is not configured; used offline parsing only."
            else:
                try:
                    parsed = resume_parser.merge_ai_result(parsed, resume_parser.parse_with_gemini(parsed["raw_text"]))
                    ai_note = "Enhanced with Gemini."
                except Exception as exc:  # noqa: BLE001 - AI is optional, never blocks
                    ai_note = f"Gemini parsing failed ({exc}); used offline parsing only."
        eng = engine()
        resume_id = storage.add_resume(eng, file.filename, path, parsed, activate=True, apply_skills=True)
        resume = storage.get_resume(eng, resume_id)
        resume.pop("raw_text", None)
        configured = {}
        if auto_configure:   # this resume's titles + experience drive the search settings
            configured = storage.configure_from_resume(eng, None, parsed["suggested_queries"],
                                                       parsed.get("experience_years"))
        return {"resume": resume, "suggested_queries": parsed["suggested_queries"],
                "queries_applied": "queries" in configured, "configured": configured, "ai_note": ai_note}

    @app.post("/api/resumes/{resume_id}/activate")
    def activate(resume_id: int, auto_configure: bool = True):
        eng = engine()
        resume = storage.activate_resume(eng, resume_id)
        if not resume:
            raise HTTPException(404, "Resume not found")
        configured = {}
        if auto_configure:
            queries = resume_parser.suggest_queries(resume.get("raw_text") or "", resume["skills"])
            configured = storage.configure_from_resume(eng, None, queries, resume.get("experience_years"))
        resume.pop("raw_text", None)
        return {"resume": resume, "configured": configured}

    @app.get("/api/resumes/{resume_id}/download")
    def download_resume(resume_id: int):
        resume = storage.get_resume(engine(), resume_id)
        if not resume or not Path(resume["file_path"]).exists():
            raise HTTPException(404, "Resume file not found")
        return FileResponse(resume["file_path"], media_type="application/pdf", filename=resume["filename"])

    # ---------------------------------------------------------------- scraping
    @app.post("/api/scrape")
    def start_scrape(request: ScrapeRequest):
        eng = engine()
        try:
            params = runner.resolve_params(eng, request.model_dump())
            current_manager().start(eng, params)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except RuntimeError as exc:
            raise HTTPException(409, str(exc))
        return {"started": True, "params": params}

    @app.post("/api/scrape/stop")
    def stop_scrape():
        m = current_manager()
        if not m.status()["running"]:
            return {"stopping": False}
        m.stop()
        return {"stopping": True}

    @app.post("/api/browser/login")
    def browser_login(body: BrowserLoginRequest | None = None):
        eng = engine()
        sources = (body.sources if body and body.sources is not None
                   else (storage.get_config(eng, "search", {}) or {}).get("sources"))
        try:
            current_manager().open_sign_in(sources=sources)
        except RuntimeError as exc:
            raise HTTPException(409, str(exc))
        return {"opened": True}

    @app.get("/api/browser/status")
    def browser_status():
        return {"sessions": browser.account_session_status(profile_dir=current_profile_dir())}

    @app.get("/api/scrape/status")
    def scrape_status():
        return current_manager().status()

    @app.get("/api/scrape/events")
    async def scrape_events(request: Request, after: int = 0, once: bool = False):
        """Server-Sent Events: each scraper event as JSON; `once=1` returns what is buffered and closes."""
        last = int(request.headers.get("last-event-id") or after)
        manager = current_manager()

        async def stream():
            nonlocal last
            idle = 0.0
            while True:
                for event in manager.events_after(last):
                    last = event["seq"]
                    yield f"id: {event['seq']}\ndata: {json.dumps(event)}\n\n"
                    idle = 0.0
                if once or await request.is_disconnected():
                    break
                await asyncio.sleep(0.5)
                idle += 0.5
                if idle >= 15:
                    yield ": keep-alive\n\n"
                    idle = 0.0

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ---------------------------------------------------------------- hiring posts
    @app.get("/api/posts")
    def list_posts(date: str = Query("all"), contact: str = "", status: str = "", q: str = "",
                   view: str = "actionable", page: int = 1, page_size: int = storage.PAGE_SIZE):
        try:
            return storage.query_posts(engine(), _post_filters(date, contact, status, q, view), page, page_size)
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @app.get("/api/posts/meta")
    def posts_meta():
        eng = engine()
        search = storage.get_config(eng, "search", {}) or {}
        return {"kpis": storage.post_kpis(eng), "dates": storage.list_post_dates(eng),
                "today": date.today().isoformat(), "queries": search.get("queries", []),
                "default_total": runner.POSTS_DEFAULT_TOTAL, "ocr": contacts.ocr_available()}

    @app.get("/api/posts/export")
    def export_posts(format: str = "xlsx", date: str = Query("all"), contact: str = "", status: str = "",
                     q: str = "", view: str = "actionable"):
        filters = _post_filters(date, contact, status, q, view)
        stamp = f"{datetime.now():%Y%m%d_%H%M}"
        try:
            if format == "json":
                records = storage.export_posts_json(engine(), filters)
                return Response(json.dumps(records, ensure_ascii=False, indent=2), media_type="application/json",
                                headers={"Content-Disposition": f'attachment; filename="hiring_posts_{stamp}.json"',
                                         "X-Row-Count": str(len(records))})
            if format != "xlsx":
                raise ValueError("format must be xlsx or json")
            data, rows = storage.export_posts_excel_bytes(engine(), filters)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="hiring_posts_{stamp}.xlsx"',
                                 "X-Row-Count": str(rows)})

    @app.post("/api/posts/scrape")
    def start_posts_scrape(request: PostsScrapeRequest):
        eng = engine()
        try:
            params = runner.resolve_posts_params(eng, request.model_dump())
            current_manager().start(eng, params, kind="posts")
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except RuntimeError as exc:
            raise HTTPException(409, str(exc))
        return {"started": True, "params": params}

    @app.get("/api/posts/{post_id}")
    def post_detail(post_id: int):
        post = storage.get_post(engine(), post_id)
        if not post:
            raise HTTPException(404, "Post not found")
        return post

    @app.patch("/api/posts/{post_id}")
    def edit_post(post_id: int, update: PostUpdate):
        try:
            post = storage.update_post(engine(), post_id, update.status, update.notes)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        if not post:
            raise HTTPException(404, "Post not found")
        return post

    @app.post("/api/posts/{post_id}/outreach")
    def post_outreach(post_id: int, body: OutreachRequest | None = None):
        req = body or OutreachRequest()
        result = tailoring.generate_post_outreach(engine(), post_id, tone=req.tone, use_ai=req.use_ai)
        if not result:
            raise HTTPException(404, "Post not found")
        return result

    @app.get("/api/runs")
    def runs(limit: int = 50):
        return storage.list_runs(engine(), limit)

    # ---------------------------------------------------------------- pipeline & reminders
    @app.get("/api/pipeline/export")
    def export_pipeline(stage: str = "", q: str = ""):
        try:
            data, rows = pipeline.export_pipeline_excel_bytes(engine(), stage=stage, q=q)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        stamp = f"{datetime.now():%Y%m%d_%H%M}"
        return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="pipeline_{stamp}.xlsx"',
                                 "X-Row-Count": str(rows)})

    @app.get("/api/pipeline")
    def get_pipeline(stage: str = "", q: str = ""):
        try:
            return pipeline.query_pipeline(engine(), stage=stage, q=q)
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @app.patch("/api/jobs/{job_id}/pipeline")
    def edit_job_pipeline(job_id: int, body: PipelineUpdate):
        try:
            job = pipeline.update_job_pipeline(
                engine(), job_id,
                pipeline_stage=body.pipeline_stage,
                notes=body.notes,
                follow_up_at=body.follow_up_at,
                interview_at=body.interview_at,
                salary_text=body.salary_text,
                contact_person=body.contact_person,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        if not job:
            raise HTTPException(404, "Job not found")
        job.pop("description", None)
        return job

    @app.get("/api/reminders")
    def list_reminders(include_done: bool = False, job_id: int | None = None):
        return pipeline.list_reminders(engine(), include_done=include_done, job_id=job_id)

    @app.post("/api/reminders")
    def add_reminder(body: ReminderCreate):
        try:
            return pipeline.create_reminder(
                engine(), body.title, body.due_at,
                job_id=body.job_id, post_id=body.post_id,
                reminder_type=body.reminder_type, notes=body.notes,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @app.patch("/api/reminders/{reminder_id}")
    def edit_reminder(reminder_id: int, body: ReminderUpdate):
        try:
            rem = pipeline.update_reminder(
                engine(), reminder_id,
                is_done=body.is_done, due_at=body.due_at, title=body.title,
                reminder_type=body.reminder_type, notes=body.notes, snooze_days=body.snooze_days,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        if not rem:
            raise HTTPException(404, "Reminder not found")
        return rem

    @app.delete("/api/reminders/{reminder_id}")
    def remove_reminder(reminder_id: int):
        if not pipeline.delete_reminder(engine(), reminder_id):
            raise HTTPException(404, "Reminder not found")
        return {"deleted": True}

    # ---------------------------------------------------------------- tailoring (resume + cover letter)
    @app.post("/api/jobs/{job_id}/tailor")
    def tailor_job(job_id: int, body: TailorRequest):
        doc = tailoring.generate_and_save(engine(), job_id, resume_id=body.resume_id,
                                          tone=body.tone, use_ai=body.use_ai)
        if not doc:
            raise HTTPException(404, "Job not found")
        return doc

    @app.get("/api/jobs/{job_id}/tailored")
    def list_tailored(job_id: int):
        return tailoring.list_tailored_for_job(engine(), job_id)

    @app.put("/api/tailored/{doc_id}")
    def save_tailored(doc_id: int, body: TailorUpdate):
        doc = tailoring.update_tailored_doc(
            engine(), doc_id,
            cover_letter=body.cover_letter,
            resume_summary=body.resume_summary,
            tailored_bullets=body.tailored_bullets,
        )
        if not doc:
            raise HTTPException(404, "Tailored document not found")
        return doc

    @app.get("/api/tailored/{doc_id}/download")
    def download_tailored(doc_id: int, format: str = "pdf"):
        eng = engine()
        doc = tailoring.get_tailored_doc(eng, doc_id)
        if not doc:
            raise HTTPException(404, "Tailored document not found")
        slug = re.sub(r"[^a-z0-9]+", "_", (doc.get("title") or "cover_letter").lower()).strip("_")[:48] or "tailored"
        if format == "txt":
            data = tailoring.export_tailored_txt(doc)
            return Response(data, media_type="text/plain; charset=utf-8",
                            headers={"Content-Disposition": f'attachment; filename="{slug}.txt"'})
        if format == "pdf":
            data = tailoring.export_tailored_pdf(doc)
            return Response(data, media_type="application/pdf",
                            headers={"Content-Disposition": f'attachment; filename="{slug}_cover_letter.pdf"'})
        if format == "resume_pdf":
            resume = storage.active_resume(eng)
            candidate = storage.get_config(eng, "candidate", {}) or {}
            data = tailoring.export_tailored_resume_pdf(doc, resume=resume, candidate=candidate)
            return Response(data, media_type="application/pdf",
                            headers={"Content-Disposition": f'attachment; filename="{slug}_resume.pdf"'})
        raise HTTPException(400, "format must be pdf, resume_pdf, or txt")

    @app.post("/api/jobs/{job_id}/interview-prep")
    def job_interview_prep(job_id: int, body: InterviewPrepRequest | None = None):
        req = body or InterviewPrepRequest()
        pack = tailoring.generate_interview_prep(engine(), job_id, use_ai=req.use_ai)
        if not pack:
            raise HTTPException(404, "Job not found")
        return pack

    # ---------------------------------------------------------------- portfolio & notifications
    @app.get("/api/portfolio")
    def get_portfolio():
        return portfolio.build_portfolio(engine())

    @app.put("/api/portfolio")
    def update_portfolio(body: PortfolioUpdateRequest):
        return portfolio.save_portfolio_overrides(engine(), body.model_dump(exclude_none=False))

    @app.delete("/api/portfolio")
    def reset_portfolio():
        return portfolio.reset_portfolio_overrides(engine())

    @app.get("/api/portfolio/export")
    def export_portfolio():
        data = portfolio.build_portfolio(engine())
        html = portfolio.export_portfolio_html(data)
        slug = re.sub(r"[^a-z0-9]+", "_", (data.get("name") or "portfolio").lower()).strip("_")[:40] or "portfolio"
        return Response(html, media_type="text/html; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{slug}_portfolio.html"'})

    @app.post("/api/notifications/test")
    def test_notifications(body: NotificationTestRequest | None = None):
        req = body or NotificationTestRequest()
        sent = notifications.send_alert(engine(), req.title, req.message)
        return {"sent": sent}

    @app.post("/api/notifications/telegram/detect")
    def detect_telegram_chat(body: TelegramDetectRequest):
        try:
            return notifications.detect_telegram_chat_id(body.bot_token)
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    # ---------------------------------------------------------------- scheduled searches
    @app.get("/api/schedules")
    def get_schedules():
        return scheduler.list_schedules(engine())

    @app.post("/api/schedules")
    def add_schedule(body: ScheduleCreate):
        try:
            return scheduler.create_schedule(
                engine(), body.name, kind=body.kind, frequency=body.frequency,
                time_of_day=body.time_of_day, day_of_week=body.day_of_week,
                interval_minutes=body.interval_minutes, params=body.params, enabled=body.enabled,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @app.patch("/api/schedules/{schedule_id}")
    def edit_schedule(schedule_id: int, body: ScheduleUpdate):
        try:
            sched = scheduler.update_schedule(
                engine(), schedule_id, name=body.name, kind=body.kind, frequency=body.frequency,
                time_of_day=body.time_of_day, day_of_week=body.day_of_week,
                interval_minutes=body.interval_minutes, params=body.params, enabled=body.enabled,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        if not sched:
            raise HTTPException(404, "Schedule not found")
        return sched

    @app.delete("/api/schedules/{schedule_id}")
    def remove_schedule(schedule_id: int):
        if not scheduler.delete_schedule(engine(), schedule_id):
            raise HTTPException(404, "Schedule not found")
        return {"deleted": True}

    @app.post("/api/schedules/{schedule_id}/run")
    def run_schedule_now(schedule_id: int):
        try:
            sched, params = scheduler.trigger_schedule(engine(), current_manager(), schedule_id)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except RuntimeError as exc:
            raise HTTPException(409, str(exc))
        if not sched:
            raise HTTPException(404, "Schedule not found")
        return {"started": True, "schedule": sched, "params": params}

    # ---------------------------------------------------------------- web application assistant
    @app.post("/api/apply/start")
    def start_apply_assistant(body: ApplyStartRequest):
        eng = engine()
        try:
            profile = assistant.build_web_profile(eng)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        max_daily = 25
        already_today = storage.applied_today_count(eng)
        if body.auto_submit and already_today >= max_daily:
            raise HTTPException(400, f"Daily auto-submit cap ({max_daily}) already reached today")
        if body.job_ids:
            placeholders = ", ".join("?" for _ in body.job_ids)
            rows = eng.fetchall(f"SELECT * FROM jobs WHERE id IN ({placeholders})", list(body.job_ids))
            by_id = {r["id"]: r for r in rows}
            jobs = [by_id[jid] for jid in body.job_ids if jid in by_id]
        else:
            cap = max(1, min(25, body.limit))
            if body.auto_submit:
                cap = min(cap, max(1, max_daily - already_today))
            jobs = storage.apply_queue(eng, sources=body.sources, limit=cap, min_score=max(0, min(100, body.min_score)))
        if not jobs:
            raise HTTPException(400, "No eligible jobs selected for the application assistant")
        try:
            current_manager().start_apply(eng, jobs, profile, auto_submit=body.auto_submit)
        except RuntimeError as exc:
            raise HTTPException(409, str(exc))
        return {"started": True, "count": len(jobs), "job_ids": [j["id"] for j in jobs]}

    @app.post("/api/apply/respond")
    def respond_apply_assistant(body: ApplyRespondRequest):
        try:
            current_manager().respond_apply(body.model_dump())
        except RuntimeError as exc:
            raise HTTPException(409, str(exc))
        return {"accepted": True}

    @app.post("/api/apply/stop")
    def stop_apply_assistant():
        m = current_manager()
        st = m.status()
        if not st["running"] or st.get("kind") != "apply":
            return {"stopping": False}
        m.stop()
        return {"stopping": True}

    @app.get("/api/apply/status")
    def apply_status():
        return current_manager().status()

    # ---------------------------------------------------------------- analytics
    @app.get("/api/analytics")
    def get_analytics(days: int = 30):
        return analytics.compute_analytics(engine(), days=days)

    return app


app = create_app(start_scheduler=True)


def _wait_for_thread(manager, timeout=10):
    """Test helper: wait for a background run to finish."""
    deadline = time.time() + timeout
    while (manager.status()["running"] or manager.status()["browser_open"]) and time.time() < deadline:
        time.sleep(0.05)
