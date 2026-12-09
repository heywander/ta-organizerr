from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

from flask import Flask

from ta_organizerr import channel_designation, db, recovered_channels, symlinks
from ta_organizerr.routes import recovered_channels as recovered_channel_routes

from tests import test_recovered_channels as base


VIDEO_ID = base.VIDEO_ID
SECOND_VIDEO_ID = base.SECOND_VIDEO_ID
CHANNEL_ID = base.SOURCE_CHANNEL_ID


class RenamingTestCase(base.RecoveredChannelTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.hidden_patcher = patch.object(
            recovered_channels, "HIDDEN_DIR", self.hidden_dir
        )
        self.hidden_patcher.start()

    def tearDown(self) -> None:
        self.hidden_patcher.stop()
        super().tearDown()

    def published_case(self, name: str = "Unknown Channel", *video_ids: str) -> tuple[str, dict[str, dict]]:
        for video_id in video_ids or (VIDEO_ID,):
            if not (self.source_dir / CHANNEL_ID / f"{video_id}.mp4").exists():
                self.make_media(video_id)
        case_id = self.case_id(self.create_case(name))
        for item in self.items(case_id):
            self.seed_completed_inspection(item)
        self.approve(case_id, *self.items(case_id))
        _plan, job = self.organize(case_id)
        self.assertEqual(job["status"], "completed")
        return case_id, {item["video_id"]: item for item in self.items(case_id)}

    def item(self, case_id: str, video_id: str = VIDEO_ID) -> dict:
        return next(item for item in self.items(case_id) if item["video_id"] == video_id)

    def owner(self, video_id: str = VIDEO_ID) -> dict:
        with db.get_db() as conn:
            return dict(
                conn.execute("SELECT * FROM videos WHERE video_id = ?", (video_id,)).fetchone()
            )


class LinkNameTests(RenamingTestCase):
    def name(self, **metadata: object) -> str:
        return recovered_channels._item_link_name(
            {"video_id": VIDEO_ID, "suffix": ".mp4", **metadata}
        )

    def test_link_name_keeps_the_exact_id_last_and_parseable(self) -> None:
        self.assertEqual(self.name(), f"{VIDEO_ID}.mp4")
        self.assertEqual(self.name(manual_title="A Title"), f"A Title [{VIDEO_ID}].mp4")
        self.assertEqual(
            self.name(manual_title="A Title", manual_published="2019-05-04"),
            f"2019-05-04 - A Title [{VIDEO_ID}].mp4",
        )
        self.assertEqual(
            self.name(manual_published="2019-05-04"), f"2019-05-04 [{VIDEO_ID}].mp4"
        )
        tricky = self.name(manual_title='What/Why: "Part 2"? [zzzzzzzzzzz]')
        self.assertEqual(tricky, f"What_Why_ _Part 2__ [zzzzzzzzzzz] [{VIDEO_ID}].mp4")
        for name in (tricky, self.name(manual_title="日本語のタイトル")):
            self.assertEqual(
                recovered_channels.extract_id_from_filename(name), VIDEO_ID
            )
        self.assertIn("日本語のタイトル", self.name(manual_title="日本語のタイトル"))

    def test_long_titles_are_capped_to_a_safe_filename_length(self) -> None:
        name = self.name(manual_title="漢" * 200)
        self.assertLessEqual(len(os.fsencode(name)), 255)
        self.assertTrue(name.endswith(f" [{VIDEO_ID}].mp4"))

    def test_metadata_validation_rejects_unusable_values(self) -> None:
        self.make_media()
        case_id = self.case_id(self.create_case())
        item_id = self.item_id(self.items(case_id)[0])
        bad_requests = (
            {},
            {"decision": "approved"},
            {"manual_title": 7},
            {"manual_title": "x" * 201},
            {"manual_title": "..."},
            {"manual_published": "2019-13-40"},
            {"manual_published": "May 2019"},
            {"metadata_source_url": "javascript:alert(1)"},
            {"metadata_source_url": "https://example.com/a b"},
            {"metadata_notes": "x" * 2001},
        )
        for body in bad_requests:
            with self.subTest(body=body), self.assertRaises(
                recovered_channels.RecoveredChannelError
            ):
                recovered_channels.update_item_metadata(case_id, item_id, body)


class ItemTitleTests(RenamingTestCase):
    def test_title_set_before_publication_names_the_published_link(self) -> None:
        source = self.make_media()
        before = self.source_signature(source)
        case_id = self.case_id(self.create_case("Unknown Channel"))
        item = self.items(case_id)[0]
        updated = recovered_channels.update_item_metadata(
            case_id,
            self.item_id(item),
            {
                "manual_title": "  The   Lost Episode ",
                "manual_published": "2019-05-04",
                "metadata_source_url": "https://web.archive.org/web/2019/https://www.youtube.com/watch?v=x",
                "metadata_notes": "Title read from an archived watch page.",
            },
            actor="tester",
        )
        self.assertEqual(updated["manual_title"], "The Lost Episode")
        self.assertEqual(
            updated["link_name"], f"2019-05-04 - The Lost Episode [{VIDEO_ID}].mp4"
        )
        self.assertEqual(list(self.target_dir.iterdir()), [])

        self.seed_completed_inspection(item)
        self.approve(case_id, item)
        plan, job = self.organize(case_id)

        self.assertEqual(job["status"], "completed")
        link = (
            self.target_dir
            / "Unknown Channel [Recovered]"
            / f"2019-05-04 - The Lost Episode [{VIDEO_ID}].mp4"
        )
        self.assertEqual(plan["items"][0]["destination_path"], str(link))
        self.assertTrue(link.is_symlink())
        self.assertEqual(
            os.readlink(link), str(self.host_source_dir / CHANNEL_ID / source.name)
        )
        owner = self.owner()
        self.assertEqual(owner["title"], "The Lost Episode")
        self.assertEqual(owner["published"], "2019-05-04")
        self.assertEqual(owner["symlink"], str(link))
        published = self.item(case_id)
        self.assertEqual(published["link_status"], "healthy")
        self.assertEqual(self.source_signature(source), before)

    def test_changing_a_title_invalidates_a_reviewed_plan(self) -> None:
        self.make_media()
        case_id = self.case_id(self.create_case())
        item = self.items(case_id)[0]
        self.seed_completed_inspection(item)
        self.approve(case_id, item)
        plan = recovered_channels.build_organization_plan(case_id)
        recovered_channels.update_item_metadata(
            case_id, self.item_id(item), {"manual_title": "Named later"}
        )

        with self.assertRaises(recovered_channels.RecoveredChannelError) as caught:
            recovered_channels.start_organization(
                case_id, plan["plan_token"], actor="tester", background=False
            )
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(list(self.target_dir.iterdir()), [])

    def test_published_link_is_renamed_when_a_title_is_added_changed_and_cleared(self) -> None:
        source = self.make_media()
        before = self.source_signature(source)
        case_id, items = self.published_case()
        folder = self.target_dir / "Unknown Channel [Recovered]"
        id_link = folder / f"{VIDEO_ID}.mp4"
        target_text = os.readlink(id_link)
        item_id = self.item_id(items[VIDEO_ID])

        titled = recovered_channels.update_item_metadata(
            case_id, item_id, {"manual_title": "First Title"}, actor="tester"
        )
        first = folder / f"First Title [{VIDEO_ID}].mp4"
        self.assertEqual([path.name for path in folder.iterdir()], [first.name])
        self.assertEqual(os.readlink(first), target_text)
        self.assertEqual(titled["organized_path"], str(first))
        self.assertEqual(titled["link_status"], "healthy")
        self.assertEqual(self.owner()["symlink"], str(first))
        self.assertEqual(self.owner()["title"], "First Title")
        self.assertEqual(
            recovered_channels.organized_recovered_video_ids(), {VIDEO_ID}
        )

        recovered_channels.update_item_metadata(
            case_id, item_id, {"manual_title": "Second Title", "manual_published": "2020-02-02"}
        )
        second = folder / f"2020-02-02 - Second Title [{VIDEO_ID}].mp4"
        self.assertEqual([path.name for path in folder.iterdir()], [second.name])

        notes_only = recovered_channels.update_item_metadata(
            case_id, item_id, {"metadata_notes": "Confirmed by the uploader."}
        )
        self.assertEqual(notes_only["organized_path"], str(second))
        self.assertEqual(notes_only["link_status"], "healthy")

        cleared = recovered_channels.update_item_metadata(
            case_id, item_id, {"manual_title": None, "manual_published": None}
        )
        self.assertEqual([path.name for path in folder.iterdir()], [id_link.name])
        self.assertEqual(cleared["organized_path"], str(id_link))
        self.assertEqual(self.owner()["title"], VIDEO_ID)
        self.assertIsNone(self.owner()["published"])
        self.assertEqual(self.source_signature(source), before)

    def test_rename_never_overwrites_a_foreign_entry_and_leaves_the_link_intact(self) -> None:
        self.make_media()
        case_id, items = self.published_case()
        folder = self.target_dir / "Unknown Channel [Recovered]"
        foreign = folder / f"Taken [{VIDEO_ID}].mp4"
        foreign.write_bytes(b"someone else's file")

        with self.assertRaises(recovered_channels.RecoveredChannelError) as caught:
            recovered_channels.update_item_metadata(
                case_id, self.item_id(items[VIDEO_ID]), {"manual_title": "Taken"}
            )

        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(foreign.read_bytes(), b"someone else's file")
        self.assertTrue((folder / f"{VIDEO_ID}.mp4").is_symlink())
        current = self.item(case_id)
        self.assertIsNone(current["manual_title"])
        self.assertEqual(current["link_status"], "healthy")

    def test_database_failure_rolls_back_the_new_link_name(self) -> None:
        self.make_media()
        case_id, items = self.published_case()
        folder = self.target_dir / "Unknown Channel [Recovered]"
        with patch.object(
            recovered_channels,
            "_assert_pinned_managed_root",
            side_effect=[None, recovered_channels.RecoveredChannelError("moved", 409)],
        ):
            with self.assertRaises(recovered_channels.RecoveredChannelError):
                recovered_channels.update_item_metadata(
                    case_id, self.item_id(items[VIDEO_ID]), {"manual_title": "Never"}
                )

        self.assertEqual(
            [path.name for path in folder.iterdir()], [f"{VIDEO_ID}.mp4"]
        )
        self.assertIsNone(self.item(case_id)["manual_title"])
        self.assertEqual(self.owner()["symlink"], str(folder / f"{VIDEO_ID}.mp4"))

    def test_missing_published_link_must_be_repaired_before_renaming(self) -> None:
        self.make_media()
        case_id, items = self.published_case()
        link = self.target_dir / "Unknown Channel [Recovered]" / f"{VIDEO_ID}.mp4"
        link.unlink()

        with self.assertRaises(recovered_channels.RecoveredChannelError) as caught:
            recovered_channels.update_item_metadata(
                case_id, self.item_id(items[VIDEO_ID]), {"manual_title": "Title"}
            )
        self.assertIn("repair it before renaming", str(caught.exception))
        self.assertEqual(self.item(case_id)["link_status"], "missing")

    def test_titled_link_can_be_repaired_under_its_titled_name(self) -> None:
        self.make_media()
        case_id, items = self.published_case()
        item_id = self.item_id(items[VIDEO_ID])
        recovered_channels.update_item_metadata(
            case_id, item_id, {"manual_title": "Titled"}
        )
        link = self.target_dir / "Unknown Channel [Recovered]" / f"Titled [{VIDEO_ID}].mp4"
        link.unlink()
        self.assertTrue(self.item(case_id)["repairable_link"])

        recovered_channels.repair_recovered_link(case_id, item_id, actor="tester")

        self.assertTrue(link.is_symlink())
        self.assertEqual(self.item(case_id)["link_status"], "healthy")

    def test_normal_scan_leaves_a_titled_recovered_link_alone(self) -> None:
        source = self.make_media()
        case_id, items = self.published_case()
        recovered_channels.update_item_metadata(
            case_id, self.item_id(items[VIDEO_ID]), {"manual_title": "Titled"}
        )
        link = self.target_dir / "Unknown Channel [Recovered]" / f"Titled [{VIDEO_ID}].mp4"
        metadata = {
            VIDEO_ID: {
                "title": "Upstream title", "channel_name": "Upstream",
                "channel_id": CHANNEL_ID, "published": "2026-01-01", "is_live": False,
            }
        }
        with patch.object(symlinks, "fetch_all_metadata", return_value=metadata):
            self.assertIsNone(symlinks.process_videos())

        self.assertTrue(link.is_symlink())
        self.assertEqual(
            sorted(path.name for path in self.target_dir.iterdir()),
            ["Unknown Channel [Recovered]"],
        )
        self.assertEqual(self.owner()["title"], "Titled")
        self.assertTrue(source.exists())


class PublishedCaseRenameTests(RenamingTestCase):
    def test_published_channel_folder_is_renamed_with_every_database_path(self) -> None:
        source = self.make_media()
        second_source = self.make_media(SECOND_VIDEO_ID)
        before = (self.source_signature(source), self.source_signature(second_source))
        case_id, items = self.published_case("Unknown Channel", VIDEO_ID, SECOND_VIDEO_ID)
        recovered_channels.update_item_metadata(
            case_id, self.item_id(items[VIDEO_ID]), {"manual_title": "Titled"}
        )
        old_folder = self.target_dir / "Unknown Channel [Recovered]"
        extra = old_folder / "poster.jpg"
        extra.write_bytes(b"artwork")
        link_texts = {
            path.name: os.readlink(path) for path in old_folder.iterdir() if path.is_symlink()
        }

        case = recovered_channels.update_case(
            case_id, {"target_channel_name": "The Real Name"}, actor="tester"
        )

        new_folder = self.target_dir / "The Real Name [Recovered]"
        self.assertEqual(case["target_channel_name"], "The Real Name")
        self.assertEqual(case["target_component"], "The Real Name [Recovered]")
        self.assertFalse(old_folder.exists())
        self.assertEqual((new_folder / "poster.jpg").read_bytes(), b"artwork")
        self.assertEqual(
            {path.name: os.readlink(path) for path in new_folder.iterdir() if path.is_symlink()},
            link_texts,
        )
        for item in self.items(case_id):
            self.assertEqual(Path(item["organized_path"]).parent, new_folder)
            self.assertEqual(item["link_status"], "healthy")
            owner = self.owner(item["video_id"])
            self.assertEqual(owner["symlink"], item["organized_path"])
            self.assertEqual(owner["channel"], "The Real Name [Recovered]")
        self.assertEqual(
            recovered_channels.organized_recovered_video_ids(), {VIDEO_ID, SECOND_VIDEO_ID}
        )
        with db.get_db() as conn:
            identity = conn.execute(
                "SELECT display_name, storage_component FROM channel_identities WHERE channel_id = ?",
                (CHANNEL_ID,),
            ).fetchone()
            pending = conn.execute(
                "SELECT 1 FROM app_config WHERE key = ?",
                (recovered_channels._PENDING_RENAME_KEY,),
            ).fetchone()
        self.assertEqual(identity["display_name"], "The Real Name")
        self.assertEqual(identity["storage_component"], "The Real Name [Recovered]")
        self.assertIsNone(pending)
        self.assertEqual(
            (self.source_signature(source), self.source_signature(second_source)), before
        )

    def test_rename_refuses_an_existing_destination_and_changes_nothing(self) -> None:
        self.make_media()
        case_id, _items = self.published_case()
        occupied = self.target_dir / "Taken [Recovered]"
        occupied.mkdir()
        (occupied / "keep.txt").write_text("keep", encoding="utf-8")

        with self.assertRaises(recovered_channels.RecoveredChannelError) as caught:
            recovered_channels.update_case(case_id, {"target_channel_name": "Taken"})

        self.assertEqual(caught.exception.status, 409)
        self.assertTrue((self.target_dir / "Unknown Channel [Recovered]").is_dir())
        self.assertEqual((occupied / "keep.txt").read_text(encoding="utf-8"), "keep")
        self.assertEqual(self.item(case_id)["link_status"], "healthy")

    def test_rename_refuses_a_folder_shared_with_another_channel(self) -> None:
        self.make_media()
        case_id, _items = self.published_case()
        folder = self.target_dir / "Unknown Channel [Recovered]"
        foreign_source = self.make_media(SECOND_VIDEO_ID, channel_id=base.OTHER_CHANNEL_ID)
        foreign_link = folder / f"{SECOND_VIDEO_ID}.mp4"
        foreign_link.symlink_to(foreign_source)
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO videos (video_id, channel_id, symlink, status) "
                "VALUES (?, ?, ?, 'linked')",
                (SECOND_VIDEO_ID, base.OTHER_CHANNEL_ID, str(foreign_link)),
            )
            conn.commit()

        with self.assertRaises(recovered_channels.RecoveredChannelError) as caught:
            recovered_channels.update_case(case_id, {"target_channel_name": "New"})

        self.assertIn("not owned exclusively", str(caught.exception))
        self.assertTrue(folder.is_dir())

    def test_database_failure_moves_the_folder_back(self) -> None:
        self.make_media()
        case_id, _items = self.published_case()
        with patch.object(
            recovered_channels,
            "_commit_case_rename",
            side_effect=recovered_channels.RecoveredChannelError("database busy", 409),
        ):
            with self.assertRaises(recovered_channels.RecoveredChannelError):
                recovered_channels.update_case(case_id, {"target_channel_name": "New"})

        self.assertTrue((self.target_dir / "Unknown Channel [Recovered]").is_dir())
        self.assertFalse((self.target_dir / "New [Recovered]").exists())
        self.assertEqual(self.item(case_id)["link_status"], "healthy")
        with db.get_db() as conn:
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM app_config WHERE key = ?",
                    (recovered_channels._PENDING_RENAME_KEY,),
                ).fetchone()
            )

    def test_crash_after_the_folder_moved_is_completed_on_restart(self) -> None:
        self.make_media()
        case_id, _items = self.published_case()

        class Crash(BaseException):
            pass

        with (
            patch.object(recovered_channels, "_commit_case_rename", side_effect=Crash()),
            patch.object(
                channel_designation,
                "_rename_directory_noreplace_compat",
                side_effect=[
                    "renameat2_noreplace",
                    OSError("power lost before the rollback"),
                ],
            ) as rename,
        ):
            # Perform the real first move, then fail both commit and rollback.
            real = channel_designation._rename_noreplace

            def first_real_then_fail(root_fd, source, destination, identity):
                if rename.call_count == 1:
                    real(root_fd, source, root_fd, destination)
                    return "renameat2_noreplace"
                raise OSError("power lost before the rollback")

            rename.side_effect = first_real_then_fail
            with self.assertRaises(Crash):
                recovered_channels.update_case(case_id, {"target_channel_name": "New"})

        new_folder = self.target_dir / "New [Recovered]"
        self.assertTrue(new_folder.is_dir())
        self.assertEqual(self.item(case_id)["link_status"], "missing")

        self.assertEqual(recovered_channels.recover_pending_case_rename(), "completed")

        item = self.item(case_id)
        self.assertEqual(item["link_status"], "healthy")
        self.assertEqual(Path(item["organized_path"]).parent, new_folder)
        self.assertIsNone(recovered_channels.recover_pending_case_rename())

    def test_hidden_recovered_folder_stays_hidden_after_rename(self) -> None:
        self.make_media()
        case_id, _items = self.published_case()
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO hidden_channels (channel_name) VALUES (?)",
                ("Unknown Channel [Recovered]",),
            )
            conn.commit()
        with patch.object(symlinks, "fetch_all_metadata", return_value={}):
            self.assertIsNone(symlinks.process_videos())
        self.assertTrue((self.hidden_dir / "Unknown Channel [Recovered]").is_dir())

        recovered_channels.update_case(case_id, {"target_channel_name": "Named"})
        with patch.object(symlinks, "fetch_all_metadata", return_value={}):
            self.assertIsNone(symlinks.process_videos())

        self.assertTrue((self.hidden_dir / "Named [Recovered]").is_dir())
        self.assertEqual(list(self.target_dir.iterdir()), [])
        self.assertEqual(self.item(case_id)["link_status"], "healthy")

    def test_unpublished_case_rename_still_changes_only_the_record(self) -> None:
        self.make_media()
        case_id = self.case_id(self.create_case("Draft"))
        case = recovered_channels.update_case(case_id, {"target_channel_name": "Better"})
        self.assertEqual(case["target_component"], "Better [Recovered]")
        self.assertEqual(list(self.target_dir.iterdir()), [])


class RenamingRouteTests(RenamingTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.app = Flask(__name__, static_folder=None)
        self.app.secret_key = "renaming-route-test-secret"
        self.app.register_blueprint(recovered_channel_routes.bp)
        self.client = self.app.test_client()

    def login(self) -> None:
        with self.client.session_transaction() as session:
            session["logged_in"] = True
            session["username"] = "route-tester"

    def test_metadata_route_requires_login_and_renames_the_link(self) -> None:
        self.make_media()
        case_id, items = self.published_case()
        url = f"/api/recovery/channel-cases/{case_id}/items/{self.item_id(items[VIDEO_ID])}/metadata"
        self.assertEqual(
            self.client.patch(url, json={"manual_title": "Nope"}).status_code, 401
        )
        self.login()

        bad = self.client.patch(url, json={"manual_published": "yesterday"})
        self.assertEqual(bad.status_code, 400)
        response = self.client.patch(url, json={"manual_title": "Route Title"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json["item"]["link_name"], f"Route Title [{VIDEO_ID}].mp4"
        )
        self.assertTrue(
            (
                self.target_dir / "Unknown Channel [Recovered]" / f"Route Title [{VIDEO_ID}].mp4"
            ).is_symlink()
        )

    def test_case_patch_renames_a_published_channel(self) -> None:
        self.make_media()
        case_id, _items = self.published_case()
        self.login()

        response = self.client.patch(
            f"/api/recovery/channel-cases/{case_id}",
            json={"target_channel_name": "Route Name"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue((self.target_dir / "Route Name [Recovered]").is_dir())
