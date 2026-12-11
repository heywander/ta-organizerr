from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from flask import Flask

from ta_organizerr import db, recovered_channels, wayback
from ta_organizerr.routes import wayback as wayback_routes


CHANNEL = "UCO6gtrXEGKXmqMGjHlrkUnA"
OTHER = "UC" + "x" * 22
V1 = "sjgAz-pMvuA"
V2 = "ntK23WN7yUM"
V3 = "li7qnMnW03w"
V4 = "abcdefghijk"


def channel_html(videos, *, name="Sent My Own Way", channel_id=CHANNEL, form="var", handle=None) -> str:
    meta = {"title": name, "externalId": channel_id}
    if handle:
        meta["vanityChannelUrl"] = f"http://www.youtube.com/{handle}"
        meta["ownerUrls"] = [f"http://www.youtube.com/{handle}"]
    data = {
        "metadata": {"channelMetadataRenderer": meta},
        "contents": {"items": [
            {"gridVideoRenderer": {
                "videoId": video_id,
                "title": {"simpleText": title},
                "publishedTimeText": {"simpleText": age},
                "navigationEndpoint": {"watchEndpoint": {"videoId": video_id}},
            }}
            for video_id, title, age in videos
        ]},
    }
    assignment = "var ytInitialData = " if form == "var" else 'window["ytInitialData"] = '
    return (
        f"<html><head><title>{name} - YouTube</title></head><body><script>"
        f"{assignment}{json.dumps(data)};</script></body></html>"
    )


def watch_html(video_id, title, date_text, *, channel_id=CHANNEL, blocked=True) -> str:
    initial = {"contents": {"results": [
        {"videoPrimaryInfoRenderer": {
            "title": {"runs": [{"text": title}]},
            "dateText": {"simpleText": date_text},
        }},
        {"videoSecondaryInfoRenderer": {"owner": {"videoOwnerRenderer": {
            "navigationEndpoint": {"browseEndpoint": {"browseId": channel_id}},
        }}}},
    ]}}
    player = (
        {"playabilityStatus": {"status": "LOGIN_REQUIRED"}}
        if blocked
        else {
            "videoDetails": {"videoId": video_id, "title": title, "channelId": channel_id},
            "microformat": {"playerMicroformatRenderer": {"publishDate": "2025-06-17T10:00:00-07:00"}},
        }
    )
    return (
        "<html><head><title> - YouTube</title></head><body><script>"
        f"var ytInitialPlayerResponse = {json.dumps(player)};var meta = 1;</script>"
        f"<script>var ytInitialData = {json.dumps(initial)};</script></body></html>"
    )


class ReadingPagesTests(unittest.TestCase):
    def test_a_channel_page_gives_ids_titles_ages_and_the_channel_name(self) -> None:
        for form in ("var", "window"):
            with self.subTest(form=form):
                page = wayback.parse_channel_page(
                    channel_html([(V1, "First  video", "3 days ago"), (V2, "Second", "2 weeks ago")], form=form),
                    CHANNEL,
                )
                self.assertEqual(page["channel_name"], "Sent My Own Way")
                self.assertFalse(page["other_channel"])
                self.assertEqual(
                    page["videos"],
                    [
                        {"video_id": V1, "title": "First video", "age": "3 days ago"},
                        {"video_id": V2, "title": "Second", "age": "2 weeks ago"},
                    ],
                )

    def test_a_page_that_belongs_to_another_channel_is_not_used(self) -> None:
        page = wayback.parse_channel_page(channel_html([(V1, "Title", "1 day ago")]), OTHER)
        self.assertTrue(page["other_channel"])
        self.assertEqual(page["videos"], [])

    def test_an_old_style_page_without_the_data_block_still_gives_titles(self) -> None:
        html = (
            "<html><head><title>Old Name - YouTube</title></head><body>"
            f'<a class="yt-uix-tile-link" title="Tom &amp; Jerry" href="/watch?v={V1}">x</a>'
            f'<a title="Another one" href="/web/2015/https://www.youtube.com/watch?v={V2}">y</a>'
            "</body></html>"
        )
        page = wayback.parse_channel_page(html, CHANNEL)
        self.assertEqual(page["channel_name"], "Old Name")
        self.assertEqual(
            [(item["video_id"], item["title"]) for item in page["videos"]],
            [(V1, "Tom & Jerry"), (V2, "Another one")],
        )

    def test_an_empty_or_broken_page_gives_nothing_and_does_not_raise(self) -> None:
        for html in ("", "<html></html>", "<script>var ytInitialData = {broken;</script>"):
            page = wayback.parse_channel_page(html, CHANNEL)
            self.assertEqual(page["videos"], [])

    def test_an_age_becomes_a_date_with_how_sure_it_is(self) -> None:
        cases = {
            "3 days ago": ("2025-06-17", "day"),
            "5 hours ago": ("2025-06-20", "day"),
            "Streamed 2 weeks ago": ("2025-06-06", "week"),
            "3 months ago": ("2025-03-22", "month"),
            "1 year ago": ("2024-06-20", "year"),
            "soon": (None, None),
            None: (None, None),
        }
        for age, expected in cases.items():
            with self.subTest(age=age):
                self.assertEqual(wayback.estimate_published("20250620185035", age), expected)

    def test_a_video_page_gives_the_title_an_exact_date_and_the_channel(self) -> None:
        # What Wayback usually holds: a "sign in" copy with the details in the page data.
        blocked = wayback.parse_watch_page(watch_html(V1, "A title", "Jun 17, 2025"), V1)
        self.assertEqual(
            blocked, {"title": "A title", "published": "2025-06-17", "channel_id": CHANNEL}
        )
        full = wayback.parse_watch_page(watch_html(V1, "A title", "ignored", blocked=False), V1)
        self.assertEqual(full["published"], "2025-06-17")
        self.assertEqual(full["channel_id"], CHANNEL)
        for text, expected in {
            "Premiered Jan 5, 2021": "2021-01-05",
            "Streamed live on Dec 31, 2019": "2019-12-31",
            "17 Jun 2025": "2025-06-17",
            "yesterday": None,
        }.items():
            with self.subTest(text=text):
                self.assertEqual(
                    wayback.parse_watch_page(watch_html(V1, "T", text), V1)["published"], expected
                )

    def test_copies_are_chosen_one_a_day_videos_tab_first_and_spread_out(self) -> None:
        base = f"https://www.youtube.com/channel/{CHANNEL}"
        captures = [
            {"timestamp": f"2020{month:02d}01120000", "original": base} for month in range(1, 13)
        ]
        captures.append({"timestamp": "20200601130000", "original": base})  # same day twice
        captures.append({"timestamp": "20190101000000", "original": base + "/videos"})
        chosen = wayback.pick_captures(captures, 6)
        self.assertEqual(len(chosen), 6)
        self.assertEqual(chosen[0]["original"], base + "/videos")
        stamps = [item["timestamp"] for item in chosen]
        self.assertEqual(len(set(stamp[:8] for stamp in stamps)), 6)
        self.assertIn("20201201120000", stamps)       # newest kept
        self.assertIn("20200101120000", stamps)       # and the oldest
        self.assertTrue(any(stamp < "20200601" for stamp in stamps))  # and older ones
        self.assertEqual(len(wayback.pick_captures(captures[:3], 12)), 3)


class FakeArchive:
    """Answers the three kinds of request a lookup makes."""

    def __init__(self) -> None:
        self.index_failures = 0
        self.offline_addresses: set[str] = set()
        self.captures: list[tuple[str, str]] = []
        self.pages: dict[str, str] = {}
        self.video_captures: dict[str, str] = {}
        self.requests: list[str] = []

    def fetch(self, url: str) -> tuple[int, bytes]:
        self.requests.append(url)
        if "/cdx/search/cdx" in url:
            address = parse_qs(urlsplit(url).query)["url"][0]
            if address in self.offline_addresses:
                return 503, b"<html>Temporarily Offline</html>"
            if self.index_failures > 0:
                self.index_failures -= 1
                return 503, b"<html>Temporarily Offline</html>"
            rows = [["timestamp", "original", "statuscode", "mimetype"]]
            # A prefix search: everything that starts with the address.
            rows += [
                [stamp, original, "200", "text/html"]
                for stamp, original in self.captures
                if original.split("youtube.com/", 1)[-1].startswith(address.split("youtube.com/", 1)[-1])
            ]
            rows.append(["20200101000000", f"https://www.youtube.com/channel/{CHANNEL}", "404", "text/html"])
            return 200, json.dumps(rows).encode()
        if "archive.org/wayback/available" in url:
            for video_id, stamp in self.video_captures.items():
                if video_id in url:
                    return 200, json.dumps({"archived_snapshots": {"closest": {
                        "status": "200", "available": True, "timestamp": stamp,
                    }}}).encode()
            return 200, json.dumps({"archived_snapshots": {}}).encode()
        for key, html in self.pages.items():
            if key in url:
                return 200, html.encode()
        return 404, b""


class LookupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.archive = FakeArchive()
        self.held = [V1, V2, V3, V4]
        self.patchers = [
            patch.object(db, "DB_PATH", Path(self.temp.name) / "videos.db"),
            patch.object(wayback, "_fetch", side_effect=self.archive.fetch),
            patch.object(wayback, "_held_video_ids", side_effect=lambda _channel: list(self.held)),
            patch.object(wayback, "WAYBACK_REQUEST_PAUSE_SECONDS", 0),
            patch.object(wayback, "WAYBACK_CHANNEL_CAPTURES", 12),
            patch.object(wayback, "WAYBACK_VIDEO_LOOKUP_LIMIT", 200),
        ]
        for patcher in self.patchers:
            patcher.start()
        db.init_db()
        base = f"https://www.youtube.com/channel/{CHANNEL}"
        self.archive.captures = [("20210811052847", base), ("20250620185035", base)]
        self.archive.pages = {
            "20210811052847id_": channel_html([], name="Gang Weed"),
            "20250620185035id_": channel_html(
                [(V1, "Newest", "3 days ago"), (V2, "Older", "2 weeks ago")]
            ),
        }

    def tearDown(self) -> None:
        wayback.reset_runtime_for_tests()
        for patcher in reversed(self.patchers):
            patcher.stop()
        self.temp.cleanup()

    def run_lookup(self) -> dict:
        return wayback.start_lookup(CHANNEL, "tester", background=False)

    def test_a_lookup_collects_video_names_dates_and_channel_names(self) -> None:
        self.archive.video_captures = {V2: "20250620185039", V3: "20240101000000"}
        self.archive.pages[f"20250620185039id_/https://www.youtube.com/watch?v={V2}"] = watch_html(
            V2, "Older, full title", "Jun 4, 2025"
        )
        self.archive.pages[f"20240101000000id_/https://www.youtube.com/watch?v={V3}"] = watch_html(
            V3, "Only on its own page", "Jan 2, 2023"
        )

        result = self.run_lookup()

        self.assertEqual(result["status"], "completed")
        self.assertFalse(result["active"])
        self.assertEqual(
            [(item["name"], item["first_seen"], item["last_seen"]) for item in result["channel_names"]],
            [("Sent My Own Way", "2025", "2025"), ("Gang Weed", "2021", "2021")],
        )
        videos = result["videos"]
        # From the channel page, dated to the day.
        self.assertEqual(
            (videos[V1]["title"], videos[V1]["published"], videos[V1]["published_precision"]),
            ("Newest", "2025-06-17", "day"),
        )
        self.assertIn("/web/20250620185035/", videos[V1]["source_url"])
        # "2 weeks ago" was too rough; its own page gave the exact date and a newer title.
        self.assertEqual(
            (videos[V2]["title"], videos[V2]["published"], videos[V2]["published_precision"]),
            ("Older, full title", "2025-06-04", "exact"),
        )
        # Not on any channel page: found only through its own page.
        self.assertEqual((videos[V3]["title"], videos[V3]["kind"]), ("Only on its own page", "video_page"))
        # Never archived: no suggestion at all.
        self.assertNotIn(V4, videos)
        # A day-precise video was not looked up a second time.
        self.assertFalse(any(V1 in url and "available" in url for url in self.archive.requests))
        self.assertIn("Names found for 3 of your 4 files", result["message"])

    def test_copies_under_the_channels_handle_are_found_and_read_too(self) -> None:
        base = f"https://www.youtube.com/channel/{CHANNEL}"
        handle = "https://www.youtube.com/@SentMyOwnWay"
        self.held = []
        self.archive.captures = [
            ("20250620185035", base),
            ("20240716052031", handle),
            ("20241118205205", handle + "/videos"),
            ("20251205152901", handle),            # the handle now belongs to someone else
            ("20230101000000", handle),            # a copy that does not say whose it is
            ("20240101000000", handle + "2"),      # a different handle that starts the same
        ]
        self.archive.pages = {
            "20250620185035id_": channel_html([(V1, "Newest", "3 days ago")], handle="@SentMyOwnWay"),
            "20240716052031id_": channel_html([(V2, "From 2024", "1 day ago")], handle="@SentMyOwnWay"),
            "20241118205205id_": channel_html([(V3, "From the videos tab", "5 days ago")], handle="@SentMyOwnWay"),
            "20251205152901id_": channel_html([(V4, "Not ours", "1 day ago")], channel_id=OTHER, name="Squatter"),
            "20230101000000id_": f'<html><title>Old - YouTube</title><a title="Unverified" href="/watch?v={V4}">x</a></html>',
            "20240101000000id_": channel_html([(V4, "Other handle", "1 day ago")]),
        }

        result = self.run_lookup()

        self.assertEqual(result["status"], "completed")
        self.assertEqual(set(result["videos"]), {V1, V2, V3})
        self.assertEqual(result["videos"][V2]["published"], "2024-07-15")
        self.assertIn("/web/20241118205205/https://www.youtube.com/@SentMyOwnWay/videos", result["videos"][V3]["source_url"])
        self.assertEqual([item["name"] for item in result["channel_names"]], ["Sent My Own Way"])
        asked = [parse_qs(urlsplit(url).query)["url"][0] for url in self.archive.requests if "cdx" in url]
        self.assertEqual(asked, [f"youtube.com/channel/{CHANNEL}", "youtube.com/@SentMyOwnWay"])
        self.assertFalse(any("20240101000000" in url for url in self.archive.requests))
        self.assertIn("5 archived copies", result["message"])
        self.assertIn("3 video names found", result["message"])

    def test_a_handle_whose_index_is_offline_does_not_lose_what_the_channel_address_gave(self) -> None:
        base = f"https://www.youtube.com/channel/{CHANNEL}"
        self.held = []
        self.archive.captures = [("20250620185035", base)]
        self.archive.pages = {
            "20250620185035id_": channel_html([(V1, "Newest", "3 days ago")], handle="@SentMyOwnWay"),
        }
        self.archive.offline_addresses = {"youtube.com/@SentMyOwnWay"}
        result = self.run_lookup()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(set(result["videos"]), {V1})

    def test_a_rough_age_is_a_hint_not_a_date(self) -> None:
        self.held = [V2]
        result = self.run_lookup()
        video = result["videos"][V2]
        self.assertIsNone(video["published"])
        self.assertEqual(video["published_hint"], "around June 2025")

    def test_a_video_page_that_names_another_channel_is_not_used(self) -> None:
        self.held = [V4]
        self.archive.video_captures = {V4: "20240101000000"}
        self.archive.pages[f"watch?v={V4}"] = watch_html(V4, "Someone else's", "Jan 2, 2023", channel_id=OTHER)
        result = self.run_lookup()
        self.assertNotIn(V4, result["videos"])

    def test_running_it_again_does_not_repeat_finished_video_lookups(self) -> None:
        self.run_lookup()
        first = len([url for url in self.archive.requests if "available" in url])
        self.assertEqual(first, 3)  # V2 (rough date), V3 and V4 (no name)
        self.archive.requests.clear()
        self.run_lookup()
        self.assertEqual([url for url in self.archive.requests if "available" in url], [])

    def test_a_page_that_fails_is_tried_twice_reported_and_read_on_the_next_run(self) -> None:
        self.held = [V1]
        broken = {"count": 0}
        real = self.archive.fetch

        def flaky(url):
            if "20250620185035id_" in url and broken["count"] < 2:
                broken["count"] += 1
                self.archive.requests.append(url)
                return 0, b""
            return real(url)

        with patch.object(wayback, "_fetch", side_effect=flaky):
            first = wayback.start_lookup(CHANNEL, "tester", background=False)
            self.assertEqual(broken["count"], 2)
            self.assertIn("1 copy could not be read", first["message"])
            self.assertNotIn(V1, first["videos"])
            self.archive.requests.clear()
            second = wayback.start_lookup(CHANNEL, "tester", background=False)
        self.assertIn(V1, second["videos"])
        self.assertNotIn("could not be read", second["message"])
        pages = [url for url in self.archive.requests if "id_/" in url and "watch" not in url]
        # Only the copy that failed was fetched again, not the one already read.
        self.assertEqual(len(pages), 1)
        self.assertIn("20250620185035id_", pages[0])

    def test_the_per_run_limit_leaves_the_rest_for_the_next_run(self) -> None:
        with patch.object(wayback, "WAYBACK_VIDEO_LOOKUP_LIMIT", 1):
            result = self.run_lookup()
            self.assertIn("2 more videos", result["message"])
            self.archive.requests.clear()
            self.run_lookup()
        self.assertEqual(len([url for url in self.archive.requests if "available" in url]), 1)

    def test_the_index_is_asked_again_when_wayback_says_it_is_offline(self) -> None:
        self.archive.index_failures = 2
        result = self.run_lookup()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len([url for url in self.archive.requests if "cdx" in url]), 3)

    def test_an_index_that_never_answers_ends_the_lookup_with_a_plain_reason(self) -> None:
        self.archive.index_failures = 99
        result = self.run_lookup()
        self.assertEqual(result["status"], "failed")
        self.assertIn("try again later", result["error"])
        self.assertEqual(result["videos"], {})

    def test_a_lookup_cut_off_by_a_restart_is_marked_and_keeps_what_it_found(self) -> None:
        self.run_lookup()
        with db.get_db() as conn:
            conn.execute("UPDATE wayback_lookups SET status = 'running'")
            conn.commit()
        self.assertEqual(wayback.get_lookup(CHANNEL)["status"], "interrupted")
        self.assertEqual(wayback.recover_interrupted(), 1)
        state = wayback.get_lookup(CHANNEL)
        self.assertEqual(state["status"], "interrupted")
        self.assertIn(V1, state["videos"])

    def test_only_the_internet_archive_is_ever_contacted(self) -> None:
        for patcher in self.patchers[1:2]:
            patcher.stop()  # use the real _fetch for this check
        try:
            with patch.object(wayback.requests, "get") as get:
                with self.assertRaises(wayback.WaybackError):
                    wayback._fetch("https://www.youtube.com/channel/" + CHANNEL)
                get.assert_not_called()
        finally:
            self.patchers[1].start()
        self.run_lookup()
        for url in self.archive.requests:
            self.assertRegex(url, r"^https://(web\.)?archive\.org/")
        with self.assertRaises(wayback.WaybackError):
            wayback.start_lookup("not-a-channel")

    # -- accepting suggestions --------------------------------------------

    def case(self, items: dict[str, dict]) -> None:
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO recovered_channel_cases (case_id, source_channel_id, "
                "target_channel_name, target_component) VALUES ('case1', ?, 'Name', 'Name [Recovered]')",
                (CHANNEL,),
            )
            for index, (video_id, extra) in enumerate(items.items()):
                conn.execute(
                    "INSERT INTO recovered_channel_items (item_id, case_id, video_id, source_path, "
                    "suffix, size_bytes, device, inode, mtime_ns, ctime_ns, manual_title, manual_published) "
                    "VALUES (?, 'case1', ?, ?, '.mp4', 1, 1, ?, 1, 1, ?, ?)",
                    (
                        f"item{index}", video_id, f"/source/{video_id}.mp4", index,
                        extra.get("manual_title"), extra.get("manual_published"),
                    ),
                )
            conn.commit()

    def test_accepting_all_names_only_fills_in_videos_that_have_none(self) -> None:
        self.held = [V1, V2]
        self.run_lookup()
        self.case({
            V1: {},
            V2: {"manual_published": "2020-01-01"},
            V4: {},
        })
        update = MagicMock(return_value={})
        with patch.object(recovered_channels, "update_item_metadata", update):
            result = wayback.apply_suggestions("case1", "tester")
        self.assertEqual(result["applied"], 2)
        self.assertEqual(result["failed"], [])
        calls = {call.args[1]: call.args[2] for call in update.call_args_list}
        self.assertEqual(calls["item0"]["manual_title"], "Newest")
        self.assertEqual(calls["item0"]["manual_published"], "2025-06-17")
        self.assertIn("web.archive.org/web/20250620185035/", calls["item0"]["metadata_source_url"])
        # A rough date is not written, and a date already entered is kept.
        self.assertNotIn("manual_published", calls["item1"])
        self.assertNotIn("item2", calls)

    def test_a_video_that_already_has_a_name_is_left_alone_and_one_failure_does_not_stop_the_rest(self) -> None:
        self.held = [V1, V2]
        self.run_lookup()
        self.case({V1: {"manual_title": "Mine"}, V2: {}})

        def update(case_id, item_id, change, actor=None):
            raise recovered_channels.RecoveredChannelError("link name too long")

        with patch.object(recovered_channels, "update_item_metadata", side_effect=update) as called:
            result = wayback.apply_suggestions("case1", "tester")
        self.assertEqual(called.call_count, 1)
        self.assertEqual(result["applied"], 0)
        self.assertEqual(result["failed"][0]["video_id"], V2)
        with patch.object(recovered_channels, "update_item_metadata") as called:
            only = wayback.apply_suggestions("case1", "tester", ["item0"])
        self.assertEqual(only["applied"], 0)
        called.assert_not_called()
        with self.assertRaises(wayback.WaybackError):
            wayback.apply_suggestions("missing", "tester")


class RouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.app = Flask(__name__)
        self.app.secret_key = "test"
        self.app.register_blueprint(wayback_routes.bp)
        self.client = self.app.test_client()

    def login(self) -> None:
        with self.client.session_transaction() as session:
            session["logged_in"] = True
            session["username"] = "route-tester"

    def test_every_route_needs_a_session(self) -> None:
        for method, path in (
            ("get", f"/api/recovery/wayback/channels/{CHANNEL}"),
            ("post", f"/api/recovery/wayback/channels/{CHANNEL}/lookup"),
            ("post", f"/api/recovery/wayback/channels/{CHANNEL}/cancel"),
            ("post", "/api/recovery/wayback/cases/case1/apply"),
        ):
            with self.subTest(path=path):
                self.assertEqual(getattr(self.client, method)(path).status_code, 401)

    def test_routes_validate_and_forward(self) -> None:
        self.login()
        with (
            patch.object(wayback_routes.wayback, "start_lookup", return_value={"status": "queued"}) as start,
            patch.object(wayback_routes.wayback, "apply_suggestions", return_value={"applied": 1}) as apply,
        ):
            started = self.client.post(f"/api/recovery/wayback/channels/{CHANNEL}/lookup")
            applied = self.client.post(
                "/api/recovery/wayback/cases/case1/apply", json={"item_ids": ["item0"]}
            )
            bad_body = self.client.post(
                "/api/recovery/wayback/cases/case1/apply", json={"item_ids": "all"}
            )
            bad_case = self.client.post("/api/recovery/wayback/cases/..%2Fx/apply", json={})
        self.assertEqual(started.status_code, 202)
        start.assert_called_once_with(CHANNEL, "route-tester")
        self.assertEqual(applied.status_code, 200)
        apply.assert_called_once_with("case1", "route-tester", ["item0"])
        self.assertEqual(bad_body.status_code, 400)
        self.assertIn(bad_case.status_code, (400, 404))
        with patch.object(wayback_routes.wayback, "get_lookup", side_effect=wayback.WaybackError("no", 400)):
            self.assertEqual(self.client.get("/api/recovery/wayback/channels/nope").status_code, 400)


if __name__ == "__main__":
    unittest.main()
