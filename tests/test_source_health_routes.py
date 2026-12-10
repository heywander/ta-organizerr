from __future__ import annotations

import json
import unittest
from datetime import timedelta
from unittest.mock import patch

from flask import Flask

from ta_organizerr import source_health
from ta_organizerr.routes.source_health import bp

from tests import test_source_health as base


class SourceHealthRouteTests(base.SourceHealthTestCase):
    def setUp(self) -> None:
        super().setUp()
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(bp)
        self.client = app.test_client()

    def login(self) -> None:
        with self.client.session_transaction() as session:
            session["logged_in"] = True
            session["username"] = "route-tester"

    def test_every_route_requires_a_session(self) -> None:
        requests_to_try = [
            ("get", "/api/source-health/overview"),
            ("get", "/api/source-health/videos"),
            ("get", "/api/source-health/settings"),
            ("put", "/api/source-health/settings"),
            ("post", "/api/source-health/sweep"),
            ("post", "/api/source-health/webhook/test"),
            ("post", f"/api/source-health/videos/{base.VIDEO}/recheck"),
            ("post", f"/api/source-health/videos/{base.VIDEO}/dismiss"),
            ("post", f"/api/source-health/videos/{base.VIDEO}/redownload"),
            ("post", "/api/source-health/redownloads/abc/cancel"),
            ("post", "/api/source-health/redownloads/abc/accept"),
            ("post", "/api/source-health/redownloads/abc/delete-backup"),
            ("get", "/api/source-health/channels"),
            ("post", f"/api/source-health/channels/{base.CHANNEL}/check"),
            ("post", f"/api/source-health/channels/{base.CHANNEL}/cancel-check"),
        ]
        for method, url in requests_to_try:
            response = getattr(self.client, method)(url)
            self.assertEqual(response.status_code, 401, url)
        self.mocks["request"].assert_not_called()

    def test_list_overview_and_manual_redownload(self) -> None:
        self.make_bad()
        self.login()
        overview = self.client.get("/api/source-health/overview").get_json()
        self.assertEqual((overview["attention"], overview["bad"]), (1, 1))

        listing = self.client.get("/api/source-health/videos?filter=bad").get_json()
        self.assertEqual(listing["total"], 1)
        video = listing["videos"][0]
        self.assertEqual((video["video_id"], video["state"], video["can_redownload"]),
                         (base.VIDEO, "bad", True))
        self.assertEqual(self.client.get("/api/source-health/videos?filter=nope").status_code, 400)

        started = self.client.post(f"/api/source-health/videos/{base.VIDEO}/redownload")
        self.assertEqual(started.status_code, 202)
        attempt = started.get_json()["redownload"]
        self.assertEqual((attempt["status"], attempt["trigger"], attempt["actor"]),
                         ("queued", "manual", "route-tester"))
        again = self.client.post(f"/api/source-health/videos/{base.VIDEO}/redownload")
        self.assertEqual(again.status_code, 409)

        listed = self.client.get("/api/source-health/videos").get_json()["videos"][0]
        self.assertEqual(listed["redownload"]["status"], "queued")
        self.assertFalse(listed["can_redownload"])

        cancelled = self.client.post(f"/api/source-health/redownloads/{attempt['id']}/cancel")
        self.assertEqual(cancelled.get_json()["redownload"]["status"], "cancelled")
        self.assertEqual(
            self.client.post(f"/api/source-health/redownloads/{attempt['id']}/accept").status_code,
            409,
        )
        self.assertEqual(
            self.client.post("/api/source-health/redownloads/unknown/delete-backup").status_code,
            404,
        )
        self.assertEqual(
            self.client.post("/api/source-health/redownloads/not-an-id!/cancel").status_code, 400
        )

    def test_redownload_is_refused_when_tubearchivist_cannot_do_it(self) -> None:
        self.make_bad()
        self.login()
        self.mocks["support"].return_value = (False, "TubeArchivist v0.5.5 is older than 0.5.10", "v0.5.5")
        response = self.client.post(f"/api/source-health/videos/{base.VIDEO}/redownload")
        self.assertEqual(response.status_code, 409)
        self.assertIn("older", response.get_json()["error"])
        self.assertEqual(self.client.post("/api/source-health/videos/short/redownload").status_code, 400)
        listed = self.client.get("/api/source-health/videos").get_json()["videos"][0]
        self.assertFalse(listed["can_redownload"])

    def test_dismiss_and_recheck(self) -> None:
        self.make_bad()
        self.login()
        dismissed = self.client.post(f"/api/source-health/videos/{base.VIDEO}/dismiss")
        self.assertTrue(dismissed.get_json()["video"]["dismissed"])
        self.assertEqual(self.client.get("/api/source-health/overview").get_json()["attention"], 0)
        restored = self.client.post(
            f"/api/source-health/videos/{base.VIDEO}/dismiss", json={"dismissed": False}
        )
        self.assertFalse(restored.get_json()["video"]["dismissed"])
        self.assertEqual(
            self.client.post(
                f"/api/source-health/videos/{base.VIDEO}/dismiss", json={"dismissed": "no"}
            ).status_code,
            400,
        )

        del self.probe_errors[base.VIDEO]
        rechecked = self.client.post(f"/api/source-health/videos/{base.VIDEO}/recheck")
        video = rechecked.get_json()["video"]
        self.assertEqual((video["quick_status"], video["deep_pending"]), ("ok", True))
        self.assertEqual(
            self.client.post("/api/source-health/videos/AAAAAAAAAAA/recheck").status_code, 404
        )

    def test_settings_never_expose_the_webhook_address(self) -> None:
        self.login()
        secret = "https://hook.example/super-secret-token"
        with patch.object(source_health, "SOURCE_HEALTH_WEBHOOK_URL", secret):
            settings = self.client.get("/api/source-health/settings")
            self.assertTrue(settings.get_json()["webhook_configured"])
            self.assertNotIn("super-secret-token", settings.get_data(as_text=True))

            turned_on = self.client.put("/api/source-health/settings", json={"auto_redownload": True})
            self.assertTrue(turned_on.get_json()["auto_redownload"])
            self.assertNotIn("super-secret-token", turned_on.get_data(as_text=True))
            self.assertEqual(
                self.client.put("/api/source-health/settings", json={"auto_redownload": "yes"}).status_code,
                400,
            )

            failing = patch.object(
                source_health.requests, "post",
                side_effect=source_health.requests.ConnectionError(secret),
            )
            with failing:
                tested = self.client.post("/api/source-health/webhook/test")
            self.assertEqual(tested.status_code, 502)
            self.assertNotIn("super-secret-token", tested.get_data(as_text=True))

        self.mocks["support"].return_value = (False, "too old", "v0.5.5")
        refused = self.client.put("/api/source-health/settings", json={"auto_redownload": True})
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(self.client.post("/api/source-health/webhook/test").status_code, 502)

    def test_a_channel_can_be_checked_listed_and_stopped(self) -> None:
        self.media()
        self.media(base.THIRD, channel=base.OTHER_CHANNEL)
        source_health.run_quick_sweep(base.T0)
        self.login()
        channels = self.client.get("/api/source-health/channels").get_json()["channels"]
        self.assertEqual(len(channels), 2)

        started = self.client.post(f"/api/source-health/channels/{base.CHANNEL}/check")
        self.assertEqual(started.status_code, 202)
        source_health._sweep_thread.join(timeout=10)
        self.assertEqual(started.get_json()["queued"], 1)
        listing = self.client.get(
            f"/api/source-health/videos?filter=all&channel={base.CHANNEL}"
        ).get_json()
        self.assertEqual((listing["total"], listing["channel"]), (1, base.CHANNEL))
        self.assertTrue(listing["videos"][0]["channel_check"])

        stopped = self.client.post(f"/api/source-health/channels/{base.CHANNEL}/cancel-check")
        self.assertEqual(stopped.get_json()["withdrawn"], 1)

        unknown = "UC" + "q" * 22
        self.assertEqual(
            self.client.post(f"/api/source-health/channels/{unknown}/check").status_code, 404
        )
        for bad in ("not.a.channel", "x" * 65):
            self.assertEqual(
                self.client.post(f"/api/source-health/channels/{bad}/check").status_code, 400
            )
            self.assertEqual(
                self.client.get(f"/api/source-health/videos?channel={bad}").status_code, 400
            )

    def test_a_sweep_can_be_started_once(self) -> None:
        self.media()
        self.login()
        with patch.object(source_health, "request_sweep", side_effect=[True, False]) as sweep:
            self.assertEqual(self.client.post("/api/source-health/sweep").status_code, 202)
            self.assertEqual(self.client.post("/api/source-health/sweep").status_code, 409)
        self.assertEqual(sweep.call_count, 2)
        self.assertTrue(source_health.request_sweep())
        source_health._sweep_thread.join(timeout=10)
        self.assertEqual(self.row()["state"], "ok")
        self.assertFalse(source_health.overview()["sweep"]["running"])

    def test_a_tick_runs_every_stage_even_if_one_fails(self) -> None:
        self.make_bad()
        with patch.object(source_health, "_advance_deep", side_effect=RuntimeError("boom")), \
                patch.object(source_health, "_flush_notifications") as flush, \
                patch.object(source_health, "_maybe_start_sweep") as sweep:
            source_health.tick(True, base.T0 + timedelta(hours=2))
            flush.assert_called_once()
            sweep.assert_called_once()
            source_health.tick(False, base.T0 + timedelta(hours=2))
            self.assertEqual(sweep.call_count, 1)
            self.assertEqual(flush.call_count, 2)


if __name__ == "__main__":
    unittest.main()
