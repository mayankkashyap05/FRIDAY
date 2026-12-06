"""Tests for api_keys.py — multi-key loading + env var support.

Uses temp config files so the user's real config/api_keys.json is untouched.
Run: python -m unittest tests.test_api_keys -v
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import api_keys


class ApiKeysTest(unittest.TestCase):

    def setUp(self):
        self._old_path = api_keys.CONFIG_PATH
        self._old_state_path = api_keys.STATE_PATH
        self._old_env = {
            name: os.environ.get(name)
            for name in ("FRIDAY_GEMINI_API_KEY", "FRIDAY_GEMINI_API_KEYS")
        }
        # Tests only use synthetic credentials; never inherit a developer's
        # environment keys or read/write their persisted health state.
        for name in self._old_env:
            os.environ.pop(name, None)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        api_keys.CONFIG_PATH = Path(self._tmp.name) / "api_keys.json"
        api_keys.STATE_PATH = Path(self._tmp.name) / "api_key_state.json"

    def tearDown(self):
        api_keys.CONFIG_PATH = self._old_path
        api_keys.STATE_PATH = self._old_state_path
        for name, value in self._old_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def _write_config(self, data):
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        with open(path, "w", encoding="utf-8") as f:
            import json
            json.dump(data, f)
        api_keys.CONFIG_PATH = Path(os.path.abspath(path))
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))

    def test_loads_single_key(self):
        self._write_config({"gemini_api_key": "AIzaA"})
        self.assertEqual(api_keys.get_all_keys(), ["AIzaA"])

    def test_loads_multi_key_dedup(self):
        self._write_config({
            "gemini_api_key": "AIzaA",
            "gemini_api_keys": ["AIzaB", "AIzaA"],
        })
        self.assertEqual(api_keys.get_all_keys(), ["AIzaA", "AIzaB"])

    def test_env_key_included(self):
        self._write_config({"gemini_api_key": "AIzaA"})
        os.environ["FRIDAY_GEMINI_API_KEY"] = "AIzaEnv"
        self.assertIn("AIzaEnv", api_keys.get_all_keys())

    def test_env_list_included(self):
        self._write_config({"gemini_api_key": "AIzaA"})
        os.environ["FRIDAY_GEMINI_API_KEYS"] = "AIzaEnv1,AIzaEnv2"
        keys = api_keys.get_all_keys()
        self.assertIn("AIzaEnv1", keys)
        self.assertIn("AIzaEnv2", keys)

    def test_no_keys_raises(self):
        self._write_config({})
        with self.assertRaises(KeyError):
            api_keys.next_key()


if __name__ == "__main__":
    unittest.main()