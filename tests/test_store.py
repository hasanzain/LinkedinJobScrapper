import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kerjaradar import store as store_module
from kerjaradar.scoring import Preferences, score_job
from kerjaradar.store import NotFound, Store, StoreError

from tests.helpers import job


class Clock:
    def __init__(self):
        self.minute = 0

    def __call__(self):
        self.minute += 1
        return f"2026-12-16T07:{self.minute // 60:02d}:{self.minute % 60:02d}Z"


def score(item):
    return score_job(item, Preferences(preferred_roles=("backend",)))


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "kerjaradar.sqlite3"
        self.store = Store(self.path, clock=Clock())

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def run_with(self, jobs, search_id=None):
        run_id = self.store.create_run(
            trigger="api",
            items=[{"search_id": search_id, "label": "S", "search_url": "https://www.linkedin.com/jobs/search/?keywords=x"}],
        )
        item = self.store.run_items(run_id)[0]
        found_new = self.store.record_item_results(
            run_id=run_id, item_id=item["id"], search_id=search_id, jobs=jobs, score=score
        )
        self.store.finish_run(run_id, "completed")
        return run_id, found_new


class MigrationTests(StoreTestCase):
    def test_fresh_database_has_current_schema(self):
        self.assertEqual(self.store.schema_version(), store_module.SCHEMA_VERSION)
        self.assertEqual(self.store.get_session_state()["state"], "unknown")
        connection = sqlite3.connect(self.path)
        try:
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        finally:
            connection.close()
        self.assertTrue({"searches", "runs", "run_items", "jobs", "sightings", "session_state"} <= tables)
        self.assertEqual(mode, "wal")

    def test_reopen_is_idempotent(self):
        self.store.close()
        self.store = Store(self.path)
        self.assertEqual(self.store.schema_version(), store_module.SCHEMA_VERSION)
        self.assertEqual(list(self.path.parent.glob("*.bak")), [])

    def test_upgrade_backs_up_and_runs_in_a_transaction(self):
        self.store.create_search({"name": "a", "keywords": "a"})
        self.store.close()
        migrations = dict(store_module.MIGRATIONS)
        migrations[2] = ("ALTER TABLE searches ADD COLUMN note TEXT", "SELECT * FROM no_such_table")
        with patch.object(store_module, "MIGRATIONS", migrations):
            with self.assertRaises(sqlite3.OperationalError):
                Store(self.path)
        backups = list(self.path.parent.glob("kerjaradar.sqlite3.v1.*.bak"))
        self.assertEqual(len(backups), 1)
        self.store = Store(self.path)
        self.assertEqual(self.store.schema_version(), 1)
        columns = [row[1] for row in self.store._query("PRAGMA table_info(searches)")]
        self.assertNotIn("note", columns)

    def test_newer_database_is_refused(self):
        with self.store.transaction() as conn:
            conn.execute("UPDATE schema_meta SET value = '99' WHERE key = 'schema_version'")
        self.store.close()
        with self.assertRaises(StoreError):
            Store(self.path)
        self.store = Store.__new__(Store)
        self.store.close = lambda: None


class SearchTests(StoreTestCase):
    def test_crud(self):
        created = self.store.create_search(
            {"name": "Backend", "keywords": "backend", "work_modes": ["remote"], "preferences": {"seniority": "senior"}}
        )
        self.assertTrue(created["active"])
        self.assertEqual(created["work_modes"], ["remote"])
        updated = self.store.update_search(created["id"], {"location": "Jakarta", "active": False})
        self.assertEqual(updated["location"], "Jakarta")
        self.assertFalse(updated["active"])
        self.assertEqual(self.store.list_searches(active=True), [])
        self.assertEqual(len(self.store.list_searches()), 1)
        with self.assertRaises(NotFound):
            self.store.get_search("missing")
        with self.assertRaises(NotFound):
            self.store.update_search("missing", {"name": "x"})


class JobIdentityTests(StoreTestCase):
    def test_first_seen_is_written_once_and_rerun_is_not_new(self):
        first_run, (found, new) = self.run_with([job("1"), job("2")])
        self.assertEqual((found, new), (2, 2))
        first_seen = self.store.get_job("1")["first_seen_at"]

        second_run, (found, new) = self.run_with([job("1", description=""), job("3")])
        self.assertEqual((found, new), (2, 1))
        stored = self.store.get_job("1")
        self.assertEqual(stored["first_seen_at"], first_seen)
        self.assertEqual(stored["description"], "Python SQL Docker")  # empty detail does not erase
        self.assertEqual(len(stored["sightings"]), 2)

        new_jobs = self.store.list_jobs(score_version="score-v1", run_id=second_run, only_new=True)
        self.assertEqual([item["id"] for item in new_jobs], ["3"])
        self.assertEqual(self.store.get_run(second_run)["totals"], {"found": 2, "new": 1})

    def test_same_job_in_two_searches_of_one_run_is_new_in_both(self):
        run_id = self.store.create_run(
            trigger="api",
            items=[
                {"search_id": None, "label": "A", "search_url": "u1"},
                {"search_id": None, "label": "B", "search_url": "u2"},
            ],
        )
        items = self.store.run_items(run_id)
        for item in items:
            self.store.record_item_results(run_id=run_id, item_id=item["id"], search_id=None, jobs=[job("7")], score=score)
        self.assertEqual([i["new"] for i in self.store.run_items(run_id)], [1, 1])
        self.assertEqual(self.store.get_run(run_id)["totals"], {"found": 1, "new": 1})

    def test_jobs_without_id_and_duplicates_are_skipped(self):
        _, (found, new) = self.run_with([job("5"), job("5"), job("", title="No id")])
        self.assertEqual((found, new), (1, 1))

    def test_list_jobs_uses_best_sighting_and_filters(self):
        search = self.store.create_search({"name": "Backend", "keywords": "backend"})
        run_id, _ = self.run_with([job("1"), job("2", title="Sales Rep")], search_id=search["id"])
        jobs = self.store.list_jobs(score_version="score-v1", run_id=run_id)
        self.assertEqual([item["id"] for item in jobs], ["1", "2"])
        self.assertGreater(jobs[0]["score"], jobs[1]["score"])
        self.assertEqual(jobs[0]["search_name"], "Backend")
        self.assertNotIn("description", jobs[0])
        high = self.store.list_jobs(score_version="score-v1", min_score=jobs[0]["score"])
        self.assertEqual([item["id"] for item in high], ["1"])
        self.assertEqual(self.store.list_jobs(score_version="score-v2"), [])
        self.assertEqual(self.store.list_jobs(score_version="score-v1", since="2999-01-01T00:00:00Z"), [])
        self.assertIn("description", self.store.list_jobs(score_version="score-v1", include_description=True)[0])


class RunLifecycleTests(StoreTestCase):
    def test_recover_marks_active_runs_interrupted(self):
        run_id = self.store.create_run(
            trigger="api",
            items=[{"search_url": "a"}, {"search_url": "b"}],
            callback_url="http://127.0.0.1/cb",
        )
        self.store.mark_run_started(run_id)
        first = self.store.run_items(run_id)[0]
        self.store.mark_item_started(first["id"])
        self.assertEqual(self.store.active_run_id(), run_id)
        recovered = self.store.recover_interrupted()
        self.assertEqual(recovered, [{"id": run_id, "callback_url": "http://127.0.0.1/cb"}])
        run = self.store.get_run(run_id)
        self.assertEqual(run["status"], "interrupted")
        self.assertEqual([item["status"] for item in run["items"]], ["interrupted", "skipped"])
        self.assertIsNone(self.store.active_run_id())

    def test_last_run_started_ignores_statuses(self):
        run_id = self.store.create_run(trigger="api", items=[{"search_url": "a"}])
        self.store.mark_run_started(run_id)
        self.store.finish_run(run_id, "needs_login")
        self.assertIsNone(self.store.last_run_started_at(("needs_login",)))
        self.assertIsNotNone(self.store.last_run_started_at())


if __name__ == "__main__":
    unittest.main()
