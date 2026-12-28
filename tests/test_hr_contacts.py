"""HR email and phone extraction, grouped by company."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from jobscraper.hr_contacts import (
    extract_emails,
    extract_phones,
    filter_contacts,
    normalize_phone,
    scrape_hr_contacts,
    schedule_day,
    schedule_hour,
)


JOBS = [
    {
        "company": "Sadita Holding Company",
        "title": "Sales Executive",
        "description": "Send your CV to hr@sadita.net or call +966 55 123 4567.",
        "raw_description": json.dumps({"emails": "hr@sadita.net", "company_url_direct": "https://sadita.net"}),
        "company_career_url": "https://sadita.net/careers",
        "url": "https://sa.indeed.com/viewjob?jk=1",
    },
    {
        "company": "sadita holding company",
        "title": "Accountant",
        "description": "Apply through the career portal.",
        "raw_description": "",
        "company_career_url": "",
        "url": "https://example.com/job",
    },
    {
        "company": "Hi Design",
        "title": "Accountant",
        "description": "Contact HR.",
        "raw_description": json.dumps({"emails": "hr@hidesign-sa.com"}),
        "company_career_url": "",
        "url": "https://sa.indeed.com/viewjob?jk=2",
    },
    {
        "company": "Unknown",
        "title": "Driver",
        "description": "Email jobs@spam.example",
        "raw_description": "",
    },
]


class ExtractTests(unittest.TestCase):
    def test_listing_keeps_hr_mailbox(self):
        emails = extract_emails("Please write to hr@sadita.net and noreply@sadita.net", listing=True)
        self.assertEqual(emails, ["hr@sadita.net"])

    def test_page_skips_unrelated_mailbox(self):
        html = '<a href="mailto:careers@acme.sa">Careers</a> press@acme.sa'
        self.assertEqual(extract_emails(html, listing=False), ["careers@acme.sa"])

    def test_saudi_mobile_normalizes(self):
        self.assertEqual(normalize_phone("0551234567"), "+966551234567")
        self.assertEqual(extract_phones("WhatsApp 0551234567"), ["+966551234567"])

    def test_random_digits_are_not_phones(self):
        self.assertEqual(extract_phones("invoice 9748583064536 and id 85646837"), [])

    def test_chris_is_not_an_hr_mailbox_on_a_page(self):
        self.assertEqual(extract_emails("chris@acme.sa", listing=False), [])


class CompanyScrapeTests(unittest.TestCase):
    def test_groups_jobs_by_company(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Path(folder) / "hr_contacts.json"
            report = scrape_hr_contacts(fetch_pages=False, store_path=store, jobs=JOBS, limit=20)
            saved = json.loads(store.read_text(encoding="utf-8"))
        self.assertTrue(report["ok"])
        names = {row["company"].casefold() for row in saved["contacts"]}
        self.assertIn("sadita holding company", names)
        self.assertIn("hi design", names)
        self.assertNotIn("unknown", names)
        sadita = next(row for row in saved["contacts"] if row["company"].casefold() == "sadita holding company")
        self.assertEqual(sadita["email"], "hr@sadita.net")
        self.assertEqual(sadita["phone"], "+966551234567")
        self.assertGreaterEqual(sadita["job_count"], 2)

    def test_scrapes_company_missing_from_jobs(self):
        pages = {
            "https://www.rajhi.com.sa/careers": (
                '<a href="mailto:careers@alrajhi.bank">HR</a> Call +966 11 828 2515'
            )
        }

        def fetch(url: str) -> str:
            return pages.get(url, "")

        def discover(company: str) -> list[str]:
            return ["https://www.rajhi.com.sa/careers"] if "rajhi" in company.casefold() else []

        with tempfile.TemporaryDirectory() as folder:
            store = Path(folder) / "hr_contacts.json"
            scrape_hr_contacts(
                fetch_pages=True,
                store_path=store,
                jobs=JOBS,
                extra_companies=["Al Rajhi Bank"],
                fetch=fetch,
                discover=discover,
                limit=20,
            )
            saved = json.loads(store.read_text(encoding="utf-8"))
        rajhi = next(row for row in saved["contacts"] if row["company"] == "Al Rajhi Bank")
        self.assertEqual(rajhi["email"], "careers@alrajhi.bank")
        self.assertEqual(rajhi["phone"], "+966118282515")
        self.assertEqual(rajhi["job_count"], 0)
        self.assertIn("company_page", rajhi["sources"])

    def test_filter_by_company_and_email(self):
        rows = [
            {"company": "Sadita Holding Company", "emails": ["hr@sadita.net"], "phones": ["+966551234567"], "website": ""},
            {"company": "Hi Design", "emails": ["hr@hidesign-sa.com"], "phones": [], "website": ""},
        ]
        matched = filter_contacts(rows, company="sadita", has_email=True, has_phone=True)
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["company"], "Sadita Holding Company")


class ScheduleTests(unittest.TestCase):
    def test_weekly_defaults(self):
        self.assertEqual(schedule_day(), "sun")
        self.assertEqual(schedule_hour(), 3)


if __name__ == "__main__":
    unittest.main()
