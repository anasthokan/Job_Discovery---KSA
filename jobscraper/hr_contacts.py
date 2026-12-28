"""Company-wise HR emails and phone numbers for Saudi employers.

The weekly scrape groups saved jobs by company, then reads hiring contacts
already published on those listings. Companies that are not in the jobs table
are included too: the companies directory and the preferred-employer catalog.
When a website is missing, the scrape finds the public career and contact
pages and reads the HR email and phone printed there.
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

log = logging.getLogger("jobscraper.hr_contacts")

ROOT = Path(__file__).resolve().parent.parent
STORE_FILE = ROOT / "data" / "hr_contacts.json"
STATE_FILE = ROOT / "data" / "hr_contacts_state.json"
TABLE = "hr_contacts"
_LOCK = threading.Lock()
_PAGE_GAP = 0.35

CREATE_HR_CONTACTS_SQL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
  id BIGINT NOT NULL AUTO_INCREMENT,
  company VARCHAR(255) NOT NULL,
  normalized_name VARCHAR(255) NOT NULL,
  email VARCHAR(255) NOT NULL DEFAULT '',
  phone VARCHAR(64) NOT NULL DEFAULT '',
  emails JSON NOT NULL,
  phones JSON NOT NULL,
  website VARCHAR(1000) NOT NULL DEFAULT '',
  career_page VARCHAR(1000) NOT NULL DEFAULT '',
  sources JSON NOT NULL,
  scraped_at DATETIME(6) NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_hr_contacts_normalized (normalized_name),
  KEY idx_hr_contacts_company (company)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

_EMAIL_RE = re.compile(r"[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}", re.I)
_MAILTO_RE = re.compile(r"mailto:([^\"'\s>]+)", re.I)
_TEL_RE = re.compile(r"tel:([^\"'\s>]+)", re.I)
_PHONE_RE = re.compile(
    r"(?:\+|00)966[\s\-.]?\d[\d\s\-.]{7,12}"
    r"|(?<!\d)9665\d{8}(?!\d)"
    r"|(?<!\d)0?5\d{8}(?!\d)"
    r"|(?<!\d)01[1-7]\d{7}(?!\d)"
)
_GENERIC_TOKENS = {
    "saudi",
    "arabia",
    "company",
    "group",
    "limited",
    "holding",
    "holdings",
    "bank",
    "power",
    "energy",
    "capital",
    "national",
    "international",
    "middle",
    "east",
    "retail",
    "medical",
    "hospital",
    "hospitals",
    "pharmacy",
    "pharmacies",
    "logistics",
    "bookstore",
    "hypermarket",
    "markets",
    "services",
    "solutions",
    "technologies",
    "technology",
}
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

_SKIP_EMAIL_DOMAINS = {
    "example.com",
    "email.com",
    "domain.com",
    "sentry.io",
    "wixpress.com",
    "schema.org",
    "wordpress.com",
    "google.com",
    "gstatic.com",
    "googleapis.com",
    "cloudflare.com",
    "w3.org",
    "jquery.com",
    "github.com",
    "githubusercontent.com",
    "indeed.com",
    "linkedin.com",
    "bayt.com",
    "naukrigulf.com",
    "glassdoor.com",
    "sentry-next.wixpress.com",
}
_SKIP_EMAIL_LOCAL = {
    "noreply",
    "no-reply",
    "donotreply",
    "do-not-reply",
    "privacy",
    "legal",
    "abuse",
    "webmaster",
    "postmaster",
    "mailer-daemon",
    "notifications",
    "notification",
}
_SKIP_EMAIL_EXT = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js", ".ico")
_HR_LOCAL = (
    "hr",
    "hrs",
    "career",
    "careers",
    "job",
    "jobs",
    "recruit",
    "recruitment",
    "recruiting",
    "recruiter",
    "talent",
    "hiring",
    "hire",
    "cv",
    "resume",
    "resumes",
    "apply",
    "people",
    "vacancy",
    "vacancies",
    "employment",
    "join",
    "humanresources",
    "human.resources",
    "human-resources",
)
_AGGREGATOR_HOSTS = (
    "indeed.com",
    "linkedin.com",
    "glassdoor.com",
    "bayt.com",
    "naukrigulf.com",
    "naukri.com",
    "gulftalent.com",
    "google.com",
    "bing.com",
    "facebook.com",
    "twitter.com",
    "instagram.com",
    "youtube.com",
)
_CONTACT_PATHS = (
    "/careers",
    "/career",
    "/jobs",
    "/contact",
    "/contact-us",
    "/en/careers",
    "/en/contact",
    "/en/contact-us",
)
_LAST: dict = {
    "ok": None,
    "running": False,
    "companies": 0,
    "with_email": 0,
    "with_phone": 0,
    "pages_read": 0,
    "error": None,
    "started_at": None,
    "finished_at": None,
}


class HrContactsError(Exception):
    """HR contacts could not be scraped or read."""


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _truthy(name: str, default: str = "true") -> bool:
    return _env(name, default).lower() not in {"0", "false", "no", "off"}


def enabled() -> bool:
    return _truthy("HR_CONTACTS_ENABLED", "true")


def schedule_day() -> str:
    day = (_env("HR_CONTACTS_DAY", "sun") or "sun").lower()[:3]
    allowed = {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}
    return day if day in allowed else "sun"


def schedule_hour() -> int:
    try:
        hour = int(_env("HR_CONTACTS_HOUR", "3") or "3")
    except ValueError:
        hour = 3
    return max(0, min(hour, 23))


def max_companies() -> int:
    try:
        cap = int(_env("HR_CONTACTS_MAX_COMPANIES", "1200") or "1200")
    except ValueError:
        cap = 800
    return max(1, min(cap, 2000))


def fetch_pages_default() -> bool:
    return _truthy("HR_CONTACTS_FETCH_PAGES", "true")


def company_key(name: str) -> str:
    return _WS_RE.sub(" ", (name or "").strip().lower())[:255]


def extract_emails(text: str, *, listing: bool = False) -> list[str]:
    """Hiring emails from listing text or a public company page."""
    blob = html.unescape(unquote(text or ""))
    found: list[str] = []
    seen: set[str] = set()
    for raw in [*_MAILTO_RE.findall(blob), *_EMAIL_RE.findall(blob)]:
        email = _clean_email(raw)
        if not email or email in seen:
            continue
        if not _keep_email(email, listing=listing):
            continue
        seen.add(email)
        found.append(email)
    found.sort(key=_email_rank)
    return found


def extract_phones(text: str) -> list[str]:
    """Saudi phone numbers from tel: links and contact text."""
    blob = html.unescape(unquote(text or ""))
    found: list[str] = []
    seen: set[str] = set()
    for raw in _TEL_RE.findall(blob):
        phone = normalize_phone(raw, loose=True)
        if phone and phone.startswith("+966") and phone not in seen:
            seen.add(phone)
            found.append(phone)
    for raw in _PHONE_RE.findall(blob):
        phone = normalize_phone(raw, loose=False)
        if phone and phone not in seen:
            seen.add(phone)
            found.append(phone)
    return found


def normalize_phone(value: str, *, loose: bool = False) -> str:
    digits = re.sub(r"\D+", "", value or "")
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("966") and len(digits) >= 12:
        return "+" + digits[:12]
    if digits.startswith("05") and len(digits) == 10:
        return "+966" + digits[1:]
    if digits.startswith("5") and len(digits) == 9:
        return "+966" + digits
    if digits.startswith("01") and len(digits) == 10:
        return "+966" + digits[1:]
    if digits.startswith("1") and len(digits) == 9 and digits[1] in "1234567":
        return "+966" + digits
    if loose and 10 <= len(digits) <= 15 and (value or "").strip().startswith("+"):
        return "+" + digits
    return ""


def list_contacts(
    *,
    company: str = "",
    q: str = "",
    has_email: bool | None = None,
    has_phone: bool | None = None,
    limit: int = 50,
    page: int = 1,
) -> dict:
    stored = load_contacts()
    rows = filter_contacts(stored, company=company, q=q, has_email=has_email, has_phone=has_phone)
    limit = max(1, min(int(limit or 50), 200))
    page = max(1, int(page or 1))
    start = (page - 1) * limit
    page_rows = rows[start : start + limit]
    total = len(rows)
    pages = max(1, (total + limit - 1) // limit) if total else 1
    state = _read_state()
    return {
        "ok": True,
        "count": len(page_rows),
        "total": total,
        "limit": limit,
        "page": page,
        "total_pages": pages,
        "has_next": page < pages,
        "scraped_at": state.get("finished_at") or _store_scraped_at(),
        "schedule": schedule_info(),
        "contacts": page_rows,
        "message": None if stored else "No HR contacts are saved yet. Run the weekly scrape.",
    }


def lookup_company(company: str, *, refresh: bool = False) -> dict:
    name = _WS_RE.sub(" ", (company or "").strip())
    if len(name) < 2 or len(name) > 120:
        raise ValueError("Enter a company name.")
    if refresh:
        row = scrape_company(name, fetch_pages=True)
        _merge_one(row)
        return {"ok": True, "found": bool(row.get("emails") or row.get("phones")), "contact": row}
    key = company_key(name)
    stored = None
    for row in load_contacts():
        if company_key(row.get("company") or "") == key or key in company_key(row.get("company") or ""):
            stored = row
            break
    if stored and (stored.get("emails") or stored.get("phones")):
        return {"ok": True, "found": True, "contact": stored}
    row = scrape_company(name, fetch_pages=True)
    if row.get("emails") or row.get("phones"):
        _merge_one(row)
        return {"ok": True, "found": True, "contact": row}
    return {
        "ok": True,
        "found": False,
        "contact": row,
        "message": "No public HR email or phone was found for this company yet.",
    }


def filter_contacts(
    rows: list[dict],
    *,
    company: str = "",
    q: str = "",
    has_email: bool | None = None,
    has_phone: bool | None = None,
) -> list[dict]:
    company_q = company_key(company)
    needle = (q or "").strip().casefold()
    matched = []
    for row in rows:
        name = str(row.get("company") or "")
        emails = [str(item) for item in (row.get("emails") or [])]
        phones = [str(item) for item in (row.get("phones") or [])]
        if company_q and company_q not in company_key(name):
            continue
        if has_email is True and not emails:
            continue
        if has_email is False and emails:
            continue
        if has_phone is True and not phones:
            continue
        if has_phone is False and phones:
            continue
        if needle:
            blob = " ".join([name, *emails, *phones, str(row.get("website") or "")]).casefold()
            if needle not in blob:
                continue
        matched.append(row)
    matched.sort(key=lambda item: str(item.get("company") or "").casefold())
    return matched


def load_contacts() -> list[dict]:
    stored = _read_store()
    rows = [row for row in (stored.get("contacts") or []) if isinstance(row, dict)]
    if rows:
        return rows
    mysql_rows = _load_mysql()
    if mysql_rows:
        return mysql_rows
    try:
        scrape_hr_contacts(fetch_pages=False)
    except HrContactsError:
        return []
    stored = _read_store()
    return [row for row in (stored.get("contacts") or []) if isinstance(row, dict)]


def scrape_status() -> dict:
    state = _read_state()
    stored = [row for row in (_read_store().get("contacts") or []) if isinstance(row, dict)] or _load_mysql()
    return {
        "ok": True,
        "enabled": enabled(),
        "running": bool(_LOCK.locked() or state.get("running")),
        "cached": len(stored),
        "with_email": sum(1 for row in stored if row.get("emails")),
        "with_phone": sum(1 for row in stored if row.get("phones")),
        "schedule": schedule_info(),
        "last": {**_LAST, **{k: state.get(k) for k in _LAST if k in state}},
        "database": _database_status(len(stored)),
    }


def schedule_info() -> dict:
    return {
        "enabled": enabled(),
        "cadence": "weekly",
        "day": schedule_day(),
        "hour": schedule_hour(),
        "tz": _env("SCRAPE_TZ", "Asia/Riyadh") or "Asia/Riyadh",
        "fetch_pages": fetch_pages_default(),
        "max_companies": max_companies(),
    }


def scheduled_hr_contacts_scrape() -> dict:
    """Weekly company-wise HR mail and mobile scrape."""
    if not enabled():
        log.info("Weekly HR contacts scrape is off")
        return {"ok": True, "skipped": "disabled"}
    log.info("Weekly HR contacts scrape starting")
    return scrape_hr_contacts(fetch_pages=fetch_pages_default())


def start_scrape_background(*, fetch_pages: bool | None = None, limit: int | None = None) -> dict:
    if not _LOCK.acquire(blocking=False):
        raise HrContactsError("An HR contacts scrape is already running.")
    pages = fetch_pages_default() if fetch_pages is None else bool(fetch_pages)
    cap = max_companies() if limit is None else max(1, min(int(limit), 2000))

    def _run() -> None:
        try:
            scrape_hr_contacts(fetch_pages=pages, limit=cap, already_locked=True)
        except Exception:
            log.exception("Background HR contacts scrape failed")
        finally:
            if _LOCK.locked():
                _LOCK.release()

    thread = threading.Thread(target=_run, name="hr-contacts-scrape", daemon=True)
    thread.start()
    return {
        "ok": True,
        "started": True,
        "running": True,
        "fetch_pages": pages,
        "limit": cap,
        "message": "HR email and phone scrape started. Poll /api/hr-contacts/status.",
    }


def scrape_hr_contacts(
    *,
    fetch_pages: bool = True,
    limit: int | None = None,
    already_locked: bool = False,
    fetch=None,
    store_path: Path | None = None,
    jobs: list[dict] | None = None,
    extra_companies: list[str] | None = None,
    discover=None,
) -> dict:
    """Scrape HR emails and phones company by company, then save the list."""
    owned = False
    if not already_locked:
        if not _LOCK.acquire(blocking=False):
            raise HrContactsError("An HR contacts scrape is already running.")
        owned = True
    started = datetime.now(timezone.utc).isoformat()
    live = store_path is None
    if live:
        _write_state({"running": True, "started_at": started, "error": None})
        _LAST.update({"ok": None, "running": True, "started_at": started, "error": None})
    try:
        companies = _company_jobs(
            jobs if jobs is not None else _load_job_rows(),
            include_catalog=jobs is None,
            extra_companies=extra_companies if extra_companies is not None else (
                _load_directory_companies() if jobs is None else []
            ),
        )
        cap = max_companies() if limit is None else max(1, min(int(limit), 2000))
        names = sorted(
            companies,
            key=lambda name: (0 if any(job.get("title") or job.get("url") for job in companies[name]) else 1, name.casefold()),
        )[:cap]
        fetcher = fetch or _fetch_page
        contacts = []
        pages_read = 0
        for name in names:
            row, read = _scrape_company_jobs(
                name,
                companies[name],
                fetch_pages=fetch_pages,
                fetch=fetcher,
                discover=discover,
            )
            pages_read += read
            contacts.append(row)
        scraped_at = datetime.now(timezone.utc).isoformat()
        payload = {"updated_at": scraped_at, "contacts": contacts}
        _write_store(payload, store_path)
        if store_path is None:
            _save_mysql(contacts, scraped_at)
        report = {
            "ok": True,
            "running": False,
            "companies": len(contacts),
            "with_email": sum(1 for row in contacts if row.get("emails")),
            "with_phone": sum(1 for row in contacts if row.get("phones")),
            "pages_read": pages_read,
            "scraped_at": scraped_at,
            "fetch_pages": fetch_pages,
        }
        if live:
            _LAST.update({**report, "error": None, "started_at": started, "finished_at": scraped_at})
            _write_state({**_LAST, "running": False})
        log.info(
            "HR contacts scrape finished companies=%s emails=%s phones=%s pages=%s",
            report["companies"],
            report["with_email"],
            report["with_phone"],
            pages_read,
        )
        return report
    except Exception as exc:
        detail = str(exc)[:500]
        if live:
            _LAST.update({"ok": False, "running": False, "error": detail, "finished_at": datetime.now(timezone.utc).isoformat()})
            _write_state({**_LAST, "running": False})
        log.exception("HR contacts scrape failed")
        raise
    finally:
        if owned and _LOCK.locked():
            _LOCK.release()


def scrape_company(
    company: str,
    *,
    fetch_pages: bool = False,
    fetch=None,
    jobs: list[dict] | None = None,
    discover=None,
) -> dict:
    name = _WS_RE.sub(" ", (company or "").strip())
    grouped = _company_jobs(
        jobs if jobs is not None else _load_job_rows(),
        include_catalog=jobs is None,
        extra_companies=_load_directory_companies() if jobs is None else [],
    )
    rows = grouped.get(name) or grouped.get(_match_company(name, grouped)) or [{"company": name}]
    display = rows[0]["company"] if rows else name
    row, _read = _scrape_company_jobs(
        display,
        rows,
        fetch_pages=fetch_pages,
        fetch=fetch or _fetch_page,
        discover=discover,
    )
    return row


def _match_company(name: str, grouped: dict[str, list[dict]]) -> str:
    key = company_key(name)
    for existing in grouped:
        if company_key(existing) == key or key in company_key(existing):
            return existing
    return name


def _scrape_company_jobs(
    company: str,
    jobs: list[dict],
    *,
    fetch_pages: bool,
    fetch,
    discover=None,
) -> tuple[dict, int]:
    emails: list[str] = []
    phones: list[str] = []
    sources: list[str] = []
    website = ""
    career_page = ""
    for job in jobs:
        blob = " ".join(
            str(job.get(key) or "")
            for key in ("description", "raw_description", "title", "url")
        )
        listing_emails = extract_emails(blob, listing=True)
        listing_phones = extract_phones(blob)
        raw = _parse_raw(job.get("raw_description"))
        if isinstance(raw, dict) and raw.get("emails"):
            listing_emails = _unique([*extract_emails(str(raw.get("emails")), listing=True), *listing_emails])
        if listing_emails or listing_phones:
            sources.append("job_listing")
        emails = _unique([*emails, *listing_emails])
        phones = _unique([*phones, *listing_phones])
        website = website or _company_website(job, raw if isinstance(raw, dict) else {})
        career_page = career_page or str(job.get("company_career_url") or "").strip()
    pages_read = 0
    if fetch_pages:
        pages = _pages_to_read(website, career_page)
        discovered = not pages
        if discovered:
            finder = discover or _discover_pages
            pages = finder(company) or []
            if pages:
                career_page = career_page or pages[0]
                website = website or _site_root(pages[0])
                pages = _unique([*pages, *_pages_to_read(website, career_page)])[:5]
        for url in pages:
            page = fetch(url)
            pages_read += 1
            if not page:
                continue
            if discovered and not _page_mentions_company(page, url, company):
                continue
            page_emails = [
                email
                for email in extract_emails(page, listing=False)
                if _email_belongs_to_company(email, company, website or url)
            ]
            page_phones = [phone for phone in extract_phones(page) if phone.startswith("+966")]
            if page_emails or page_phones:
                sources.append("company_page")
            emails = _unique([*emails, *page_emails])
            phones = _unique([*phones, *page_phones])
            if not career_page and ("career" in url or "job" in url):
                career_page = url
            if emails or phones:
                break
            time.sleep(_PAGE_GAP)
    emails.sort(key=_email_rank)
    row = {
        "company": company,
        "email": emails[0] if emails else "",
        "phone": phones[0] if phones else "",
        "emails": emails,
        "phones": phones,
        "website": website,
        "career_page": career_page,
        "sources": _unique(sources),
        "job_count": sum(1 for job in jobs if job.get("title") or job.get("url")),
        "scraped_at": datetime.now(timezone.utc).isoformat(),
    }
    return row, pages_read


def _pages_to_read(website: str, career_page: str) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()

    def add(url: str) -> None:
        clean = _safe_http(url)
        if not clean or clean in seen or _aggregator(clean):
            return
        seen.add(clean)
        urls.append(clean)

    add(career_page)
    root = _site_root(website) or _site_root(career_page)
    if root:
        add(root)
        for path in _CONTACT_PATHS:
            add(urljoin(root, path.lstrip("/")))
    return urls[:5]


def _company_website(job: dict, raw: dict) -> str:
    for value in (
        raw.get("company_url_direct"),
        raw.get("company_url"),
        job.get("company_career_url"),
        job.get("url"),
    ):
        url = _safe_http(str(value or ""))
        if url and not _aggregator(url):
            return _site_root(url) or url
    return ""


def _company_jobs(
    jobs: list[dict],
    *,
    include_catalog: bool = True,
    extra_companies: list | None = None,
) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = {}
    display: dict[str, str] = {}
    for job in jobs:
        name = _WS_RE.sub(" ", str(job.get("company") or "").strip())
        if len(name) < 2 or name.casefold() in {"unknown", "n/a", "na", "none"}:
            continue
        key = company_key(name)
        display.setdefault(key, name)
        grouped.setdefault(key, []).append({**job, "company": display[key]})
    if include_catalog:
        try:
            from jobscraper.preferred_jobs import INDUSTRIES

            for rows in INDUSTRIES.values():
                for item in rows:
                    name = _WS_RE.sub(" ", str(item.get("name") or "").strip())
                    key = company_key(name)
                    if key and key not in grouped:
                        grouped[key] = [{"company": name}]
                        display[key] = name
        except Exception:
            log.info("Preferred company catalog was not added to the HR scrape")
    for item in extra_companies or []:
        if isinstance(item, dict):
            name = _WS_RE.sub(" ", str(item.get("name") or item.get("company") or "").strip())
            website = str(item.get("website") or "").strip()
        else:
            name = _WS_RE.sub(" ", str(item or "").strip())
            website = ""
        key = company_key(name)
        if len(name) < 2 or not key:
            continue
        if key not in grouped:
            stub = {"company": name}
            if website:
                stub["company_career_url"] = website
            grouped[key] = [stub]
            display[key] = name
        elif website and not any(row.get("company_career_url") for row in grouped[key]):
            grouped[key][0]["company_career_url"] = website
    return {display[key]: rows for key, rows in grouped.items()}


def _load_directory_companies() -> list[dict]:
    """Companies saved in the companies table, including ones with no current job."""
    try:
        from jobscraper.db import COMPANIES_TABLE, get_conn, mysql_configured
    except Exception:
        return []
    if not mysql_configured():
        return []
    conn = get_conn()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT name, website FROM {COMPANIES_TABLE} WHERE name IS NOT NULL AND TRIM(name) <> ''")
            return [
                {"name": str(row.get("name") or "").strip(), "website": str(row.get("website") or "").strip()}
                for row in (cur.fetchall() or [])
            ]
    except Exception:
        log.exception("Could not read the companies table for HR contacts")
        return []


def _discover_pages(company: str) -> list[str]:
    """Public career and contact pages for a company that has no saved website."""
    urls: list[str] = []
    try:
        from jobscraper.career_portal import _search_links

        urls.extend(_company_guesses(company))
        urls.extend(_search_links(company)[:4])
    except Exception:
        log.info("Career page search failed for %s", company)
        urls.extend(_company_guesses(company))
    found: list[str] = []
    seen: set[str] = set()
    for url in urls:
        clean = _safe_http(url)
        if not clean or clean in seen or _aggregator(clean):
            continue
        seen.add(clean)
        found.append(clean)
        if len(found) >= 5:
            break
    return found


def _company_guesses(company: str) -> list[str]:
    slugs = _company_slugs(company)
    urls: list[str] = []
    for slug in slugs:
        urls.extend(
            [
                f"https://www.{slug}.com.sa/",
                f"https://www.{slug}.com.sa/careers",
                f"https://www.{slug}.com.sa/en/careers",
                f"https://www.{slug}.com/",
                f"https://www.{slug}.com/careers",
                f"https://www.{slug}.com/en/careers",
                f"https://www.{slug}.com/contact-us",
                f"https://www.{slug}.com.sa/contact-us",
                f"https://careers.{slug}.com/",
                f"https://jobs.{slug}.com/",
            ]
        )
    return urls


def _company_slugs(company: str) -> list[str]:
    parts = [re.sub(r"[^a-z0-9]", "", part.casefold()) for part in re.findall(r"[^\W_]+", company or "", flags=re.UNICODE)]
    distinctive = [part for part in parts if len(part) >= 3 and part not in _GENERIC_TOKENS]
    slugs: list[str] = []

    def add(value: str) -> None:
        if len(value) >= 3 and value not in slugs:
            slugs.append(value)

    if distinctive:
        add("".join(distinctive))
    if parts:
        add("".join(parts))
    for part in distinctive:
        add(part)
    return slugs[:4]


def _email_belongs_to_company(email: str, company: str, website: str) -> bool:
    domain = email.split("@", 1)[-1].casefold()
    host = (urlparse(website).hostname or "").casefold()
    if host.startswith("www."):
        host = host[4:]
    if host and (domain == host or domain.endswith("." + host) or host.endswith("." + domain) or host.endswith(domain)):
        return True
    labels = [part.replace("-", "") for part in domain.split(".") if part]
    return any(
        label == slug or label.startswith(slug) or label.endswith(slug)
        for slug in _company_slugs(company)
        if len(slug) >= 4
        for label in labels
    )


def _page_mentions_company(page: str, url: str, company: str) -> bool:
    hay = f"{url} {_TAG_RE.sub(' ', page[:12000])}".casefold()
    slugs = _company_slugs(company)
    if any(slug in hay.replace(" ", "") or slug in hay for slug in slugs if len(slug) >= 4):
        return True
    tokens = [part for part in re.findall(r"[a-z0-9]{4,}", company.casefold()) if part not in _GENERIC_TOKENS]
    return bool(tokens) and all(token in hay for token in tokens[:2])


def _load_job_rows() -> list[dict]:
    rows = _load_jobs_mysql()
    if rows:
        return rows
    path = ROOT / "data" / "jobs.json"
    if not path.exists():
        return []
    try:
        text = path.read_text(encoding="utf-8").replace("\x00", "").strip()
        payload, _ = json.JSONDecoder().raw_decode(text)
    except (OSError, json.JSONDecodeError, ValueError):
        return []
    return payload if isinstance(payload, list) else []


def _load_jobs_mysql() -> list[dict]:
    try:
        from jobscraper.db import JOBS_TABLE, get_conn, mysql_configured
    except Exception:
        return []
    if not mysql_configured():
        return []
    conn = get_conn()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT company, title, url, company_career_url, "
                f"LEFT(description, 4000) AS description, "
                f"LEFT(raw_description, 8000) AS raw_description "
                f"FROM {JOBS_TABLE} "
                f"WHERE company IS NOT NULL AND TRIM(company) <> ''"
            )
            return list(cur.fetchall() or [])
    except Exception:
        log.exception("Could not read jobs for HR contacts")
        return []


def _clean_email(value: str) -> str:
    email = html.unescape(unquote(value or "")).strip().strip(".,;:<>()[]{}\"'").lower()
    email = email.split("?", 1)[0]
    if email.startswith("mailto:"):
        email = email[7:]
    return email


def _keep_email(email: str, *, listing: bool) -> bool:
    if email.count("@") != 1:
        return False
    local, domain = email.split("@", 1)
    if not local or not domain or "." not in domain:
        return False
    if any(email.endswith(ext) for ext in _SKIP_EMAIL_EXT):
        return False
    if domain in _SKIP_EMAIL_DOMAINS or any(domain.endswith("." + item) for item in _SKIP_EMAIL_DOMAINS):
        return False
    if local in _SKIP_EMAIL_LOCAL:
        return False
    if listing:
        return True
    return _hr_local(local) or local in {"info", "contact", "hello", "office", "admin"}


def _hr_local(local: str) -> bool:
    parts = [part for part in re.split(r"[._+\-]+", local) if part]
    folded = local.replace("_", "").replace("-", "").replace(".", "")
    tokens = {token.replace(".", "").replace("-", "") for token in _HR_LOCAL}
    if folded in tokens:
        return True
    if any(part in _HR_LOCAL or part in tokens for part in parts):
        return True
    if any(folded.startswith(token) or folded.endswith(token) for token in tokens if len(token) >= 4):
        return True
    return any(token in folded for token in tokens if len(token) >= 5)


def _email_rank(email: str) -> tuple[int, str]:
    local = email.split("@", 1)[0]
    return (0 if _hr_local(local) else 1, email)


def _unique(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        item = str(value or "").strip()
        key = item.casefold()
        if not item or key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def _parse_raw(value) -> dict | list | str:
    if isinstance(value, (dict, list)):
        return value
    text = str(value or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return text
    return parsed


def _aggregator(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == item or host.endswith("." + item) for item in _AGGREGATOR_HOSTS)


def _safe_http(url: str) -> str:
    try:
        from jobscraper.career_portal import _safe_url

        return _safe_url(url)
    except Exception:
        parsed = urlparse((url or "").strip())
        if parsed.scheme in {"http", "https"} and parsed.hostname:
            return parsed.geturl()
        return ""


def _site_root(url: str) -> str:
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.hostname:
        return ""
    return f"{parsed.scheme}://{parsed.hostname}/"


def _fetch_page(url: str) -> str:
    try:
        from jobscraper.career_portal import _fetch

        result = _fetch(url, timeout=6, accept="text/html,*/*", max_bytes=800_000)
    except Exception:
        return ""
    if not result:
        return ""
    status, _final, body = result
    if status >= 400:
        return ""
    return body or ""


def _read_store(path: Path | None = None) -> dict:
    target = path or STORE_FILE
    if not target.exists():
        return {"updated_at": None, "contacts": []}
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"updated_at": None, "contacts": []}
    if not isinstance(payload, dict):
        return {"updated_at": None, "contacts": []}
    payload.setdefault("contacts", [])
    return payload


def _write_store(payload: dict, path: Path | None = None) -> None:
    target = path or STORE_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(target)


def _store_scraped_at() -> str | None:
    return _read_store().get("updated_at")


def _read_state() -> dict:
    if not STATE_FILE.exists():
        return {}
    try:
        payload = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _write_state(payload: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    current = _read_state()
    current.update(payload)
    STATE_FILE.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")


def _merge_one(row: dict) -> None:
    stored = _read_store()
    contacts = [item for item in (stored.get("contacts") or []) if isinstance(item, dict)]
    key = company_key(row.get("company") or "")
    kept = [item for item in contacts if company_key(item.get("company") or "") != key]
    kept.append(row)
    scraped_at = datetime.now(timezone.utc).isoformat()
    _write_store({"updated_at": scraped_at, "contacts": kept})
    _save_mysql([row], scraped_at)


def _save_mysql(contacts: list[dict], scraped_at: str) -> None:
    try:
        from jobscraper.db import get_conn, mysql_configured
    except Exception:
        return
    if not mysql_configured():
        return
    conn = get_conn()
    if conn is None:
        return
    stamp = _mysql_stamp(scraped_at)
    try:
        with conn.cursor() as cur:
            cur.execute(CREATE_HR_CONTACTS_SQL)
            for row in contacts:
                cur.execute(
                    f"INSERT INTO {TABLE} ("
                    "company, normalized_name, email, phone, emails, phones, website, career_page, sources, scraped_at"
                    ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                    "ON DUPLICATE KEY UPDATE company=VALUES(company), email=VALUES(email), phone=VALUES(phone), "
                    "emails=VALUES(emails), phones=VALUES(phones), website=VALUES(website), "
                    "career_page=VALUES(career_page), sources=VALUES(sources), scraped_at=VALUES(scraped_at)",
                    (
                        str(row.get("company") or "")[:255],
                        company_key(row.get("company") or ""),
                        str(row.get("email") or "")[:255],
                        str(row.get("phone") or "")[:64],
                        json.dumps(row.get("emails") or [], ensure_ascii=False),
                        json.dumps(row.get("phones") or [], ensure_ascii=False),
                        str(row.get("website") or "")[:1000],
                        str(row.get("career_page") or "")[:1000],
                        json.dumps(row.get("sources") or [], ensure_ascii=False),
                        stamp,
                    ),
                )
    except Exception:
        log.exception("Could not save HR contacts to MySQL")


def _load_mysql() -> list[dict]:
    try:
        from jobscraper.db import get_conn, mysql_configured
    except Exception:
        return []
    if not mysql_configured():
        return []
    conn = get_conn()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(CREATE_HR_CONTACTS_SQL)
            cur.execute(
                f"SELECT company, email, phone, emails, phones, website, career_page, sources, scraped_at "
                f"FROM {TABLE} ORDER BY company"
            )
            rows = []
            for row in cur.fetchall() or []:
                rows.append(
                    {
                        "company": row.get("company") or "",
                        "email": row.get("email") or "",
                        "phone": row.get("phone") or "",
                        "emails": _json_list(row.get("emails")),
                        "phones": _json_list(row.get("phones")),
                        "website": row.get("website") or "",
                        "career_page": row.get("career_page") or "",
                        "sources": _json_list(row.get("sources")),
                        "scraped_at": str(row.get("scraped_at") or ""),
                    }
                )
            return rows
    except Exception:
        log.exception("Could not read HR contacts from MySQL")
        return []


def _database_status(json_rows: int) -> dict:
    status = {
        "json_file": "data/hr_contacts.json",
        "json_rows": json_rows,
        "mysql_table": TABLE,
        "mysql_configured": False,
        "mysql_rows": None,
        "saved_in_mysql": False,
    }
    try:
        from jobscraper.db import get_conn, mysql_configured

        status["mysql_configured"] = mysql_configured()
        if not status["mysql_configured"]:
            return status
        conn = get_conn()
        if conn is None:
            return status
        with conn.cursor() as cur:
            cur.execute(CREATE_HR_CONTACTS_SQL)
            cur.execute(f"SELECT COUNT(*) AS n FROM {TABLE}")
            row = cur.fetchone() or {}
        status["mysql_rows"] = int(row.get("n") or 0)
        status["saved_in_mysql"] = status["mysql_rows"] > 0
    except Exception as exc:
        status["mysql_error"] = str(exc)[:200]
    return status


def _json_list(value) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    text = str(value or "").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return []
    return parsed if isinstance(parsed, list) else []


def _mysql_stamp(value: str) -> str:
    text = (value or "").replace("T", " ").replace("Z", "")
    if "+" in text:
        text = text.split("+", 1)[0]
    return text[:26] or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
