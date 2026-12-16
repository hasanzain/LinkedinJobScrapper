import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

from kerjaradar.browser import BrowserSession, LoginRequired
from kerjaradar.collector import (
    CollectionCancelled,
    CollectionLimits,
    CollectionTimeout,
    Collector,
    JobCardSchemaMismatch,
    NoJobCardsFound,
    job_id_from,
)

from tests.helpers import FIXTURES

ROUTES = {
    "/jobs/search/classic": "classic_results.html",
    "/jobs/search/semantic": "semantic_results.html",
    "/jobs/search/empty": "empty_results.html",
    "/login": "login_page.html",
}


class FixtureHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path.startswith("/jobs/view/"):
            name = "classic_detail.html"
        else:
            name = ROUTES.get(path)
        if name is None:
            self.send_error(404)
            return
        body = (FIXTURES / name).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


class CollectorChromiumTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"
        cls._tmp = tempfile.TemporaryDirectory()
        cls.browser = BrowserSession(Path(cls._tmp.name) / "browser-profile", headless=True)
        cls.browser.start()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls._tmp.cleanup()
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def collect(self, path, **limits):
        options = {"scroll_rounds": 0, "timeout_seconds": 30}
        options.update(limits)
        page = self.browser.new_page()
        try:
            return Collector(CollectionLimits(**options)).collect(page, self.base + path)
        finally:
            page.close()

    def test_classic_cards_with_detail_pages(self):
        jobs = self.collect("/jobs/search/classic", max_rows=10, max_detail_pages=1)
        self.assertEqual([job.stable_job_id for job in jobs], ["4000000001", "4000000002", "4000000003"])
        first, second = jobs[0], jobs[1]
        self.assertEqual((first.title, first.company, first.location), ("Backend Engineer", "Fixture Co", "Jakarta, Indonesia"))
        self.assertEqual(first.canonical_url, "https://www.linkedin.com/jobs/view/4000000001/")
        self.assertIn("Python APIs", first.description)
        self.assertEqual(first.salary_min, 15_000_000.0)
        self.assertEqual(first.work_mode, "Hybrid")
        # Only one detail page allowed: the second job keeps card data only.
        self.assertEqual(second.description, "")
        self.assertEqual((second.location, second.work_mode), ("Bandung", "Remote"))

    def test_classic_respects_max_rows(self):
        jobs = self.collect("/jobs/search/classic", max_rows=2, max_detail_pages=0)
        self.assertEqual(len(jobs), 2)

    def test_semantic_cards_rendered_late(self):
        jobs = self.collect("/jobs/search/semantic", max_rows=2, max_detail_pages=1)
        self.assertEqual(len(jobs), 2)
        backend, data = jobs
        self.assertEqual((backend.title, backend.company, backend.location), ("Backend Engineer", "PT Satu", "Jakarta"))
        self.assertEqual(backend.work_mode, "Di Kantor")
        self.assertIn("Membangun layanan backend Python", backend.description)
        self.assertEqual(backend.salary_min, 8_500_000.0)
        self.assertEqual(backend.canonical_url, "https://www.linkedin.com/jobs/view/9001/")
        self.assertEqual((data.title, data.company, data.location, data.work_mode), ("Data Engineer", "PT Dua", "Bandung", "Jarak Jauh"))
        self.assertEqual(data.salary_min, 12_000_000.0)

    def test_empty_results_page(self):
        with self.assertRaises(NoJobCardsFound):
            self.collect("/jobs/search/empty", page_timeout_ms=1_000)

    def test_login_page_is_detected(self):
        with self.assertRaises(LoginRequired):
            self.collect("/login")


class CollectorUnitTests(unittest.TestCase):
    def mock_page(self, count=0):
        page = Mock(url="https://www.linkedin.com/jobs/search/")
        page.locator.return_value.count.return_value = count
        page.locator.return_value.first.count.return_value = 0
        return page

    def test_cards_without_complete_jobs_are_a_schema_mismatch(self):
        page = self.mock_page(count=3)
        collector = Collector(CollectionLimits(scroll_rounds=0))
        collector._wait_for_results = lambda _: None
        collector._collect_semantic = lambda _: False
        collector._collect_cards = lambda _: None
        with patch("kerjaradar.collector.assert_authenticated"):
            with self.assertRaises(JobCardSchemaMismatch):
                collector.collect(page)

    def test_deadline_returns_partial_jobs(self):
        collector = Collector(CollectionLimits(timeout_seconds=0))
        with self.assertRaises(CollectionTimeout) as caught:
            collector.collect(self.mock_page(), "https://www.linkedin.com/jobs/search/")
        self.assertEqual(caught.exception.jobs, [])

    def test_cancel_is_checked(self):
        collector = Collector(CollectionLimits(), should_stop=lambda: True)
        with self.assertRaises(CollectionCancelled):
            collector.collect(self.mock_page(), "https://www.linkedin.com/jobs/search/")

    def test_job_id_parsing(self):
        self.assertEqual(job_id_from("4012345678"), "4012345678")
        self.assertEqual(job_id_from("/jobs/view/4012345678/?trk=x"), "4012345678")
        self.assertEqual(job_id_from("https://www.linkedin.com/jobs/view/senior-dev-at-co-4012345678"), "4012345678")
        self.assertEqual(job_id_from("https://www.linkedin.com/jobs/search/?currentJobId=42&keywords=x"), "42")
        self.assertIsNone(job_id_from("fixture-1"))
        self.assertIsNone(job_id_from(None))

    def test_salary_and_work_mode_parsers(self):
        self.assertEqual(Collector._parse_salary_min("Rp 8,5 jt - Rp 12 jt"), 8_500_000.0)
        self.assertEqual(Collector._parse_salary_min("IDR 15.000.000"), 15_000_000.0)
        self.assertEqual(Collector._parse_salary_min("$120,000/yr"), 120_000.0)
        self.assertIsNone(Collector._parse_salary_min("100 pelamar"))
        self.assertEqual(Collector._parse_work_mode("Jakarta (Hibrida)"), "Hibrida")
        self.assertEqual(Collector._strip_work_mode("Jakarta (Hibrida)"), "Jakarta")

    def test_max_rows_is_hard_capped(self):
        self.assertEqual(Collector(CollectionLimits(max_rows=50)).max_rows, 10)


if __name__ == "__main__":
    unittest.main()
