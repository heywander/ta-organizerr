from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

import requests

from ta_organizerr import ta_api
from ta_organizerr.ta_api import MetadataFetchError, fetch_all_metadata


class MetadataFetchTests(unittest.TestCase):
    def test_request_failure_raises(self) -> None:
        with patch("ta_organizerr.ta_api.requests.get", side_effect=requests.Timeout("boom")):
            with self.assertRaises(MetadataFetchError):
                fetch_all_metadata()

    def test_missing_data_key_raises(self) -> None:
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"unexpected": []}

        with patch("ta_organizerr.ta_api.requests.get", return_value=response):
            with self.assertRaises(MetadataFetchError):
                fetch_all_metadata()

    def test_non_list_data_raises(self) -> None:
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"data": {"not": "a list"}}

        with patch("ta_organizerr.ta_api.requests.get", return_value=response):
            with self.assertRaises(MetadataFetchError):
                fetch_all_metadata()

    def test_empty_page_before_reported_last_page_raises(self) -> None:
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "data": [],
            "paginate": {"current_page": 1, "last_page": 5},
        }

        with patch("ta_organizerr.ta_api.requests.get", return_value=response):
            with self.assertRaisesRegex(MetadataFetchError, "empty page"):
                fetch_all_metadata()

    def test_repeated_page_raises_instead_of_looping_forever(self) -> None:
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "data": [{"youtube_id": "AAAAAAAAAAA", "title": "Example"}],
        }

        with patch("ta_organizerr.ta_api.requests.get", return_value=response) as get:
            with self.assertRaises(MetadataFetchError):
                fetch_all_metadata()
        self.assertEqual(get.call_count, 2)

    def test_metadata_types_are_normalized(self) -> None:
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "data": [{
                "youtube_id": "AAAAAAAAAAA",
                "title": None,
                "channel": "malformed",
                "published": 20260715,
            }],
            "paginate": {"current_page": "1", "last_page": "1"},
        }

        with patch("ta_organizerr.ta_api.requests.get", return_value=response):
            result = fetch_all_metadata()

        self.assertEqual(result["AAAAAAAAAAA"]["title"], "unknown_title")
        self.assertEqual(result["AAAAAAAAAAA"]["channel_name"], "Unknown Channel")
        self.assertEqual(result["AAAAAAAAAAA"]["published"], "20260715")
        self.assertIsNone(result["AAAAAAAAAAA"]["channel_id"])

    def test_channel_id_is_preserved_when_canonical(self) -> None:
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "data": [{
                "youtube_id": "AAAAAAAAAAA",
                "title": "Example",
                "channel": {
                    "channel_name": "Example channel",
                    "channel_id": "UCtbyZ5js_2m1LLi4nrrnFfw",
                },
            }],
            "paginate": {"current_page": 1, "last_page": 1},
        }
        with patch("ta_organizerr.ta_api.requests.get", return_value=response):
            result = fetch_all_metadata()
        self.assertEqual(
            result["AAAAAAAAAAA"]["channel_id"],
            "UCtbyZ5js_2m1LLi4nrrnFfw",
        )



def _response(status: int = 200, payload=None):
    response = Mock()
    response.status_code = status
    if payload is None:
        response.json.side_effect = ValueError("no body")
    else:
        response.json.return_value = payload
    return response


class RedownloadClientTests(unittest.TestCase):
    def setUp(self) -> None:
        ta_api.reset_support_cache_for_tests()
        self.headers = patch.object(ta_api, "HEADERS", {"Authorization": "Token secret"})
        self.url = patch.object(ta_api, "API_URL", "http://ta.test/api")
        self.headers.start()
        self.url.start()

    def tearDown(self) -> None:
        self.url.stop()
        self.headers.stop()
        ta_api.reset_support_cache_for_tests()

    def test_versions_are_parsed(self) -> None:
        self.assertEqual(ta_api.parse_version("v0.6.0"), (0, 6, 0))
        self.assertEqual(ta_api.parse_version("0.5.10"), (0, 5, 10))
        self.assertIsNone(ta_api.parse_version("unstable"))
        self.assertIsNone(ta_api.parse_version(None))

    def test_support_follows_the_reported_version(self) -> None:
        cases = [
            ("v0.6.0", True, None),
            ("v0.5.10", True, None),
            ("v0.5.9", False, "older than 0.5.10"),
            ("nightly", False, "did not report a version"),
        ]
        for version, expected, reason in cases:
            ta_api.reset_support_cache_for_tests()
            with patch("ta_organizerr.ta_api.requests.get",
                       return_value=_response(200, {"response": "pong", "version": version})):
                supported, why, raw = ta_api.redownload_support()
            self.assertEqual(supported, expected, version)
            self.assertEqual(raw, version)
            if reason:
                self.assertIn(reason, why)

    def test_support_is_cached_and_an_outage_only_briefly(self) -> None:
        with patch("ta_organizerr.ta_api.requests.get",
                   return_value=_response(200, {"version": "v0.6.0"})) as get:
            ta_api.redownload_support()
            ta_api.redownload_support()
            self.assertEqual(get.call_count, 1)
            ta_api.redownload_support(refresh=True)
            self.assertEqual(get.call_count, 2)
        ta_api.reset_support_cache_for_tests()
        with patch("ta_organizerr.ta_api.requests.get",
                   side_effect=requests.ConnectionError("http://ta.test/api secret")) as get, \
                patch("ta_organizerr.ta_api.time.monotonic", side_effect=[1000.0, 1010.0, 1100.0]):
            supported, reason, _raw = ta_api.redownload_support()
            ta_api.redownload_support()
            self.assertEqual(get.call_count, 1)
            ta_api.redownload_support()
            self.assertEqual(get.call_count, 2)
        self.assertFalse(supported)
        self.assertNotIn("secret", reason)

    def test_no_token_means_no_request_at_all(self) -> None:
        with patch.object(ta_api, "HEADERS", {}), \
                patch("ta_organizerr.ta_api.requests.get") as get:
            supported, reason, _raw = ta_api.redownload_support()
        self.assertFalse(supported)
        self.assertIn("API_TOKEN", reason)
        get.assert_not_called()

    def test_redownload_request_uses_force_and_only_this_video(self) -> None:
        with patch("ta_organizerr.ta_api.requests.post",
                   return_value=_response(200, {"message": "started", "task_id": "t-1"})) as post:
            self.assertEqual(ta_api.request_redownload("abcdefghijk"), "t-1")
        args, kwargs = post.call_args
        self.assertEqual(args[0], "http://ta.test/api/download/")
        self.assertEqual(kwargs["params"], {"force": "true", "autostart": "true"})
        self.assertEqual(
            kwargs["json"], {"data": [{"youtube_id": "abcdefghijk", "status": "pending"}]}
        )
        self.assertEqual(kwargs["headers"], {"Authorization": "Token secret"})

    def test_a_malformed_id_never_reaches_the_network(self) -> None:
        with patch("ta_organizerr.ta_api.requests.post") as post, \
                patch("ta_organizerr.ta_api.requests.get") as get, \
                patch("ta_organizerr.ta_api.requests.delete") as delete:
            for call in (ta_api.request_redownload, ta_api.get_video,
                         ta_api.get_download_item, ta_api.delete_download_item):
                with self.assertRaises(ta_api.TaApiError):
                    call("../../video")
        post.assert_not_called()
        get.assert_not_called()
        delete.assert_not_called()

    def test_starting_the_manual_import_uses_the_call_of_the_running_version(self) -> None:
        started = _response(200, {"task_id": "abc", "status": True, "task_name": "manual_import"})
        with (
            patch.object(ta_api, "get_version", return_value=((0, 5, 12), "v0.5.12")),
            patch("ta_organizerr.ta_api.requests.post", return_value=started) as post,
        ):
            self.assertEqual(ta_api.start_manual_import(), "abc")
        self.assertTrue(post.call_args.args[0].endswith("/appsettings/manual-import/"))
        self.assertEqual(
            post.call_args.kwargs["json"], {"ignore_error": False, "prefer_local": False}
        )

        with (
            patch.object(ta_api, "get_version", return_value=((0, 5, 8), "v0.5.8")),
            patch("ta_organizerr.ta_api.requests.post", return_value=started) as post,
        ):
            self.assertEqual(ta_api.start_manual_import(), "abc")
        self.assertTrue(post.call_args.args[0].endswith("/task/by-name/manual_import/"))
        self.assertNotIn("json", post.call_args.kwargs)

        with (
            patch.object(ta_api, "get_version", return_value=((0, 5, 12), "v0.5.12")),
            patch("ta_organizerr.ta_api.requests.post", return_value=_response(404)),
        ):
            with self.assertRaisesRegex(ta_api.TaApiError, "Settings → Actions"):
                ta_api.start_manual_import()

    def test_knows_whether_a_manual_import_is_running(self) -> None:
        for results, expected in (
            ([], False),
            ([{"status": "SUCCESS"}], False),
            ([{"status": "SUCCESS"}, {"status": "STARTED"}], True),
            ([{"status": "PENDING"}], True),
        ):
            with patch("ta_organizerr.ta_api.requests.get", return_value=_response(200, results)):
                self.assertEqual(ta_api.manual_import_running(), expected)

    def test_missing_records_are_none_and_errors_are_raised(self) -> None:
        with patch("ta_organizerr.ta_api.requests.get", return_value=_response(404)):
            self.assertIsNone(ta_api.get_video("abcdefghijk"))
            self.assertIsNone(ta_api.get_download_item("abcdefghijk"))
        with patch("ta_organizerr.ta_api.requests.get",
                   return_value=_response(200, {"data": {"youtube_id": "abcdefghijk"}})):
            self.assertEqual(ta_api.get_video("abcdefghijk"), {"youtube_id": "abcdefghijk"})
        with patch("ta_organizerr.ta_api.requests.get", return_value=_response(403)):
            with self.assertRaisesRegex(ta_api.TaApiError, "admin token"):
                ta_api.get_download_item("abcdefghijk")
        with patch("ta_organizerr.ta_api.requests.post", return_value=_response(500)):
            with self.assertRaisesRegex(ta_api.TaApiError, "HTTP 500"):
                ta_api.request_redownload("abcdefghijk")
        with patch("ta_organizerr.ta_api.requests.delete", return_value=_response(204)) as delete:
            self.assertTrue(ta_api.delete_download_item("abcdefghijk"))
        self.assertEqual(delete.call_args.args[0], "http://ta.test/api/download/abcdefghijk/")


if __name__ == "__main__":
    unittest.main()
