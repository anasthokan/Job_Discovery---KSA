"""HR email and phone extraction, grouped by company."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from jobscraper.hr_contacts import (
    clean_company,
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
        "description": "Send your CV to hr@sadita.net or call +966 55 482 7316.",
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
        self.assertEqual(normalize_phone("0554827316"), "+966554827316")
        self.assertEqual(extract_phones("WhatsApp 0554827316"), ["+966554827316"])

    def test_random_digits_are_not_phones(self):
        self.assertEqual(extract_phones("invoice 9748583064536 and id 85646837"), [])

    def test_chris_is_not_an_hr_mailbox_on_a_page(self):
        self.assertEqual(extract_emails("chris@acme.sa", listing=False), [])

    def test_accommodation_mailbox_is_skipped(self):
        text = "If you need a reasonable accommodation to apply, please contact us at careers@otis.com."
        self.assertEqual(extract_emails(text, listing=True), [])

    def test_escaped_newline_does_not_stick_to_email(self):
        self.assertEqual(extract_emails("Send CV:\\ncareers@acme.sa", listing=True), ["careers@acme.sa"])

    def test_whatsapp_group_id_is_not_a_contact(self):
        text = "Join 966563226748-1448363692@g.us"
        self.assertEqual(extract_emails(text, listing=True), [])
        self.assertEqual(extract_phones(text, listing=True), [])

    def test_company_codes_are_removed(self):
        self.assertEqual(clean_company("(1085) Sanofi-Aventis Arabia"), "Sanofi-Aventis Arabia")
        self.assertEqual(clean_company("077 Saudi Arabian Parsons Limited"), "Saudi Arabian Parsons Limited")
        self.assertEqual(clean_company("28 CAE Middle East"), "CAE Middle East")
        self.assertEqual(clean_company("360 VUZ"), "360 VUZ")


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
        self.assertEqual(sadita["phone"], "+966554827316")
        self.assertGreaterEqual(sadita["job_count"], 2)

    def test_scrapes_company_missing_from_jobs(self):
        pages = {
            "https://www.najdworks.com.sa/careers": (
                '<a href="mailto:careers@najdworks.com.sa">HR</a> Call +966 11 828 2515'
            )
        }

        def fetch(url: str) -> str:
            return pages.get(url, "")

        def discover(company: str) -> list[str]:
            return ["https://www.najdworks.com.sa/careers"] if "najd" in company.casefold() else []

        with tempfile.TemporaryDirectory() as folder:
            store = Path(folder) / "hr_contacts.json"
            scrape_hr_contacts(
                fetch_pages=True,
                store_path=store,
                jobs=JOBS,
                extra_companies=["Najd Works"],
                fetch=fetch,
                discover=discover,
                limit=20,
            )
            saved = json.loads(store.read_text(encoding="utf-8"))
        rajhi = next(row for row in saved["contacts"] if row["company"] == "Najd Works")
        self.assertEqual(rajhi["email"], "careers@najdworks.com.sa")
        self.assertEqual(rajhi["phone"], "+966118282515")
        self.assertEqual(rajhi["job_count"], 0)
        self.assertIn("company_page", rajhi["sources"])

    def test_filter_by_company_and_email(self):
        rows = [
            {"company": "Sadita Holding Company", "emails": ["hr@sadita.net"], "phones": ["+966554827316"], "website": ""},
            {"company": "Hi Design", "emails": ["hr@hidesign-sa.com"], "phones": [], "website": ""},
        ]
        matched = filter_contacts(rows, company="sadita", has_email=True, has_phone=True)
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["company"], "Sadita Holding Company")

    def test_list_hides_companies_without_contacts(self):
        rows = [
            {"company": "Alpha", "emails": [], "phones": []},
            {"company": "Beta", "emails": ["hr@beta.sa"], "phones": []},
            {"company": "Gamma", "emails": ["hr@gamma.sa"], "phones": ["+966554827316"]},
        ]
        self.assertEqual([row["company"] for row in filter_contacts(rows)], ["Gamma", "Beta"])
        self.assertEqual(len(filter_contacts(rows, include_empty=True)), 3)

    def test_job_portal_is_not_the_company_website(self):
        job = {
            "company": "(1085) Sanofi-Aventis Arabia",
            "description": "Apply online.",
            "company_career_url": "https://sanofi.wd3.myworkdayjobs.com/SanofiCareers/job/Al-Khobar/Manager_R1",
            "url": "https://sanofi.wd3.myworkdayjobs.com/SanofiCareers/job/Al-Khobar/Manager_R1",
        }
        with tempfile.TemporaryDirectory() as folder:
            store = Path(folder) / "hr_contacts.json"
            scrape_hr_contacts(fetch_pages=False, store_path=store, jobs=[job])
            row = json.loads(store.read_text(encoding="utf-8"))["contacts"][0]
        self.assertEqual(row["company"], "Sanofi-Aventis Arabia")
        self.assertEqual(row["website"], "")
        self.assertEqual(row["career_page"], "https://sanofi.wd3.myworkdayjobs.com/SanofiCareers")

    def test_resume_skips_companies_already_checked(self):
        calls: list[str] = []

        def fetch(url: str) -> str:
            calls.append(url)
            return ""

        with tempfile.TemporaryDirectory() as folder:
            store = Path(folder) / "hr_contacts.json"
            options = dict(fetch_pages=True, store_path=store, jobs=JOBS, fetch=fetch, discover=lambda _name: [])
            scrape_hr_contacts(**options)
            self.assertTrue(calls)
            calls.clear()
            report = scrape_hr_contacts(**options, resume=True)
        self.assertEqual(calls, [])
        self.assertEqual(report["checked"], 0)


class ScheduleTests(unittest.TestCase):
    def test_weekly_defaults(self):
        self.assertEqual(schedule_day(), "sun")
        self.assertEqual(schedule_hour(), 3)


if __name__ == "__main__":
    unittest.main()
