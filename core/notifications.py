"""Webhook & Telegram notifications for strong matches and end-of-search summaries."""

import httpx

from core import storage

_TG_MAX = 3900


def detect_telegram_chat_id(bot_token, transport=None):
    """Fetch the most recent sender chat_id from Telegram getUpdates for `bot_token`."""
    token = (bot_token or "").strip()
    if not token:
        raise ValueError("Enter your Telegram Bot Token first")
    url = f"https://api.telegram.org/bot{token}/getUpdates"
    with httpx.Client(transport=transport, timeout=10.0) as client:
        resp = client.get(url, params={"limit": 20})
        data = resp.json() if resp.content else {}
    if not resp.is_success or not data.get("ok"):
        desc = data.get("description") or f"HTTP {resp.status_code}"
        raise ValueError(f"Telegram API error: {desc}")
    for upd in reversed(data.get("result") or []):
        msg = upd.get("message") or upd.get("channel_post") or upd.get("edited_message") or {}
        chat = msg.get("chat") or {}
        if chat.get("id") is not None:
            who = " ".join(p for p in (chat.get("first_name"), chat.get("last_name")) if p) or chat.get("title") or chat.get("username") or "Telegram Chat"
            return {"chat_id": str(chat["id"]), "name": who, "username": chat.get("username") or ""}
    raise ValueError("No messages found yet. Open your bot in Telegram, press Start or send 'hi', then click Detect Chat ID again.")


def send_alert(engine, title, message, transport=None):
    """Best-effort notification via configured Webhook URL and/or Telegram Bot. Returns {channel: bool}."""
    cfg = storage.get_config(engine, "notifications", {}) or {}
    results = {}
    full_text = f"{title}\n\n{message}".strip() if title else (message or "").strip()
    webhook = (cfg.get("webhook_url") or "").strip()
    tg_token = (cfg.get("telegram_bot_token") or "").strip()
    tg_chat = (cfg.get("telegram_chat_id") or "").strip()

    if not webhook and not (tg_token and tg_chat):
        return results

    try:
        with httpx.Client(transport=transport, timeout=10.0) as client:
            if webhook:
                try:
                    resp = client.post(webhook, json={"title": title, "text": full_text, "message": message})
                    results["webhook"] = 200 <= resp.status_code < 300
                except Exception:  # noqa: BLE001
                    results["webhook"] = False
            if tg_token and tg_chat:
                try:
                    url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
                    chunks = [full_text[i:i + _TG_MAX] for i in range(0, max(1, len(full_text)), _TG_MAX)]
                    ok_all = True
                    for chunk in chunks:
                        resp = client.post(url, json={
                            "chat_id": tg_chat,
                            "text": chunk,
                            "disable_web_page_preview": True,
                        })
                        if not (200 <= resp.status_code < 300):
                            ok_all = False
                    results["telegram"] = ok_all
                except Exception:  # noqa: BLE001
                    results["telegram"] = False
    except Exception:  # noqa: BLE001
        pass
    return results


def _recent_jobs_for_run(engine, run_id, limit):
    if engine is None or limit <= 0:
        return []
    if run_id:
        rows = engine.fetchall(
            "SELECT id, title, company, location, source, match_score, resume_fit, job_url "
            "FROM jobs WHERE run_id = ? AND apply_status = 'NEW' "
            "ORDER BY match_score DESC, id DESC LIMIT ?",
            (run_id, max(1, min(15, limit))),
        )
        if rows:
            return rows
    return engine.fetchall(
        "SELECT id, title, company, location, source, match_score, resume_fit, job_url "
        "FROM jobs WHERE apply_status = 'NEW' ORDER BY id DESC LIMIT ?",
        (max(1, min(10, limit)),),
    )


def _recent_posts_for_run(engine, run_id, limit):
    if engine is None or limit <= 0:
        return []
    return engine.fetchall(
        "SELECT id, detected_role, author_name, primary_email, primary_phone, match_score, post_url "
        "FROM hiring_posts ORDER BY id DESC LIMIT ?",
        (max(1, min(10, limit)),),
    )


def format_run_summary(engine, kind, summary, params=None):
    """Build (title, body) summarizing a finished search or apply session for Telegram / webhooks."""
    status = str((summary or {}).get("status") or "COMPLETED").capitalize()
    saved = int((summary or {}).get("saved") or 0)
    filtered = int((summary or {}).get("filtered") or 0)
    target = int((summary or {}).get("target") or 0)
    by_src = (summary or {}).get("by_source") or {}
    params = params or {}

    if kind == "apply":
        title = f"Job Seeker — Apply Assistant {status}"
        body = str((summary or {}).get("summary") or f"{saved} applied, {filtered} skipped/failed.")
        return title, body

    if kind == "posts":
        title = f"Job Seeker — Hiring Posts {status} ({saved}/{target} new)"
        lines = [f"Collected {saved} new hiring post(s), {filtered} filtered."]
        if params.get("queries"):
            lines.append(f"Queries: {', '.join(params['queries'][:5])}")
        posts = _recent_posts_for_run(engine, (summary or {}).get("run_id"), min(8, saved))
        if posts:
            lines.append("")
            lines.append("Top Hiring Posts:")
            for i, p in enumerate(posts, 1):
                contact = p.get("primary_email") or p.get("primary_phone") or "no direct contact"
                lines.append(f"{i}. {p.get('detected_role') or 'Hiring'} — {p.get('author_name') or 'Recruiter'} ({p.get('match_score') or 0}% · {contact})")
                if p.get("post_url"):
                    lines.append(f"   {p['post_url']}")
        return title, "\n".join(lines)

    # Default: job search
    title = f"Job Seeker — Job Search {status} ({saved}/{target} new jobs)"
    lines = []
    if by_src:
        src_parts = ", ".join(f"{s.title()}: {cnt}" for s, cnt in by_src.items())
        lines.append(f"Sources: {src_parts} ({filtered} filtered)")
    if params.get("queries"):
        loc = f" in {params['location']}" if params.get("location") else ""
        lines.append(f"Search: {', '.join(params['queries'][:5])}{loc}")
    if (summary or {}).get("error"):
        lines.append(f"Note: {summary['error']}")

    jobs = _recent_jobs_for_run(engine, (summary or {}).get("run_id"), min(10, saved))
    if jobs:
        lines.append("")
        lines.append(f"Top {len(jobs)} Found Jobs:")
        for i, j in enumerate(jobs, 1):
            comp = f" @ {j['company']}" if j.get("company") else ""
            loc = f" · {j['location']}" if j.get("location") else ""
            src = (j.get("source") or "").upper()
            lines.append(f"{i}. {j.get('title')}{comp}{loc} — {j.get('match_score') or 0}% [{src}]")
            if j.get("job_url"):
                lines.append(f"   {j['job_url']}")
        if saved > len(jobs):
            lines.append(f"\n...and {saved - len(jobs)} more job(s) ready in Job Seeker.")
    elif saved == 0:
        lines.append("No new matching jobs saved this run.")

    return title, "\n".join(lines)


def notify_run_finished(engine, kind, summary, params=None, transport=None):
    """Automatically send end-of-search summary to Telegram/webhook when enabled."""
    if engine is None:
        return {}
    cfg = storage.get_config(engine, "notifications", {}) or {}
    if not cfg.get("telegram_on_run_end", True) and not cfg.get("webhook_url"):
        return {}
    if not (cfg.get("webhook_url") or (cfg.get("telegram_bot_token") and cfg.get("telegram_chat_id"))):
        return {}
    title, body = format_run_summary(engine, kind, summary, params=params)
    return send_alert(engine, title, body, transport=transport)
