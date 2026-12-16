import threading
import unittest

from fastapi.testclient import TestClient

from kerjaradar.api import create_app

from tests.helpers import ScriptedCollector, ServicesFixture, job

KEY = {"X-API-Key": "test-key"}


class ApiTestCase(unittest.TestCase):
    overrides: dict = {}

    def setUp(self):
        self.release = threading.Event()

        def blocking(limits, should_stop):
            self.release.wait(5)
            return [job("50")]

        self.fx = ServicesFixture(
            ScriptedCollector(
                {
                    "backend": [job("1", title="Senior Backend Engineer"), job("2", title="Sales Executive")],
                    "data": [job("2"), job("3", title="Data Engineer")],
                    "block": blocking,
                }
            ),
            **self.overrides,
        )
        self.services = self.fx.services
        self.client = TestClient(create_app(services=self.services))

    def tearDown(self):
        self.release.set()
        self.services.runner.wait_idle(5)
        self.client.close()
        self.fx.close()

    def create_search(self, **body):
        body.setdefault("keywords", "backend")
        response = self.client.post("/api/searches", headers=KEY, json=body)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def start_run(self, body=None):
        return self.client.post("/api/runs", headers=KEY, json=body if body is not None else {})


class SystemAndAuthTests(ApiTestCase):
    def test_health_needs_no_key(self):
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"status": "ok", "version": "abc1234", "active_run": None, "login_in_progress": False},
        )

    def test_api_requires_key(self):
        for headers in ({}, {"X-API-Key": "wrong"}):
            response = self.client.get("/api/searches", headers=headers)
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.json()["error"]["code"], "unauthorized")
        self.assertEqual(self.client.post("/api/runs", json={}).status_code, 401)

    def test_openapi_docs(self):
        self.assertEqual(self.client.get("/docs").status_code, 200)
        spec = self.client.get("/openapi.json").json()
        self.assertIn("/api/runs", spec["paths"])

    def test_unknown_route_uses_error_format(self):
        response = self.client.get("/api/nope", headers=KEY)
        self.assertEqual(response.status_code, 404)
        self.assertIn("error", response.json())


class SearchApiTests(ApiTestCase):
    def test_crud(self):
        created = self.create_search(
            name="Backend Jakarta",
            keywords="backend engineer python",
            location="Jakarta, Indonesia",
            work_modes=["hybrid", "remote"],
            experience_levels=["mid_senior"],
            preferences={"preferred_roles": ["backend"], "required_skills": ["python"], "salary_floor": None},
        )
        self.assertIn("location=Jakarta%2C%20Indonesia", created["search_url"])
        self.assertIn("f_WT=2%2C3", created["search_url"])
        search_id = created["id"]
        self.assertEqual(self.client.get(f"/api/searches/{search_id}", headers=KEY).json()["name"], "Backend Jakarta")
        patched = self.client.patch(f"/api/searches/{search_id}", headers=KEY, json={"location": "Bandung", "max_results": 5})
        self.assertEqual(patched.status_code, 200)
        self.assertEqual((patched.json()["location"], patched.json()["max_results"]), ("Bandung", 5))
        self.assertEqual(patched.json()["keywords"], "backend engineer python")
        deleted = self.client.delete(f"/api/searches/{search_id}", headers=KEY)
        self.assertFalse(deleted.json()["active"])
        self.assertEqual(self.client.get("/api/searches?active=true", headers=KEY).json()["count"], 0)
        self.assertEqual(self.client.get("/api/searches", headers=KEY).json()["count"], 1)
        self.assertEqual(self.client.get("/api/searches/missing", headers=KEY).status_code, 404)

    def test_name_defaults_to_keywords(self):
        self.assertEqual(self.create_search(keywords="qa engineer")["name"], "qa engineer")

    def test_validation_is_422(self):
        bad_bodies = [
            {},
            {"keywords": "   "},
            {"keywords": "x", "max_results": 11},
            {"keywords": "x", "max_results": 0},
            {"keywords": "x", "posted_within": "year"},
            {"keywords": "x", "work_modes": ["mars"]},
            {"keywords": "x", "experience_levels": ["guru"]},
            {"keywords": "x", "unknown": 1},
            {"keywords": "x", "preferences": {"bogus": []}},
            {"keywords": "x", "geo_id": "abc"},
        ]
        for body in bad_bodies:
            with self.subTest(body=body):
                response = self.client.post("/api/searches", headers=KEY, json=body)
                self.assertEqual(response.status_code, 422)
                self.assertEqual(response.json()["error"]["code"], "validation_error")
        search = self.create_search()
        response = self.client.patch(f"/api/searches/{search['id']}", headers=KEY, json={"keywords": None})
        self.assertEqual(response.status_code, 422)


class RunApiTests(ApiTestCase):
    def wait(self):
        self.assertTrue(self.services.runner.wait_idle(5))

    def test_run_lifecycle_and_jobs(self):
        search = self.create_search(name="Backend", keywords="backend", preferences={"preferred_roles": ["backend"]})
        self.create_search(name="Data", keywords="data")
        response = self.start_run()
        self.assertEqual(response.status_code, 202, response.text)
        run_id = response.json()["id"]
        self.assertIn(response.json()["status"], ("queued", "running", "completed"))
        self.wait()

        run = self.client.get(f"/api/runs/{run_id}", headers=KEY).json()
        self.assertEqual(run["status"], "completed")
        self.assertEqual(run["totals"], {"found": 3, "new": 3})
        self.assertEqual([item["search_name"] for item in run["items"]], ["Backend", "Data"])
        self.assertTrue(run["items"][0]["search_url"].startswith("https://www.linkedin.com/jobs/search/"))
        self.assertEqual(self.client.get("/api/runs?limit=5", headers=KEY).json()["runs"][0]["id"], run_id)

        jobs = self.client.get(f"/api/jobs?run_id={run_id}&only_new=true", headers=KEY).json()
        self.assertEqual(jobs["count"], 3)
        first = jobs["jobs"][0]
        self.assertEqual(first["id"], "1")
        self.assertEqual(first["url"], "https://www.linkedin.com/jobs/view/1/")
        self.assertTrue(first["is_new"])
        self.assertEqual(first["score_version"], "score-v1")
        self.assertEqual(first["search_name"], "Backend")
        self.assertIn("+ Preferred role matches", first["reasons"])
        self.assertNotIn("description", first)
        scores = [item["score"] for item in jobs["jobs"]]
        self.assertEqual(scores, sorted(scores, reverse=True))

        filtered = self.client.get(f"/api/jobs?search_id={search['id']}&min_score={first['score']}", headers=KEY).json()
        self.assertEqual([item["id"] for item in filtered["jobs"]], ["1"])
        with_desc = self.client.get("/api/jobs?include_description=true&limit=1", headers=KEY).json()
        self.assertIn("description", with_desc["jobs"][0])

        detail = self.client.get("/api/jobs/2", headers=KEY).json()
        self.assertEqual(len(detail["sightings"]), 2)
        self.assertEqual(detail["description"], "Python SQL Docker")
        self.assertEqual(self.client.get("/api/jobs/999", headers=KEY).status_code, 404)

        rerun = self.start_run()
        self.assertEqual(rerun.status_code, 202)
        self.wait()
        again = self.client.get(f"/api/jobs?run_id={rerun.json()['id']}&only_new=true", headers=KEY).json()
        self.assertEqual(again["count"], 0)

    def test_conflict_and_cancel(self):
        self.create_search(keywords="block")
        first = self.start_run()
        self.assertEqual(first.status_code, 202)
        run_id = first.json()["id"]
        self.assertEqual(self.client.get("/health").json()["active_run"], run_id)

        second = self.start_run()
        self.assertEqual(second.status_code, 409)
        self.assertEqual(second.json()["error"]["code"], "run_active")
        self.assertEqual(second.json()["active_run"], run_id)

        login = self.client.post("/api/session/login/start", headers=KEY)
        self.assertEqual(login.status_code, 409)

        cancelled = self.client.post(f"/api/runs/{run_id}/cancel", headers=KEY)
        self.assertEqual(cancelled.status_code, 202)
        self.release.set()
        self.wait()
        self.assertEqual(self.client.get(f"/api/runs/{run_id}", headers=KEY).json()["status"], "completed")
        self.assertIsNone(self.client.get("/health").json()["active_run"])
        self.assertEqual(self.client.post(f"/api/runs/{run_id}/cancel", headers=KEY).status_code, 409)
        self.assertEqual(self.client.get("/api/runs/missing", headers=KEY).status_code, 404)

    def test_bad_run_requests_are_422(self):
        self.create_search(keywords="backend")
        cases = [
            {"url": "https://example.com/jobs/search/?keywords=x"},
            {"url": "https://www.linkedin.com/jobs/view/1/"},
            {"adhoc": {"keywords": "x"}, "url": "https://www.linkedin.com/jobs/search/"},
            {"adhoc": {"keywords": "x", "posted_within": "year"}},
            {"adhoc": {"location": "Jakarta"}},
            {"search_ids": ["missing"]},
            {"callback_url": "http://evil.test/hook"},
            {"bogus": True},
        ]
        for body in cases:
            with self.subTest(body=body):
                response = self.start_run(body)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIn("error", response.json())

    def test_no_active_searches_is_422(self):
        self.assertEqual(self.start_run().status_code, 422)

    def test_adhoc_and_url_runs(self):
        response = self.start_run({"adhoc": {"keywords": "data", "location": "Bandung", "posted_within": "week"}})
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()["trigger"], "adhoc")
        self.wait()
        jobs = self.client.get(f"/api/jobs?run_id={response.json()['id']}&min_score=0&limit=10", headers=KEY).json()
        self.assertEqual(jobs["count"], 2)
        self.assertTrue(jobs["jobs"][0]["search_name"].startswith("Ad-hoc"))
        url_run = self.start_run({"url": "https://www.linkedin.com/jobs/search/?keywords=backend&location=Jakarta"})
        self.assertEqual(url_run.status_code, 202)
        self.wait()

    def test_jobs_query_validation(self):
        self.assertEqual(self.client.get("/api/jobs?limit=101", headers=KEY).status_code, 422)
        self.assertEqual(self.client.get("/api/jobs?min_score=-1", headers=KEY).status_code, 422)
        self.assertEqual(self.client.get("/api/jobs?since=yesterday", headers=KEY).status_code, 422)
        self.assertEqual(self.client.get("/api/jobs?since=2026-01-01T07:00:00%2B07:00", headers=KEY).status_code, 200)


class IntervalApiTests(ApiTestCase):
    overrides = {"min_run_interval_minutes": 30}

    def test_second_run_too_soon_is_429(self):
        self.create_search(keywords="backend")
        self.assertEqual(self.start_run().status_code, 202)
        self.services.runner.wait_idle(5)
        response = self.start_run()
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()["error"]["code"], "run_too_soon")
        self.assertGreater(int(response.headers["Retry-After"]), 0)


class SessionApiTests(ApiTestCase):
    def test_session_flow(self):
        self.assertEqual(self.client.get("/api/session", headers=KEY).json()["state"], "unknown")
        self.assertEqual(self.client.post("/api/session/check", headers=KEY).json()["state"], "authenticated")
        self.assertEqual(self.client.post("/api/session/login/finish", headers=KEY).status_code, 409)
        started = self.client.post("/api/session/login/start", headers=KEY).json()
        self.assertEqual(started["novnc_url"], "http://10.0.0.5:6080/vnc.html")
        self.assertTrue(self.client.get("/health").json()["login_in_progress"])
        self.assertEqual(self.client.post("/api/session/check", headers=KEY).status_code, 409)
        self.create_search(keywords="backend")
        blocked = self.start_run()
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(blocked.json()["error"]["code"], "login_in_progress")
        finished = self.client.post("/api/session/login/finish", headers=KEY).json()
        self.assertEqual(finished["state"], "authenticated")
        self.assertFalse(self.client.get("/health").json()["login_in_progress"])

    def test_responses_do_not_leak_profile_paths(self):
        self.fx.world.open_error = RuntimeError(f"launch failed: {self.fx.config.profile_dir}/SingletonLock")
        response = self.client.post("/api/session/check", headers=KEY)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(str(self.fx.config.profile_dir), response.text)
        self.assertNotIn(str(self.fx.config.data_dir), response.text)


if __name__ == "__main__":
    unittest.main()
