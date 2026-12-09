"""Preferred jobs: one industry per user, scraped from company career pages once a month.

The user's current employer, work history, and resume pick the industry. That
industry has a fixed list of companies. Open roles come from those companies'
public career pages, not from the general job-board feed.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

log = logging.getLogger("jobscraper.preferred")

ROOT = Path(__file__).resolve().parent.parent
CACHE_FILE = ROOT / "data" / "preferred_jobs.json"
MAX_AGE = timedelta(days=30)
_LOCK = threading.Lock()
_DESC_LOCK = threading.Lock()
_TAG = re.compile(r"<[^>]+>")
_PRESENT = re.compile(r"present|current", re.I)
_KSA = re.compile(
    r"saudi|ksa|riyadh|jeddah|dammam|khobar|dhahran|neom|makkah|mecca|madinah|medina|"
    r"jubail|yanbu|tabuk|abha|qassim|hail|hofuf|al ahsa",
    re.I,
)
_FOREIGN = re.compile(
    r"\b(uae|dubai|abu dhabi|india|pakistan|egypt|london|united kingdom|\buk\b|"
    r"united states|\busa\b|singapore|qatar|bahrain|kuwait|oman|jordan|lebanon)\b",
    re.I,
)

# board is greenhouse, lever, smartrecruiters, or workday when a public feed is known.
INDUSTRIES: dict[str, list[dict]] = {
    "Fintech": [
        {"name": "Tamara", "board": "greenhouse", "token": "tamara"},
        {"name": "Tabby", "board": "greenhouse", "token": "tabby"},
        {"name": "STC Pay", "board": "greenhouse", "token": "stcpay"},
        {"name": "Geidea", "board": "greenhouse", "token": "geidea"},
        {"name": "Foodics", "board": "greenhouse", "token": "foodics"},
        {"name": "HyperPay", "board": "greenhouse", "token": "hyperpay"},
        {"name": "Moyasar", "board": "greenhouse", "token": "moyasar"},
        {"name": "Hala", "board": "greenhouse", "token": "hala"},
        {"name": "Lean Technologies", "board": "greenhouse", "token": "lean"},
        {"name": "Barq", "board": "greenhouse", "token": "barq"},
        {"name": "PayTabs", "board": "greenhouse", "token": "paytabs"},
        {"name": "NearPay", "board": "greenhouse", "token": "nearpay"},
        {"name": "Bayzat", "board": "greenhouse", "token": "bayzat"},
        {"name": "Jisr", "board": "greenhouse", "token": "jisr"},
        {"name": "ZenHR", "board": "greenhouse", "token": "zenhr"},
        {"name": "Unifonic", "board": "greenhouse", "token": "unifonic"},
        {"name": "Rewaa", "board": "greenhouse", "token": "rewaa"},
        {"name": "Qlub", "board": "greenhouse", "token": "qlub"},
        {"name": "Telr"},
        {"name": "Tap Payments"},
    ],
    "Banking": [
        {"name": "Al Rajhi Bank"},
        {"name": "Saudi National Bank"},
        {"name": "Riyad Bank"},
        {"name": "Saudi Awwal Bank"},
        {"name": "Alinma Bank"},
        {"name": "Banque Saudi Fransi"},
        {"name": "Arab National Bank"},
        {"name": "Bank AlJazira"},
        {"name": "Bank Albilad"},
        {"name": "The Saudi Investment Bank"},
        {"name": "Gulf International Bank"},
        {"name": "SNB Capital"},
        {"name": "Al Rajhi Capital"},
        {"name": "Jadwa Investment"},
        {"name": "Derayah Financial"},
        {"name": "Visa", "board": "workday", "tenant": "visa", "cluster": "wd5", "site": "visa"},
        {"name": "Mastercard", "board": "workday", "tenant": "mastercard", "cluster": "wd1", "site": "CorporateCareers"},
        {"name": "Emirates NBD"},
        {"name": "Saudi Fransi Capital"},
        {"name": "ANB Capital"},
    ],
    "Energy": [
        {"name": "Saudi Aramco"},
        {"name": "SABIC"},
        {"name": "ACWA Power"},
        {"name": "Maaden"},
        {"name": "Saudi Electricity Company"},
        {"name": "Baker Hughes", "board": "workday", "tenant": "bakerhughes", "cluster": "wd5", "site": "BakerHughes"},
        {"name": "SLB"},
        {"name": "Halliburton"},
        {"name": "Weatherford"},
        {"name": "Sipchem"},
        {"name": "Tasnee"},
        {"name": "Petro Rabigh"},
        {"name": "Luberef"},
        {"name": "Marafiq"},
        {"name": "Advanced Petrochemical"},
        {"name": "Yansab"},
        {"name": "Chemanol"},
        {"name": "Farabi Petrochemicals"},
        {"name": "GASCO"},
        {"name": "Aldrees"},
    ],
    "Telecom": [
        {"name": "stc"},
        {"name": "Mobily"},
        {"name": "Zain KSA"},
        {"name": "Salam"},
        {"name": "center3"},
        {"name": "TAWAL"},
        {"name": "Dawiyat"},
        {"name": "Integrated Telecom Company"},
        {"name": "Etihad Atheeb Telecom"},
        {"name": "GO Telecom"},
        {"name": "Solutions by stc"},
        {"name": "specialized by stc"},
        {"name": "channels by stc"},
        {"name": "Sirar by stc"},
        {"name": "iot squared"},
        {"name": "Nokia"},
        {"name": "Ericsson"},
        {"name": "Huawei"},
        {"name": "Virgin Mobile KSA"},
        {"name": "Lebara KSA"},
    ],
    "Technology": [
        {"name": "Elm"},
        {"name": "Thiqah"},
        {"name": "SITE"},
        {"name": "Salla", "board": "greenhouse", "token": "salla"},
        {"name": "Zid", "board": "greenhouse", "token": "zid"},
        {"name": "Jahez", "board": "greenhouse", "token": "jahez"},
        {"name": "HungerStation", "board": "greenhouse", "token": "hungerstation"},
        {"name": "Mrsool", "board": "greenhouse", "token": "mrsool"},
        {"name": "Nana", "board": "greenhouse", "token": "nana"},
        {"name": "Careem", "board": "greenhouse", "token": "careem"},
        {"name": "Mozn", "board": "greenhouse", "token": "mozn"},
        {"name": "The Chefz", "board": "greenhouse", "token": "thechefz"},
        {"name": "ToYou", "board": "greenhouse", "token": "toyou"},
        {"name": "Soum", "board": "greenhouse", "token": "soum"},
        {"name": "Lucidya"},
        {"name": "Qoyod"},
        {"name": "Rasan"},
        {"name": "Hakbah"},
        {"name": "Salesforce", "board": "workday", "tenant": "salesforce", "cluster": "wd12", "site": "External_Career_Site"},
        {"name": "Cisco", "board": "workday", "tenant": "cisco", "cluster": "wd5", "site": "Cisco_Careers"},
    ],
    "Retail": [
        {"name": "Noon", "board": "greenhouse", "token": "noon"},
        {"name": "Namshi", "board": "greenhouse", "token": "namshi"},
        {"name": "Floward", "board": "greenhouse", "token": "floward"},
        {"name": "Eyewa", "board": "greenhouse", "token": "eyewa"},
        {"name": "Jarir Bookstore"},
        {"name": "eXtra"},
        {"name": "Panda"},
        {"name": "BinDawood"},
        {"name": "Danube"},
        {"name": "Abdullah Al Othaim Markets"},
        {"name": "Lulu Hypermarket"},
        {"name": "Centrepoint"},
        {"name": "Cenomi Retail"},
        {"name": "Alshaya Group"},
        {"name": "IKEA"},
        {"name": "Amazon"},
        {"name": "Saco"},
        {"name": "Nice One"},
        {"name": "Golden Scent"},
        {"name": "Whites"},
    ],
    "Healthcare": [
        {"name": "Dr. Sulaiman Al Habib"},
        {"name": "Mouwasat Medical Services"},
        {"name": "Dallah Healthcare"},
        {"name": "Saudi German Health"},
        {"name": "Fakeeh Care"},
        {"name": "Magrabi Hospitals"},
        {"name": "Nahdi Medical"},
        {"name": "Al Dawaa Pharmacies"},
        {"name": "Aster DM Healthcare"},
        {"name": "Almana Hospitals"},
        {"name": "Johns Hopkins Aramco Healthcare"},
        {"name": "King Faisal Specialist Hospital"},
        {"name": "International Medical Center"},
        {"name": "Abbott", "board": "workday", "tenant": "abbott", "cluster": "wd5", "site": "abbottcareers"},
        {"name": "AstraZeneca", "board": "workday", "tenant": "astrazeneca", "cluster": "wd3", "site": "Careers"},
        {"name": "Novartis", "board": "workday", "tenant": "novartis", "cluster": "wd3", "site": "Novartis_Careers"},
        {"name": "Philips", "board": "workday", "tenant": "philips", "cluster": "wd3", "site": "jobs-and-careers"},
        {"name": "Medtronic", "board": "workday", "tenant": "medtronic", "cluster": "wd1", "site": "MedtronicCareers"},
        {"name": "IQVIA", "board": "workday", "tenant": "iqvia", "cluster": "wd1", "site": "IQVIA"},
        {"name": "Cigna", "board": "workday", "tenant": "cigna", "cluster": "wd5", "site": "cignacareers"},
    ],
    "Construction": [
        {"name": "ROSHN"},
        {"name": "NEOM"},
        {"name": "Red Sea Global"},
        {"name": "Diriyah Company"},
        {"name": "Qiddiya"},
        {"name": "El Seif Engineering"},
        {"name": "Saudi Binladin Group"},
        {"name": "Almabani"},
        {"name": "Al Bawani"},
        {"name": "Al Ayuni"},
        {"name": "Dar Al Arkan"},
        {"name": "Retal Urban Development"},
        {"name": "Jabal Omar"},
        {"name": "Emaar"},
        {"name": "Wasalt", "board": "greenhouse", "token": "wasalt"},
        {"name": "Property Finder", "board": "greenhouse", "token": "propertyfinder"},
        {"name": "AECOM", "board": "smartrecruiters", "token": "AECOM2"},
        {"name": "Egis", "board": "smartrecruiters", "token": "EgisGroup"},
        {"name": "Khatib & Alami"},
        {"name": "Parsons"},
    ],
    "Logistics": [
        {"name": "SPL"},
        {"name": "SMSA Express"},
        {"name": "Aramex"},
        {"name": "Naqel Express"},
        {"name": "DHL"},
        {"name": "FedEx"},
        {"name": "UPS"},
        {"name": "Almajdouie Logistics"},
        {"name": "Agility"},
        {"name": "iMile"},
        {"name": "Saudi Airlines Cargo"},
        {"name": "Bahri"},
        {"name": "Maersk"},
        {"name": "Kuehne+Nagel"},
        {"name": "DB Schenker"},
        {"name": "CEVA Logistics"},
        {"name": "GLT"},
        {"name": "Aljomaih"},
        {"name": "Rhenus Logistics"},
        {"name": "JAS Worldwide"},
    ],
    "Consulting": [
        {"name": "PwC", "board": "workday", "tenant": "pwc", "cluster": "wd3", "site": "Global_Experienced_Careers"},
        {"name": "Accenture", "board": "workday", "tenant": "accenture", "cluster": "wd103", "site": "AccentureCareers"},
        {"name": "AlixPartners", "board": "greenhouse", "token": "alixpartners"},
        {"name": "Deloitte"},
        {"name": "EY"},
        {"name": "KPMG"},
        {"name": "McKinsey"},
        {"name": "BCG"},
        {"name": "Bain"},
        {"name": "Kearney"},
        {"name": "Oliver Wyman"},
        {"name": "Arthur D. Little"},
        {"name": "Strategy&"},
        {"name": "IBM"},
        {"name": "Capgemini"},
        {"name": "Cognizant"},
        {"name": "Infosys"},
        {"name": "TCS"},
        {"name": "Mercer"},
        {"name": "Aon"},
    ],
}

KEYWORDS: dict[str, tuple[str, ...]] = {
    "Fintech": (
        "fintech",
        "payment gateway",
        "payments",
        "bnpl",
        "buy now pay later",
        "digital wallet",
        "remittance",
        "point of sale",
        "merchant acquiring",
    ),
    "Banking": (
        "banking",
        "retail banking",
        "corporate banking",
        "investment banking",
        "commercial bank",
        "private banking",
        "trade finance",
        "bank teller",
        "bank",
    ),
    "Energy": (
        "oil and gas",
        "oil & gas",
        "petroleum",
        "upstream",
        "downstream",
        "petrochemical",
        "refinery",
        "drilling",
        "renewable energy",
        "power plant",
    ),
    "Telecom": (
        "telecom",
        "telecommunications",
        "mobile network",
        "fiber optic",
        "broadband",
    ),
    "Technology": (
        "software engineer",
        "software developer",
        "full stack",
        "backend",
        "frontend",
        "devops",
        "information technology",
        "saas",
        "web developer",
    ),
    "Retail": (
        "e-commerce",
        "ecommerce",
        "merchandising",
        "retail operations",
        "store manager",
        "category manager",
        "retail",
    ),
    "Healthcare": (
        "healthcare",
        "hospital",
        "clinical",
        "pharmaceutical",
        "pharmacy",
        "medical",
    ),
    "Construction": (
        "construction",
        "civil engineer",
        "quantity surveyor",
        "real estate",
        "property development",
    ),
    "Logistics": (
        "logistics",
        "supply chain",
        "warehouse",
        "freight",
        "last mile",
        "fleet",
    ),
    "Consulting": (
        "consulting",
        "consultant",
        "management consulting",
        "strategy consultant",
        "advisory",
    ),
}


def preferred_status() -> dict:
    cached = _read_cache()
    scraped = [
        {"industry": name, "scraped_at": row.get("scraped_at"), "jobs": len(row.get("jobs") or [])}
        for name, row in (cached.get("industries") or {}).items()
        if isinstance(row, dict)
    ]
    return {
        "enabled": _enabled(),
        "cadence": "monthly",
        "day": 1,
        "hour": 4,
        "industries": list(INDUSTRIES),
        "last": scraped,
    }


def detect_industry(profile: dict | None) -> dict:
    """Industry of the user's current work, then resume text, then a past employer."""
    profile = profile or {}
    history = [row for row in (profile.get("work_history") or []) if isinstance(row, dict)]
    current, earlier = _split_history(history)
    for job in current:
        industry = _company_industry(str(job.get("company") or ""))
        if industry:
            return {
                "industry": industry,
                "matched_on": "current_company",
                "matched_company": str(job.get("company") or "").strip(),
            }
    scores: dict[str, int] = {}
    blobs = [( _job_text(job), 4) for job in current]
    if profile.get("headline"):
        blobs.append((str(profile.get("headline") or ""), 3))
    if profile.get("professional_summary"):
        blobs.append((str(profile.get("professional_summary") or ""), 3))
    blobs.extend((_job_text(job), 2) for job in earlier)
    resume = str(profile.get("resume_text") or "").strip()
    if resume:
        blobs.append((resume[:8000], 1))
    for text, weight in blobs:
        _add_scores(scores, text, weight)
    industry = _best_score(scores)
    if industry:
        return {"industry": industry, "matched_on": "resume", "matched_company": ""}
    for job in earlier:
        industry = _company_industry(str(job.get("company") or ""))
        if industry:
            return {
                "industry": industry,
                "matched_on": "past_company",
                "matched_company": str(job.get("company") or "").strip(),
            }
    return {"industry": None, "matched_on": "", "matched_company": ""}


def keep_saudi_location(location: str) -> bool:
    """Blank locations stay. A named city must be in Saudi Arabia."""
    text = (location or "").strip()
    if not text:
        return True
    if _KSA.search(text):
        return True
    if _FOREIGN.search(text):
        return False
    return True


def scrape_industry(industry: str, *, include_portals: bool = False, portal_limit: int = 2) -> dict:
    """Read career pages for one industry. Portal lookup is capped; board feeds run together."""
    companies = INDUSTRIES.get(industry) or []
    ats = [company for company in companies if company.get("board")]
    plain = [company for company in companies if not company.get("board")]
    found: list[dict] = []
    if ats:
        with ThreadPoolExecutor(max_workers=6, thread_name_prefix="preferred") as pool:
            futures = [pool.submit(_scrape_one, company) for company in ats]
            for future in as_completed(futures):
                try:
                    found.append(future.result())
                except Exception:
                    log.exception("Preferred career scrape failed")
    have_jobs = any(row.get("jobs") for row in found)
    portals = plain if include_portals or not have_jobs else []
    for company in portals[: max(0, portal_limit)]:
        try:
            found.append(_scrape_one({**company, "board": "portal"}))
        except Exception:
            log.exception("Preferred portal scrape failed for %s", company.get("name"))
    by_name = {row["name"]: row for row in found}
    ordered = []
    for company in companies:
        row = by_name.get(company["name"])
        if row is None:
            row = {"name": company["name"], "career_page": "", "job_count": 0, "jobs": [], "error": ""}
        ordered.append(row)
    jobs: list[dict] = []
    seen: set[str] = set()
    for row in ordered:
        for job in row.get("jobs") or []:
            url = str(job.get("url") or "")
            if not url or url in seen:
                continue
            seen.add(url)
            jobs.append(job)
    return {
        "industry": industry,
        "scraped_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "companies": [_company_public(row) for row in ordered],
        "jobs": jobs,
    }


def jobs_for_profile(profile: dict | None, *, refresh: bool = False, scraper=None) -> dict:
    """Cached career-page jobs for this user's industry. Scrapes when the month is stale."""
    found = detect_industry(profile)
    payload = {
        "ok": True,
        "industry": found.get("industry"),
        "matched_on": found.get("matched_on") or "",
        "matched_company": found.get("matched_company") or "",
        "companies": [],
        "jobs": [],
        "scraped_at": None,
        "cadence": "monthly",
        "message": "",
    }
    industry = found.get("industry")
    if not industry:
        payload["message"] = "Could not read an industry from this user's resume or work history."
        return payload
    cached = _cached_industry(industry)
    if cached and not refresh and _fresh(cached):
        return _fill(payload, _ensure_descriptions(industry, cached), "")
    if not _LOCK.acquire(blocking=False):
        if cached:
            return _fill(payload, cached, "A scrape is already running. Showing the last saved jobs.")
        payload["message"] = "A preferred-jobs scrape is already running. Try again in a minute."
        return payload
    try:
        cached = _cached_industry(industry)
        if cached and not refresh and _fresh(cached):
            return _fill(payload, _ensure_descriptions(industry, cached), "")
        scrape = scraper or scrape_industry
        entry = scrape(industry, include_portals=False, portal_limit=2)
        _store_industry(industry, entry)
        entry = _ensure_descriptions(industry, entry)
        message = ""
        if not entry.get("jobs"):
            message = "Career pages were read, but no open Saudi jobs were listed."
        return _fill(payload, entry, message)
    finally:
        _LOCK.release()


def scheduled_preferred_scrape() -> None:
    """Monthly refresh of every industry. Safe to call from the scheduler."""
    if not _enabled():
        log.info("Preferred jobs monthly scrape is off")
        return
    if not _LOCK.acquire(blocking=False):
        log.info("Preferred jobs scrape already running")
        return
    try:
        for industry in INDUSTRIES:
            entry = scrape_industry(industry, include_portals=True, portal_limit=8)
            _store_industry(industry, entry)
            log.info(
                "Preferred jobs %s: %s jobs across %s companies",
                industry,
                len(entry.get("jobs") or []),
                len(entry.get("companies") or []),
            )
    except Exception:
        log.exception("Preferred jobs monthly scrape failed")
    finally:
        _LOCK.release()


def _enabled() -> bool:
    return (os.getenv("PREFERRED_JOBS_ENABLED") or "true").strip().lower() not in {"0", "false", "no", "off"}


def _checked_recently(entry: dict) -> bool:
    stamp = str(entry.get("descriptions_checked_at") or "").strip()
    if not stamp:
        return False
    try:
        checked = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    return datetime.now(timezone.utc) - checked < timedelta(minutes=10)


def _blank_description_jobs(jobs: list[dict]) -> list[dict]:
    pending = []
    for job in jobs:
        if not isinstance(job, dict) or not _description_is_short(job):
            continue
        url = str(job.get("url") or "").strip()
        if _can_load_description(url):
            pending.append(job)
    return pending


def _load_posting_description(job: dict) -> tuple[dict, str]:
    from jobscraper.agent_reach import career_description

    try:
        text, supported = career_description(str(job.get("url") or ""))
    except Exception:
        log.info("Preferred description fetch failed for %s", job.get("url"), exc_info=True)
        return job, ""
    if not supported:
        return job, ""
    return job, _description_text(text)


def _fill_blank_descriptions(jobs: list[dict], on_change=None) -> bool:
    """Read employer pages for roles whose About the Role text was never stored."""
    pending = _blank_description_jobs(jobs)
    if not pending:
        return False
    changed = False
    pool = ThreadPoolExecutor(max_workers=min(6, len(pending)), thread_name_prefix="preferred-desc")
    futures = [pool.submit(_load_posting_description, job) for job in pending]
    try:
        for future in as_completed(futures, timeout=55):
            try:
                job, text = future.result()
            except Exception:
                log.exception("Preferred description fill failed")
                continue
            if len(text) < 120:
                continue
            job["description"] = text
            changed = True
            if on_change:
                on_change()
    except FuturesTimeout:
        log.info("Preferred description fill timed out with %s roles still short", len(pending))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return changed


def _ensure_descriptions(industry: str, entry: dict) -> dict:
    """Fill blank cached descriptions once, then reuse them for the rest of the month."""
    if not isinstance(entry, dict):
        return entry
    if not _blank_description_jobs(list(entry.get("jobs") or [])):
        return entry
    if _checked_recently(entry):
        return entry
    if not _DESC_LOCK.acquire(timeout=60):
        return entry
    try:
        current = _cached_industry(industry) or entry
        jobs = list(current.get("jobs") or [])
        if not _blank_description_jobs(jobs) or _checked_recently(current):
            return current
        _fill_blank_descriptions(jobs, on_change=lambda: _store_industry(industry, current))
        if _blank_description_jobs(jobs):
            current["descriptions_checked_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        else:
            current.pop("descriptions_checked_at", None)
        _store_industry(industry, current)
        return current
    finally:
        _DESC_LOCK.release()


def _fill(payload: dict, entry: dict, message: str) -> dict:
    payload["companies"] = list(entry.get("companies") or [])
    payload["jobs"] = list(entry.get("jobs") or [])
    payload["scraped_at"] = entry.get("scraped_at")
    payload["message"] = message
    return payload


def _split_history(history: list[dict]) -> tuple[list[dict], list[dict]]:
    current = []
    earlier = []
    for job in history:
        end = str(job.get("end_date") or "").strip()
        if not end or _PRESENT.search(end):
            current.append(job)
        else:
            earlier.append(job)
    if not current and history:
        current = [history[0]]
        earlier = history[1:]
    return current, earlier


def _job_text(job: dict) -> str:
    return " ".join(
        str(job.get(key) or "")
        for key in ("company", "job_title", "description")
    )


def _fold(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (value or "").casefold()).strip()


_ALIASES = {
    "ey": "Consulting",
    "ernst young": "Consulting",
    "sab": "Banking",
    "snb": "Banking",
}
_GENERIC = {
    "and",
    "arabia",
    "bank",
    "by",
    "capital",
    "company",
    "development",
    "engineering",
    "express",
    "financial",
    "for",
    "global",
    "group",
    "health",
    "healthcare",
    "holding",
    "holdings",
    "hospital",
    "hospitals",
    "industrial",
    "industries",
    "international",
    "investment",
    "limited",
    "logistics",
    "markets",
    "medical",
    "national",
    "saudi",
    "service",
    "services",
    "solutions",
    "technologies",
    "technology",
    "the",
}


def _company_industry(name: str) -> str | None:
    """Match an employer to a catalog company by the full name or a distinctive word.

    Short words such as "site" do not match just because they appear inside a
    longer unrelated employer name.
    """
    folded = _fold(name)
    if folded in _ALIASES:
        return _ALIASES[folded]
    if len(folded) < 2:
        return None
    user_tokens = [token for token in folded.split() if len(token) >= 2]
    best = None
    best_score = 0
    for industry, companies in INDUSTRIES.items():
        for company in companies:
            target = _fold(company["name"])
            tokens = [token for token in target.split() if len(token) >= 2]
            if not tokens:
                continue
            if folded == target:
                score = 100
            elif all(token in user_tokens for token in tokens) and any(len(token) >= 5 for token in tokens):
                score = 20 + len(tokens)
            else:
                score = sum(
                    1
                    for token in user_tokens
                    if token in tokens and len(token) >= 5 and token not in _GENERIC
                )
            if score > best_score:
                best = industry
                best_score = score
    return best


def _add_scores(scores: dict[str, int], text: str, weight: int) -> None:
    if not text or not text.strip():
        return
    for industry, words in KEYWORDS.items():
        hit = 0
        for word in words:
            if re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", text, re.I):
                hit += weight
        if hit:
            scores[industry] = scores.get(industry, 0) + hit


def _best_score(scores: dict[str, int]) -> str | None:
    specific = {name: score for name, score in scores.items() if name != "Technology" and score > 0}
    technology = scores.get("Technology", 0)
    if specific:
        best = max(specific, key=lambda name: (specific[name], name))
        if technology > specific[best]:
            return "Technology"
        return best
    if technology:
        return "Technology"
    return None


def _plain(value: str, limit: int = 400) -> str:
    text = _TAG.sub(" ", value or "")
    text = (
        text.replace("&amp;", "&")
        .replace("&nbsp;", " ")
        .replace("&#39;", "'")
        .replace("&quot;", '"')
    )
    return re.sub(r"\s+", " ", text).strip()[:limit]


def _description_text(value: str, limit: int = 12000) -> str:
    """Posting body for About the Role. Paragraphs stay; tags do not."""
    text = _TAG.sub("\n", value or "")
    text = (
        text.replace("&amp;", "&")
        .replace("&nbsp;", " ")
        .replace("&#39;", "'")
        .replace("&quot;", '"')
        .replace("&lt;", "<")
        .replace("&gt;", ">")
    )
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(line for line in lines if line))
    return text.strip()[:limit]


def _description_is_short(job: dict) -> bool:
    return len(_description_text(str(job.get("description") or ""), 800)) < 120


_DESCRIPTION_HOSTS = ("myworkdayjobs.com", "greenhouse.io", "lever.co", "smartrecruiters.com")


def _can_load_description(url: str) -> bool:
    host = urlparse(url).netloc.lower()
    return any(token in host for token in _DESCRIPTION_HOSTS)


def _career_home(url: str) -> str:
    if "/jobs/" in url:
        return url.split("/jobs/", 1)[0]
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}"


def _public_job(job: dict, company: str) -> dict | None:
    title = _plain(str(job.get("title") or ""), 180)
    url = str(job.get("url") or "").strip()
    if not title or not url.startswith("http"):
        return None
    return {
        "title": title,
        "company": _plain(str(job.get("company") or company), 120) or company,
        "location": _plain(str(job.get("location") or ""), 160),
        "url": url[:1000],
        "platform": _plain(str(job.get("platform") or "Career page"), 40) or "Career page",
        "posted_at": str(job.get("posted_at") or "")[:40],
        "description": _description_text(str(job.get("description") or "")),
    }


def _company_public(row: dict) -> dict:
    public = {
        "name": row.get("name") or "",
        "career_page": row.get("career_page") or "",
        "job_count": int(row.get("job_count") or 0),
    }
    error = str(row.get("error") or "").strip()
    if error:
        public["error"] = error
    return public


def _scrape_one(company: dict) -> dict:
    name = str(company.get("name") or "").strip()
    board = str(company.get("board") or "")
    jobs: list[dict] = []
    error = ""
    career_page = ""
    try:
        if board == "greenhouse":
            from jobscraper.ats_boards import _load_greenhouse

            jobs = _load_greenhouse(str(company.get("token") or ""))
        elif board == "lever":
            from jobscraper.ats_boards import _load_lever

            jobs = _load_lever(str(company.get("token") or ""))
        elif board == "smartrecruiters":
            from jobscraper.ats_boards import _load_smartrecruiters

            jobs = _load_smartrecruiters(str(company.get("token") or ""), name)
        elif board == "workday":
            from jobscraper.ats_boards import _load_workday

            jobs = _load_workday(
                {
                    "company": name,
                    "tenant": company.get("tenant"),
                    "cluster": company.get("cluster"),
                    "site": company.get("site"),
                }
            )
        elif board == "portal":
            jobs, career_page = _from_portal(name)
        else:
            return {"name": name, "career_page": "", "job_count": 0, "jobs": [], "error": ""}
    except Exception as exc:
        log.exception("Preferred scrape failed for %s", name)
        error = str(exc)[:200]
        jobs = []
    public = []
    for job in jobs or []:
        if board == "portal" and not keep_saudi_location(str(job.get("location") or "")):
            continue
        item = _public_job(job, name)
        if item:
            public.append(item)
    if public and not career_page:
        career_page = _career_home(public[0]["url"])
    return {
        "name": name,
        "career_page": career_page,
        "job_count": len(public),
        "jobs": public,
        "error": error,
    }


def _from_portal(name: str) -> tuple[list[dict], str]:
    from jobscraper.career_portal import lookup_company_jobs

    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="preferred-portal")
    future = pool.submit(lookup_company_jobs, name, location="", limit=30, refresh=True)
    try:
        found = future.result(timeout=22)
    except Exception:
        log.info("Preferred portal lookup failed for %s", name, exc_info=True)
        return [], ""
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    if not isinstance(found, dict):
        return [], ""
    return list(found.get("jobs") or []), str(found.get("career_page") or "")


def _fresh(entry: dict) -> bool:
    stamp = str(entry.get("scraped_at") or "").strip()
    if not stamp:
        return False
    try:
        scraped = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    return datetime.now(timezone.utc) - scraped < MAX_AGE


def _read_cache() -> dict:
    try:
        data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _cached_industry(industry: str) -> dict | None:
    row = (_read_cache().get("industries") or {}).get(industry)
    if isinstance(row, dict) and isinstance(row.get("jobs"), list):
        return row
    return None


def _store_industry(industry: str, entry: dict) -> None:
    cache = _read_cache()
    industries = cache.get("industries")
    if not isinstance(industries, dict):
        industries = {}
    industries[industry] = entry
    cache["industries"] = industries
    cache["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp = CACHE_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    temp.replace(CACHE_FILE)
