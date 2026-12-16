import unittest
from datetime import datetime, timedelta, timezone

from kerjaradar.scoring import SCORE_VERSION, Job, Preferences, score_job


class ScoringTests(unittest.TestCase):
    def test_preferred_remote_backend_score(self):
        now = datetime.now(timezone.utc)
        job = Job(
            title="Senior Backend Engineer",
            company="Example",
            location="Jakarta",
            work_mode="Remote",
            description="Python API",
            first_seen_at=(now - timedelta(days=10)).isoformat(),
        )
        result = score_job(
            job,
            Preferences(
                preferred_roles=("backend",),
                required_skills=("python", "sql"),
                seniority="senior",
                preferred_locations=("jakarta",),
                preferred_work_modes=("remote",),
            ),
            now=now,
        )
        self.assertEqual(result.score, 79)
        self.assertEqual(result.version, SCORE_VERSION)
        self.assertIn("+ Preferred role matches", result.reasons)
        self.assertIn("+ Skills match 1/2", result.reasons)

    def test_hard_exclusion_wins(self):
        result = score_job(
            Job("Backend Engineer", "Example", description="Onsite only"),
            Preferences(preferred_roles=("backend",), hard_exclusions=("onsite",)),
        )
        self.assertEqual(result.score, 0)
        self.assertTrue(result.reasons[0].startswith("- Excluded"))

    def test_empty_preferences_are_neutral(self):
        now = datetime.now(timezone.utc)
        result = score_job(Job("Anything", "Co", first_seen_at=now.isoformat()), Preferences(), now=now)
        # role, skills, seniority, location/mode and salary neutral (0.5); recency 1.0
        self.assertEqual(result.score, 55)
        self.assertIn("? Roles not configured", result.reasons)

    def test_api_work_mode_matches_indonesian_label(self):
        now = datetime.now(timezone.utc)
        prefs = Preferences(preferred_work_modes=("hybrid",), preferred_locations=("jakarta",))
        job = Job("Engineer", "Co", location="Jakarta", work_mode="Hibrida", first_seen_at=now.isoformat())
        self.assertIn("+ Location/work mode matches", score_job(job, prefs, now=now).reasons)

    def test_preferences_from_mapping(self):
        prefs = Preferences.from_mapping(
            {"preferred_roles": ["backend"], "salary_floor": 10, "hard_exclusions": ["intern", ""]}
        )
        self.assertEqual(prefs.preferred_roles, ("backend",))
        self.assertEqual(prefs.salary_floor, 10.0)
        self.assertEqual(prefs.hard_exclusions, ("intern",))
        self.assertEqual(Preferences.from_mapping(None), Preferences())


if __name__ == "__main__":
    unittest.main()
