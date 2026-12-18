"""Application pipeline stages and follow-up / interview reminders."""

import io
from datetime import date, datetime, timedelta

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from core import storage

PIPELINE_STAGES = ("DISCOVERED", "SHORTLISTED", "APPLIED", "SCREENING", "INTERVIEW", "OFFER", "REJECTED")
BOARD_STAGES = ("SHORTLISTED", "APPLIED", "SCREENING", "INTERVIEW", "OFFER", "REJECTED")
REMINDER_TYPES = ("follow_up", "interview", "deadline", "custom")

_PIPELINE_COLUMNS = (
    "id, source, title, company, location, job_url, match_score, resume_fit, "
    "matched_skills, apply_status, applied_at, scraped_date, posted_text, apply_type, "
    "notes, pipeline_stage, follow_up_at, interview_at, salary_text, contact_person, stage_updated_at"
)


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _normalize_due(due_at):
    """Accept YYYY-MM-DD or YYYY-MM-DD HH:MM[:SS] and return YYYY-MM-DD HH:MM:SS."""
    raw = (due_at or "").strip().replace("T", " ")
    if not raw:
        raise ValueError("due_at is required")
    if len(raw) == 10:
        date.fromisoformat(raw)
        return f"{raw} 09:00:00"
    if len(raw) == 16:
        datetime.strptime(raw, "%Y-%m-%d %H:%M")
        return f"{raw}:00"
    datetime.strptime(raw[:19], "%Y-%m-%d %H:%M:%S")
    return raw[:19]


def update_job_pipeline(engine, job_id, pipeline_stage=None, notes=None, follow_up_at=None,
                        interview_at=None, salary_text=None, contact_person=None):
    """Move a job to a pipeline stage and/or update pipeline metadata; keeps apply_status in sync."""
    existing = storage.get_job(engine, job_id)
    if not existing:
        return None
    values = {}
    if pipeline_stage is not None:
        stage = pipeline_stage.strip().upper()
        if stage not in PIPELINE_STAGES:
            raise ValueError(f"Unknown pipeline stage: {pipeline_stage}")
        values["pipeline_stage"] = stage
        values["stage_updated_at"] = _now()
        if stage in ("APPLIED", "SCREENING", "INTERVIEW", "OFFER"):
            values["apply_status"] = "APPLIED"
            if not existing.get("applied_at"):
                values["applied_at"] = _now()
        elif stage in ("DISCOVERED", "SHORTLISTED"):
            if existing.get("apply_status") in ("APPLIED", "SKIPPED"):
                values["apply_status"] = "NEW"
                values["applied_at"] = None
        elif stage == "REJECTED":
            values["apply_status"] = "APPLIED" if existing.get("applied_at") else "SKIPPED"
    if notes is not None:
        values["notes"] = notes
    if follow_up_at is not None:
        values["follow_up_at"] = _normalize_due(follow_up_at) if follow_up_at.strip() else None
    if interview_at is not None:
        values["interview_at"] = _normalize_due(interview_at) if interview_at.strip() else None
    if salary_text is not None:
        values["salary_text"] = salary_text.strip()[:128]
    if contact_person is not None:
        values["contact_person"] = contact_person.strip()[:255]
    if values:
        assignments = ", ".join(f"{col} = ?" for col in values)
        engine.execute(f"UPDATE jobs SET {assignments} WHERE id = ?", [*values.values(), job_id])
    return storage.get_job(engine, job_id)


def query_pipeline(engine, stage="", q=""):
    """Return pipeline board jobs, counts per stage, and upcoming reminders per job."""
    placeholders = ", ".join("?" for _ in BOARD_STAGES)
    counts_rows = engine.fetchall(
        f"SELECT pipeline_stage, COUNT(*) AS n FROM jobs WHERE pipeline_stage IN ({placeholders}) "
        "GROUP BY pipeline_stage",
        list(BOARD_STAGES),
    )
    counts = {s: 0 for s in BOARD_STAGES}
    for row in counts_rows:
        counts[row["pipeline_stage"]] = row["n"]

    clauses = [f"pipeline_stage IN ({placeholders})"]
    params = list(BOARD_STAGES)
    if stage:
        stage_u = stage.strip().upper()
        if stage_u not in PIPELINE_STAGES:
            raise ValueError(f"Unknown pipeline stage: {stage}")
        clauses = ["pipeline_stage = ?"]
        params = [stage_u]
    if (q or "").strip():
        like = f"%{q.strip().lower()}%"
        clauses.append("(LOWER(title) LIKE ? OR LOWER(company) LIKE ? OR LOWER(COALESCE(notes, '')) LIKE ?)")
        params.extend([like, like, like])

    where = " WHERE " + " AND ".join(clauses)
    order = "ORDER BY COALESCE(stage_updated_at, applied_at, scraped_at) DESC, match_score DESC, id DESC"
    items = engine.fetchall(f"SELECT {_PIPELINE_COLUMNS} FROM jobs{where} {order}", params)

    active_reminders = engine.fetchall(
        "SELECT id, job_id, title, reminder_type, due_at, is_done FROM reminders "
        "WHERE is_done = 0 AND job_id IS NOT NULL ORDER BY due_at ASC"
    )
    by_job = {}
    for rem in active_reminders:
        by_job.setdefault(rem["job_id"], []).append(rem)

    now_str = _now()
    today_end = f"{date.today().isoformat()} 23:59:59"
    for item in items:
        rems = by_job.get(item["id"], [])
        item["reminders"] = rems
        item["next_reminder"] = rems[0] if rems else None
        item["has_overdue"] = bool(rems and rems[0]["due_at"] < now_str)
        item["has_due_today"] = bool(rems and not item["has_overdue"] and rems[0]["due_at"] <= today_end)

    return {"stages": list(BOARD_STAGES), "counts": counts, "items": items, "total": len(items)}


# ============================================================
# REMINDERS
# ============================================================

def _enrich_reminder(row, now_str=None, today_str=None):
    if not row:
        return None
    item = dict(row)
    item["is_done"] = bool(item.get("is_done"))
    now_str = now_str or _now()
    today_str = today_str or date.today().isoformat()
    due = item.get("due_at") or ""
    item["is_overdue"] = (not item["is_done"]) and bool(due) and due < now_str
    item["is_due_today"] = (not item["is_done"]) and (not item["is_overdue"]) and due[:10] == today_str
    return item


def create_reminder(engine, title, due_at, job_id=None, post_id=None, reminder_type="follow_up", notes=None):
    title = (title or "").strip()[:255]
    if not title:
        raise ValueError("Reminder title is required")
    rtype = (reminder_type or "follow_up").strip().lower()
    if rtype not in REMINDER_TYPES:
        raise ValueError(f"Unknown reminder type: {reminder_type}")
    due_norm = _normalize_due(due_at)
    now = _now()
    _, rem_id = engine.execute(
        "INSERT INTO reminders (job_id, post_id, title, reminder_type, due_at, notes, is_done, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 0, ?)",
        (job_id, post_id, title, rtype, due_norm, notes, now),
    )
    if job_id and rtype == "follow_up":
        engine.execute("UPDATE jobs SET follow_up_at = ? WHERE id = ?", (due_norm, job_id))
    elif job_id and rtype == "interview":
        engine.execute("UPDATE jobs SET interview_at = ? WHERE id = ?", (due_norm, job_id))
    return get_reminder(engine, rem_id)


def get_reminder(engine, reminder_id):
    row = engine.fetchone(
        "SELECT r.*, j.title AS job_title, j.company AS job_company, j.pipeline_stage AS job_stage "
        "FROM reminders r LEFT JOIN jobs j ON j.id = r.job_id WHERE r.id = ?",
        (reminder_id,),
    )
    return _enrich_reminder(row)


def list_reminders(engine, include_done=False, job_id=None, post_id=None):
    clauses, params = [], []
    if not include_done:
        clauses.append("r.is_done = 0")
    if job_id is not None:
        clauses.append("r.job_id = ?")
        params.append(int(job_id))
    if post_id is not None:
        clauses.append("r.post_id = ?")
        params.append(int(post_id))
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = engine.fetchall(
        f"SELECT r.*, j.title AS job_title, j.company AS job_company, j.pipeline_stage AS job_stage "
        f"FROM reminders r LEFT JOIN jobs j ON j.id = r.job_id{where} "
        "ORDER BY r.is_done ASC, r.due_at ASC, r.id DESC",
        params,
    )
    now_str, today_str = _now(), date.today().isoformat()
    return [_enrich_reminder(r, now_str, today_str) for r in rows]


def update_reminder(engine, reminder_id, is_done=None, due_at=None, title=None, reminder_type=None,
                    notes=None, snooze_days=None):
    existing = get_reminder(engine, reminder_id)
    if not existing:
        return None
    values = {}
    if is_done is not None:
        values["is_done"] = 1 if is_done else 0
        values["completed_at"] = _now() if is_done else None
    if snooze_days is not None:
        base = datetime.strptime(existing["due_at"][:19], "%Y-%m-%d %H:%M:%S")
        base = max(base, datetime.now().replace(microsecond=0))
        values["due_at"] = (base + timedelta(days=int(snooze_days))).strftime("%Y-%m-%d %H:%M:%S")
    elif due_at is not None:
        values["due_at"] = _normalize_due(due_at)
    if title is not None:
        clean = title.strip()[:255]
        if not clean:
            raise ValueError("Reminder title cannot be empty")
        values["title"] = clean
    if reminder_type is not None:
        rtype = reminder_type.strip().lower()
        if rtype not in REMINDER_TYPES:
            raise ValueError(f"Unknown reminder type: {reminder_type}")
        values["reminder_type"] = rtype
    if notes is not None:
        values["notes"] = notes
    if values:
        assignments = ", ".join(f"{col} = ?" for col in values)
        engine.execute(f"UPDATE reminders SET {assignments} WHERE id = ?", [*values.values(), reminder_id])
    return get_reminder(engine, reminder_id)


def delete_reminder(engine, reminder_id):
    rowcount, _ = engine.execute("DELETE FROM reminders WHERE id = ?", (reminder_id,))
    return rowcount > 0


def due_reminders_count(engine, today=None):
    today = (today or date.today()).isoformat()
    return engine.scalar(
        "SELECT COUNT(*) FROM reminders WHERE is_done = 0 AND due_at <= ?",
        (f"{today} 23:59:59",),
    ) or 0


_PIPE_EXPORT_COLUMNS = [
    ("Stage", 14), ("Match %", 9), ("Job Title", 40), ("Company", 26), ("Location", 22),
    ("Source", 16), ("Salary / CTC", 16), ("Contact Person", 22), ("Applied At", 19),
    ("Follow Up", 19), ("Interview", 19), ("Next Reminder", 26), ("Notes", 34), ("Apply Link", 12),
]


def export_pipeline_excel_bytes(engine, stage="", q=""):
    """Build a formatted 'Pipeline' Excel workbook as bytes. Returns (bytes, row_count)."""
    data = query_pipeline(engine, stage=stage, q=q)
    items = data["items"]
    wb = Workbook()
    ws = wb.active
    ws.title = "Pipeline"
    ws.append([header for header, _ in _PIPE_EXPORT_COLUMNS])

    header_fill = PatternFill("solid", fgColor="1F4E78")
    header_font = Font(bold=True, color="FFFFFF")
    for col, (_, width) in enumerate(_PIPE_EXPORT_COLUMNS, 1):
        cell = ws.cell(row=1, column=col)
        cell.font, cell.fill = header_font, header_fill
        ws.column_dimensions[get_column_letter(col)].width = width

    for row_idx, j in enumerate(items, 2):
        rem = j.get("next_reminder")
        rem_txt = f"{rem['due_at'][:16]} ({rem['title']})" if rem else ""
        ws.append([
            j.get("pipeline_stage") or "",
            int(j.get("match_score") or 0),
            j.get("title") or "",
            j.get("company") or "",
            j.get("location") or "",
            j.get("source") or "",
            j.get("salary_text") or "",
            j.get("contact_person") or "",
            j.get("applied_at") or "",
            j.get("follow_up_at") or "",
            j.get("interview_at") or "",
            rem_txt,
            j.get("notes") or "",
            "Open" if j.get("job_url") else "",
        ])
        if j.get("job_url"):
            link = ws.cell(row=row_idx, column=len(_PIPE_EXPORT_COLUMNS))
            link.hyperlink = j["job_url"]
            link.font = Font(color="0563C1", underline="single")

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(_PIPE_EXPORT_COLUMNS))}{max(len(items) + 1, 1)}"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue(), len(items)
