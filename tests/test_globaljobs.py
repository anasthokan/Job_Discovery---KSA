"""Dev Global Jobs requests must look like a browser so Cloudflare allows them."""

from __future__ import annotations

import unittest

from jobscraper.globaljobs import _get_json


class GlobalJobsFetchTests(unittest.TestCase):
    def test_saudi_list_is_not_forbidden(self):
        payload = _get_json("https://devglobaljobs.com/api/v1/jobs?limit=1&offset=0&country=sa")
        self.assertIsInstance(payload, dict)
        self.assertTrue(payload.get("data") or payload.get("jobs") or payload.get("meta") is not None)


if __name__ == "__main__":
    unittest.main()
