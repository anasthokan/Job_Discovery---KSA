"""Search stored jobs by a role title and a description."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from fastapi import HTTPException

from jobscraper.job_search import matched_on, search_jobs


JOBS = [
    {
        "title": "Senior Product Manager",
        "company": "Elm",
        "description": "Own the product roadmap and work with engineering and stakeholders in Riyadh.",
        "skills": ["Roadmapping", "SQL"],
        "daysAgo": 4,
    },
    {
        "title": "Engineering Manager",
        "company": "Aramco",
        "description": "Lead a backend team. Java and AWS.",
        "skills": ["Java", "AWS"],
        "daysAgo": 1,
    },
    {
        "title": "Senior Full-Stack Engineer",
        "company": "SIHAMCO",
        "description": "Build web apps with React, TypeScript, and Node.js for the Riyadh office.",
        "skills": ["React", "TypeScript", "Node.js"],
        "daysAgo": 2,
    },
    {
        "title": "Accountant",
        "company": "Northwind",
        "description": "Prepare monthly financial statements and reconcile invoices.",
        "skills": [],
        "daysAgo": 0,
    },
]


class JobSearchTests(unittest.TestCase):
    def test_title_ranks_product_manager_and_skips_unrelated_roles(self):
        ranked = search_jobs(JOBS, title="Product Manager")
        self.assertGreaterEqual(len(ranked), 1)
        self.assertEqual(ranked[0]["title"], "Senior Product Manager")
        self.assertTrue(ranked[0]["match"]["title_match"])
        self.assertIn("product", ranked[0]["match"]["matched_title_terms"])
        titles = [row["title"] for row in ranked]
        self.assertNotIn("Accountant", titles)
        self.assertNotIn("Engineering Manager", titles)
        scores = [row["match"]["score"] for row in ranked]
        self.assertEqual(scores, sorted(scores, reverse=True))
        for score in scores:
            self.assertGreaterEqual(score, 1)
            self.assertLessEqual(score, 100)

    def test_description_finds_the_stack_even_when_the_title_differs(self):
        ranked = search_jobs(JOBS, description="React, TypeScript, and Node.js")
        self.assertEqual(ranked[0]["title"], "Senior Full-Stack Engineer")
        self.assertFalse(ranked[0]["match"]["title_match"])
        matched = ranked[0]["match"]["matched_description_terms"]
        self.assertIn("react", matched)
        self.assertIn("typescript", matched)
        self.assertIn("node.js", matched)
        self.assertNotIn("Accountant", [row["title"] for row in ranked])

    def test_title_and_description_prefer_the_role_that_matches_both(self):
        ranked = search_jobs(
            JOBS,
            title="Full Stack Developer",
            description="React TypeScript Node.js",
        )
        self.assertEqual(ranked[0]["title"], "Senior Full-Stack Engineer")
        self.assertTrue(ranked[0]["match"]["title_match"])
        self.assertGreater(ranked[0]["match"]["score"], 70)
        self.assertNotEqual(ranked[0]["title"], "Senior Product Manager")

    def test_skill_aliases_match(self):
        ranked = search_jobs(JOBS, description="reactjs nodejs")
        self.assertEqual(ranked[0]["title"], "Senior Full-Stack Engineer")
        self.assertIn("react", ranked[0]["match"]["matched_description_terms"])
        self.assertIn("node.js", ranked[0]["match"]["matched_description_terms"])

    def test_blank_or_filler_text_matches_nothing(self):
        self.assertEqual(search_jobs(JOBS, title="  ", description=""), [])
        self.assertEqual(search_jobs(JOBS, description="the and with a role"), [])

    def test_matched_on_names_the_fields_that_were_sent(self):
        self.assertEqual(matched_on("Product Manager", "roadmap"), "title_and_description")
        self.assertEqual(matched_on("Product Manager", "  "), "title")
        self.assertEqual(matched_on("", "React"), "description")

    def test_search_does_not_change_the_original_row(self):
        original = dict(JOBS[0])
        search_jobs(JOBS, title="Product Manager")
        self.assertEqual(JOBS[0], original)
        self.assertNotIn("match", JOBS[0])


def _ksa(job: dict) -> dict:
    row = dict(job)
    row["state"] = "Riyadh"
    row["location"] = "Riyadh, Saudi Arabia"
    return row


class SearchEndpointTests(unittest.TestCase):
    def test_endpoint_ranks_saudi_jobs_and_rejects_an_empty_query(self):
        rows = [_ksa(job) for job in JOBS]
        with (
            patch("api.load_jobs", return_value=rows),
            patch("api.mysql_configured", return_value=False),
            patch("api._with_time_ago", side_effect=lambda jobs: list(jobs)),
            patch("api.cache_meta", return_value={"scraped_at": None, "age_seconds": None}),
        ):
            from api import _search_jobs_payload

            payload = _search_jobs_payload(
                title="Full Stack Developer",
                job_title="",
                description="React, TypeScript, Node.js",
                state="All",
                platform="All",
                days=0,
                city="Riyadh",
                work_model="",
                job_type="",
                experience_level="",
                visa_sponsorship="",
                clearance_required="",
                saudi_national_required="",
                years=None,
                limit=1,
                page=1,
            )
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["matched_on"], "title_and_description")
            self.assertEqual(payload["jobs"][0]["title"], "Senior Full-Stack Engineer")
            self.assertTrue(payload["jobs"][0]["match"]["title_match"])
            self.assertEqual(payload["count"], 1)
            self.assertGreaterEqual(payload["total"], 1)
            self.assertEqual(payload["pagination"]["page"], 1)
            with self.assertRaises(HTTPException) as raised:
                _search_jobs_payload(
                    title="  ",
                    job_title="",
                    description="",
                    state="All",
                    platform="All",
                    days=0,
                    city="",
                    work_model="",
                    job_type="",
                    experience_level="",
                    visa_sponsorship="",
                    clearance_required="",
                    saudi_national_required="",
                    years=None,
                    limit=20,
                    page=1,
                )
            self.assertEqual(raised.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
