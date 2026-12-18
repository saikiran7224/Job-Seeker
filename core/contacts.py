"""Contact details and hiring signals from LinkedIn post text, plus optional, dependency-free image OCR.

  extract_emails(text)        -> (primary_email, "a@x.com, b@y.com")
  extract_phones(text)        -> (primary_phone, "+919876543210, +14155550123")
  extract_contacts(caption, image_text) -> the contact columns of a hiring_posts row
  is_hiring_post(text)        -> True for "we are hiring / send your CV" posts, False for #opentowork posts
  detect_post_role(text, target_queries) -> "SAP SD Consultant"
  extract_image_text(path)    -> (text, note) via the Tesseract CLI or Gemini Vision, if either is available

OCR adds no Python packages: Tesseract runs as an external program (subprocess) and Gemini is an
HTTPS call. With neither installed, OCR is skipped with a note and nothing crashes.
"""

import base64
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import httpx

# ============================================================
# EMAILS
# ============================================================

_EMAIL = re.compile(r"(?<![\w.+-])[A-Za-z0-9][A-Za-z0-9._%+-]*@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,24}")
# "hr [at] example [dot] com" / "hr(at)example(dot)com" -> hr@example.com
_AT = re.compile(r"\s*[\[({]\s*at\s*[\])}]\s*", re.IGNORECASE)
_DOT = re.compile(r"\s*[\[({]\s*dot\s*[\])}]\s*", re.IGNORECASE)

PLACEHOLDER_DOMAINS = {"example.com", "example.org", "example.net", "domain.com", "email.com", "yourdomain.com",
                       "company.com", "linkedin.com", "sentry.io", "test.com"}
PLACEHOLDER_LOCALS = {"name", "yourname", "your.name", "username", "email", "youremail", "abc", "xyz", "xxx"}
_FILE_TLDS = {"png", "jpg", "jpeg", "gif", "svg", "webp", "bmp", "ico", "pdf"}


def _clean_email(raw):
    email = raw.strip().strip(".").lower()
    local, _, domain = email.partition("@")
    if not local or not domain or domain.rsplit(".", 1)[-1] in _FILE_TLDS:     # logo@2x.png
        return None
    if domain in PLACEHOLDER_DOMAINS or any(domain.endswith("." + d) for d in PLACEHOLDER_DOMAINS):
        return None
    if local in PLACEHOLDER_LOCALS or ".." in email:
        return None
    return email


def find_emails(text):
    """Valid emails in order of appearance, lower-cased, without duplicates or placeholders."""
    text = _DOT.sub(".", _AT.sub("@", text or ""))
    found = []
    for match in _EMAIL.finditer(text):
        email = _clean_email(match.group(0))
        if email and email not in found:
            found.append(email)
    return found


def extract_emails(text):
    """(primary_email, all_emails_csv); ("", "") when none."""
    emails = find_emails(text)
    return (emails[0] if emails else ""), ", ".join(emails)


# ============================================================
# PHONES
# ============================================================

# A run of digits with single separators, optionally starting with "+" (e.g. "+91 98765-43210").
_PHONE_CANDIDATE = re.compile(r"(?<![\w+/])(\+?\(?\d[\d\s().-]{6,20}\d)(?![\w/])")
_MONEY_BEFORE = re.compile(r"(?:₹|rs\.?|inr|ctc|salary|package|lpa|\$|usd|pay)\s*[:\-]?\s*$", re.IGNORECASE)
_MONEY_AFTER = re.compile(r"^\s*(?:lpa|lakhs?|lacs?|k\b|/-|per\s+(?:annum|month)|pa\b|inr|usd)", re.IGNORECASE)
_PIN_BEFORE = re.compile(r"(?:pin(?:\s*code)?|zip|postal\s*code)\s*[:\-]?\s*$", re.IGNORECASE)


def _normalize_phone(raw):
    """'+91 98765 43210' / '098765-43210' / '9876543210' -> '+919876543210'; '+1 415 555 0123' -> '+14155550123'.
    None for anything that is not a phone number (years, salaries, pin codes, landlines without +)."""
    if re.search(r"[\s().-]{3,}", raw):                         # "2025 -- 2026": not one number
        return None
    digits = re.sub(r"\D", "", raw)
    if len(set(digits)) == 1:                                   # 9999999999 placeholders
        return None
    indian = None
    if len(digits) == 10:
        indian = digits
    elif len(digits) == 11 and digits.startswith("0"):
        indian = digits[1:]
    elif len(digits) == 12 and digits.startswith("91"):
        indian = digits[2:]
    if indian and indian[0] in "6789":
        return "+91" + indian
    if raw.lstrip("(").startswith("+") and 8 <= len(digits) <= 15 and not digits.startswith("91"):
        return "+" + digits                                     # international, written with its + code
    return None


def find_phones(text):
    """Phone numbers in order of appearance, normalized and deduplicated."""
    text = text or ""
    found = []
    for match in _PHONE_CANDIDATE.finditer(text):
        before, after = text[max(0, match.start() - 20):match.start()], text[match.end():match.end() + 15]
        if _MONEY_BEFORE.search(before) or _MONEY_AFTER.search(after) or _PIN_BEFORE.search(before):
            continue
        phone = _normalize_phone(match.group(1).strip())
        if phone and phone not in found:
            found.append(phone)
    return found


def extract_phones(text):
    """(primary_phone, all_phones_csv); ("", "") when none."""
    phones = find_phones(text)
    return (phones[0] if phones else ""), ", ".join(phones)


# ============================================================
# CONTACT COLUMNS
# ============================================================

def extract_contacts(caption, image_text=""):
    """Contact columns for a hiring post: caption contacts first, then any only found in the image.

    contact_source: "Caption", "Image OCR", "Caption + Image OCR" (both contributed) or "" (none found).
    """
    caption_emails, caption_phones = find_emails(caption), find_phones(caption)
    image_emails = [e for e in find_emails(image_text) if e not in caption_emails]
    image_phones = [p for p in find_phones(image_text) if p not in caption_phones]
    emails, phones = caption_emails + image_emails, caption_phones + image_phones
    from_caption, from_image = bool(caption_emails or caption_phones), bool(image_emails or image_phones)
    source = ("Caption + Image OCR" if from_caption and from_image else
              "Caption" if from_caption else "Image OCR" if from_image else "")
    return {
        "primary_email": emails[0] if emails else "", "all_emails": ", ".join(emails),
        "primary_phone": phones[0] if phones else "", "all_phones": ", ".join(phones),
        "has_email": bool(emails), "has_phone": bool(phones), "contact_source": source,
    }


# ============================================================
# HIRING POSTS
# ============================================================

_SEEKER = re.compile(
    r"#\s*open\s*to\s*work|\bopen\s+to\s+work\b|\bi\s*(?:'m|am)\s+(?:actively\s+)?(?:looking|seeking)\b|"
    r"\blooking\s+for\s+(?:a\s+)?(?:new\s+)?(?:job|jobs|opportunit(?:y|ies)|role|roles|position)\b|"
    r"\bseeking\s+(?:a\s+)?(?:new\s+)?(?:job|opportunit(?:y|ies)|role)\b|\bactively\s+(?:looking|seeking)\b|"
    r"\bmy\s+(?:resume|cv)\s+is\s+attached\b|\bplease\s+refer\s+me\b|\bneed\s+a\s+referral\b|"
    r"\b(?:i\s*(?:'m|am)\s+)?(?:an?\s+)?(?:immediate\s+joiner|serving\s+notice)\s+(?:and\s+)?looking\b",
    re.IGNORECASE)
_HIRING = re.compile(
    r"\bwe\s*(?:'re|\s+are)\s+hiring\b|#\s*hiring\b|\bnow\s+hiring\b|\bis\s+hiring\b|\bhiring\s+(?:for|now|alert)\b|"
    r"\burgent(?:ly)?\s+(?:hiring|requirement|opening)\b|\bsend\s+(?:your|ur|me\s+your)\s+(?:cv|resume|profile)s?\b|"
    r"\bshare\s+(?:your|ur)\s+(?:updated\s+)?(?:cv|resume|profile)s?\b|\bdrop\s+(?:your|ur)\s+(?:cv|resume)s?\b|"
    r"\b(?:mail|email|forward|send)\s+(?:your\s+|ur\s+)?(?:updated\s+)?(?:cv|resume)s?\b|"
    r"\bimmediate\s+joiners?\b|\bopenings?\s+for\b|\bjob\s+opening\b|\bwe\s+have\s+(?:an?\s+)?openings?\b|"
    r"\bjoin\s+our\s+team\b|\binterested\s+candidates\b|\bnotice\s+period\b|\bwalk[\s-]?in\b|\bvacanc(?:y|ies)\b|"
    r"\bjob\s+description\b|\bapply\s+(?:now|here)\b|\blooking\s+for\s+(?:an?\s+)?(?:experienced\s+)?"
    r"[\w/.+#-]+(?:\s+[\w/.+#-]+){0,3}\s+(?:developer|engineer|consultant|analyst|tester|designer|architect)s?\b",
    re.IGNORECASE)
_STRONG_HIRING = re.compile(r"\bwe\s*(?:'re|\s+are)\s+hiring\b|\binterested\s+candidates\b|\bsend\s+your\s+(?:cv|resume)",
                            re.IGNORECASE)
_ROLE_WORDS = (r"developer|engineer|consultant|analyst|tester|testing|designer|architect|administrator|admin|"
               r"manager|lead|specialist|executive|programmer|sdet|scientist|associate|intern|trainee|"
               r"recruiter|accountant|officer|support|devops|qa")
_ROLE_WORD = re.compile(rf"\b(?:{_ROLE_WORDS})s?\b", re.IGNORECASE)


def is_hiring_post(text):
    """True for a recruiter/manager hiring post; False for #opentowork / job-seeker posts and chatter."""
    text = text or ""
    if _SEEKER.search(text) and not _STRONG_HIRING.search(text):
        return False
    if _HIRING.search(text):
        return True
    return bool((find_emails(text) or find_phones(text)) and _ROLE_WORD.search(text))


# ============================================================
# ROLE
# ============================================================

_ROLE_LABEL = re.compile(r"(?:^|\n)\s*[^\w\n]{0,4}\s*(?:job\s+)?(?:role|position|designation|job\s+title|title|"
                         r"opening|profile)\s*(?:name)?\s*[:\-–—]\s*(?P<role>[^\n]{3,80})", re.IGNORECASE)
_HIRING_ROLE = re.compile(r"(?:hiring|looking)\s*(?:for)?\s*(?:an?\s+|the\s+)?(?:immediate\s+)?(?:[:\-–—|!]+\s*)?"
                          r"(?P<role>[^\n]{3,90})", re.IGNORECASE)
_CUT = re.compile(r"\s+(?:[-–—|•@]|at|with|in|for|to|who|location|exp|experience|having|based|–)\s+|[|(\[,;:!?\n]|"
                  r"\s[-–—]\s|(?<![Ss]r)(?<![Jj]r)\.\s|\s+\d+\s*[-+]|\s+\d+\s*(?:yrs?|years?)\b", re.IGNORECASE)
_GENERIC_ROLE = re.compile(r"^(?:multiple|various|several|many|specialized|the\s+following|below|freshers?|"
                           r"experienced|candidates?|immediate\s+joiners?|roles?|positions?|openings?|"
                           r"talent|people|you|our\s+team)\b", re.IGNORECASE)
_LEVELS = r"senior|sr\.?|lead|principal|staff|junior|jr\.?|associate|trainee|mid[\s-]?level"
_EDGE_JUNK = re.compile(r"^[^\w.]+|[^\w)+#]+$")


def _norm_space(text):
    return re.sub(r"[\s\-–—]+", " ", text or "").strip().lower()


def _tidy_role(raw):
    role = _CUT.split(raw.strip(), maxsplit=1)[0]
    role = _EDGE_JUNK.sub("", re.sub(r"#", "", role)).strip()
    words = role.split()
    while (len(words) > 1 and words[0].isalpha() and words[0].islower()      # "strong Java Developer"
           and any(w[:1].isupper() for w in words[1:])):
        words = words[1:]
    role = " ".join(words)
    if not words or len(words) > 7 or _GENERIC_ROLE.match(role) or not _ROLE_WORD.search(role):
        return ""
    if role.isupper() and len(role) > 4:                            # "SENIOR JAVA DEVELOPER" -> Title Case
        role = " ".join(w if len(w) <= 4 and w.isalpha() and w in {"SAP", "QA", "AWS", "SQL", "BI", "UI", "UX",
                                                                     "HR", "IT", "ERP", "SDET", "API", "ETL"}
                        else w.capitalize() for w in words)
    return role


def detect_post_role(text, target_queries=()):
    """A concise role for a hiring post: your target title it mentions, else 'Role: X' / 'hiring for X',
    else the first '<Words> Developer/Engineer/Consultant...' phrase. '' if none."""
    text = text or ""
    flat = _norm_space(text)
    targets = [q for q in target_queries or () if q and _norm_space(q) and
               re.search(r"\b" + re.escape(_norm_space(q)) + r"\b", flat)]
    if targets:
        target = max(targets, key=lambda q: len(q.split()))         # most specific of your titles
        words = r"[\s\-–—]+".join(re.escape(w) for w in _norm_space(target).split())
        level = re.search(rf"\b({_LEVELS})\s+{words}\b", text, re.IGNORECASE)
        if level and not re.match(rf"(?:{_LEVELS})\b", target, re.IGNORECASE):
            return f"{level.group(1).capitalize()} {target}"       # "Senior Java Developer": keeps seniority
        return target
    for pattern in (_ROLE_LABEL, _HIRING_ROLE):
        for match in pattern.finditer(text):
            role = _tidy_role(match.group("role"))
            if role:
                return role
    phrase = re.search(rf"((?:[A-Z][\w/.+#&-]*|[A-Z]{{2,}}|\.NET|S/4HANA)\s+){{1,4}}(?:{_ROLE_WORDS})s?\b",
                       text, re.IGNORECASE)
    if phrase:
        return _tidy_role(phrase.group(0)) or ""
    return ""


# ============================================================
# IMAGE OCR (optional: Tesseract CLI or Gemini Vision)
# ============================================================

OCR_SKIPPED = "OCR skipped (install Tesseract or set GEMINI_API_KEY)"
WINDOWS_TESSERACT = (r"C:\Program Files\Tesseract-OCR\tesseract.exe",
                     r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe")
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
_VISION_PROMPT = ("Transcribe all text in this job / hiring poster image exactly as written, line by line. "
                  "Include every email address, phone number, role and requirement. Output plain text only.")


def find_tesseract():
    """Path of the tesseract executable (TESSERACT_CMD, PATH, or the standard Windows install), else None."""
    configured = os.environ.get("TESSERACT_CMD")
    if configured and Path(configured).exists():
        return configured
    found = shutil.which("tesseract")
    if found:
        return found
    if os.name == "nt":
        for candidate in WINDOWS_TESSERACT:
            if Path(candidate).exists():
                return candidate
    return None


def ocr_available():
    return bool(find_tesseract() or os.environ.get("GEMINI_API_KEY"))


def _tesseract_text(image_path, executable, runner):
    result = runner([executable, str(image_path), "stdout", "-l", "eng", "--psm", "3"],
                    capture_output=True, timeout=60, check=False)
    if result.returncode != 0:
        raise RuntimeError((result.stderr or b"").decode("utf-8", "replace").strip()[:200] or "tesseract failed")
    out = result.stdout
    return (out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out or "")).strip()


def _gemini_text(image_path, api_key, transport=None):
    model = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
    data = base64.b64encode(Path(image_path).read_bytes()).decode("ascii")
    body = {"contents": [{"parts": [{"text": _VISION_PROMPT},
                                    {"inline_data": {"mime_type": "image/png", "data": data}}]}]}
    with httpx.Client(timeout=60, transport=transport) as client:
        response = client.post(GEMINI_URL.format(model=model), params={"key": api_key}, json=body)
        response.raise_for_status()
    parts = response.json()["candidates"][0]["content"]["parts"]
    return "\n".join(p.get("text", "") for p in parts).strip()


def extract_image_text(image_path, runner=subprocess.run, transport=None):
    """Read the text in an image. Returns (text, note) and never raises.

    Tesseract (offline, free) first; Gemini Vision when Tesseract is missing or read nothing and
    GEMINI_API_KEY is set. note: "Tesseract", "Gemini Vision", OCR_SKIPPED or "OCR failed: ...".
    """
    errors = []
    executable = find_tesseract()
    if executable:
        try:
            text = _tesseract_text(image_path, executable, runner)
            if text:
                return text, "Tesseract"
        except Exception as exc:  # noqa: BLE001 - OCR is best effort
            errors.append(f"Tesseract: {exc}")
    api_key = os.environ.get("GEMINI_API_KEY")
    if api_key:
        try:
            text = _gemini_text(image_path, api_key, transport)
            if text:
                return text, "Gemini Vision"
        except Exception as exc:  # noqa: BLE001
            errors.append(f"Gemini: {type(exc).__name__}")
    if not executable and not api_key:
        return "", OCR_SKIPPED
    return "", ("OCR failed: " + "; ".join(errors)) if errors else "OCR found no text"


def ocr_image_bytes(png_bytes, runner=subprocess.run, transport=None):
    """OCR a screenshot given as bytes: written to a temp PNG that is always deleted. Returns (text, note)."""
    if not ocr_available():
        return "", OCR_SKIPPED
    handle, path = tempfile.mkstemp(prefix="jobseeker_ocr_", suffix=".png")
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(png_bytes)
        return extract_image_text(path, runner, transport)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def needs_ocr(caption, has_image):
    """OCR only a hiring post with an attached image whose caption lacks an email or a phone."""
    return bool(has_image and is_hiring_post(caption) and not (find_emails(caption) and find_phones(caption)))
