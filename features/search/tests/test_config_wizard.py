"""Older clients may still dispatch a configuration command or an old card."""
import unittest

from telepiplex_search.service import SearchFeature


class SearchConfigCompatibilityTest(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_config_entry_and_stale_buttons_never_open_sessions_or_write(self):
        feature = SearchFeature(config={"search": {"api_key": "private-key"}}, host=None)
        owner = {"chat_id": 10, "user_id": 1}
        result = await feature.command({**owner, "command": "search_config"})
        self.assertIn("/config", result["actions"][0]["text"])
        self.assertEqual(result["session"], {"state": "close"})
        for action in ("prowlarr", "tvdb", "tmdb", "apis", "api_save", "confirm", "cancel"):
            response = await feature.callback({**owner, "payload": "config:" + action})
            self.assertEqual(response["session"], {"state": "close"})
            self.assertFalse({"config_patch", "config_navigation", "operation"} & response.keys())
            self.assertNotIn("private-key", repr(response))
        self.assertFalse(feature.operations)
