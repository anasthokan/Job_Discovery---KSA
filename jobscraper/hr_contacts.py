"""Company-wise HR emails and phone numbers for Saudi employers.

The weekly scrape reads hiring contacts published in saved job listings, then
opens each company's own website and reads its careers and contact pages.
Companies come from the jobs table, the companies table, and the preferred
employer catalog. Job boards and applicant-tracking portals are never treated
as a company website.
"""

from __future__ import annotations

import html
import ipaddress
import json
import logging
import os
import re
import socket
import ssl
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import lru_cache
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlparse

from jobscraper.hr_company_sites import KNOWN_SITES

log = logging.getLogger("jobscraper.hr_contacts")

ROOT = Path(__file__).resolve().parent.parent
STORE_FILE = ROOT / "data" / "hr_contacts.json"
STATE_FILE = ROOT / "data" / "hr_contacts_state.json"
TABLE = "hr_contacts"
STORE_VERSION = 2
MAX_AGE = timedelta(days=7)
_LOCK = threading.Lock()
_STORE_LOCK = threading.RLock()
_WORKERS = 12
_CHECKPOINT_EVERY = 40
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)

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

_EMAIL_RE = re.compile(r"(?<![A-Z0-9._%+\-])[A-Z0-9][A-Z0-9._%+\-]*@[A-Z0-9\-]+(?:\.[A-Z0-9\-]+)*\.[A-Z]{2,24}(?![A-Z0-9\-])", re.I)
_MAILTO_RE = re.compile(r"mailto:([^\"'\s>?&]+)", re.I)
_TEL_RE = re.compile(r"tel:([^\"'<>]+)", re.I)
_WA_RE = re.compile(r"(?:wa\.me/|whatsapp\.com/send/?\?phone=)\+?(\d{10,15})", re.I)
_CFEMAIL_RE = re.compile(r"data-cfemail=[\"']([0-9a-f]+)[\"']", re.I)
_PHONE_RE = re.compile(
    r"(?<![\w/=.\-])(?:\+|00)\s?966[\s\-.]?\(?0?\)?[\s\-.]?\d(?:[\s\-.]?\d){8}(?![\w])"
    r"|(?<![\w/=.\-])966[\s\-.]?5(?:[\s\-.]?\d){8}(?![\w])"
    r"|(?<![\w/=.\-])05(?:[\s\-.]?\d){8}(?![\w])"
    r"|(?<![\w/=.\-])01[1-7](?:[\s\-.]?\d){7}(?![\w])"
    r"|(?<![\w/=.\-])9200(?:[\s\-.]?\d){5}(?![\w])"
    r"|(?<![\w/=.\-])800(?:[\s\-.]?\d){7}(?![\w])"
)
_PHONE_CONTEXT = re.compile(
    r"phone|tel\b|telephone|call|mobile|mob\b|whats\s?app|contact|reach|cv|resume|hr\b|recruit|"
    r"رقم|جوال|هاتف|واتس|تواصل|اتصال|للتواصل",
    re.I,
)
_TAG_RE = re.compile(r"<[^>]+>")
_NOISE_RE = re.compile(r"<(script|style|noscript|svg|template)\b.*?</\1\s*>|<!--.*?-->", re.I | re.S)
_WS_RE = re.compile(r"\s+")
_HREF_RE = re.compile(r"<a\b[^>]*?href\s*=\s*[\"']([^\"'#]+)[\"'][^>]*>(.*?)</a>", re.I | re.S)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_SITE_NAME_RE = re.compile(r"<meta[^>]+property=[\"']og:site_name[\"'][^>]+content=[\"']([^\"']+)", re.I)
_INDUSTRY_WORDS = {
    "bank", "capital", "investment", "investments", "hospital", "hospitals", "medical", "health",
    "healthcare", "pharmacy", "pharmacies", "logistics", "telecom", "insurance", "university",
    "school", "hotel", "hotels", "clinic", "clinics", "construction", "contracting", "engineering",
    "consulting", "recruitment", "manpower", "energy", "power", "retail", "food", "foods",
}
_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_HAS_ARABIC_DIGIT = re.compile(r"[٠-٩۰-۹]")
_PHONE_HINT = re.compile(r"966|0[15]|9200|800|tel:|wa\.me|whatsapp", re.I)
_URL_RE = re.compile(r"https?://\S+|www\.\S+")
_NOT_HIRING_CONTEXT = re.compile(
    r"accommodat|accomodat|disabilit|accessib|adjustment|impersonat|fraud|scam|phishing|"
    r"should be reported|report (?:it|this|any)|missing required information|"
    r"do not (?:email|send)|unsubscribe|assistance completing|authenticity|suspicious",
    re.I,
)

_GENERIC_TOKENS = {
    "saudi", "arabia", "arabian", "ksa", "company", "co", "group", "limited", "ltd", "llc", "inc",
    "corp", "corporation", "gmbh", "plc", "pte", "fze", "fzco", "fz", "fzc", "holding", "holdings",
    "the", "and", "of", "for", "al", "el", "middle", "east", "mena", "gulf", "international",
    "global", "national", "regional", "branch", "office", "services", "service", "solutions",
    "solution", "technologies", "technology", "tech", "trading", "contracting", "consulting",
    "consultancy", "industries", "industrial", "est", "establishment", "factory", "bank", "power",
    "energy", "capital", "retail", "medical", "hospital", "hospitals", "health", "healthcare",
    "pharmacy", "pharmacies", "logistics", "markets", "systems", "digital", "engineering",
    "management", "development", "investment", "investments", "projects", "general", "enterprises",
    "enterprise", "private", "pvt", "sa", "ag", "bv", "nv", "spa", "srl", "llp", "lp", "scientific",
    "hq", "headquarters", "recruitment", "recruiting", "manpower", "construction", "food", "foods",
    "real", "estate", "properties", "hotel", "hotels", "clinic", "clinics", "center", "centre",
    "school", "university", "media", "marketing", "agency", "studio", "design", "labs", "lab",
    "software", "it", "online", "store", "shop", "restaurant", "restaurants", "cafe", "coffee",
}
_LEGAL_TOKENS = {
    "co", "company", "limited", "ltd", "llc", "inc", "corp", "corporation", "gmbh", "plc", "pte",
    "fze", "fzco", "fz", "fzc", "fzllc", "the", "est", "establishment", "ag", "bv", "nv", "llp",
    "lp", "pvt", "private", "branch", "of", "and", "for",
}
_REGION_TOKENS = {"saudi", "arabia", "arabian", "ksa", "middle", "east", "mena", "gulf", "regional", "hq"}
_BAD_COMPANY = re.compile(
    r"^(unknown|n/?a|none|null|confidential.*|private|company|employer|client|hiring|campus|remote|"
    r"staffing|recruiter|recruitment agency|various|other|test|anonymous.*|undisclosed.*|"
    r"default company.*|.*confidential (?:company|employer|client)|"
    r"شركة|شركة خاصة|سري|جهة خاصة)$",
    re.I,
)

_SKIP_EMAIL_DOMAINS = {
    "example.com", "email.com", "domain.com", "yourdomain.com", "yourcompany.com", "company.com",
    "sentry.io", "wixpress.com", "schema.org", "wordpress.com", "google.com", "gstatic.com",
    "googleapis.com", "cloudflare.com", "w3.org", "jquery.com", "github.com", "githubusercontent.com",
    "indeed.com", "indeedemail.com", "linkedin.com", "bayt.com", "naukrigulf.com", "glassdoor.com",
    "g.us", "s.whatsapp.net", "whatsapp.net", "headcountlabs.com", "devglobaljobs.com",
    "gulfdevjobs.com", "founditgulf.com", "gulftalent.com", "myworkday.com", "workday.com",
    "greenhouse.io", "lever.co", "smartrecruiters.com", "workable.com", "zohorecruit.com",
    "careers-page.com", "manatal.com", "htmlstream.com", "sentry-next.wixpress.com", "test.com",
    "sample.com", "xyz.com", "abc.com",
}
_FREE_MAIL = {
    "gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "live.com", "icloud.com", "msn.com",
    "aol.com", "protonmail.com", "proton.me", "ymail.com", "mail.com", "outlook.sa", "yahoo.co.uk",
}
_SKIP_EMAIL_LOCAL = {
    "noreply", "no-reply", "donotreply", "do-not-reply", "privacy", "legal", "abuse", "webmaster",
    "postmaster", "mailer-daemon", "notifications", "notification", "name", "yourname", "youremail",
    "your.email", "user", "username", "email", "example", "test", "john.doe", "jane.doe", "johndoe",
    "someone", "dpo", "gdpr", "security", "press", "media", "investor", "investors", "ir",
    "compliance", "ethics", "billing", "unsubscribe", "support", "helpdesk", "sales", "marketing",
    "procurement", "vendors", "supplier", "suppliers", "accounts", "finance", "customerservice",
    "customercare", "care", "feedback", "complaints", "info.privacy",
}
_SKIP_EMAIL_PARTS = (
    "accommodat", "accomodat", "accessib", "disabilit", "privacy", "dataprotection", "data.protection",
    "data-protection", "noreply", "no-reply", "donotreply", "do-not-reply", "candidateaccount",
    "fraud", "scam", "whistle", "ethic", "compliance", "investor", "unsubscribe", "greenhousesupport",
    "workdaysupport", "recruitingsupport", "applicant.support", "candidatesupport", "candidate.support",
    "adjustment", "reasonable", "eeo", "gdpr", "dpo.", "security", "phishing", "webmaster",
    "assistance", "support", "ta-ops", "taops", "ta-operations", "taenablement", "talentss",
    "peopleservices", "recruitmentpartners", "agencies", "agency",
)
_SKIP_EMAIL_EXT = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js", ".ico", ".woff", ".woff2")
_HR_LOCAL = (
    "hr", "hrs", "hrd", "hrm", "hcm", "career", "careers", "job", "jobs", "recruit", "recruitment",
    "recruiting", "recruiter", "recruiters", "talent", "talents", "hiring", "hire", "cv", "cvs",
    "resume", "resumes", "apply", "people", "vacancy", "vacancies", "employment", "join", "joinus",
    "humanresources", "human.resources", "human-resources", "humancapital", "staffing", "workwithus",
    "tawtheef", "tawzif", "personnel", "onboarding", "ta", "rec",
)
_HR_TOKENS = frozenset(re.sub(r"[.\-]", "", token) for token in _HR_LOCAL)
_HR_LONG = tuple(token for token in _HR_TOKENS if len(token) >= 5)
_GENERAL_LOCAL = {"info", "contact", "contactus", "hello", "office", "admin", "enquiries", "enquiry", "inquiries", "inquiry", "mail"}

_PORTAL_HOSTS = (
    # Job boards and social sites
    "indeed.com", "linkedin.com", "glassdoor.com", "bayt.com", "naukrigulf.com", "naukri.com",
    "gulftalent.com", "google.com", "bing.com", "facebook.com", "twitter.com", "x.com",
    "instagram.com", "youtube.com", "tiktok.com", "whatsapp.com", "wa.me", "t.me", "bit.ly",
    "lnkd.in", "devglobaljobs.com", "gulfdevjobs.com", "headcountlabs.com", "founditgulf.com",
    "foundit.in", "monstergulf.com", "monster.com", "ziprecruiter.com", "simplyhired.com",
    "jooble.org", "talent.com", "bebee.com", "careerjet.com", "careerjet.com.sa", "adzuna.com",
    "jobsyn.org", "jobrapido.com", "wuzzuf.net", "akhtaboot.com", "mihnati.com", "tanqeeb.com",
    "laimoon.com", "careers.sa", "mawahebna.com", "whitecarrot.ai", "opportunty.com", "remote.com", "gulfhire.com", "emploive.com", "growthroles.com", "dice.com",
    "builtin.com", "remotive.com", "remoteok.com", "wellfound.com", "drjobpro.com",
    "expatriates.com", "gulfcareers.com", "gccrecruitments.com", "oilgasalert.com", "rigzone.com",
    "energyjobshop.com", "efinancialcareers.com", "jadarat.sa", "sabbar.com", "wazaef.net",
    "forasna.com", "hiring.cafe", "hiringcafe.com", "jobgether.com", "himalayas.app", "jobicy.com",
    "arbeitnow.com", "whatjobs.com", "jobleads.com", "jobsora.com", "neuvoo.com", "recruit.net",
    "upwork.com", "freelancer.com", "wikipedia.org", "crunchbase.com", "zoominfo.com",
    "rocketreach.co", "signalhire.com", "dnb.com", "bloomberg.com", "reuters.com",
    # Applicant-tracking portals
    "myworkdayjobs.com", "myworkdaysite.com", "workday.com", "oraclecloud.com", "oraclecloud.eu",
    "taleo.net", "workable.com", "zohorecruit.com", "zohorecruit.eu", "zohorecruit.in",
    "zohorecruit.com.au", "smartrecruiters.com", "careers-page.com", "manatal.com",
    "successfactors.com", "successfactors.eu", "sapsf.com", "sapsf.eu", "sapsf.cn", "jobs2web.com",
    "greenhouse.io", "grnh.se", "lever.co", "ashbyhq.com", "icims.com", "bamboohr.com",
    "teamtailor.com", "applytojob.com", "jazzhr.com", "breezy.hr", "keka.com",
    "recruitmentplatform.com", "ultipro.com", "ukg.com", "ukg.net", "dover.com", "dover.io",
    "comeet.com", "comeet.co", "betterteam.com", "dayforcehcm.com", "recruitee.com", "personio.de",
    "personio.com", "jobvite.com", "adp.com", "paylocity.com", "paycomonline.net", "rippling.com",
    "pinpointhq.com", "freshteam.com", "darwinbox.in", "darwinbox.com", "jobylon.com",
    "jobscore.com", "eightfold.ai", "phenompeople.com", "avature.net", "csod.com", "brassring.com",
    "jobdiva.com", "ceipal.com", "recruitcrm.io", "trakstar.com", "recruiterbox.com", "homerun.co",
    "join.com", "softgarden.io", "elevatus.io", "zenats.com", "talentera.com", "mename.com",
    "mename.net", "talemetry.com", "careerplug.com", "hireology.com", "applicantpro.com",
    "isolvedhire.com", "clearcompany.com", "recruitingbypaycor.com", "jobsoid.com",
    "zappyhire.com", "talentlyft.com", "factorialhr.com", "hibob.com", "getro.com", "gem.com",
    "polymer.co", "ycombinator.com", "workatastartup.com", "hrapply.com", "appone.com",
    # Form and site builders
    "forms.gle", "typeform.com", "jotform.com", "notion.site", "notion.so", "airtable.com",
    "wixsite.com", "blogspot.com", "wordpress.com", "medium.com", "linktr.ee", "carrd.co",
    "github.io", "vercel.app", "netlify.app", "herokuapp.com", "web.app", "pages.dev",
    "amazonaws.com", "cloudfront.net", "azurewebsites.net", "sharepoint.com", "example.com",
)
_PORTAL_SET = frozenset(_PORTAL_HOSTS)
_JOB_BOARDS = frozenset({
    "indeed.com", "linkedin.com", "glassdoor.com", "bayt.com", "naukrigulf.com", "naukri.com",
    "gulftalent.com", "devglobaljobs.com", "gulfdevjobs.com", "headcountlabs.com", "founditgulf.com",
    "foundit.in", "monstergulf.com", "careers.sa", "mawahebna.com", "gulfhire.com", "emploive.com",
    "growthroles.com", "jobsyn.org", "drjobpro.com", "mihnati.com", "tanqeeb.com", "wuzzuf.net",
    "sabbar.com", "jadarat.sa", "gulfcareers.com", "jooble.org", "talent.com", "bebee.com",
    "opportunty.com", "remote.com", "jobgether.com", "whitecarrot.ai",
})
_CAREER_SUBDOMAINS = frozenset({"careers", "career", "jobs", "job", "apply", "recruitment", "recruiting", "talent", "join", "hiring", "work"})
_SECOND_LEVEL = {"com", "co", "net", "org", "gov", "edu", "ac", "med", "sch", "pub", "or", "ne"}
_OK_TLDS = {
    "com", "sa", "net", "org", "co", "io", "ai", "tech", "ae", "me", "biz", "info", "app", "dev",
    "global", "group", "company", "consulting", "solutions", "digital", "agency", "media", "health",
    "care", "clinic", "energy", "engineering", "construction", "properties", "estate", "finance",
    "capital", "bank", "insurance", "travel", "tours", "hotel", "restaurant", "cafe", "food",
    "store", "shop", "online", "site", "website", "world", "life", "live", "studio", "design",
    "academy", "education", "school", "training", "law", "legal", "ltd", "inc", "llc", "corp",
    "pro", "xyz", "cloud", "software", "systems", "network", "services", "management", "ventures",
    "partners", "holdings", "industries", "logistics", "express", "delivery", "auto", "cars",
    "fashion", "beauty", "salon", "spa", "fit", "fitness", "sport", "sports", "events", "marketing",
    "tv", "fm", "news", "one", "plus", "works", "team", "center", "zone", "space", "link", "page",
    "gov", "edu", "int", "aero", "asia", "mobi", "jobs", "careers", "recruitment", "hr",
}
_KSA_SIGNAL = re.compile(
    r"saudi|ksa\b|riyadh|jeddah|jiddah|dammam|khobar|dhahran|makkah|mecca|madinah|medina|jubail|"
    r"yanbu|tabuk|abha|qassim|neom|\+966|00966|السعودية|الرياض|جدة|الدمام|الخبر|المملكة",
    re.I,
)
_PARKED = re.compile(
    r"domain (?:is )?for sale|buy this domain|this domain (?:may be|is) (?:for sale|parked)|"
    r"parked (?:free|domain)|sedoparking|dan\.com|afternic|hugedomains|godaddy\.com/domainsearch|"
    r"domain has expired|account suspended|default web site page|welcome to nginx|apache2 .* default|"
    r"index of /|coming soon</title>|under construction</title>",
    re.I,
)
_CAREER_LINK = re.compile(r"careers?\b|jobs?\b|join[-_ ]?us|join[-_ ]?our|work[-_ ]?with[-_ ]?us|vacanc|recruitment\b|وظائف|توظيف|انضم", re.I)
_CONTACT_LINK = re.compile(r"contact|reach[-_ ]?us|get[-_ ]?in[-_ ]?touch|اتصل|تواصل", re.I)
_ABOUT_LINK = re.compile(r"about|who[-_ ]?we[-_ ]?are|من نحن|عن الشركة", re.I)

_LAST: dict = {
    "ok": None,
    "running": False,
    "companies": 0,
    "with_email": 0,
    "with_phone": 0,
    "pages_read": 0,
    "checked": 0,
    "to_check": 0,
    "fetch_pages": None,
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
    """How many company websites one run opens."""
    try:
        cap = int(_env("HR_CONTACTS_MAX_COMPANIES", "1500") or "1500")
    except ValueError:
        cap = 1500
    return max(1, min(cap, 5000))


def fetch_pages_default() -> bool:
    return _truthy("HR_CONTACTS_FETCH_PAGES", "true")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _age(stamp: str | None) -> timedelta | None:
    if not stamp:
        return None
    try:
        value = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - value


# ---------------------------------------------------------------- companies


def clean_company(name: str) -> str:
    """Drop employer codes and stray punctuation from a scraped company name."""
    text = _WS_RE.sub(" ", html.unescape(str(name or ""))).strip()
    if not text:
        return ""
    text = re.sub(r"^\((?:[A-Z]{2,4}|\d{1,8})\)\s*", "", text)
    text = re.sub(r"^[A-Z]{2}_[A-Z0-9]+\s+", "", text)
    text = re.sub(r"^(?:0\d+|\d{4,}[A-Za-z]?|\d{2,3}[a-z]|\d+-\d{4,})\s*[-–:]?\s+(?=\D)", "", text)
    text = re.sub(r"^(\d{1,3})\s+(?=[A-Z].*\b(?:Limited|Ltd|LLC|GmbH|Inc|Company|Arabia|Saudi|Middle East|Regional)\b)", "", text)
    text = re.sub(r"^(?:Saudi Arabia|KSA)\s*[-–]\s*Branch of\s+", "", text, flags=re.I)
    text = text.strip(" .,-–—_|:;·•*")
    if "|" in text:
        left, right = [part.strip() for part in text.split("|", 1)]
        if left and right and re.search(r"[A-Za-z]", left) and (re.search(r"[\u0600-\u06FF]", right) or len(right) <= 20):
            text = left
    if "·" in text:
        text = text.split("·", 1)[0].strip()
    text = re.sub(r"\s*\[[^\]]*\]\s*$", "", text).strip(" .,-–—_|:;")
    return text


def _usable_company(name: str) -> bool:
    if len(name) < 2 or len(name) > 90:
        return False
    if _BAD_COMPANY.match(name):
        return False
    if not re.search(r"[^\W\d_]", name):
        return False
    if len(name.split()) > 12 or "…" in name or "..." in name:
        return False
    return True


def company_key(name: str) -> str:
    return _WS_RE.sub(" ", (name or "").strip().lower())[:255]


def _ascii(text: str) -> str:
    return unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii").casefold()


def _words(company: str) -> list[str]:
    text = _ascii(company).replace("&", " and ")
    text = re.sub(r"\([^)]*\)", " ", text)
    return re.findall(r"[a-z0-9]+", text)


def _core_words(company: str) -> list[str]:
    words = [word for word in _words(company) if word not in _LEGAL_TOKENS]
    trimmed = [word for word in words if word not in _REGION_TOKENS]
    return trimmed or words


@lru_cache(maxsize=8192)
def _company_slugs(company: str) -> tuple[str, ...]:
    core = _core_words(company)
    distinctive = [word for word in core if word not in _GENERIC_TOKENS and len(word) >= 3]
    slugs: list[str] = []

    def add(value: str) -> None:
        if 3 <= len(value) <= 40 and value not in slugs:
            slugs.append(value)

    if core:
        add("".join(core))
    full = [word for word in _words(company) if word not in _LEGAL_TOKENS]
    if full:
        add("".join(full))
    if distinctive:
        add("".join(distinctive))
        if len(distinctive[0]) >= 4:
            add(distinctive[0])
    return tuple(slugs[:4])


# ---------------------------------------------------------------- extraction


def _digits(text: str) -> str:
    return text.translate(_ARABIC_DIGITS) if _HAS_ARABIC_DIGIT.search(text) else text


def _visible_text(page: str) -> str:
    text = _NOISE_RE.sub(" ", page or "")
    text = re.sub(r"<(?:br|/p|/div|/li|/h\d|/tr|/td)\b[^>]*>", "\n", text, flags=re.I)
    text = _TAG_RE.sub(" ", text)
    return _digits(html.unescape(text))


def _decode_cfemail(value: str) -> str:
    try:
        data = bytes.fromhex(value)
        return "".join(chr(byte ^ data[0]) for byte in data[1:])
    except (ValueError, IndexError):
        return ""


def extract_emails(text: str, *, listing: bool = False) -> list[str]:
    """Hiring emails from listing text or a public company page."""
    source = text or ""
    if "@" not in source and "%40" not in source and "&#64;" not in source and "cfemail" not in source:
        return []
    blob = html.unescape(unquote(source)).replace("\\n", " ").replace("\\t", " ").replace("\\r", " ")
    blob = re.sub(r"u003[ce]|u0022", " ", blob)
    found: list[str] = []
    seen: set[str] = set()
    plain = _visible_text(blob) if "<" in blob else blob
    candidates = [*_MAILTO_RE.findall(blob), *(_decode_cfemail(code) for code in _CFEMAIL_RE.findall(source))]
    candidates.extend(_EMAIL_RE.findall(plain))
    lowered = plain.lower()
    for raw in candidates:
        email = _clean_email(raw)
        if not email or email in seen:
            continue
        if not _keep_email(email, listing=listing):
            continue
        at = lowered.find(email)
        if at >= 0 and _NOT_HIRING_CONTEXT.search(plain[max(0, at - (220 if listing else 120)): at]):
            continue
        seen.add(email)
        found.append(email)
    found.sort(key=_email_rank)
    return found


def _own_numbers() -> set[str]:
    numbers = {"966563226748"}
    for name in ("WHATSAPP_GROUP_ID", "SIGNUP_DIGEST_WHATSAPP"):
        value = _env(name).split("-")[0].split("@")[0]
        digits = re.sub(r"\D", "", value)
        if digits:
            numbers.add(digits)
    return {"+" + digits for digits in numbers}


def extract_phones(text: str, *, listing: bool = False) -> list[str]:
    """Saudi phone numbers from tel: and WhatsApp links and contact text."""
    source = _digits(text or "")
    if not _PHONE_HINT.search(source):
        return []
    source = html.unescape(unquote(source))
    blocked = _own_numbers()
    found: list[str] = []
    seen: set[str] = set()

    def add(phone: str) -> None:
        if phone and phone not in seen and phone not in blocked:
            seen.add(phone)
            found.append(phone)

    for raw in [*_TEL_RE.findall(source), *_WA_RE.findall(source)]:
        add(normalize_phone(raw))
    plain = _visible_text(source) if "<" in source else source
    plain = _URL_RE.sub(" ", plain)
    if "@" in plain:
        plain = _EMAIL_RE.sub(" ", plain)
    for match in _PHONE_RE.finditer(plain):
        raw = match.group(0)
        phone = normalize_phone(raw)
        if not phone:
            continue
        explicit = raw.lstrip().startswith(("+", "00"))
        if listing or not explicit:
            window = plain[max(0, match.start() - 80): match.end() + 30]
            if not _PHONE_CONTEXT.search(window):
                continue
        add(phone)
    return found


def normalize_phone(value: str) -> str:
    digits = re.sub(r"\D+", "", _digits(value or ""))
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("966"):
        local = digits[3:].lstrip("0")
    elif digits.startswith("0"):
        local = digits[1:]
    else:
        local = digits
    if len(local) == 9 and re.fullmatch(r"5[0-9]\d{7}|1[1-7]\d{7}|9200\d{5}", local):
        pass
    elif len(local) == 10 and local.startswith("800"):
        pass
    else:
        return ""
    tail = local[-7:]
    if len(set(tail)) == 1 or tail in {"1234567", "2345678", "3456789", "7654321"}:
        return ""
    return "+966" + local


def _clean_email(value: str) -> str:
    email = html.unescape(unquote(value or "")).strip().lower()
    email = email.split("?", 1)[0]
    if email.startswith("mailto:"):
        email = email[7:]
    match = _EMAIL_RE.search(email.strip(".,;:<>()[]{}\"'*_"))
    return match.group(0).strip(".") if match else ""


def _keep_email(email: str, *, listing: bool) -> bool:
    if email.count("@") != 1 or len(email) > 120:
        return False
    local, domain = email.split("@", 1)
    if not local or not domain or "." not in domain or len(local) > 64:
        return False
    if any(email.endswith(ext) for ext in _SKIP_EMAIL_EXT):
        return False
    if domain in _SKIP_EMAIL_DOMAINS or any(domain.endswith("." + item) for item in _SKIP_EMAIL_DOMAINS):
        return False
    if local in _SKIP_EMAIL_LOCAL or any(part in local for part in _SKIP_EMAIL_PARTS):
        return False
    if re.fullmatch(r"[0-9a-f]{16,}", local) or re.search(r"@\d+x\.", email):
        return False
    if listing:
        return True
    return _hr_local(local) or local in _GENERAL_LOCAL


@lru_cache(maxsize=8192)
def _hr_local(local: str) -> bool:
    parts = [part for part in re.split(r"[._+\-\d]+", local) if part]
    folded = "".join(parts)
    if folded in _HR_TOKENS or any(part in _HR_TOKENS for part in parts):
        return True
    if (folded.startswith("hr") and len(folded) <= 10) or folded in {"askhr", "myhr", "askhrteam"}:
        return True
    return any(token in folded for token in _HR_LONG)


def _email_rank(email: str) -> tuple[int, int, str]:
    local, domain = email.split("@", 1)
    if _hr_local(local):
        rank = 0
    elif local in _GENERAL_LOCAL:
        rank = 2
    else:
        rank = 1
    return (rank, 1 if domain in _FREE_MAIL else 0, email)


def _unique(values) -> list[str]:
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


# ---------------------------------------------------------------- websites


def _host(url: str) -> str:
    try:
        host = (urlparse(url or "").hostname or "").lower().rstrip(".")
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def _domain(host: str) -> str:
    labels = [label for label in (host or "").lower().split(".") if label]
    if len(labels) <= 2:
        return ".".join(labels)
    if labels[-2] in _SECOND_LEVEL and len(labels[-1]) == 2:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _is_portal(url: str) -> bool:
    host = _host(url)
    if not host:
        return True
    labels = host.split(".")
    return any(".".join(labels[i:]) in _PORTAL_SET for i in range(len(labels) - 1))


def _safe_http(url: str) -> str:
    return _parse_http(str(url or ""))


@lru_cache(maxsize=16384)
def _parse_http(url: str) -> str:
    raw = html.unescape(str(url or "")).strip()
    if raw.startswith("//"):
        raw = "https:" + raw
    if raw and "://" not in raw and re.match(r"^[\w.-]+\.[a-z]{2,}(/|$)", raw, re.I):
        raw = "https://" + raw
    try:
        parsed = urlparse(raw)
        host = (parsed.hostname or "").lower().rstrip(".")
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"} or "." not in host:
        return ""
    if host.endswith((".local", ".internal", ".localhost")):
        return ""
    try:
        ipaddress.ip_address(host)
        return ""
    except ValueError:
        pass
    return parsed._replace(fragment="").geturl()


def _site_root(url: str) -> str:
    parsed = urlparse(url or "")
    if not parsed.scheme or not parsed.hostname:
        return ""
    return f"{parsed.scheme}://{parsed.hostname.lower()}/"


def _employer_site(url: str) -> str:
    clean = _safe_http(url)
    if not clean or _is_portal(clean):
        return ""
    host = _host(clean)
    domain = _domain(host)
    sub = host[: -len(domain)].strip(".") if host != domain else ""
    if sub and any(label in _CAREER_SUBDOMAINS for label in sub.split(".")):
        return f"https://www.{domain}/"
    return _site_root(clean).replace("http://", "https://", 1)


def _host_matches_company(host: str, company: str) -> bool:
    label = _domain(host).split(".")[0].replace("-", "")
    if len(label) < 3:
        return False
    for slug in _company_slugs(company):
        if label == slug or (len(slug) >= 5 and (label.startswith(slug) or slug.startswith(label) and len(label) >= 5)):
            return True
    core = _core_words(company)
    distinctive = [word for word in core if word not in _GENERIC_TOKENS and len(word) >= 4]
    return bool(distinctive) and distinctive[0] in label


_SUBDOMAIN_ATS = (
    "zohorecruit.com", "zohorecruit.eu", "zohorecruit.in", "teamtailor.com", "applytojob.com",
    "breezy.hr", "keka.com", "icims.com", "pinpointhq.com", "freshteam.com", "darwinbox.in",
    "darwinbox.com", "taleo.net", "jobvite.com",
)
_PATH_ATS = ("careers-page.com", "jobvite.com", "comeet.com", "recruitcrm.io")


@lru_cache(maxsize=16384)
def _ats_tenant(url: str) -> str:
    if not url:
        return ""
    host = _host(url)
    domain = _domain(host)
    token = ""
    if domain in _SUBDOMAIN_ATS and host != domain:
        token = host.split(".")[0].removeprefix("careers-")
    elif domain in _PATH_ATS:
        path = [part for part in urlparse(url).path.split("/") if part]
        token = path[0] if path else ""
    else:
        try:
            from jobscraper.career_portal import _ats_from_url

            info = _ats_from_url(url) or {}
        except Exception:
            return ""
        token = str(info.get("tenant") or info.get("token") or "")
    token = re.sub(r"[^a-z0-9-]", "", token.lower())
    if token in {"embed", "jobs", "job", "careers", "www", "api", "apply", "boards", "oneclick-ui"}:
        return ""
    if re.fullmatch(r"[0-9a-f]{8,}", token) and re.search(r"\d", token):
        return ""
    return token if len(token) >= 3 else ""


def _career_root(url: str) -> str:
    """Turn a single job posting into the employer's careers board."""
    clean = _safe_http(url)
    if not clean:
        return ""
    parsed = urlparse(clean)
    host = _host(clean)
    domain = _domain(host)
    if domain in _JOB_BOARDS:
        return ""
    path = [part for part in parsed.path.split("/") if part]
    base = f"{parsed.scheme}://{parsed.hostname}"
    if domain == "myworkdayjobs.com" and path:
        parts = path[:2] if re.fullmatch(r"[a-z]{2}(?:-[A-Za-z]{2})?", path[0]) and len(path) > 1 else path[:1]
        return f"{base}/{'/'.join(parts)}"
    if domain == "oraclecloud.com" and "sites" in path:
        index = path.index("sites")
        return f"{base}/{'/'.join(path[: index + 2])}"
    if domain == "ultipro.com" and "JobBoard" in path:
        index = path.index("JobBoard")
        return f"{base}/{'/'.join(path[: index + 2])}"
    if domain in {"greenhouse.io", "lever.co", "ashbyhq.com", "smartrecruiters.com", "workable.com", "careers-page.com"} and path:
        if path[0].lower() in {"j", "embed", "api", "oneclick-ui"}:
            return ""
        return f"{base}/{path[0]}"
    if domain in {"bamboohr.com", "recruitee.com", *_SUBDOMAIN_ATS}:
        return f"{base}/"
    if not _is_portal(clean):
        sub = host[: -len(domain)].strip(".") if host != domain else ""
        if sub and any(label in _CAREER_SUBDOMAINS for label in sub.split(".")):
            return f"https://{parsed.hostname}/"
        for index, part in enumerate(path):
            if re.fullmatch(r"(?:careers?|jobs?|join-us|vacancies)", part, re.I):
                return f"{base}/{'/'.join(path[: index + 1])}"
        return f"{base}{parsed.path}"
    return clean


def _email_belongs_to_company(email: str, company: str, website: str) -> bool:
    domain = email.split("@", 1)[-1].casefold()
    if domain in _FREE_MAIL:
        return False
    host = _host(website)
    if host and _domain(domain) == _domain(host):
        return True
    return _host_matches_company(domain, company)


def _suggest(query: str) -> list[dict]:
    status, _final, body = _http_get(
        "https://autocomplete.clearbit.com/v1/companies/suggest?query=" + quote(query),
        timeout=5,
        accept="application/json",
    )
    if status != 200:
        return []
    try:
        rows = json.loads(body)
    except json.JSONDecodeError:
        return []
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _known_site(company: str) -> str:
    domain = KNOWN_SITES.get(company_key(company))
    if not domain:
        return ""
    host = domain if _domain(domain) != domain else "www." + domain
    return f"https://{host}/"


def _lookup_domains(company: str) -> list[str]:
    """Company domains from a public company-name directory."""
    core = _core_words(company)
    if not core:
        return []
    wanted = "".join(core)
    full = "".join(word for word in _words(company) if word not in _LEGAL_TOKENS)
    distinctive = [word for word in core if word not in _GENERIC_TOKENS and len(word) >= 4]
    short = "".join(distinctive)
    found: list[tuple[int, str]] = []

    def collect(rows: list[dict], names: set[str]) -> None:
        for row in rows:
            domain = str(row.get("domain") or "").lower().strip()
            name = "".join(_core_words(str(row.get("name") or "")))
            label = _domain(domain).split(".")[0].replace("-", "")
            if not domain or (name not in names and label not in names):
                continue
            tld = domain.rsplit(".", 1)[-1]
            if tld not in _OK_TLDS or _is_portal("https://" + domain):
                continue
            rank = 0 if tld == "sa" else 1 if tld == "com" else 2
            if label not in names:
                rank += 3
            found.append((rank, domain))

    collect(_suggest(" ".join(core)), {wanted, full})
    if not found and len(short) >= 6 and short != wanted:
        collect(_suggest(" ".join(distinctive)), {short})
    found.sort(key=lambda item: item[0])
    return _unique(domain for _rank, domain in found)[:3]


def _guess_domains(company: str, tenant: str = "") -> list[str]:
    core = _core_words(company)
    distinctive = [word for word in core if word not in _GENERIC_TOKENS and len(word) >= 3]
    domains: list[str] = []
    if re.fullmatch(r"[\w-]+\.(?:com|sa|com\.sa|net|io|ai|co)", company.strip().lower()):
        domains.append(company.strip().lower())
    brand = re.sub(r"\d+$", "", tenant)
    if len(brand) >= 4:
        domains.append(f"{brand}.com")
    if not distinctive:
        return _unique(domains)
    joined = "".join(core)
    if 5 <= len(joined) <= 30:
        domains.extend([f"{joined}.com.sa", f"{joined}.sa", f"{joined}.com"])
    return _unique(domains)


@lru_cache(maxsize=16384)
def _resolves(host: str) -> bool:
    result: list = []

    def lookup() -> None:
        try:
            result.extend(socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP))
        except OSError:
            pass

    worker = threading.Thread(target=lookup, name="hr-dns", daemon=True)
    worker.start()
    worker.join(4)
    if worker.is_alive():
        return False
    infos = result
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    return bool(infos)


def _page_is_company(page: str, url: str, company: str, *, trusted: bool = False, tenant: str = "") -> bool:
    if not page:
        return False
    if trusted:
        return True
    if len(page) < 300 or _PARKED.search(page[:20000]):
        return False
    title_match = _TITLE_RE.search(page)
    title = html.unescape(title_match.group(1)) if title_match else ""
    site_name = " ".join(_SITE_NAME_RE.findall(page[:100000]))
    text = _visible_text(page[:400000])
    compact = re.sub(r"[^a-z0-9]", "", _ascii(title + " " + site_name + " " + text[:30000]))
    heading = re.sub(r"[^a-z0-9]", "", _ascii(title + " " + html.unescape(site_name)))
    core = _core_words(company)
    if not core:
        return company.casefold() in text.casefold()
    joined = "".join(core)
    distinctive = [word for word in core if word not in _GENERIC_TOKENS and len(word) >= 3]
    host = _host(url)
    flat = _domain(host).split(".")[0].replace("-", "")
    brand = re.sub(r"\d+$", "", tenant).replace("-", "")
    if len(brand) >= 4 and (flat == brand or (flat == joined and len(flat) >= 5 and brand.startswith(flat))):
        # The employer's own hiring portal names this brand.
        return flat in compact or page.lower().count(flat) >= 3
    if not distinctive:
        return False
    if joined in heading or joined in compact:
        named = True
    elif len(distinctive) >= 2 and all(word in compact for word in distinctive):
        named = True
    elif len(distinctive) == 1 and len(distinctive[0]) >= 5 and distinctive[0] in heading:
        named = True
    elif flat == joined and len(flat) >= 6 and re.search(r"[\u0600-\u06FF]", title):
        named = page.lower().count(flat) >= 3
    else:
        named = False
    if not named:
        return False
    industry = [word for word in core if word in _INDUSTRY_WORDS]
    if industry and joined not in compact and not re.search(r"[\u0600-\u06FF]", title) and not any(word in compact for word in industry):
        return False
    if host.endswith(".sa"):
        return True
    return bool(_KSA_SIGNAL.search(text) or _KSA_SIGNAL.search(page[:200000]))


# ---------------------------------------------------------------- http


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = _safe_http(newurl)
        if not target or not _resolves(urlparse(target).hostname or ""):
            return None
        return super().redirect_request(req, fp, code, msg, headers, target)


def _ssl_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    try:
        import certifi

        context.load_verify_locations(certifi.where())
    except Exception:
        pass
    return context


_OPENER = urllib.request.build_opener(_SafeRedirect, urllib.request.HTTPSHandler(context=_ssl_context()))


def _http_get(url: str, *, timeout: float = 6, accept: str = "text/html,application/xhtml+xml,*/*;q=0.8") -> tuple[int, str, str]:
    target = _safe_http(url)
    if not target:
        return 0, "", ""
    host = urlparse(target).hostname or ""
    if not _resolves(host):
        return 0, "", ""
    target = quote(target, safe=":/?#[]@!$&'()*+,;=%~")
    request = urllib.request.Request(
        target,
        headers={"User-Agent": _UA, "Accept": accept, "Accept-Language": "en-US,en;q=0.9,ar;q=0.8"},
    )
    deadline = time.monotonic() + timeout * 2
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            kind = (response.headers.get("Content-Type") or "").lower()
            if kind and not any(part in kind for part in ("html", "text", "json", "xml")):
                return 0, "", ""
            chunks = []
            size = 0
            while size < 900_000 and time.monotonic() < deadline:
                chunk = response.read(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
            charset = response.headers.get_content_charset() or "utf-8"
            try:
                body = b"".join(chunks).decode(charset, "replace")
            except LookupError:
                body = b"".join(chunks).decode("utf-8", "replace")
            return response.status, response.geturl(), body
    except urllib.error.HTTPError as exc:
        return exc.code, target, ""
    except Exception:
        return 0, "", ""


def _fetch_page(url: str) -> tuple[str, str]:
    status, final, body = _http_get(url)
    if status != 200:
        return url, ""
    return final or url, body


def _read(fetch, url: str) -> tuple[str, str]:
    result = fetch(url)
    if isinstance(result, tuple):
        return result
    return url, result or ""


# ---------------------------------------------------------------- listings


def _parse_raw(value) -> dict:
    if isinstance(value, dict):
        return value
    text = str(value or "").strip()
    if not text.startswith("{"):
        return {}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _raw_text(raw: dict) -> str:
    parts = []
    for key in ("jobDescription", "description", "descriptionExcerpt", "company_description", "content"):
        value = raw.get(key)
        if isinstance(value, str) and value:
            parts.append(html.unescape(value))
    return "\n".join(parts)


def _new_company(name: str, *, catalog: bool = False) -> dict:
    return {
        "company": name,
        "emails": [],
        "phones": [],
        "website": "",
        "career_page": "",
        "tenant": "",
        "job_count": 0,
        "catalog": catalog,
    }


_MENTIONED_URL = re.compile(r"(?:https?://|www\.)([A-Za-z0-9.-]+\.[A-Za-z]{2,})", re.I)


def _mentioned_site(text: str, company: str) -> str:
    """The company's own website when a job listing links to it."""
    slugs = _company_slugs(company)
    if not slugs:
        return ""
    for host in _MENTIONED_URL.findall(text or ""):
        domain = _domain(host.lower())
        label = domain.split(".")[0].replace("-", "")
        if len(label) >= 3 and label in slugs[:2]:
            site = _employer_site(f"https://www.{domain}/")
            if site:
                return site
    return ""


def _add_job(entry: dict, job: dict) -> None:
    entry["job_count"] += 1
    raw = _parse_raw(job.get("raw_description"))
    description = str(job.get("description") or "")
    text = description
    extra = _raw_text(raw)
    if extra and len(extra) > len(description):
        text = description + "\n" + extra
    emails = extract_emails(text, listing=True)
    listed = raw.get("emails")
    if listed:
        listed_text = " ".join(map(str, listed)) if isinstance(listed, list) else str(listed)
        lowered = text.lower()
        # Indeed repeats emails from the description; trust the context check when it is there.
        extra_emails = [email for email in extract_emails(listed_text, listing=True) if email not in lowered]
        emails = _unique([*emails, *extra_emails])
    phones = extract_phones(text, listing=True)
    if emails:
        entry["emails"] = _unique([*entry["emails"], *emails])[:8]
    if phones:
        entry["phones"] = _unique([*entry["phones"], *phones])[:5]

    career = _safe_http(str(job.get("company_career_url") or ""))
    if career and not entry["career_page"]:
        if _is_portal(career) or _host_matches_company(_host(career), entry["company"]):
            entry["career_page"] = _career_root(career)
    if career and not entry["career_page"]:
        direct_host = _host(_safe_http(str(raw.get("company_url_direct") or ""))) or _host(entry["website"])
        if direct_host and _domain(direct_host) == _domain(_host(career)):
            entry["career_page"] = _career_root(career)
    if entry["website"] and entry["tenant"]:
        return
    links = [raw.get("job_url_direct"), raw.get("apply_url"), career, job.get("url")]
    if not entry["website"]:
        direct = _employer_site(str(raw.get("company_url_direct") or ""))
        if direct:
            entry["website"] = direct
        else:
            for link in links:
                site = _employer_site(str(link or ""))
                if site and _host_matches_company(_host(site), entry["company"]):
                    entry["website"] = site
                    break
            else:
                entry["website"] = _mentioned_site(text, entry["company"])
    if not entry["tenant"]:
        for link in links:
            tenant = _ats_tenant(str(link or ""))
            if tenant:
                entry["tenant"] = tenant
                break


def _finish_company(entry: dict) -> dict:
    entry["emails"].sort(key=_email_rank)
    if entry["company"].islower() and " " in entry["company"]:
        entry["company"] = entry["company"].title()
    known = _known_site(entry["company"])
    if known:
        entry["website"] = known
    if not entry["website"]:
        for email in entry["emails"]:
            domain = email.split("@", 1)[1]
            if domain in _FREE_MAIL:
                continue
            if (
                _host_matches_company(domain, entry["company"])
                or _hr_local(email.split("@", 1)[0])
                or not _words(entry["company"])
            ):
                site = _employer_site("https://" + _domain(domain))
                if site:
                    entry["website"] = site
                    break
    return entry


def _group_jobs(jobs, *, include_catalog: bool = True, extra_companies=None) -> dict[str, dict]:
    grouped: dict[str, dict] = {}
    for job in jobs:
        if not isinstance(job, dict):
            continue
        name = clean_company(job.get("company") or "")
        if not _usable_company(name):
            continue
        key = company_key(name)
        entry = grouped.get(key)
        if entry is None:
            entry = grouped[key] = _new_company(name)
        elif entry["company"].islower() and not name.islower():
            entry["company"] = name
        _add_job(entry, job)
    if include_catalog:
        try:
            from jobscraper.preferred_jobs import INDUSTRIES

            for rows in INDUSTRIES.values():
                for item in rows:
                    name = clean_company(item.get("name") or "")
                    key = company_key(name)
                    if not key:
                        continue
                    entry = grouped.setdefault(key, _new_company(name, catalog=True))
                    entry["catalog"] = True
                    if not entry["tenant"]:
                        entry["tenant"] = re.sub(r"\d+$", "", str(item.get("tenant") or item.get("token") or "").lower())
        except Exception:
            log.info("Preferred company catalog was not added to the HR scrape")
    for item in extra_companies or []:
        if isinstance(item, dict):
            name = clean_company(item.get("name") or item.get("company") or "")
            website = _employer_site(str(item.get("website") or ""))
        else:
            name, website = clean_company(str(item or "")), ""
        if not _usable_company(name):
            continue
        entry = grouped.setdefault(company_key(name), _new_company(name))
        if website and not entry["website"]:
            entry["website"] = website
    return {key: _finish_company(entry) for key, entry in grouped.items()}


def _iter_jobs(company: str = ""):
    from jobscraper.db import JOBS_TABLE, close_conn, get_conn, mysql_configured

    if mysql_configured():
        last_id = 0
        seen_any = False
        try:
            while True:
                conn = get_conn()
                if conn is None:
                    break
                sql = (
                    f"SELECT id, company, url, company_career_url, description, raw_description "
                    f"FROM {JOBS_TABLE} WHERE id > %s AND company IS NOT NULL AND company <> ''"
                )
                params: list = [last_id]
                if company:
                    sql = (
                        f"SELECT id, company, url, company_career_url, description, raw_description "
                        f"FROM {JOBS_TABLE} WHERE company LIKE %s ORDER BY id DESC LIMIT 100"
                    )
                    escaped = company.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                    params = [f"%{escaped}%"]
                else:
                    sql += " ORDER BY id LIMIT 300"
                with conn.cursor() as cur:
                    cur.execute(sql, params)
                    rows = cur.fetchall() or []
                if not rows:
                    break
                seen_any = True
                last_id = int(rows[-1]["id"])
                yield from rows
                if company:
                    break
            if seen_any or company:
                return
        except Exception:
            close_conn()
            log.exception("Could not read jobs for HR contacts")
            if seen_any:
                raise
    path = ROOT / "data" / "jobs.json"
    if not path.exists():
        return
    try:
        payload, _ = json.JSONDecoder().raw_decode(path.read_text(encoding="utf-8").replace("\x00", "").strip())
    except (OSError, ValueError):
        return
    for job in payload if isinstance(payload, list) else []:
        if not company or company.casefold() in str(job.get("company") or "").casefold():
            yield job


def _load_directory_companies() -> list[dict]:
    """Companies saved in the companies table, including ones with no current job."""
    try:
        from jobscraper.db import COMPANIES_TABLE, get_conn, mysql_configured

        if not mysql_configured():
            return []
        conn = get_conn()
        if conn is None:
            return []
        with conn.cursor() as cur:
            cur.execute(f"SELECT name, website FROM {COMPANIES_TABLE} WHERE name IS NOT NULL AND TRIM(name) <> ''")
            return [
                {"name": str(row.get("name") or "").strip(), "website": str(row.get("website") or "").strip()}
                for row in (cur.fetchall() or [])
            ]
    except Exception:
        log.exception("Could not read the companies table for HR contacts")
        return []


# ---------------------------------------------------------------- crawling


def _find_website(entry: dict, fetch, discover) -> tuple[str, str, int]:
    """Return (website root, homepage html, pages read)."""
    company = entry["company"]
    read = 0
    known = entry.get("website") or ""
    tenant = entry.get("tenant") or ""
    if known:
        final, page = _read(fetch, known)
        read += 1
        if not page and fetch is _fetch_page:
            host = urlparse(known).hostname or ""
            other = host[4:] if host.startswith("www.") else "www." + host
            final, page = _read(fetch, f"https://{other}/")
            read += 1
            career = entry.get("career_page") or ""
            if not page and career and _domain(_host(career)) == _domain(_host(known)):
                final, page = _read(fetch, career)
                read += 1
            if not page:
                for sub in ("careers", "jobs"):
                    candidate = f"{sub}.{_domain(_host(known))}"
                    if _resolves(candidate):
                        final, page = _read(fetch, f"https://{candidate}/")
                        read += 1
                        if page:
                            break
        if page and not _is_portal(final):
            return _site_root(final) or known, page, read
        if page:
            known = ""
        else:
            return known, "", read
    if entry.get("catalog") and discover is None:
        return known, "", read
    if discover is not None:
        candidates = list(discover(company) or [])
    else:
        guesses = _guess_domains(company, tenant)
        found = _lookup_domains(company)
        saudi = [domain for domain in found if domain.endswith(".sa")]
        if tenant:
            brand = re.sub(r"\d+$", "", tenant).replace("-", "")
            own = [domain for domain in found if brand.startswith(_domain(domain).split(".")[0].replace("-", ""))]
            domains = _unique([*own, *guesses[:1]]) if own else _unique([*guesses[:1], *saudi, *found, *guesses[1:]])
        else:
            domains = _unique([*saudi, *found, *guesses])
        candidates = []
        for domain in domains:
            if _resolves("www." + domain):
                candidates.append(f"https://www.{domain}/")
            elif _resolves(domain):
                candidates.append(f"https://{domain}/")
            if len(candidates) >= 5:
                break
    deadline = time.monotonic() + 25
    for url in candidates[:5]:
        if time.monotonic() > deadline:
            break
        final, page = _read(fetch, url)
        if not page:
            continue
        read += 1
        if _is_portal(final):
            continue
        if _page_is_company(page, final, company, trusted=discover is not None, tenant=tenant):
            return _site_root(final) or url, page, read
    return known, "", read


def _site_links(page: str, base: str) -> list[str]:
    home = _domain(_host(base))
    careers: list[str] = []
    contacts: list[str] = []
    about: list[str] = []
    for href, label in _HREF_RE.findall(page[:600000]):
        href = html.unescape(href).strip()
        if href.lower().startswith(("mailto:", "tel:", "javascript:")):
            continue
        url = _safe_http(urljoin(base, href))
        if not url or _domain(_host(url)) != home or _is_portal(url):
            continue
        path = unquote(urlparse(url).path)
        if re.search(r"\.(pdf|jpe?g|png|zip|docx?|xlsx?)$", path, re.I):
            continue
        label_text = _TAG_RE.sub(" ", label).strip()[:60]
        text = f"{path} {label_text}"
        if _CAREER_LINK.search(path) or _CAREER_LINK.fullmatch(label_text) or re.fullmatch(r"(?:join us|careers?|jobs|work with us)", label_text, re.I):
            careers.append(url)
        elif _CONTACT_LINK.search(text):
            contacts.append(url)
        elif _ABOUT_LINK.search(text):
            about.append(url)

    def best(urls: list[str], count: int) -> list[str]:
        def rank(url: str) -> tuple:
            lowered = url.lower()
            local = 0 if re.search(r"/(?:en-)?sa(?:/|-)|saudi|ksa|riyadh", lowered) else 1
            return (local, urlparse(url).path.count("/"), len(url))
        return sorted(_unique(urls), key=rank)[:count]

    ordered = [*best(careers, 2), *best(contacts, 2), *best(about, 1)]
    if not careers:
        ordered.append(urljoin(base, "/careers"))
    if not contacts:
        ordered.extend([urljoin(base, "/contact-us"), urljoin(base, "/contact")])
    return [url for url in _unique(ordered) if url.rstrip("/") != base.rstrip("/")][:5]


_JSON_EMAIL = re.compile(r"\\?[\"']email\\?[\"']\s*:\s*\\?[\"']([^\"'\\]{5,120})\\?[\"']", re.I)
_JSON_PHONE = re.compile(r"\\?[\"']telephone\\?[\"']\s*:\s*\\?[\"']([^\"'\\]{8,30})\\?[\"']", re.I)
_FOREIGN_MAILBOX = re.compile(r"(?:^|[._-])(?:uk|us|usa|in|india|eu|de|fr|au|ca|sg|pk|eg|egypt)(?:$|[._-])|india|southasia|ukie|apac", re.I)


def _page_contacts(page: str, company: str, website: str, *, careers: bool) -> tuple[list[str], list[str]]:
    emails = [email for email in extract_emails(page) if _email_belongs_to_company(email, company, website)]
    for raw in _JSON_EMAIL.findall(page):
        email = _clean_email(raw)
        if email and email not in emails and _keep_email(email, listing=False) and _email_belongs_to_company(email, company, website):
            emails.append(email)
    if careers:
        text = _visible_text(page)
        for match in _EMAIL_RE.finditer(text):
            email = _clean_email(match.group(0))
            if email in emails or not _keep_email(email, listing=True):
                continue
            window = text[max(0, match.start() - 120): match.start()]
            if re.search(r"\b(cv|resume|apply|application|career|recruit|hr)\b|السيرة", window, re.I):
                if _email_belongs_to_company(email, company, website):
                    emails.append(email)
    emails = [email for email in emails if not _FOREIGN_MAILBOX.search(email.split("@", 1)[0])]
    phones = extract_phones(page)
    blocked = _own_numbers()
    for raw in _JSON_PHONE.findall(page):
        phone = normalize_phone(raw)
        if phone and phone not in phones and phone not in blocked:
            phones.append(phone)
    # Toll-free and unified numbers are customer-service lines.
    phones = [phone for phone in phones if not phone.startswith(("+966800", "+9669200"))]
    return emails, phones[:3]


def _crawl_company(entry: dict, fetch, discover=None) -> tuple[dict, int]:
    company = entry["company"]
    website, home, read = _find_website(entry, fetch, discover)
    emails: list[str] = []
    phones: list[str] = []
    career_page = entry.get("career_page") or ""
    links: list[str] = []
    if home:
        page_emails, page_phones = _page_contacts(home, company, website, careers=False)
        emails.extend(page_emails)
        phones.extend(page_phones)
        links = _site_links(home, website)
    if website and career_page and not _is_portal(career_page) and _domain(_host(career_page)) == _domain(_host(website)):
        if career_page.rstrip("/") != website.rstrip("/"):
            links = _unique([career_page, *links])[:5]
    deadline = time.monotonic() + 30
    if links:
        for url in links:
            if time.monotonic() > deadline:
                break
            final, page = _read(fetch, url)
            read += 1
            if not page or _domain(_host(final)) != _domain(_host(website)):
                continue
            path = unquote(urlparse(final).path)
            careers = bool(_CAREER_LINK.search(path) or _host(final).split(".")[0] in _CAREER_SUBDOMAINS)
            foreign = re.search(r"/(?:in|us|uk|en-us|en-in|en-gb|de|fr|au|ca)(?:/|$)", path, re.I)
            if careers and not career_page and not foreign and len(path.strip("/").split("/")) <= 3:
                career_page = final.split("?", 1)[0].replace(":443/", "/", 1)
            page_emails, page_phones = _page_contacts(page, company, website, careers=careers)
            emails.extend(page_emails)
            phones.extend(page_phones)
            if any(_hr_local(email.split("@")[0]) for email in emails) and phones:
                break
    original = entry.get("website") or ""
    if original and website and _host(website).rsplit(".", 1)[-1] not in _OK_TLDS:
        website = original
    return {"website": website, "career_page": career_page, "emails": _unique(emails), "phones": _unique(phones)[:4]}, read


def _row(entry: dict, crawled: dict | None = None, previous: dict | None = None) -> dict:
    emails = list(entry["emails"])
    phones = list(entry["phones"])
    sources = ["job_listing"] if emails or phones else []
    website = entry.get("website") or ""
    career_page = entry.get("career_page") or ""
    checked_at = None
    if crawled is not None:
        website = crawled.get("website") or website
        career_page = crawled.get("career_page") or career_page
        if crawled.get("emails") or crawled.get("phones"):
            sources.append("company_page")
        emails = _unique([*emails, *crawled.get("emails", [])])
        phones = _unique([*phones, *crawled.get("phones", [])])
        checked_at = _now()
    elif previous and previous.get("checked_at"):
        website = previous.get("website") or website
        career_page = previous.get("career_page") or career_page
        if "company_page" in (previous.get("sources") or []):
            sources.append("company_page")
            emails = _unique([*emails, *(previous.get("emails") or [])])
            phones = _unique([*phones, *(previous.get("phones") or [])])
        checked_at = previous.get("checked_at")
    emails = sorted(emails, key=_email_rank)[:8]
    phones = phones[:5]
    return {
        "company": entry["company"],
        "email": emails[0] if emails else "",
        "phone": phones[0] if phones else "",
        "emails": emails,
        "phones": phones,
        "website": website,
        "career_page": career_page,
        "sources": _unique(sources),
        "job_count": entry.get("job_count", 0),
        "scraped_at": _now(),
        "checked_at": checked_at,
    }


def _share_same_site(rows: dict[str, dict]) -> None:
    """Branches that share one company website share its published contacts."""
    by_site: dict[str, list[dict]] = {}
    for row in rows.values():
        site = _domain(_host(row.get("website") or ""))
        if site:
            by_site.setdefault(site, []).append(row)
    for site, group in by_site.items():
        if len(group) < 2 or len(group) > 8:
            continue
        emails = sorted(
            _unique(email for row in group for email in row["emails"] if _domain(email.split("@")[-1]) == site),
            key=_email_rank,
        )[:8]
        phones = _unique(
            phone for row in group if "company_page" in (row.get("sources") or []) for phone in row["phones"]
        )[:5]
        for row in group:
            if not row["emails"] and emails:
                row["emails"], row["email"] = list(emails), emails[0]
                row["sources"] = _unique([*row["sources"], "same_company"])
            if not row["phones"] and phones:
                row["phones"], row["phone"] = list(phones), phones[0]
                row["sources"] = _unique([*row["sources"], "same_company"])


# ---------------------------------------------------------------- runs


def scrape_hr_contacts(
    *,
    fetch_pages: bool = True,
    limit: int | None = None,
    already_locked: bool = False,
    fetch=None,
    store_path: Path | None = None,
    jobs: list[dict] | None = None,
    extra_companies: list | None = None,
    discover=None,
    resume: bool = False,
) -> dict:
    """Scrape HR emails and phones company by company, saving as it goes."""
    owned = False
    if not already_locked:
        if not _LOCK.acquire(blocking=False):
            raise HrContactsError("An HR contacts scrape is already running.")
        owned = True
    started = _now()
    live = store_path is None

    def progress(**values) -> None:
        if live:
            _LAST.update(values)
            _write_state(dict(_LAST))

    progress(ok=None, running=True, started_at=started, error=None, checked=0, to_check=0, pages_read=0)
    try:
        previous = {company_key(row["company"]): dict(row) for row in _stored_rows(store_path)}
        source = jobs if jobs is not None else _iter_jobs()
        if extra_companies is None:
            extra_companies = _load_directory_companies() if jobs is None else []
        companies = _group_jobs(source, include_catalog=jobs is None, extra_companies=extra_companies)
        if not companies:
            raise HrContactsError("No companies were found to scrape.")
        rows = {key: _row(entry, previous=previous.get(key)) for key, entry in companies.items()}
        for key, old in previous.items():
            if key not in rows and (old.get("emails") or old.get("phones")) and old.get("checked_at"):
                rows[key] = old
        _persist(rows, store_path, replace=True)
        progress(companies=len(rows), with_email=_count(rows, "emails"), with_phone=_count(rows, "phones"))

        pages_read = 0
        checked = 0
        if fetch_pages:
            cap = max_companies() if limit is None else max(1, min(int(limit), 5000))
            order = sorted(
                companies,
                key=lambda key: (
                    0 if companies[key]["catalog"] else 1,
                    0 if _host(companies[key]["website"]).endswith(".sa") else 1,
                    0 if companies[key]["website"] else 1,
                    0 if companies[key]["job_count"] else 1,
                    -companies[key]["job_count"],
                    key,
                ),
            )
            queue = []
            done = 0
            for key in order:
                row = rows[key]
                age = _age(row.get("checked_at"))
                if resume and age is not None and age < MAX_AGE:
                    done += 1
                    continue
                if row["emails"] and row["phones"]:
                    continue
                if len(queue) + done >= cap:
                    break
                queue.append(key)
            progress(to_check=len(queue))
            fetcher = fetch or _fetch_page
            batch: list[dict] = []
            with ThreadPoolExecutor(max_workers=_WORKERS if fetch is None else 2, thread_name_prefix="hr-contacts") as pool:
                futures = {pool.submit(_crawl_company, companies[key], fetcher, discover): key for key in queue}
                for future in as_completed(futures):
                    key = futures[future]
                    checked += 1
                    try:
                        crawled, read = future.result()
                    except Exception:
                        log.info("HR contact crawl failed for %s", key, exc_info=True)
                        crawled, read = {}, 0
                    pages_read += read
                    row = _row(companies[key], crawled)
                    old = previous.get(key)
                    if old and not (row["emails"] or row["phones"]) and not crawled.get("website"):
                        row = _row(companies[key], previous=old)
                        row["checked_at"] = _now()
                    rows[key] = row
                    batch.append(row)
                    if len(batch) >= _CHECKPOINT_EVERY:
                        _persist(rows, store_path, changed=batch)
                        batch = []
                        progress(
                            checked=checked,
                            pages_read=pages_read,
                            with_email=_count(rows, "emails"),
                            with_phone=_count(rows, "phones"),
                        )
            _share_same_site(rows)
            _persist(rows, store_path, replace=True)
        finished = _now()
        report = {
            "ok": True,
            "running": False,
            "companies": len(rows),
            "with_email": _count(rows, "emails"),
            "with_phone": _count(rows, "phones"),
            "pages_read": pages_read,
            "checked": checked,
            "scraped_at": finished,
            "fetch_pages": fetch_pages,
        }
        progress(**report, error=None, finished_at=finished)
        log.info("HR contacts scrape finished %s", report)
        return report
    except Exception as exc:
        progress(ok=False, running=False, error=str(exc)[:500], finished_at=_now())
        log.exception("HR contacts scrape failed")
        raise
    finally:
        if owned:
            _LOCK.release()


def _count(rows: dict[str, dict], field: str) -> int:
    return sum(1 for row in rows.values() if row.get(field))


def start_scrape_background(*, fetch_pages: bool | None = None, limit: int | None = None, resume: bool = False) -> dict:
    if not _LOCK.acquire(blocking=False):
        raise HrContactsError("An HR contacts scrape is already running.")
    pages = fetch_pages_default() if fetch_pages is None else bool(fetch_pages)
    cap = max_companies() if limit is None else max(1, min(int(limit), 5000))

    def _run() -> None:
        try:
            scrape_hr_contacts(fetch_pages=pages, limit=cap, already_locked=True, resume=resume)
        except Exception:
            log.exception("Background HR contacts scrape failed")
        finally:
            _LOCK.release()

    threading.Thread(target=_run, name="hr-contacts-scrape", daemon=True).start()
    return {
        "ok": True,
        "started": True,
        "running": True,
        "fetch_pages": pages,
        "limit": cap,
        "message": "HR email and phone scrape started. Poll /api/hr-contacts/status.",
    }


def scheduled_hr_contacts_scrape() -> dict:
    """Weekly company-wise HR mail and mobile scrape."""
    if not enabled():
        log.info("Weekly HR contacts scrape is off")
        return {"ok": True, "skipped": "disabled"}
    log.info("Weekly HR contacts scrape starting")
    try:
        return scrape_hr_contacts(fetch_pages=fetch_pages_default())
    except HrContactsError as exc:
        log.info("Weekly HR contacts scrape skipped: %s", exc)
        return {"ok": True, "skipped": str(exc)}


def resume_if_needed() -> bool:
    """Start or continue the scrape when the saved list is missing, stale, or unfinished."""
    if not enabled() or _LOCK.locked():
        return False
    store = _read_store()
    state = _read_state()
    age = _age(state.get("finished_at"))
    if state.get("version") == STORE_VERSION and state.get("ok") is False and age is not None and age < timedelta(minutes=30):
        return False
    unfinished = bool(state.get("running")) or state.get("ok") is False
    if fetch_pages_default() and state.get("fetch_pages") is False:
        unfinished = True
    stale = age is None or age > MAX_AGE + timedelta(days=1)
    if store.get("version") == STORE_VERSION and store.get("contacts") and not unfinished and not stale:
        return False
    try:
        start_scrape_background(resume=True)
    except HrContactsError:
        return False
    log.info("HR contacts scrape resumed in the background")
    return True


def scrape_company(company: str, *, fetch_pages: bool = False, fetch=None, jobs=None, discover=None) -> dict:
    name = clean_company(company)
    key = company_key(name)
    source = jobs if jobs is not None else _iter_jobs(name)
    grouped = _group_jobs(source, include_catalog=False)
    entry = grouped.get(key)
    if entry is None and len(grouped) == 1:
        entry = next(iter(grouped.values()))
    if entry is None:
        entry = _finish_company(_new_company(name))
    if not fetch_pages:
        return _row(entry)
    crawled, _read_count = _crawl_company(entry, fetch or _fetch_page, discover)
    return _row(entry, crawled)


# ---------------------------------------------------------------- reading


def _stored_rows(path: Path | None = None) -> list[dict]:
    store = _read_store(path)
    if store.get("version") != STORE_VERSION:
        return []
    return [row for row in (store.get("contacts") or []) if isinstance(row, dict) and row.get("company")]


def load_contacts() -> list[dict]:
    rows = _stored_rows()
    if not rows and not STORE_FILE.exists() and _read_state().get("version") == STORE_VERSION:
        rows = _load_mysql()
        if rows:
            _write_store({"updated_at": rows[0].get("scraped_at") or _now(), "contacts": rows})
    if not _LOCK.locked():
        resume_if_needed()
    return rows


def _public(row: dict) -> dict:
    return {key: value for key, value in row.items() if key != "checked_at"}


def filter_contacts(
    rows: list[dict],
    *,
    company: str = "",
    q: str = "",
    has_email: bool | None = None,
    has_phone: bool | None = None,
    include_empty: bool = False,
) -> list[dict]:
    company_q = company_key(company)
    needle = (q or "").strip().casefold()
    only_found = not include_empty and has_email is None and has_phone is None
    matched = []
    for row in rows:
        name = str(row.get("company") or "")
        emails = [str(item) for item in (row.get("emails") or [])]
        phones = [str(item) for item in (row.get("phones") or [])]
        if only_found and not emails and not phones:
            continue
        if company_q and company_q not in company_key(name):
            continue
        if has_email is not None and bool(emails) != has_email:
            continue
        if has_phone is not None and bool(phones) != has_phone:
            continue
        if needle:
            blob = " ".join([name, *emails, *phones, str(row.get("website") or "")]).casefold()
            if needle not in blob:
                continue
        matched.append(row)
    matched.sort(
        key=lambda item: (
            0 if item.get("emails") and item.get("phones") else 1 if item.get("emails") else 2 if item.get("phones") else 3,
            str(item.get("company") or "").casefold(),
        )
    )
    return matched


def list_contacts(
    *,
    company: str = "",
    q: str = "",
    has_email: bool | None = None,
    has_phone: bool | None = None,
    include_empty: bool = False,
    limit: int = 50,
    page: int = 1,
) -> dict:
    stored = load_contacts()
    rows = filter_contacts(
        stored, company=company, q=q, has_email=has_email, has_phone=has_phone, include_empty=include_empty
    )
    limit = max(1, min(int(limit or 50), 200))
    page = max(1, int(page or 1))
    start = (page - 1) * limit
    page_rows = [_public(row) for row in rows[start: start + limit]]
    total = len(rows)
    pages = max(1, (total + limit - 1) // limit) if total else 1
    running = _LOCK.locked()
    message = None
    if not stored:
        message = "HR contacts are being scraped. Try again in a few minutes." if running else "No HR contacts are saved yet."
    elif not total:
        message = "No companies with an HR email or phone matched this search."
    return {
        "ok": True,
        "count": len(page_rows),
        "total": total,
        "limit": limit,
        "page": page,
        "total_pages": pages,
        "has_next": page < pages,
        "scraping": running,
        "scraped_at": _read_store().get("updated_at"),
        "schedule": schedule_info(),
        "contacts": page_rows,
        "message": message,
    }


def lookup_company(company: str, *, refresh: bool = False) -> dict:
    name = _WS_RE.sub(" ", (company or "").strip())
    if len(name) < 2 or len(name) > 120:
        raise ValueError("Enter a company name.")
    key = company_key(clean_company(name) or name)
    rows = _stored_rows()
    stored = next((row for row in rows if company_key(row["company"]) == key), None)
    if stored is None:
        partial = [row for row in rows if key in company_key(row["company"])]
        partial.sort(key=lambda row: (0 if row.get("emails") or row.get("phones") else 1, len(row["company"])))
        stored = partial[0] if partial else None
    if stored and not refresh:
        if stored.get("emails") or stored.get("phones"):
            return {"ok": True, "found": True, "contact": _public(stored)}
        age = _age(stored.get("checked_at"))
        if age is not None and age < MAX_AGE:
            return _not_found(stored)
    row = scrape_company(stored["company"] if stored else name, fetch_pages=True)
    if stored and not (row["emails"] or row["phones"]):
        row = {**stored, "checked_at": row["checked_at"]}
    _merge_one(row)
    if row.get("emails") or row.get("phones"):
        return {"ok": True, "found": True, "contact": _public(row)}
    return _not_found(row)


def _not_found(row: dict) -> dict:
    return {
        "ok": True,
        "found": False,
        "contact": _public(row),
        "message": "No public HR email or phone was found for this company yet.",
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


def scrape_status() -> dict:
    state = _read_state()
    stored = _stored_rows()
    running = _LOCK.locked()
    last = {**_LAST, **{key: state[key] for key in _LAST if key in state}, "running": running}
    return {
        "ok": True,
        "enabled": enabled(),
        "running": running,
        "cached": sum(1 for row in stored if row.get("emails") or row.get("phones")),
        "companies_checked": len(stored),
        "with_email": sum(1 for row in stored if row.get("emails")),
        "with_phone": sum(1 for row in stored if row.get("phones")),
        "schedule": schedule_info(),
        "last": last,
        "database": _database_status(len(stored)),
    }


# ---------------------------------------------------------------- storage


def _read_json(path: Path) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    for attempt in range(5):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            time.sleep(0.1 * (attempt + 1))
    tmp.replace(path)


_STORE_CACHE: dict = {"key": None, "value": {}}


def _read_store(path: Path | None = None) -> dict:
    with _STORE_LOCK:
        if path is not None:
            return _read_json(path)
        try:
            stat = STORE_FILE.stat()
        except OSError:
            return {}
        key = (stat.st_mtime_ns, stat.st_size)
        if _STORE_CACHE["key"] != key:
            _STORE_CACHE["value"] = _read_json(STORE_FILE)
            _STORE_CACHE["key"] = key
        return _STORE_CACHE["value"]


def _write_store(payload: dict, path: Path | None = None) -> None:
    with _STORE_LOCK:
        _write_json(path or STORE_FILE, {"version": STORE_VERSION, **payload})


def _read_state() -> dict:
    return _read_json(STATE_FILE)


def _write_state(payload: dict) -> None:
    _write_json(STATE_FILE, {**payload, "version": STORE_VERSION})


def _persist(rows: dict[str, dict], path: Path | None, *, changed: list[dict] | None = None, replace: bool = False) -> None:
    stamp = _now()
    with _STORE_LOCK:
        if path is None:
            for row in _stored_rows():
                key = company_key(row["company"])
                current = rows.get(key)
                if current is None:
                    rows[key] = dict(row)
                elif row.get("checked_at") and not current.get("checked_at"):
                    rows[key] = dict(row)
        _write_store({"updated_at": stamp, "contacts": list(rows.values())}, path)
    if path is None:
        _save_mysql(list(rows.values()) if replace else (changed or []), stamp, replace=replace)


def _merge_one(row: dict) -> None:
    with _STORE_LOCK:
        store = _read_store()
        if store.get("version") != STORE_VERSION:
            return
        key = company_key(row.get("company") or "")
        contacts = [item for item in (store.get("contacts") or []) if company_key(item.get("company") or "") != key]
        contacts.append(row)
        _write_store({"updated_at": store.get("updated_at") or _now(), "contacts": contacts})
    _save_mysql([row], _now())


def _save_mysql(contacts: list[dict], scraped_at: str, *, replace: bool = False) -> None:
    try:
        from jobscraper.db import close_conn, get_conn, mysql_configured

        if not mysql_configured():
            return
        conn = get_conn()
        if conn is None:
            return
    except Exception:
        log.exception("Could not open MySQL for HR contacts")
        return
    stamp = _mysql_stamp(scraped_at)
    values = [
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
        )
        for row in contacts
    ]
    try:
        with conn.cursor() as cur:
            cur.execute(CREATE_HR_CONTACTS_SQL)
            for start in range(0, len(values), 200):
                cur.executemany(
                    f"INSERT INTO {TABLE} ("
                    "company, normalized_name, email, phone, emails, phones, website, career_page, sources, scraped_at"
                    ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                    "ON DUPLICATE KEY UPDATE company=VALUES(company), email=VALUES(email), phone=VALUES(phone), "
                    "emails=VALUES(emails), phones=VALUES(phones), website=VALUES(website), "
                    "career_page=VALUES(career_page), sources=VALUES(sources), scraped_at=VALUES(scraped_at)",
                    values[start: start + 200],
                )
            if replace and values:
                cur.execute(f"DELETE FROM {TABLE} WHERE scraped_at < %s", (stamp,))
    except Exception:
        close_conn()
        log.exception("Could not save HR contacts to MySQL")


def _load_mysql() -> list[dict]:
    try:
        from jobscraper.db import get_conn, mysql_configured

        if not mysql_configured():
            return []
        conn = get_conn()
        if conn is None:
            return []
        with conn.cursor() as cur:
            cur.execute(CREATE_HR_CONTACTS_SQL)
            cur.execute(
                f"SELECT company, email, phone, emails, phones, website, career_page, sources, scraped_at "
                f"FROM {TABLE} ORDER BY company"
            )
            return [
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
                for row in cur.fetchall() or []
            ]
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
    try:
        parsed = json.loads(str(value or "") or "[]")
    except json.JSONDecodeError:
        return []
    return parsed if isinstance(parsed, list) else []


def _mysql_stamp(value: str) -> str:
    text = (value or "").replace("T", " ").replace("Z", "")
    if "+" in text:
        text = text.split("+", 1)[0]
    return text[:26] or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
