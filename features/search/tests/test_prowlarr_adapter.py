import base64
import hashlib
import unittest
from unittest.mock import Mock, PropertyMock, patch

import requests

from telepiplex_search.adapters import prowlarr
from telepiplex_search.context import runtime_context


class ProwlarrAdapterTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(runtime_context.configure, runtime_context.config)
        runtime_context.configure({
            "search": {
                "prowlarr": {
                    "base_url": "http://prowlarr:9696",
                    "api_key": "configured",
                    "timeout": 200,
                    "indexer_timeout": 75,
                },
            },
        })

    @patch.object(
        prowlarr.requests,
        "get",
        side_effect=requests.Timeout("slow indexer"),
    )
    def test_timeout_preserves_structured_reason(self, _get):
        with self.assertRaises(prowlarr.ProwlarrRequestError) as raised:
            prowlarr.search_prowlarr("Constantine", "movie")

        self.assertEqual(raised.exception.kind, "timeout")
        self.assertEqual(raised.exception.http_status, 0)
        self.assertTrue(raised.exception.retryable)
        self.assertIn("已等待 200 秒", str(raised.exception))
        self.assertEqual(
            raised.exception.as_dict()["message"],
            str(raised.exception),
        )

    @patch.object(prowlarr.requests, "get")
    def test_http_error_preserves_status_and_provider_message(self, get):
        response = get.return_value
        response.status_code = 503
        response.raise_for_status.side_effect = requests.HTTPError(
            "upstream unavailable",
            response=response,
        )

        with self.assertRaises(prowlarr.ProwlarrRequestError) as raised:
            prowlarr.search_prowlarr("Constantine", "movie")

        self.assertEqual(raised.exception.kind, "server_error")
        self.assertEqual(raised.exception.http_status, 503)
        self.assertTrue(raised.exception.retryable)
        self.assertIn("upstream unavailable", str(raised.exception))

    @patch.object(prowlarr.requests, "get")
    def test_enabled_indexers_honor_configured_ids(self, get):
        runtime_context.config["search"]["prowlarr"]["indexer_ids"] = "1,3"
        response = get.return_value
        response.json.return_value = [
            {"id": 1, "name": "Fast", "enable": True},
            {"id": 2, "name": "Excluded", "enable": True},
            {"id": 3, "name": "Disabled", "enable": False},
        ]

        indexers = prowlarr.list_prowlarr_indexers()

        self.assertEqual(indexers, [{"id": 1, "name": "Fast"}])

    @patch.object(prowlarr.requests, "get")
    def test_aggregate_query_uses_configured_ids_once_and_does_not_repeat_discovery(self, get):
        runtime_context.config["search"]["prowlarr"]["indexer_ids"] = "7,9,7"
        get.return_value.json.return_value = []
        items = prowlarr.search_prowlarr("Title", "movie")
        self.assertEqual(get.call_args.kwargs["params"]["indexerIds"], ["7", "9"])
        self.assertEqual(prowlarr.get_prowlarr_indexer_summary(items)["down_indexers"], [])
        self.assertEqual(prowlarr.search_prowlarr("Title", "movie", indexer_ids=[]), [])
        get.assert_called_once()

    @patch.object(prowlarr.requests, "get")
    def test_unreadable_indexer_lists_are_not_empty_lists(self, get):
        for fetch, response in [
            (prowlarr.list_prowlarr_indexers, [{}]),
            (prowlarr.blocked_prowlarr_indexer_ids, {"error": "unsupported"}),
            (prowlarr.blocked_prowlarr_indexer_ids, [{"id": 1, "disabledTill": "2099-01-01"}]),
            (prowlarr.blocked_prowlarr_indexer_ids, [{"indexerId": 1, "disabledTill": "broken"}]),
        ]:
            with self.subTest(response=response):
                get.return_value.json.return_value = response
                with self.assertRaises(prowlarr.ProwlarrRequestError):
                    fetch()

    @patch.object(prowlarr.requests, "get")
    def test_single_indexer_search_uses_its_id_and_short_timeout(self, get):
        response = get.return_value
        response.json.return_value = [{
            "title": "Constantine.2005.1080p",
            "indexer": "Fast",
            "infoHash": "a" * 40,
        }]

        results = prowlarr.search_prowlarr_indexer(
            "Constantine 2005",
            "movie",
            17,
        )

        self.assertEqual(len(results), 1)
        _url, kwargs = get.call_args
        self.assertEqual(kwargs["params"]["indexerIds"], "17")
        self.assertEqual(kwargs["timeout"], 75)

    @patch.object(prowlarr.requests, "get")
    def test_series_media_type_uses_configured_tv_category(self, get):
        runtime_context.config["search"]["prowlarr"]["categories"] = {
            "movie": 2001,
            "tv": 5001,
            "series": 5999,
        }
        get.return_value.json.return_value = []

        prowlarr.search_prowlarr("Someday or One Day S01", "series")

        _url, kwargs = get.call_args
        self.assertEqual(kwargs["params"]["categories"], 5001)

    @patch.object(prowlarr.requests, "get")
    def test_torrent_download_follows_http_redirect_before_conversion(self, get):
        redirected = Mock(
            status_code=302,
            headers={"Location": "https://cdn.example/release.torrent"},
            content=b"",
            text="",
        )
        redirected.raise_for_status.return_value = None
        torrent_data = b"d4:infod4:name7:Release6:lengthi1eee"
        downloaded = Mock(
            status_code=200,
            headers={},
            content=torrent_data,
            text="",
        )
        downloaded.raise_for_status.return_value = None
        get.side_effect = [redirected, downloaded]

        result = prowlarr.resolve_prowlarr_download_url({
            "title": "Release",
            "protocol": "torrent",
            "download_url": "https://indexer.example/download/1",
        })

        self.assertEqual(
            result,
            prowlarr.magnet_from_torrent_bytes(torrent_data, "Release"),
        )
        self.assertEqual(
            [call.args[0] for call in get.call_args_list],
            [
                "https://indexer.example/download/1",
                "https://cdn.example/release.torrent",
            ],
        )
        self.assertTrue(all(
            call.kwargs["allow_redirects"] is False
            for call in get.call_args_list
        ))

    @patch.object(prowlarr.requests, "get")
    def test_torrent_uses_original_info_bytes_ignoring_comment_and_nested_names(self, get):
        comment = b"Also see magnet:?xt=urn:btih:" + b"a" * 40 + b"&dn=other release"
        info = (b"d4:name3:old10:name.utf-87:Release5:filesld4:name5:otheree"
                b"6:pieces20:" + bytes(range(20)) + b"e")
        torrent = b"d7:comment%d:" % len(comment) + comment + b"4:info" + info + b"e"
        response = Mock(status_code=200, headers={}, content=torrent)
        type(response).text = PropertyMock(side_effect=AssertionError("decoded binary response"))
        get.return_value = response
        result = prowlarr.resolve_prowlarr_download_url({
            "title": "fallback", "protocol": "torrent",
            "download_url": "https://indexer.example/file",
        })
        digest = hashlib.sha1(info).hexdigest().upper()
        self.assertEqual(result, f"magnet:?xt=urn:btih:{digest}&dn=Release")
        get.assert_called_once()

    def test_invalid_torrent_cannot_create_a_download(self):
        for torrent in (
            b"d4:info3:abce", b"d4:infod4:name3:abce", b"d4:infode4:infodee",
            b"d4:infod4:name3:abceeextra", b"d4:infod6:lengthi-0eee",
            b"d4:infod6:lengthi1xeee", b"d4:infod4:name99:abcee",
        ):
            with self.subTest(torrent=torrent), self.assertRaises(ValueError):
                prowlarr.magnet_from_torrent_bytes(torrent)

    @patch.object(prowlarr.requests, "get")
    def test_truncated_torrent_cannot_fall_back_to_its_own_comment(self, get):
        comment = b"magnet:?xt=urn:btih:" + b"a" * 40 + b" other"
        data = b"d7:comment%d:" % len(comment) + comment + b"4:infod4:name7:Rele"
        get.return_value = Mock(status_code=200, headers={}, content=data, text=data.decode())
        with self.assertRaises(prowlarr.ProwlarrRequestError):
            prowlarr.resolve_prowlarr_download_url({
                "protocol": "torrent", "download_url": "https://indexer.example/file",
            })

    @patch.object(prowlarr.requests, "get")
    def test_redirects_and_detail_fallback_share_one_timeout(self, get):
        magnet = "magnet:?xt=urn:btih:" + "a" * 40
        get.side_effect = [
            Mock(status_code=302, headers={"Location": "/download/second"}),
            requests.ConnectionError("private download URL"),
            Mock(status_code=200, headers={}, text=magnet, content=magnet.encode()),
        ]
        with patch.object(prowlarr, "monotonic", side_effect=[10, 10, 12, 13, 14]):
            result = prowlarr.resolve_prowlarr_download_url({
                "protocol": "torrent", "download_url": "https://indexer.example/download/1",
                "info_url": "https://indexer.example/item/1",
            }, timeout=5)
        self.assertEqual(result, magnet)
        self.assertEqual([c.kwargs["timeout"] for c in get.call_args_list], [5, 3, 1])
        self.assertEqual(get.call_args_list[1].args[0], "https://indexer.example/download/second")

    @patch.object(prowlarr.requests, "get")
    def test_expired_download_does_not_start_detail_request(self, get):
        get.side_effect = requests.Timeout("private download URL")
        with patch.object(prowlarr, "monotonic", side_effect=[10, 10, 16]):
            with self.assertRaises(prowlarr.ProwlarrRequestError) as caught:
                prowlarr.resolve_prowlarr_download_url({
                    "protocol": "torrent", "download_url": "https://indexer.example/download/1",
                    "info_url": "https://indexer.example/item/1",
                }, timeout=5)
        self.assertEqual(caught.exception.kind, "timeout")
        get.assert_called_once()

    @patch.object(prowlarr.requests, "get")
    def test_download_errors_do_not_disclose_private_urls_or_exception_messages(self, get):
        secret = "https://indexer.example/download?passkey=private-value"
        get.side_effect = [
            requests.HTTPError(f"HTTP error {secret}", response=Mock(status_code=403)),
            requests.ConnectionError("another-private-value"),
        ]
        with patch.object(runtime_context, "logger") as logger:
            with self.assertRaises(prowlarr.ProwlarrRequestError) as caught:
                prowlarr.resolve_prowlarr_download_url({
                    "protocol": "torrent", "download_url": secret,
                    "info_url": "https://indexer.example/item/1",
                })
        report = str(caught.exception.as_dict()) + repr(logger.mock_calls)
        self.assertIn("403", report)
        self.assertIn("ConnectionError", report)
        self.assertNotIn("private-value", report)
        self.assertNotIn("indexer.example", report)
        self.assertIsNone(caught.exception.__context__)

    @patch.object(prowlarr.requests, "get")
    def test_ambiguous_download_cannot_fall_through_to_an_unverified_detail_link(self, get):
        first = "magnet:?xt=urn:btih:" + "a" * 40
        for other in (
            "magnet:?xt=urn:btih:" + "b" * 40,
            "magnet:?dn=Other&amp;xt=urn:btih:" + "c" * 40,
            "magnet:?xt=urn%3Abtih%3A" + "d" * 40,
        ):
            with self.subTest(other=other):
                get.reset_mock()
                html = f'<a href="{first}">One</a><a href="{other}">Two</a>'
                get.side_effect = [
                    Mock(status_code=200, headers={}, text=html, content=html.encode()),
                    Mock(status_code=200, headers={}, text=first, content=first.encode()),
                ]
                with self.assertRaises(prowlarr.ProwlarrRequestError) as caught:
                    prowlarr.resolve_prowlarr_download_url({
                        "protocol": "torrent", "download_url": "https://indexer.example/download",
                        "info_url": "https://indexer.example/details",
                    })
                self.assertEqual(caught.exception.kind, "ambiguous_magnet")
                self.assertNotIn("magnet:?", str(caught.exception))
                get.assert_called_once()

    def test_same_torrent_repeated_in_different_encodings_keeps_original_link(self):
        raw = bytes(range(20))
        first = "magnet:?xt=urn:btih:" + raw.hex() + "&dn=One&tr=https%3A%2F%2Ftracker.example"
        mirror = "magnet:?xt=urn:btih:" + base64.b32encode(raw).decode() + "&dn=Other"
        html = f'<a href="{first.replace("&", "&amp;")}">First</a> {mirror}'
        self.assertEqual(prowlarr._extract_magnet_from_text(html), first)
        self.assertEqual(prowlarr._extract_magnet_from_text(html, expected="b" * 40), "")

    @patch.object(prowlarr.requests, "get")
    def test_plain_text_magnet_download_is_accepted(self, get):
        magnet = "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=Release"
        response = Mock(
            status_code=200,
            headers={"Content-Type": "text/plain"},
            content=magnet.encode(),
            text=magnet,
        )
        response.raise_for_status.return_value = None
        get.return_value = response

        result = prowlarr.resolve_prowlarr_download_url({
            "title": "Release",
            "protocol": "torrent",
            "download_url": "https://indexer.example/download/1",
        })

        self.assertEqual(result, magnet)


if __name__ == "__main__":
    unittest.main()
