import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import settings


class ScopeTests(unittest.TestCase):
    def setUp(self):
        settings._CACHE.clear()
        self.home = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(
            os.environ, {"CODEX_HOME": self.home.name}, clear=False
        )
        self.env.start()
        os.environ.pop("TURN_TIMING_SCOPE", None)

    def tearDown(self):
        self.env.stop()
        self.home.cleanup()

    def write(self, name, text):
        with open(os.path.join(self.home.name, name), "w", encoding="utf-8") as handle:
            handle.write(text)

    def test_defaults_to_turn(self):
        self.assertEqual(settings.scope(), "turn")

    def test_section_sets_session(self):
        self.write("config.toml", "[turn_timing]\nscope = \"session\"\n")
        self.assertEqual(settings.scope(), "session")

    def test_profile_overrides_base(self):
        self.write("config.toml", "[turn_timing]\nscope = \"session\"\n")
        self.write("magpie.config.toml", "[turn_timing]\nscope = \"turn\"\n")
        self.assertEqual(settings.scope("magpie"), "turn")

    def test_plugin_table_is_supported(self):
        self.write(
            "config.toml",
            '[plugins."turn-timing@codex-turn-timing"]\n'
            'statusline_scope = "session"\n',
        )
        self.assertEqual(settings.scope(), "session")

    def test_env_override_wins(self):
        self.write("config.toml", "[turn_timing]\nscope = \"turn\"\n")
        os.environ["TURN_TIMING_SCOPE"] = "session"
        self.assertEqual(settings.scope(), "session")

    def test_invalid_value_falls_back(self):
        self.write("config.toml", "[turn_timing]\nscope = \"nonsense\"\n")
        self.assertEqual(settings.scope(), "turn")


if __name__ == "__main__":
    unittest.main()
