import unittest
from pathlib import Path

from kerjaradar.config import Config, ConfigError


class ConfigTests(unittest.TestCase):
    def test_api_key_is_required(self):
        with self.assertRaises(ConfigError):
            Config.from_env({})

    def test_defaults_and_caps(self):
        config = Config.from_env(
            {"API_KEY": "k", "MAX_RESULTS": "50", "BIND_IP": "192.168.1.50", "CALLBACK_ALLOWED_HOSTS": "N8N.lan, 192.168.1.20,"}
        )
        self.assertEqual(config.max_results, 10)
        self.assertEqual(config.data_dir, Path("/data"))
        self.assertEqual(config.db_path, Path("/data/kerjaradar.sqlite3"))
        self.assertEqual(config.profile_dir, Path("/data/browser-profile"))
        self.assertEqual(config.public_novnc_url, "http://192.168.1.50:6080/vnc.html")
        self.assertEqual(config.callback_allowed_hosts, frozenset({"n8n.lan", "192.168.1.20"}))
        self.assertEqual(config.min_run_interval_minutes, 30)
        self.assertEqual(config.app_version, "dev")

    def test_invalid_numbers_are_rejected(self):
        with self.assertRaises(ConfigError):
            Config.from_env({"API_KEY": "k", "SEARCH_TIMEOUT_SECONDS": "abc"})
        with self.assertRaises(ConfigError):
            Config.from_env({"API_KEY": "k", "MAX_SEARCHES_PER_RUN": "0"})


if __name__ == "__main__":
    unittest.main()
