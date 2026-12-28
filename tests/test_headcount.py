"""Headcount pull decisions stay inside the free monthly allowance."""

from __future__ import annotations

import unittest

from jobscraper.headcount import choose_pull


class ChoosePullTests(unittest.TestCase):
    def test_partial_budget_still_runs_incremental(self):
        decision = choose_pull(
            8000,
            1200,
            has_full=True,
            days_since_full=3,
            remaining=316,
            max_pull=30000,
            refresh_days=7,
        )
        self.assertEqual(decision, "incremental")

    def test_no_remaining_budget_skips(self):
        decision = choose_pull(
            8000,
            1200,
            has_full=True,
            days_since_full=3,
            remaining=0,
            max_pull=30000,
            refresh_days=7,
        )
        self.assertEqual(decision, "budget")

    def test_empty_delta_stays_empty(self):
        decision = choose_pull(
            8000,
            0,
            has_full=True,
            days_since_full=3,
            remaining=316,
            max_pull=30000,
            refresh_days=7,
        )
        self.assertEqual(decision, "empty")


if __name__ == "__main__":
    unittest.main()
