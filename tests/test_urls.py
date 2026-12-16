import unittest
from urllib.parse import parse_qs, urlsplit

from kerjaradar.urls import InvalidSearchUrl, build_search_url, url_for_search, validate_search_url


def params(url):
    return {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}


class BuildSearchUrlTests(unittest.TestCase):
    def test_keywords_and_location_are_both_used(self):
        url = build_search_url("backend engineer python", "Jakarta, Indonesia", posted_within="any")
        self.assertTrue(url.startswith("https://www.linkedin.com/jobs/search/?"))
        self.assertEqual(params(url), {"keywords": "backend engineer python", "location": "Jakarta, Indonesia"})

    def test_filters_map_to_linkedin_codes(self):
        url = build_search_url(
            "data",
            "Bandung",
            geo_id="102478259",
            posted_within="week",
            work_modes=["hybrid", "onsite", "remote"],
            experience_levels=["mid_senior", "entry"],
        )
        self.assertEqual(
            params(url),
            {
                "keywords": "data",
                "location": "Bandung",
                "geoId": "102478259",
                "f_TPR": "r604800",
                "f_WT": "1,2,3",
                "f_E": "2,4",
            },
        )

    def test_posted_within_codes(self):
        self.assertEqual(params(build_search_url("x", posted_within="day"))["f_TPR"], "r86400")
        self.assertEqual(params(build_search_url("x", posted_within="month"))["f_TPR"], "r2592000")
        self.assertNotIn("f_TPR", params(build_search_url("x", posted_within="any")))

    def test_empty_location_is_omitted_and_whitespace_collapsed(self):
        url = build_search_url("  backend   engineer ", "  ")
        self.assertEqual(params(url)["keywords"], "backend engineer")
        self.assertNotIn("location", params(url))

    def test_invalid_values_are_rejected(self):
        with self.assertRaises(ValueError):
            build_search_url("")
        with self.assertRaises(ValueError):
            build_search_url("x", posted_within="year")
        with self.assertRaises(ValueError):
            build_search_url("x", work_modes=["mars"])
        with self.assertRaises(ValueError):
            build_search_url("x", experience_levels=["guru"])

    def test_url_for_search_uses_stored_fields(self):
        url = url_for_search(
            {"keywords": "qa", "location": "Surabaya", "geo_id": None, "posted_within": "day",
             "work_modes": ["remote"], "experience_levels": []}
        )
        self.assertEqual(params(url), {"keywords": "qa", "location": "Surabaya", "f_TPR": "r86400", "f_WT": "2"})


class ValidateSearchUrlTests(unittest.TestCase):
    def test_accepts_linkedin_search_and_drops_paging_and_fragment(self):
        url = validate_search_url(
            "https://www.linkedin.com/jobs/search/?keywords=go&location=Jakarta&start=25#frag"
        )
        self.assertEqual(url, "https://www.linkedin.com/jobs/search/?keywords=go&location=Jakarta")

    def test_accepts_search_results_path(self):
        self.assertTrue(validate_search_url("https://www.linkedin.com/jobs/search-results/?keywords=go"))

    def test_rejects_other_hosts_paths_and_schemes(self):
        for url in (
            "http://www.linkedin.com/jobs/search/?keywords=go",
            "https://linkedin.com/jobs/search/?keywords=go",
            "https://www.linkedin.com.evil.test/jobs/search/",
            "https://evil.test/jobs/search/",
            "https://www.linkedin.com/jobs/view/123/",
            "https://www.linkedin.com/feed/",
            "https://user:pw@www.linkedin.com/jobs/search/",
            "https://www.linkedin.com:8443/jobs/search/",
            "not a url",
        ):
            with self.subTest(url=url), self.assertRaises(InvalidSearchUrl):
                validate_search_url(url)


if __name__ == "__main__":
    unittest.main()
