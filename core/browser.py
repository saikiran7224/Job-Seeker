"""Shared Playwright helpers: one persistent Chromium context + clean pause/resume.

Reuses the local browser_profile/ directory (git-ignored), so existing
LinkedIn / Naukri sign-ins are kept. Only ONE context may use the profile at a
time, so scrapers and the apply assistant run sequentially in a single context.

On any login wall / checkpoint / CAPTCHA we never try to bypass it: we raise
AccessRestricted, the caller pauses, and the user solves it in the visible window.
"""

import asyncio
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

from playwright.async_api import TimeoutError as PlaywrightTimeoutError

BASE_DIR = Path(__file__).resolve().parent.parent
PROFILE_DIR = BASE_DIR / "browser_profile"

BLOCK_URLS = ["checkpoint", "authwall", "/login", "captcha", "/uas/", "challenge", "google.com/sorry/"]

BLOCK_TEXTS = [
    "unusual activity",
    "security verification",
    "let's do a quick security check",
    "verify you're not a robot",
    "verify you are human",
    "you've reached the weekly limit",
    "temporarily restricted",
    "access denied",
    "unusual traffic from your computer network",
]

CAPTCHA_FRAME_SELECTOR = (
    'iframe[src*="recaptcha"], iframe[src*="hcaptcha"], '
    'iframe[src*="challenges.cloudflare.com"], iframe[title*="captcha" i]'
)


class AccessRestricted(Exception):
    """Raised when a site shows a login wall, checkpoint or CAPTCHA."""


# Playwright adds --enable-automation (shows the "controlled by automated software" bar and trips
# LinkedIn's bot checks, which bounce the login form back to /login) and --no-sandbox (Chrome's
# "unsupported command-line flag" warning). Strip both; hide navigator.webdriver too.
IGNORED_DEFAULT_ARGS = ["--enable-automation", "--no-sandbox"]
LAUNCH_ARGS = ["--start-maximized", "--disable-blink-features=AutomationControlled"]
# Signed system browsers first (Playwright's bundled Chromium is unsigned on Windows).
BROWSER_CHANNELS = ("chrome", "msedge", None)
NAVIGATION_TIMEOUT_MS = 60000


def _launch_options(channel, ignore_default_args, profile_dir=None):
    options = {
        "user_data_dir": str(Path(profile_dir) if profile_dir else PROFILE_DIR),
        "viewport": {"width": 1366, "height": 900},
        "args": list(LAUNCH_ARGS),
        "ignore_default_args": list(ignore_default_args),
    }
    if channel:
        options["channel"] = channel
    return options


async def launch_context(playwright, headless=False, profile_dir=None):
    """Open the persistent browser context on browser_profile/ (or user `profile_dir`). Returns (context, first_page).

    Tries signed Google Chrome, then Microsoft Edge, then Playwright's bundled Chromium, always
    without the automation / --no-sandbox flags. Only if all of those fail (e.g. a restricted
    container that needs --no-sandbox) is bundled Chromium retried with its default sandbox flag.
    """
    attempts = [(channel, IGNORED_DEFAULT_ARGS) for channel in BROWSER_CHANNELS]
    attempts.append((None, ["--enable-automation"]))
    error = None
    for channel, ignored in attempts:
        try:
            context = await playwright.chromium.launch_persistent_context(
                headless=headless, **_launch_options(channel, ignored, profile_dir=profile_dir))
        except Exception as exc:  # noqa: BLE001 - fall back to the next available browser
            error = exc
            continue
        context.set_default_navigation_timeout(NAVIGATION_TIMEOUT_MS)
        page = context.pages[0] if context.pages else await context.new_page()
        return context, page
    raise error


async def open_url(page, url, attempts=2, settle_ms=30000):
    """Navigate without waiting for every slow script / tracker.

    goto(wait_until="commit") returns once the server answered (retried on a timeout), then we
    give the DOM up to `settle_ms` to load and carry on with whatever is there.
    """
    for attempt in range(1, attempts + 1):
        try:
            await page.goto(url, wait_until="commit")
            break
        except PlaywrightTimeoutError:
            if attempt == attempts:
                raise
            print(f"[browser] {url} timed out, retrying ({attempt}/{attempts - 1})", flush=True)
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=settle_ms)
    except PlaywrightTimeoutError:
        pass


SIGN_IN_PAGES = {
    "LinkedIn": "https://www.linkedin.com/login",
    "Naukri": "https://www.naukri.com/nlogin/login",
}

SOURCE_SIGN_IN_PAGES = {
    "linkedin": ("LinkedIn", "https://www.linkedin.com/login"),
    "naukri": ("Naukri", "https://www.naukri.com/nlogin/login"),
    "google": ("Google Jobs", "https://accounts.google.com/"),
    "indeed": ("Indeed", "https://secure.indeed.com/auth"),
    "foundit": ("Foundit", "https://www.foundit.in/rio/login"),
    "unstop": ("Unstop", "https://unstop.com/auth/login"),
}

_SESSION_COOKIE_RULES = {
    "linkedin": ("linkedin.com", {"li_at"}),
    "naukri": ("naukri.com", {"nauk_at", "MYNAUKRI", "naukri_session", "_t_ds"}),
    "google": ("google.com", {"SID", "HSID", "SSID", "SAPISID"}),
    "indeed": ("indeed.com", {"SHOE", "PPID", "SURF"}),
    "foundit": ("foundit.in", {"token", "auth_token", "JSESSIONID", "session"}),
    "unstop": ("unstop.com", {"token", "d2c_token", "unstop_token", "laravel_session"}),
}


def account_session_status(profile_dir=None):
    """Best-effort read-only check of Chromium's Cookies DB for signed-in sessions per source.

    Returns {source: True|False|None} where True = session cookie present, False = not found,
    None = DB locked/unavailable. Never decrypts cookie values or touches credentials.
    """
    base = Path(profile_dir) if profile_dir else PROFILE_DIR
    candidates = [base / "Default" / "Cookies", base / "Cookies"]
    cookie_db = next((p for p in candidates if p.is_file()), None)
    if cookie_db is None:
        return {src: False for src in SOURCE_SIGN_IN_PAGES}
    try:
        conn = sqlite3.connect(f"file:{cookie_db.as_posix()}?mode=ro", uri=True, timeout=1.0)
        try:
            rows = conn.execute("SELECT host_key, name FROM cookies").fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return {src: None for src in SOURCE_SIGN_IN_PAGES}

    status = {}
    for src, (domain, names) in _SESSION_COOKIE_RULES.items():
        status[src] = any(domain in (host or "").lower() and name in names for host, name in rows)
    return status


def sign_in_pages_for_sources(sources=None):
    """Return ordered {Label: url} for the given preference sources (defaults to SIGN_IN_PAGES)."""
    if not sources:
        return dict(SIGN_IN_PAGES)
    pages = {}
    for src in sources:
        key = (src or "").strip().lower()
        if key in SOURCE_SIGN_IN_PAGES:
            label, url = SOURCE_SIGN_IN_PAGES[key]
            pages[label] = url
    return pages or dict(SIGN_IN_PAGES)


def _browser_candidates():
    """Installed Chrome / Edge executables, Chrome first (same order as BROWSER_CHANNELS)."""
    if sys.platform.startswith("win"):
        roots = [os.environ.get(name) for name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
        roots = [r for r in roots if r] or [r"C:\Program Files", r"C:\Program Files (x86)"]
        chrome = [Path(r) / "Google" / "Chrome" / "Application" / "chrome.exe" for r in roots]
        edge = [Path(r) / "Microsoft" / "Edge" / "Application" / "msedge.exe" for r in roots]
        return [str(p) for p in chrome + edge]
    if sys.platform == "darwin":
        return ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"]
    names = ["google-chrome", "google-chrome-stable", "microsoft-edge", "microsoft-edge-stable"]
    return [found for found in (shutil.which(n) for n in names) if found]


def find_system_browser(candidates=None):
    """Path of system Google Chrome (or else Microsoft Edge), or None."""
    for path in _browser_candidates() if candidates is None else candidates:
        if path and Path(path).is_file():
            return path
    return None


def sign_in_command(executable, urls=None, profile_dir=None):
    """A plain browser launch on browser_profile/: no Playwright / automation flags at all."""
    prof = Path(profile_dir) if profile_dir else PROFILE_DIR
    return [executable, f"--user-data-dir={prof}", "--no-first-run",
            "--no-default-browser-check", "--new-window", *(urls or SIGN_IN_PAGES.values())]


async def open_sign_in_browser(on_status=None, timeout_s=1800, launch=None, find_browser=None,
                               popen=None, sources=None, profile_dir=None):
    """Open browser_profile/ on the sign-in pages for `sources` (default LinkedIn + Naukri) and wait until closed.

    Uses the installed Chrome / Edge directly (no automation flags, so LinkedIn treats it as a
    normal browser and keeps the sign-in); Playwright is only the fallback when neither is
    installed. The user signs in (cookies are saved in browser_profile/) and closes the window;
    it is closed automatically after `timeout_s`. Never fills in credentials.
    """
    pages = sign_in_pages_for_sources(sources)
    urls = list(pages.values())
    labels = ", ".join(pages.keys())
    executable = (find_browser or find_system_browser)() if launch is None else None
    if executable:
        kw = {"urls": urls, "labels": labels}
        if profile_dir is not None:
            kw["profile_dir"] = profile_dir
        await _run_native_browser(executable, on_status, timeout_s, popen or subprocess.Popen, **kw)
    elif sources or profile_dir is not None:
        kw = {}
        if sources:
            kw["pages"] = pages
        if profile_dir is not None:
            kw["profile_dir"] = profile_dir
        await _run_playwright_browser(on_status, timeout_s, launch, **kw)
    else:
        await _run_playwright_browser(on_status, timeout_s, launch)
    await _notify(on_status, "browser_closed", "Sign-in browser closed. Your sign-ins are saved for future searches.")


OPENED_MESSAGE = "Sign-in browser open: sign in to LinkedIn and Naukri, then close the window."


async def _run_native_browser(executable, on_status, timeout_s, popen, urls=None, labels="LinkedIn and Naukri", profile_dir=None):
    prof = Path(profile_dir) if profile_dir else PROFILE_DIR
    prof.mkdir(parents=True, exist_ok=True)
    process = popen(sign_in_command(executable, urls=urls, profile_dir=prof), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    msg = OPENED_MESSAGE if not urls or list(urls) == list(SIGN_IN_PAGES.values()) \
        else f"Sign-in browser open: sign in to {labels}, then close the window."
    await _notify(on_status, "browser_opened", msg)
    try:
        await asyncio.to_thread(process.wait, timeout_s)
    except subprocess.TimeoutExpired:
        await _close_gracefully(process)


async def _close_gracefully(process, grace_s=15):
    """Ask the browser to close like the user clicking X (so cookies are flushed), else kill it."""
    if sys.platform.startswith("win"):
        try:   # taskkill without /F sends WM_CLOSE to the browser windows
            subprocess.run(["taskkill", "/PID", str(process.pid)], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, check=False)
        except OSError:
            process.terminate()
    else:
        process.terminate()   # SIGTERM: Chrome / Edge shut down cleanly
    try:
        await asyncio.to_thread(process.wait, grace_s)
    except subprocess.TimeoutExpired:
        process.kill()


async def _run_playwright_browser(on_status, timeout_s, launch, pages=None, profile_dir=None):
    from playwright.async_api import async_playwright

    pages = pages or SIGN_IN_PAGES
    async with async_playwright() as playwright:
        if launch:
            context, page = await launch(playwright)
        else:
            context, page = await launch_context(playwright, profile_dir=profile_dir)
        closed = asyncio.Event()
        context.on("close", lambda *_: closed.set())
        try:
            for index, (site, url) in enumerate(pages.items()):
                tab = page if index == 0 else await context.new_page()
                try:
                    await tab.goto(url, wait_until="commit")
                except Exception as exc:  # noqa: BLE001 - a slow site must not block the other tab
                    print(f"[{site}] could not open sign-in page: {exc}")
            await page.bring_to_front()
            msg = OPENED_MESSAGE if list(pages.values()) == list(SIGN_IN_PAGES.values()) \
                else f"Sign-in browser open: sign in to {', '.join(pages.keys())}, then close the window."
            await _notify(on_status, "browser_opened", msg)
            try:
                await asyncio.wait_for(closed.wait(), timeout_s)
            except asyncio.TimeoutError:
                pass
        finally:
            if not closed.is_set():
                await context.close()


async def check_access(page, site="site"):
    """Raise AccessRestricted if the page is a checkpoint / login wall / security notice."""
    url = page.url.lower()
    if any(word in url for word in BLOCK_URLS):
        raise AccessRestricted(f"{site} access restriction detected: {page.url}")
    try:
        body = (await page.locator("body").inner_text(timeout=5000)).lower()
    except PlaywrightTimeoutError:
        return
    for word in BLOCK_TEXTS:
        if word in body:
            raise AccessRestricted(f"{site} security notice detected: {word}")


async def has_captcha(page):
    """True if a visible CAPTCHA / Turnstile widget is on the page."""
    frames = page.locator(CAPTCHA_FRAME_SELECTOR)
    count = await frames.count()
    for i in range(count):
        if await frames.nth(i).is_visible():
            return True
    return False


def pause_for_user(message):
    """Block until the user presses ENTER in the terminal. Returns what they typed."""
    print(f"\n>>> PAUSED: {message}")
    return input(">>> Resolve it in the browser window, then press ENTER here to continue... ").strip()


class StopRequested(Exception):
    """Raised when the user pressed Stop while the scraper was waiting."""


async def _notify(on_status, event, message):
    """Call a sync or async status callback (UI); no-op without one."""
    if on_status is None:
        return
    result = on_status(event, message)
    if hasattr(result, "__await__"):
        await result


async def _is_access_clear(page, site):
    try:
        await check_access(page, site)
        return True
    except AccessRestricted:
        return False


async def _poll_until(page, is_clear, timeout_s, stop_event=None, interval_s=3):
    """Re-check every few seconds until is_clear() is True (user acted in the browser)."""
    for _ in range(max(1, int(timeout_s / interval_s))):
        if stop_event is not None and stop_event.is_set():
            raise StopRequested("stopped while waiting for the user")
        await page.wait_for_timeout(interval_s * 1000)
        if await is_clear():
            return
    raise AccessRestricted(f"not resolved within {timeout_s}s")


async def wait_for_user(page, site, message, is_clear, on_status=None, stop_event=None, timeout_s=600):
    """Ask the user to act in the visible browser (sign in / solve a check), then continue.

    UI mode (on_status given): emit an "action_required" event and poll the browser;
    never blocks on input(). CLI mode: terminal ENTER prompt, falling back to polling
    when there is no interactive stdin.
    """
    print(f"\n[{site}] ACTION REQUIRED: {message}", flush=True)
    if on_status is not None:
        await _notify(on_status, "action_required", f"{site}: {message}")
        await _poll_until(page, is_clear, timeout_s, stop_event)
        await _notify(on_status, "action_cleared", f"{site}: resolved, continuing")
        return
    while True:
        try:
            pause_for_user(f"{site}: {message}")
        except EOFError:
            print(f"[{site}] No terminal input; waiting up to {timeout_s // 60} min for it to be "
                  "solved in the browser...", flush=True)
            await _poll_until(page, is_clear, timeout_s, stop_event)
            return
        if await is_clear():
            return
        print(f"[{site}] Still not resolved.")


async def wait_until_clear(page, site, error, on_status=None, stop_event=None, timeout_s=600):
    """After AccessRestricted: let the user solve the check, continue once the page is clear."""
    await wait_for_user(page, site, f"complete the security check in the browser ({error})",
                        lambda: _is_access_clear(page, site), on_status, stop_event, timeout_s)
