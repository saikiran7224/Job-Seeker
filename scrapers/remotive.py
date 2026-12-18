"""Remotive public remote jobs API scraper (no browser required).

Queries https://remotive.com/api/remote-jobs?search=... via httpx, strips HTML,
checks freshness, applies title & experience filters, and scores against active skills.
"""

import html
import re
from datetime import datetime, timezone
from urllib.parse import quote_plus

import httpx

from core.matcher import evaluate_job, title_skip_reason
from scrapers import ScrapeContext, report_result

SITE = "Remotive"
API_URL = "https://remotive.com/api/remote-jobs"
_TAG_RE = re.compile(r"<[^>]+>")


def search_url(query):
    return f"{API_URL}?search={quote_plus(query)}&limit=50"


def strip_html(raw):
    text = re.sub(r"<(br|p|div|li|h[1-6])\b[^>]*>", "\n", raw or "", flags=re.IGNORECASE)
    text = _TAG_RE.sub(" ", text)
    text = html.unescape(text)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def is_recent(publication_date, days, now=None):
    """Check ISO publication_date against freshness window (`days`)."""
    if not publication_date:
        return True
    try:
        dt = datetime.fromisoformat(publication_date.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now = now or datetime.now(timezone.utc)
        age_days = (now - dt).total_seconds() / 86400.0
        return age_days <= max(1, int(days)) + 0.5
    except ValueError:
        return True


def posted_label(publication_date):
    if not publication_date:
        return ""
    try:
        dt = datetime.fromisoformat(publication_date.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        hours = max(0, int((datetime.now(timezone.utc) - dt).total_seconds() // 3600))
        if hours < 24:
            return f"{max(1, hours)}h ago"
        return f"{hours // 24}d ago"
    except ValueError:
        return publication_date[:10]


def card_skip_reason(ctx, item):
    title = (item.get("title") or "").strip()
    url = (item.get("url") or "").strip()
    if not title or not url:
        return "unreadable item"
    reason = title_skip_reason(title, ctx.opts.allow_intern, ctx.rules)
    if reason:
        return reason
    if not is_recent(item.get("publication_date"), ctx.opts.days):
        return f"older than {ctx.opts.days}d"
    if ctx.seen.seen(job_url=url, title=title, company=item.get("company_name")):
        return "already seen"
    return None


async def fetch_jobs(query, client=None):
    if client is not None:
        resp = await client.get(search_url(query), timeout=20.0)
        resp.raise_for_status()
        return resp.json().get("jobs", [])
    async with httpx.AsyncClient(headers={"User-Agent": "JobSeeker/1.0"}) as http:
        resp = await http.get(search_url(query), timeout=20.0)
        resp.raise_for_status()
        return resp.json().get("jobs", [])


async def scrape(page, ctx, queries, limit, client=None):
    """Fetch remote jobs from Remotive API (`page` may be None). Returns relevant new jobs saved."""
    ctx = ctx or ScrapeContext()
    total = 0
    for query in queries:
        if total >= limit or ctx.stopped():
            break
        try:
            items = await fetch_jobs(query, client=client)
        except Exception as error:  # noqa: BLE001
            print(f"[{SITE}] query {query!r} failed: {error}")
            await ctx.emit("error", f"[{SITE}] query '{query}' failed: {error}")
            continue
        await ctx.emit("progress", f"[{SITE}] '{query}': {len(items)} API result(s)")
        for item in items:
            if total >= limit or ctx.stopped():
                break
            if card_skip_reason(ctx, item):
                continue
            tags = ", ".join(item.get("tags") or [])
            desc = strip_html(item.get("description") or "")
            if tags:
                desc = f"Skills: {tags}\n{desc}"
            job = evaluate_job({
                "source": "remotive",
                "title": (item.get("title") or "").strip(),
                "company": (item.get("company_name") or "").strip(),
                "location": (item.get("candidate_required_location") or "Remote").strip(),
                "job_url": (item.get("url") or "").strip(),
                "search_query": query,
                "posted_text": posted_label(item.get("publication_date")),
                "apply_type": "Remote API",
                "salary_text": (item.get("salary") or "").strip(),
                "description": desc,
            }, ctx.opts.exp, ctx.rules)
            saved_relevant = ctx.save(job)
            total += saved_relevant
            await report_result(ctx, SITE, job, saved_relevant)
    print(f"[{SITE}] relevant new jobs: {total}")
    return total
