"""The Host edits provider inputs. Search still consumes and validates them."""
import unittest
from unittest.mock import patch

from telepiplex_search.adapters import prowlarr
from telepiplex_search.service import SearchFeature


class ProviderConfigTest(unittest.TestCase):
    def test_saved_zero_cache_ttl_reaches_the_provider(self):
        reloaded = SearchFeature(config={"metadata": {"douban": {"cache_ttl": 0}}}, host=None)
        with patch("telepiplex_search.service.lookup_douban_evidence", return_value={}) as lookup:
            reloaded._douban_provider({"source_queries": {"douban": ["Test Movie"]}})
        self.assertEqual(lookup.call_args.kwargs["cache_ttl"], 0)

    def test_saved_status_timeout_reaches_the_http_request(self):
        for value in (1, 300):
            with self.subTest(value=value):
                configured = {"search": {"prowlarr": {"base_url": "http://prowlarr:9696",
                                                       "api_key": "test-key", "status_timeout": value}}}
                with patch.object(prowlarr.runtime_context, "config", configured), patch.object(prowlarr.requests, "get") as get:
                    get.return_value.json.return_value = []
                    prowlarr.list_prowlarr_indexers()
                self.assertEqual(get.call_args.kwargs["timeout"], float(value))
