"""Preferred jobs follow the user's industry and the monthly career-page cache."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from jobscraper.preferred_jobs import (
    INDUSTRIES,
    _public_job,
    detect_industry,
    jobs_for_profile,
    keep_saudi_location,
)


def _entry(industry: str, jobs: list[dict], *, age_days: int = 0) -> dict:
    stamp = datetime.now(timezone.utc) - timedelta(days=age_days)
    return {
        "industry": industry,
        "scraped_at": stamp.strftime("%Y-%m-%d %H:%M:%S"),
        "companies": [{"name": "Tamara", "career_page": "https://jobs.example/tamara", "job_count": len(jobs)}],
        "jobs": jobs,
    }


class PreferredJobsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self.tmp.name) / "preferred_jobs.json"
        self.patch = patch("jobscraper.preferred_jobs.CACHE_FILE", self.cache)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_each_industry_lists_twenty_companies(self):
        self.assertGreaterEqual(len(INDUSTRIES), 8)
        for name, companies in INDUSTRIES.items():
            self.assertEqual(len(companies), 20, name)
            titles = [company["name"] for company in companies]
            self.assertEqual(len(titles), len(set(titles)), name)

    def test_current_employer_picks_the_industry(self):
        found = detect_industry(
            {
                "work_history": [
                    {"company": "Tamara", "job_title": "Software Engineer", "end_date": "Present"},
                    {"company": "Saudi Aramco", "job_title": "Intern", "end_date": "2020-01"},
                ]
            }
        )
        self.assertEqual(found["industry"], "Fintech")
        self.assertEqual(found["matched_on"], "current_company")

    def test_bank_employer_beats_a_software_title(self):
        found = detect_industry(
            {"work_history": [{"company": "Al Rajhi Bank", "job_title": "Software Engineer", "end_date": ""}]}
        )
        self.assertEqual(found["industry"], "Banking")

    def test_resume_text_picks_energy_when_no_employer_matches(self):
        found = detect_industry(
            {
                "work_history": [{"company": "North Site Services", "job_title": "Field Supervisor", "end_date": "Present"}],
                "resume_text": "Ten years in upstream petroleum and refinery operations.",
            }
        )
        self.assertEqual(found["industry"], "Energy")
        self.assertEqual(found["matched_on"], "resume")

    def test_empty_profile_has_no_industry(self):
        self.assertIsNone(detect_industry({})["industry"])

    def test_fresh_cache_is_returned_without_scraping(self):
        job = {
            "title": "Collections Advisor",
            "company": "Tamara",
            "location": "Riyadh",
            "url": "https://jobs.example/1",
            "platform": "Greenhouse",
            "posted_at": "2026-11-01",
            "description": "Collect payments",
        }
        self.cache.write_text(
            json.dumps({"industries": {"Fintech": _entry("Fintech", [job])}}),
            encoding="utf-8",
        )

        def boom(*_args, **_kwargs):
            raise AssertionError("scrape should not run")

        payload = jobs_for_profile(
            {"work_history": [{"company": "Tamara", "job_title": "Analyst", "end_date": "Present"}]},
            scraper=boom,
        )
        self.assertEqual(payload["industry"], "Fintech")
        self.assertEqual(payload["jobs"][0]["title"], "Collections Advisor")
        self.assertEqual(payload["message"], "")

    def test_stale_cache_scrapes_again(self):
        self.cache.write_text(
            json.dumps({"industries": {"Fintech": _entry("Fintech", [], age_days=40)}}),
            encoding="utf-8",
        )
        calls = []

        def fake_scrape(industry, **_kwargs):
            calls.append(industry)
            return _entry(industry, [{"title": "New role", "company": "Tabby", "location": "Riyadh", "url": "https://jobs.example/2", "platform": "Greenhouse", "posted_at": "", "description": ""}])

        payload = jobs_for_profile(
            {"work_history": [{"company": "Tabby", "job_title": "Ops", "end_date": "Current"}]},
            scraper=fake_scrape,
        )
        self.assertEqual(calls, ["Fintech"])
        self.assertEqual(payload["jobs"][0]["company"], "Tabby")
        saved = json.loads(self.cache.read_text(encoding="utf-8"))
        self.assertEqual(saved["industries"]["Fintech"]["jobs"][0]["title"], "New role")

    def test_public_job_keeps_the_full_description(self):
        body = "Lead the Riyadh architecture practice. " * 40
        job = _public_job(
            {
                "title": "Technical Architect",
                "company": "Salesforce",
                "location": "Riyadh",
                "url": "https://salesforce.wd12.myworkdayjobs.com/job/1",
                "platform": "Workday",
                "description": body,
            },
            "Salesforce",
        )
        self.assertIsNotNone(job)
        self.assertGreater(len(job["description"]), 400)
        self.assertIn("Lead the Riyadh architecture practice.", job["description"])

    def test_blank_cached_description_is_loaded_from_the_posting(self):
        job = {
            "title": "Technical Architect",
            "company": "Salesforce",
            "location": "Saudi Arabia - Riyadh",
            "url": "https://salesforce.wd12.myworkdayjobs.com/en-US/External_Career_Site/job/Saudi-Arabia---Riyadh/Technical-Architect_JR359403",
            "platform": "Workday",
            "posted_at": "Posted 11 Days Ago",
            "description": "",
        }
        self.cache.write_text(
            json.dumps({"industries": {"Technology": _entry("Technology", [job])}}),
            encoding="utf-8",
        )
        body = (
            "About Salesforce\n\n"
            "The Technical Architect owns the customer solution in Riyadh, "
            "including integration design, delivery governance, and the technical roadmap."
        )

        def fake_description(url: str):
            self.assertIn("Technical-Architect_JR359403", url)
            return body, True

        with patch("jobscraper.agent_reach.career_description", side_effect=fake_description):
            payload = jobs_for_profile(
                {"work_history": [{"company": "Salesforce", "job_title": "Architect", "end_date": "Present"}]}
            )
        text = payload["jobs"][0]["description"]
        self.assertIn("owns the customer solution in Riyadh", text)
        self.assertGreater(len(text), 120)
        saved = json.loads(self.cache.read_text(encoding="utf-8"))
        self.assertIn("owns the customer solution in Riyadh", saved["industries"]["Technology"]["jobs"][0]["description"])

    def test_saudi_location_filter(self):
        self.assertTrue(keep_saudi_location(""))
        self.assertTrue(keep_saudi_location("Riyadh, Saudi Arabia"))
        self.assertTrue(keep_saudi_location("Riyadh Saudi Arabia, Dubai United Arab Emirates"))
        self.assertFalse(keep_saudi_location("Dubai, United Arab Emirates"))
        self.assertFalse(keep_saudi_location("London, United Kingdom"))


if __name__ == "__main__":
    unittest.main()
