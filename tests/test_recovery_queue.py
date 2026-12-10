from __future__ import annotations

import threading
import time
from collections import defaultdict
from unittest.mock import patch

from flask import Flask

from ta_organizerr import db, recovered_channels
from ta_organizerr.routes import recovered_channels as recovered_channel_routes

from tests import test_recovered_channels as base


FIRST = base.SOURCE_CHANNEL_ID
SECOND = base.OTHER_CHANNEL_ID
THIRD = "UC" + "z" * 22
VIDEOS = {FIRST: "g58pQud8er0", SECOND: "abcdefghijk", THIRD: "zyxwvutsrqp"}


class QueueTestCase(base.RecoveredChannelTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.started: list[str] = []
        self.draining = False
        self.gates: defaultdict[str, threading.Event] = defaultdict(threading.Event)
        self.worker_patch = patch.object(
            recovered_channels, "run_inspection_job", side_effect=self.fake_worker
        )
        self.worker_patch.start()

    def tearDown(self) -> None:
        # Let every remaining job, including ones that only start once an
        # earlier one finishes, run straight through.
        self.draining = True
        for gate in list(self.gates.values()):
            gate.set()
        self.wait_until(lambda: not recovered_channels._threads)
        self.worker_patch.stop()
        super().tearDown()

    def fake_worker(self, job_id: str) -> None:
        """Stand in for a long decode: run until the test opens the gate."""
        with db.get_db() as conn:
            conn.execute(
                "UPDATE recovered_channel_jobs SET status = 'running', "
                "started_at = ? WHERE job_id = ? AND status = 'queued'",
                (recovered_channels._now(), job_id),
            )
            conn.commit()
        self.started.append(job_id)
        if not self.draining:
            self.gates[job_id].wait(10)
        with db.get_db() as conn:
            conn.execute(
                "UPDATE recovered_channel_jobs SET status = 'completed', "
                "completed_at = ? WHERE job_id = ? AND status = 'running'",
                (recovered_channels._now(), job_id),
            )
            conn.execute(
                "UPDATE recovered_channel_cases SET status = 'review' WHERE case_id = "
                "(SELECT case_id FROM recovered_channel_jobs WHERE job_id = ?)",
                (job_id,),
            )
            conn.commit()

    def wait_until(self, condition, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.01)
        self.fail("Timed out waiting for the queue to reach the expected state")

    def case_for(self, channel_id: str, name: str) -> str:
        self.make_media(VIDEOS[channel_id], channel_id=channel_id)
        return self.case_id(
            recovered_channels.create_case(channel_id, name, actor="tester")
        )

    def enqueue(self, case_id: str) -> dict:
        return recovered_channels.start_inspection(
            case_id, background=True, actor="tester"
        )

    def status(self, case_id: str, job: dict) -> dict:
        return recovered_channels.get_job(case_id, job["job_id"])


class InspectionQueueTests(QueueTestCase):
    def test_inspections_run_one_channel_at_a_time_in_the_order_queued(self) -> None:
        cases = [
            self.case_for(FIRST, "First"),
            self.case_for(SECOND, "Second"),
            self.case_for(THIRD, "Third"),
        ]
        jobs = [self.enqueue(case_id) for case_id in cases]
        self.wait_until(lambda: self.started == [jobs[0]["job_id"]])

        self.assertEqual(self.status(cases[0], jobs[0])["status"], "running")
        second = self.status(cases[1], jobs[1])
        third = self.status(cases[2], jobs[2])
        self.assertEqual(
            (second["status"], second["queue_position"], second["queue_length"]),
            ("queued", 1, 2),
        )
        self.assertEqual((third["status"], third["queue_position"]), ("queued", 2))
        self.assertEqual(
            recovered_channels.get_case(cases[2])["active_job"]["queue_position"], 2
        )

        self.gates[jobs[0]["job_id"]].set()
        self.wait_until(lambda: len(self.started) == 2)
        self.assertEqual(self.started[1], jobs[1]["job_id"])
        self.assertEqual(self.status(cases[2], jobs[2])["queue_position"], 1)

        self.gates[jobs[1]["job_id"]].set()
        self.wait_until(lambda: len(self.started) == 3)
        self.gates[jobs[2]["job_id"]].set()
        self.wait_until(
            lambda: self.status(cases[2], jobs[2])["status"] == "completed"
        )
        self.assertEqual(self.started, [job["job_id"] for job in jobs])

    def test_waiting_inspections_can_be_reordered_and_cancelled(self) -> None:
        cases = [
            self.case_for(FIRST, "First"),
            self.case_for(SECOND, "Second"),
            self.case_for(THIRD, "Third"),
        ]
        jobs = [self.enqueue(case_id) for case_id in cases]
        self.wait_until(lambda: len(self.started) == 1)

        moved = recovered_channels.move_queued_job(
            cases[2], jobs[2]["job_id"], "top", actor="tester"
        )
        self.assertEqual(moved["queue_position"], 1)
        self.assertEqual(self.status(cases[1], jobs[1])["queue_position"], 2)
        back = recovered_channels.move_queued_job(cases[2], jobs[2]["job_id"], "down")
        self.assertEqual(back["queue_position"], 2)
        again = recovered_channels.move_queued_job(cases[2], jobs[2]["job_id"], "up")
        self.assertEqual(again["queue_position"], 1)

        with self.assertRaises(recovered_channels.RecoveredChannelError) as running:
            recovered_channels.move_queued_job(cases[0], jobs[0]["job_id"], "top")
        self.assertEqual(running.exception.status, 409)
        with self.assertRaises(recovered_channels.RecoveredChannelError):
            recovered_channels.move_queued_job(cases[1], jobs[1]["job_id"], "sideways")

        cancelled = recovered_channels.cancel_job(cases[1], jobs[1]["job_id"])
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertIsNone(cancelled["queue_position"])

        self.gates[jobs[0]["job_id"]].set()
        self.wait_until(lambda: len(self.started) == 2)
        self.assertEqual(self.started[1], jobs[2]["job_id"])
        self.gates[jobs[2]["job_id"]].set()
        self.wait_until(
            lambda: self.status(cases[2], jobs[2])["status"] == "completed"
        )
        self.assertEqual(len(self.started), 2)
        # The cancelled channel can simply be queued again later.
        requeued = self.enqueue(cases[1])
        self.wait_until(lambda: requeued["job_id"] in self.started)

    def test_a_job_queued_after_a_reorder_still_joins_the_back_of_the_line(self) -> None:
        cases = [
            self.case_for(FIRST, "First"),
            self.case_for(SECOND, "Second"),
            self.case_for(THIRD, "Third"),
        ]
        first = self.enqueue(cases[0])
        second = self.enqueue(cases[1])
        self.wait_until(lambda: len(self.started) == 1)
        recovered_channels.move_queued_job(cases[1], second["job_id"], "top")
        third = self.enqueue(cases[2])

        self.assertEqual(self.status(cases[1], second)["queue_position"], 1)
        self.assertEqual(third["queue_position"], 2)
        self.gates[first["job_id"]].set()

    def test_waiting_jobs_survive_a_restart_and_running_work_is_interrupted(self) -> None:
        cases = [self.case_for(FIRST, "First"), self.case_for(SECOND, "Second")]
        jobs = [self.enqueue(case_id) for case_id in cases]
        self.wait_until(lambda: len(self.started) == 1)

        # Simulate the process dying: the worker thread is gone, the rows stay.
        recovered_channels.reset_runtime_for_tests()

        after = recovered_channels.list_job_overview()
        self.assertEqual(self.status(cases[0], jobs[0])["status"], "interrupted")
        self.wait_until(lambda: jobs[1]["job_id"] in self.started)
        self.assertEqual(after["queued_count"] + after["running_count"], 1)
        interrupted = next(
            entry for entry in recovered_channels.list_job_overview()["cases"]
            if entry["case_id"] == cases[0]
        )
        self.assertEqual(interrupted["attention"], "needs_restart")

    def test_a_job_that_cannot_start_does_not_stall_the_queue(self) -> None:
        cases = [
            self.case_for(FIRST, "First"),
            self.case_for(SECOND, "Second"),
            self.case_for(THIRD, "Third"),
        ]
        first = self.enqueue(cases[0])
        self.wait_until(lambda: len(self.started) == 1)
        second = self.enqueue(cases[1])
        third = self.enqueue(cases[2])
        original_start = threading.Thread.start
        refused: list[str] = []

        def start(thread: threading.Thread) -> None:
            if thread.name == f"recovered-channel-{second['job_id'][:8]}":
                refused.append(thread.name)
                raise RuntimeError("can't start new thread")
            original_start(thread)

        with patch.object(threading.Thread, "start", start):
            self.gates[first["job_id"]].set()
            self.wait_until(lambda: third["job_id"] in self.started)

        self.assertEqual(len(refused), 1)
        self.assertEqual(self.status(cases[1], second)["status"], "failed")
        self.gates[third["job_id"]].set()

    def test_overview_lists_every_investigation_with_what_it_needs(self) -> None:
        cases = [
            self.case_for(FIRST, "First"),
            self.case_for(SECOND, "Second"),
            self.case_for(THIRD, "Third"),
        ]
        running = self.enqueue(cases[0])
        waiting = self.enqueue(cases[1])
        self.wait_until(lambda: len(self.started) == 1)

        overview = recovered_channels.list_job_overview()

        self.assertEqual((overview["running_count"], overview["queued_count"]), (1, 1))
        self.assertEqual(
            [entry["case_id"] for entry in overview["cases"]], cases
        )
        by_case = {entry["case_id"]: entry for entry in overview["cases"]}
        self.assertEqual(by_case[cases[0]]["attention"], "running")
        self.assertEqual(by_case[cases[0]]["job"]["job_id"], running["job_id"])
        self.assertEqual(by_case[cases[1]]["attention"], "queued")
        self.assertEqual(by_case[cases[1]]["job"]["queue_position"], 1)
        self.assertEqual(by_case[cases[2]]["attention"], "needs_inspection")
        self.assertIsNone(by_case[cases[2]]["job"])
        self.assertEqual(by_case[cases[2]]["target_channel_name"], "Third")
        self.assertEqual(by_case[cases[2]]["counts"]["total"], 1)
        self.assertEqual(overview["finished"], [])

        self.gates[running["job_id"]].set()
        self.gates[waiting["job_id"]].set()
        self.wait_until(
            lambda: self.status(cases[1], waiting)["status"] == "completed"
        )
        finished = recovered_channels.list_job_overview()
        self.assertEqual((finished["running_count"], finished["queued_count"]), (0, 0))
        self.assertEqual(
            {item["job_id"] for item in finished["finished"]},
            {running["job_id"], waiting["job_id"]},
        )
        self.assertEqual(
            {item["status"] for item in finished["finished"]}, {"completed"}
        )


class QueueRouteTests(QueueTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.app = Flask(__name__, static_folder=None)
        self.app.secret_key = "queue-route-test-secret"
        self.app.register_blueprint(recovered_channel_routes.bp)
        self.client = self.app.test_client()

    def login(self) -> None:
        with self.client.session_transaction() as session:
            session["logged_in"] = True
            session["username"] = "route-tester"

    def test_overview_and_move_routes(self) -> None:
        first = self.case_for(FIRST, "First")
        second = self.case_for(SECOND, "Second")
        third = self.case_for(THIRD, "Third")
        self.assertEqual(
            self.client.get("/api/recovery/channel-cases/jobs").status_code, 401
        )
        self.login()
        responses = [
            self.client.post(f"/api/recovery/channel-cases/{case_id}/inspect", json={})
            for case_id in (first, second, third)
        ]
        self.assertEqual([response.status_code for response in responses], [202] * 3)
        self.wait_until(lambda: len(self.started) == 1)
        waiting_job = responses[2].json["job"]["job_id"]

        overview = self.client.get("/api/recovery/channel-cases/jobs")
        self.assertEqual(overview.status_code, 200)
        self.assertEqual(overview.json["queued_count"], 2)

        moved = self.client.post(
            f"/api/recovery/channel-cases/{third}/jobs/{waiting_job}/move",
            json={"direction": "top"},
        )
        self.assertEqual(moved.status_code, 200)
        self.assertEqual(moved.json["job"]["queue_position"], 1)
        bad = self.client.post(
            f"/api/recovery/channel-cases/{third}/jobs/{waiting_job}/move",
            json={"direction": "sideways"},
        )
        self.assertEqual(bad.status_code, 400)
        self.gates[responses[0].json["job"]["job_id"]].set()
        self.wait_until(lambda: waiting_job in self.started)
