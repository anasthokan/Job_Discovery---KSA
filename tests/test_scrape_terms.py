"""Board-search terms must be real skills, titles, and certifications."""

from __future__ import annotations

import unittest

from jobscraper.db import _balance_terms, _clean_search_term, _merge_search_terms


class CleanSearchTermTests(unittest.TestCase):
    def test_keeps_real_roles_and_skills(self):
        self.assertEqual(_clean_search_term("Senior Product Manager"), "Senior Product Manager")
        self.assertEqual(_clean_search_term("Python"), "Python")
        self.assertEqual(_clean_search_term("FCM"), "FCM")

    def test_drops_hashes_levels_and_ids(self):
        self.assertIsNone(_clean_search_term("9ce245b8a8194eb5a37c7ad2729d180a"))
        self.assertIsNone(_clean_search_term("INTERMEDIATE"))
        self.assertIsNone(_clean_search_term("Fcm1232"))
        self.assertIsNone(_clean_search_term("12345"))


class BalanceSearchTermTests(unittest.TestCase):
    def test_profile_junk_does_not_enter_the_scrape_list(self):
        terms = _balance_terms(
            ["INTERMEDIATE", "PMP", "9ce245b8a8194eb5a37c7ad2729d180a"],
            ["Python", "Fcm1232", "SQL"],
            10,
            ["tech support", "enginerr"],
        )
        lowered = {item.lower() for item in terms}
        self.assertIn("python", lowered)
        self.assertIn("sql", lowered)
        self.assertIn("pmp", lowered)
        self.assertIn("tech support", lowered)
        self.assertNotIn("intermediate", lowered)
        self.assertNotIn("fcm1232", lowered)
        self.assertNotIn("9ce245b8a8194eb5a37c7ad2729d180a", lowered)

    def test_merge_drops_hashes(self):
        terms = _merge_search_terms(
            ["LinkedIn", "692689cce1994c469a967d495bea8486"],
            ["Accountant"],
            limit=10,
        )
        self.assertEqual(terms, ["LinkedIn", "Accountant"])


if __name__ == "__main__":
    unittest.main()
