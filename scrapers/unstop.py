"""Unstop.com jobs scraper (Playwright, shared persistent browser_profile/).

Opens Unstop in its own browser tab, checks title/experience/seen-cache before
opening detail pages, and pauses cleanly via check_access() on any login/CAPTCHA wall.
"""

import html
import re
from datetime import datetime, timezone
from urllib.parse import quote_plus

from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from core.browser import AccessRestricted, StopRequested, check_access
from core.matcher import card_experience_range, evaluate_job, range_too_senior, title_skip_reason
from scrapers import ScrapeContext, human_pause, report_result

SITE = "Unstop"
CARD = 'a[href*="/jobs/"], [class*="single_profile"], [class*="opportunity-card"]'
DESCRIPTION = '[class*="job-desc"], [class*="description"], main'
MAX_PAGES = 3
_TAG_RE = re.compile(r"<[^>]+>")

_CARDS_JS = r"""
() => {
    const links = Array.from(document.querySelectorAll('a[href*="/jobs/"]'));
    const seen = new Set();
    const out = [];
    for (const a of links) {
        const href = a.href || "";
        if (!href || seen.has(href) || /\/jobs\/?(\?|$)/.test(href)) continue;
        seen.add(href);
        const card = a.closest('[class*="single_profile"], [class*="card"], article, li') || a;
        const lines = (card.innerText || "").split("\n").map(s => s.trim()).filter(Boolean);
        const titleEl = card.querySelector("h2, h3, [class*='title']");
        const title = (titleEl ? titleEl.innerText.trim() : "") || lines[0] || "";
        const companyEl = card.querySelector("[class*='org'], [class*='company']");
        const company = (companyEl ? companyEl.innerText.trim() : "") || lines[1] || "";
        const locEl = card.querySelector("[class*='loc']");
        out.push({
            title,
            company,
            location: locEl ? locEl.innerText.trim() : "",
            job_url: href.split("?")[0],
            posted_text: "",
            experience: "",
            description: "",
        });
    }
    return out;
}
"""


def _strip_html(raw):
    text = re.sub(r"<(br|p|div|li|h[1-6])\b[^>]*>", "\n", raw or "", flags=re.IGNORECASE)
    text = _TAG_RE.sub(" ", text)
    text = html.unescape(text)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def search_url(query, opts, page_number=1):
    url = f"https://unstop.com/jobs?searchTerm={quote_plus(query)}"
    if page_number > 1:
        url += f"&page={page_number}"
    return url


def api_url(query, page_number=1):
    return (
        f"https://unstop.com/api/public/opportunity/search-result"
        f"?opportunity=jobs&searchTerm={quote_plus(query)}&page={page_number}&per_page=20"
    )


def is_recent(updated_at, days, now=None):
    if not updated_at:
        return True
    try:
        dt = datetime.fromisoformat(str(updated_at).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now = now or datetime.now(timezone.utc)
        return (now - dt).total_seconds() / 86400.0 <= max(1, int(days)) + 0.5
    except ValueError:
        return True


def parse_api_item(item):
    """Normalize one Unstop search-result JSON item into a card dict."""
    seo = (item.get("seo_url") or item.get("public_url") or "").strip()
    if seo and not seo.startswith("http"):
        seo = f"https://unstop.com/{seo.lstrip('/')}"
    elif not seo and item.get("id"):
        seo = f"https://unstop.com/jobs/{item['id']}"
    org = item.get("organisation") or {}
    company = (org.get("name") or item.get("company_name") or "").strip()
    locs = item.get("job_detail", {}).get("locations") if isinstance(item.get("job_detail"), dict) else None
    location = ", ".join(str(x) for x in locs) if isinstance(locs, list) and locs else (item.get("city") or "")
    skills = [s.get("skill_name") or s.get("name") or "" for s in (item.get("required_skills") or []) if isinstance(s, dict)]
    skills_line = f"Skills: {', '.join(s for s in skills if s)}\n" if any(skills) else ""
    desc = _strip_html(item.get("details") or item.get("description") or "")
    exp_min = (item.get("job_detail") or {}).get("min_experience") if isinstance(item.get("job_detail"), dict) else None
    exp_max = (item.get("job_detail") or {}).get("max_experience") if isinstance(item.get("job_detail"), dict) else None
    exp_text = f"{exp_min}-{exp_max} yrs" if exp_min is not None and exp_max is not None else ""
    return {
        "title": (item.get("title") or "").strip(),
        "company": company,
        "location": str(location).strip(),
        "job_url": seo,
        "posted_text": (item.get("updated_at") or item.get("start_date") or "")[:10],
        "experience": exp_text,
        "description": f"{skills_line}{desc}".strip(),
    }


def card_skip_reason(ctx, card):
    if not card.get("title") or not card.get("job_url"):
        return "unreadable card"
    reason = title_skip_reason(card["title"], ctx.opts.allow_intern, ctx.rules)
    if reason:
        return reason
    if card.get("posted_text") and not is_recent(card["posted_text"], ctx.opts.days):
        return f"older than {ctx.opts.days}d"
    years = card_experience_range(card.get("experience") or card.get("description") or "")
    if years and years[0] > ctx.opts.exp:
        return f"needs {years[0]}+ yrs"
    if years and range_too_senior(years[0], years[1], ctx.opts.exp):
        return f"mid-senior range {years[0]}-{years[1]} yrs"
    if ctx.seen.seen(job_url=card["job_url"], title=card["title"], company=card.get("company")):
        return "already seen"
    return None


async def read_cards(page, query, page_number):
    """Fetch cards via Unstop's search JSON inside the browser session, else scrape rendered DOM."""
    try:
        resp = await page.request.get(api_url(query, page_number), timeout=12000)
        if resp.ok:
            data = await resp.json()
            items = ((data.get("data") or {}).get("data") or []) if isinstance(data, dict) else []
            if items:
                return [parse_api_item(item) for item in items]
    except Exception:  # noqa: BLE001 - fall back to DOM scraping
        pass
    try:
        await page.locator(CARD).first.wait_for(state="visible", timeout=12000)
    except PlaywrightTimeoutError:
        return []
    return await page.evaluate(_CARDS_JS)


async def read_job_page(page, job_url):
    await page.goto(job_url, wait_until="domcontentloaded")
    await check_access(page, SITE)
    desc = page.locator(DESCRIPTION).first
    try:
        await desc.wait_for(state="visible", timeout=10000)
        text = (await desc.inner_text()).strip()
    except PlaywrightTimeoutError:
        text = ""
    return text


async def scrape_query(page, ctx, query, limit):
    saved = 0
    for page_number in range(1, MAX_PAGES + 1):
        await page.goto(search_url(query, ctx.opts, page_number), wait_until="domcontentloaded")
        await check_access(page, SITE)
        cards = await read_cards(page, query, page_number)
        if not cards:
            break
        todo = []
        for card in cards:
            reason = card_skip_reason(ctx, card)
            if reason:
                print(f"  skip: {card['title'][:60]} [{reason}]")
            else:
                todo.append(card)
        print(f"[{SITE}] {query!r} page {page_number}: {len(cards)} cards, {len(todo)} to evaluate")
        await ctx.emit("progress", f"[{SITE}] '{query}' page {page_number}: {len(cards)} cards, {len(todo)} to check")
        for card in todo:
            if saved >= limit or ctx.stopped():
                return saved
            description = card.get("description") or ""
            if len(description) < 80:
                try:
                    description = await read_job_page(page, card["job_url"]) or description
                except AccessRestricted:
                    raise
                except Exception as error:  # noqa: BLE001
                    print(f"  [{SITE}] could not read {card['job_url']}: {error}")
            exp_line = f"Experience: {card['experience']}\n" if card.get("experience") else ""
            job = evaluate_job({
                "source": "unstop",
                "title": card["title"],
                "company": card.get("company") or "",
                "location": card.get("location") or "",
                "job_url": card["job_url"],
                "search_query": query,
                "posted_text": card.get("posted_text") or "",
                "apply_type": "Unstop",
                "description": f"{exp_line}{description}",
            }, ctx.opts.exp, ctx.rules)
            saved_relevant = ctx.save(job)
            saved += saved_relevant
            await report_result(ctx, SITE, job, saved_relevant)
            await human_pause()
        if saved >= limit or ctx.stopped():
            break
    return saved


async def scrape(page, ctx, queries, limit):
    """Scrape Unstop for every query. Returns relevant new jobs saved (<= limit)."""
    ctx = ctx or ScrapeContext()
    total = 0
    for query in queries:
        if total >= limit or ctx.stopped():
            break
        for _attempt in range(3):
            try:
                total += await scrape_query(page, ctx, query, limit - total)
                break
            except StopRequested:
                return total
            except AccessRestricted as error:
                await ctx.wait_until_clear(page, SITE, error)
            except Exception as error:  # noqa: BLE001
                print(f"[{SITE}] query {query!r} stopped with error: {error}")
                await ctx.emit("error", f"[{SITE}] query '{query}' stopped: {error}")
                break
    print(f"[{SITE}] relevant new jobs: {total}")
    return total
