"""Job source scrapers: LinkedIn, Naukri, Google Jobs, optional Greenhouse/Lever/Ashby.

Every scraper receives a ScrapeContext: search options, DB-configured match rules,
the in-memory SeenCache, and the UI hooks (status callback + stop flag).
"""

import asyncio
import random
from dataclasses import dataclass, field

from core.browser import StopRequested, wait_for_user, wait_until_clear
from core.matcher import DEFAULT_RULES, MatchRules, apply_search_criteria
from core.storage import SeenCache, save_evaluated


@dataclass
class SearchOptions:
    """Search parameters shared by every scraper (from CLI / UI / app_config)."""
    days: int = 1
    exp: int = 2
    location: str = "India"
    allow_intern: bool = False
    strict_experience: bool = False      # only jobs that state a fitting experience range count
    min_salary: float = 0.0              # expected minimum annual CTC in LPA (0 = any)
    search_mode: str = "resume"          # "resume" (skills match) | "basic" (role + exp + location + salary)
    queries: tuple = ()


@dataclass
class ScrapeContext:
    """Everything a scraper needs for one run.

    engine=None or dry_run=True -> nothing is written to the database.
    stop_event: any object with is_set() (threading.Event / asyncio.Event).
    on_status(event, message): optional sync/async callback for the UI.
    """
    engine: object = None
    opts: SearchOptions = field(default_factory=SearchOptions)
    rules: MatchRules = DEFAULT_RULES
    seen: SeenCache = field(default_factory=SeenCache)
    run_id: int = None
    dry_run: bool = False
    stop_event: object = None
    on_status: object = None
    saved: int = 0
    filtered: int = 0
    _user_lock: asyncio.Lock = field(default=None, init=False, repr=False)

    def _lock(self):
        if self._user_lock is None:
            self._user_lock = asyncio.Lock()
        return self._user_lock

    def stopped(self):
        return self.stop_event is not None and self.stop_event.is_set()

    async def emit(self, event, message, **data):
        """Send a progress event to the UI (and nothing in CLI mode)."""
        if self.on_status is None:
            return
        result = self.on_status(event, message, **data) if data else self.on_status(event, message)
        if hasattr(result, "__await__"):
            await result

    def save(self, job):
        """Store an evaluated job (unless dry run), remember it, update counters.

        Returns True for a newly saved relevant job (counts toward the target).
        """
        job["run_id"] = self.run_id
        apply_search_criteria(
            job,
            search_mode=getattr(self.opts, "search_mode", "resume"),
            min_salary=getattr(self.opts, "min_salary", 0),
            target_location=getattr(self.opts, "location", ""),
            queries=getattr(self.opts, "queries", ()),
        )
        if self.dry_run or self.engine is None:
            from core.matcher import is_relevant
            relevant = is_relevant(job, self.opts.strict_experience) and not self.seen.seen(job.get("job_url"), job.get("title"),
                                                               job.get("company"), job.get("job_key"))
        else:
            relevant = save_evaluated(self.engine, job, self.opts.strict_experience)
        self.seen.add(job)
        if relevant:
            self.saved += 1
        else:
            self.filtered += 1
        return relevant

    async def wait_until_clear(self, page, site, error):
        async with self._lock():
            await wait_until_clear(page, site, error, self.on_status, self.stop_event)

    async def wait_for_user(self, page, site, message, is_clear):
        async with self._lock():
            await wait_for_user(page, site, message, is_clear, self.on_status, self.stop_event)


async def human_pause(low=1.0, high=2.5):
    """Short random pause between clicked jobs."""
    await asyncio.sleep(random.uniform(low, high))


async def report_result(ctx, site, job, saved_relevant):
    tag = "SAVED" if saved_relevant else "filtered"
    line = (f"  [{tag}] {job['experience_decision']} | {job['resume_fit']} ({job['match_score']}%) "
            f"| {job.get('apply_type') or '-'} | {job.get('posted_text') or '-'}")
    print(line)
    await ctx.emit("job_saved" if saved_relevant else "job_filtered",
                   f"[{site}] {'Saved' if saved_relevant else 'Filtered'}: {job['title']} @ {job['company']} "
                   f"({job['resume_fit']}, {job['match_score']}%)",
                   saved=ctx.saved, filtered=ctx.filtered)


__all__ = ["SearchOptions", "ScrapeContext", "StopRequested", "human_pause", "report_result"]
