from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from flask import Flask


class StaticPageGuardTests(unittest.TestCase):
    def test_html_build_artifacts_are_not_public_catch_all_assets(self) -> None:
        from ta_organizerr.routes.pages import bp

        with tempfile.TemporaryDirectory() as tmp:
            static_root = Path(tmp)
            (static_root / "maintenance").mkdir()
            (static_root / "maintenance" / "index.html").write_text(
                "private shell",
                encoding="utf-8",
            )
            app = Flask(__name__, static_folder=None)
            app.config["STATIC_BUILD_FOLDER"] = str(static_root)
            app.register_blueprint(bp)

            response = app.test_client().get("/maintenance/index.html")
            self.assertEqual(response.status_code, 404)

    def test_health_page_requires_a_session(self) -> None:
        from ta_organizerr.routes.pages import bp

        with tempfile.TemporaryDirectory() as tmp:
            static_root = Path(tmp)
            (static_root / "health").mkdir()
            (static_root / "health" / "index.html").write_text("health shell", encoding="utf-8")
            app = Flask(__name__, static_folder=None)
            app.secret_key = "test"
            app.config["STATIC_BUILD_FOLDER"] = str(static_root)
            app.register_blueprint(bp)
            client = app.test_client()

            anonymous = client.get("/health")
            self.assertNotEqual(anonymous.status_code, 200)
            self.assertNotIn(b"health shell", anonymous.data)
            self.assertEqual(client.get("/health/index.html").status_code, 404)

            with client.session_transaction() as session:
                session["logged_in"] = True
                session["username"] = "admin"
            self.assertEqual(client.get("/health").data, b"health shell")


class AreaPageTests(unittest.TestCase):
    """The pages are grouped into areas; old addresses still lead somewhere."""

    def setUp(self) -> None:
        from ta_organizerr.routes import pages

        self.pages = pages
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        static_root = Path(self._tmp.name)
        (static_root / "index.html").write_text("library shell", encoding="utf-8")
        for url, built in pages._PAGES.items():
            target = static_root / built
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"shell for {url}", encoding="utf-8")
        app = Flask(__name__, static_folder=None)
        app.secret_key = "test"
        app.config["STATIC_BUILD_FOLDER"] = str(static_root)
        app.register_blueprint(pages.bp)
        self.client = app.test_client()

    def _sign_in(self) -> None:
        with self.client.session_transaction() as session:
            session["logged_in"] = True
            session["username"] = "admin"

    def test_every_page_needs_a_session_and_then_serves_its_own_file(self) -> None:
        for url in self.pages._PAGES:
            with self.subTest(url=url, signed_in=False):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.headers["Location"], "/login")
        self._sign_in()
        for url in self.pages._PAGES:
            with self.subTest(url=url, signed_in=True):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data, f"shell for {url}".encode())
                response.close()

    def test_built_page_files_are_not_served_by_their_file_name(self) -> None:
        self._sign_in()
        for built in self.pages._PAGES.values():
            with self.subTest(built=built):
                self.assertEqual(self.client.get("/" + built).status_code, 404)

    def test_the_expected_pages_exist(self) -> None:
        self.assertEqual(
            set(self.pages._PAGES),
            {
                "/health",
                "/health/links",
                "/health/availability",
                "/recovery",
                "/recovery/salvage",
                "/maintenance",
                "/maintenance/channels",
                "/maintenance/hidden",
                "/maintenance/transcode",
                "/maintenance/log",
            },
        )

    def test_old_addresses_redirect_and_keep_their_query(self) -> None:
        moved = {
            "/reconciliation": "/health/links",
            "/availability": "/health/availability",
            "/salvage": "/recovery/salvage",
            "/transcode": "/maintenance/transcode",
        }
        for old, new in moved.items():
            with self.subTest(old=old):
                response = self.client.get(old)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.headers["Location"], new)
        response = self.client.get("/salvage?path=%2Fsource%2Fa%20b.mp4&expected=12")
        self.assertEqual(
            response.headers["Location"],
            "/recovery/salvage?path=%2Fsource%2Fa%20b.mp4&expected=12",
        )

    def test_the_old_recovery_pop_up_address_opens_the_recovery_page(self) -> None:
        with mock.patch.object(self.pages, "admin_exists", return_value=True):
            anonymous = self.client.get("/?recovery=jobs")
            self.assertEqual(anonymous.headers["Location"], "/login")
            self._sign_in()
            self.assertEqual(
                self.client.get("/?recovery=jobs").headers["Location"],
                "/recovery?tab=jobs",
            )
            # Anything that is not a plain tab name is dropped, not passed on.
            self.assertEqual(
                self.client.get("/?recovery=jobs%26x%3D1").headers["Location"],
                "/recovery",
            )
            self.assertEqual(
                self.client.get("/?recovery=//evil.example").headers["Location"],
                "/recovery",
            )
            library = self.client.get("/")
            self.assertEqual(library.data, b"library shell")
            library.close()


if __name__ == "__main__":
    unittest.main()
