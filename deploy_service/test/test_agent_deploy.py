#!/usr/bin/env python3
"""Unit tests for the async agent deployment API (no network, no OpenCode).

Mocks subprocess.Popen and the Firestore job client:
  - POST /agent/deploy returns job_id/device_id immediately and writes the
    initial `queued` document;
  - the background worker moves the job queued -> running -> completed/failed;
  - GET /agent/jobs/{job_id} serves the Firestore doc (memory fallback).

Run from the repo root:
    python3 deploy_service/test/test_agent_deploy.py -v
"""
import asyncio
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main  # noqa: E402


class FakeRequest:
    def __init__(self, key=None):
        self.headers = {"X-API-Key": main.API_KEY if key is None else key}


class FakePopen:
    def __init__(self, lines, rc=0):
        self.stdout = iter(lines)
        self._rc = rc
        self.killed = False

    def wait(self, timeout=None):
        return self._rc

    def kill(self):
        self.killed = True
        self._rc = -9


class AgentDeployEndpointTest(unittest.TestCase):
    def setUp(self):
        main._agent_jobs.clear()

    def test_post_returns_job_and_device_id_immediately(self):
        writes, started = [], []
        with mock.patch.object(main, "_fs_write_job",
                               side_effect=lambda job: writes.append(dict(job)) or True), \
             mock.patch.object(main, "_start_agent_job",
                               side_effect=lambda *a: started.append(a)):
            resp = asyncio.run(main.agent_deploy(
                main.AgentDeployRequest(model="BH1750", site_id="1",
                                        site_name="Lab", place="bath"),
                FakeRequest()))

        self.assertTrue(resp["success"])
        self.assertTrue(resp["job_id"].startswith("JOB_"))
        self.assertTrue(resp["device_id"].startswith("AGENT_"))
        self.assertEqual(len(started), 1)

        doc = writes[0]
        self.assertEqual(doc["job_id"], resp["job_id"])
        self.assertEqual(doc["device_id"], resp["device_id"])
        self.assertEqual(doc["model"], "BH1750")
        self.assertEqual(doc["site_id"], "1")
        self.assertEqual(doc["status"], "queued")
        self.assertEqual(doc["step"], "準備啟動 OpenCode")
        self.assertEqual(doc["logs_tail"], "")
        self.assertTrue(doc["updated_at"])

    def test_post_respects_explicit_device_id_and_bad_ids(self):
        writes = []
        with mock.patch.object(main, "_fs_write_job",
                               side_effect=lambda job: writes.append(job) or True), \
             mock.patch.object(main, "_start_agent_job"):
            resp = asyncio.run(main.agent_deploy(
                main.AgentDeployRequest(model="X", site_id="1", device_id="MY_DEV"), FakeRequest()))
        self.assertEqual(resp["device_id"], "MY_DEV")

        from fastapi import HTTPException
        with self.assertRaises(HTTPException):
            asyncio.run(main.agent_deploy(
                main.AgentDeployRequest(model="X", site_id="1", device_id="bad id;rm"), FakeRequest()))

    def test_post_requires_api_key(self):
        from fastapi import HTTPException
        with self.assertRaises(HTTPException):
            asyncio.run(main.agent_deploy(
                main.AgentDeployRequest(model="X", site_id="1"), FakeRequest(key="wrong")))


class BackgroundJobTest(unittest.TestCase):
    def setUp(self):
        main._agent_jobs.clear()

    def _run(self, lines, rc):
        updates = []

        def record(job_id, **fields):
            updates.append((job_id, dict(fields)))
            return {}

        fake = FakePopen(lines, rc=rc)
        with mock.patch.object(main, "_update_job", side_effect=record), \
             mock.patch.object(main, "_sync_firebase_to_pi",
                               return_value="/home/admin/.config/scv_water/firebase_service_account.json") as sync, \
             mock.patch.object(main.subprocess, "Popen", return_value=fake):
            main._run_agent_job("JOB_TEST", "prompt", "host", 22, "admin")
        return updates, sync

    def test_running_then_completed(self):
        updates, sync = self._run(
            ["researching...\n", 'SCV_RESULT: {"verified": true, "message": "ok"}\n'], rc=0)
        self.assertEqual(updates[0][1]["status"], "running")
        last = updates[-1][1]
        self.assertEqual(last["status"], "completed")
        self.assertTrue(last["verified"])
        self.assertEqual(last["exit_code"], 0)
        self.assertIn("SCV_RESULT", last["logs_tail"])
        sync.assert_called_once_with("host", 22, "admin")

    def test_exit_zero_but_unverified_is_failed(self):
        updates, _ = self._run(
            ['SCV_RESULT: {"verified": false, "message": "sensor not wired"}\n'], rc=0)
        last = updates[-1][1]
        self.assertEqual(last["status"], "failed")
        self.assertFalse(last["verified"])

    def test_missing_result_line_is_failed(self):
        updates, _ = self._run(["no result marker\n"], rc=0)
        self.assertEqual(updates[-1][1]["status"], "failed")
        self.assertFalse(updates[-1][1]["verified"])

    def test_nonzero_exit_is_failed(self):
        updates, _ = self._run(
            ['SCV_RESULT: {"verified": true}\n'], rc=1)
        self.assertEqual(updates[-1][1]["status"], "failed")

    def test_logs_tail_is_capped(self):
        updates, _ = self._run(["x" * 5000 + "\n"], rc=0)
        self.assertLessEqual(len(updates[-1][1]["logs_tail"]), main.AGENT_LOG_TAIL)


class JobQueryAndStoreTest(unittest.TestCase):
    def setUp(self):
        main._agent_jobs.clear()

    def test_get_reads_firestore(self):
        with mock.patch.object(main, "_fs_read_job",
                               return_value={"job_id": "JOB_A", "status": "running"}):
            out = asyncio.run(main.agent_job_status("JOB_A", FakeRequest()))
        self.assertEqual(out["status"], "running")

    def test_get_falls_back_to_memory(self):
        main._agent_jobs["JOB_MEM"] = {"job_id": "JOB_MEM", "status": "queued"}
        with mock.patch.object(main, "_fs_read_job", return_value=None):
            out = asyncio.run(main.agent_job_status("JOB_MEM", FakeRequest()))
        self.assertEqual(out["status"], "queued")

    def test_get_unknown_is_404_and_bad_id_is_400(self):
        from fastapi import HTTPException
        with mock.patch.object(main, "_fs_read_job", return_value=None):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(main.agent_job_status("JOB_NOPE", FakeRequest()))
        self.assertEqual(ctx.exception.status_code, 404)
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(main.agent_job_status("not-a-job", FakeRequest()))
        self.assertEqual(ctx.exception.status_code, 400)

    def test_update_job_mirrors_to_firestore(self):
        with mock.patch.object(main, "_fs_write_job", return_value=True) as write:
            job = main._update_job("JOB_U", status="running", logs_tail="abc")
        self.assertEqual(job["status"], "running")
        self.assertEqual(job["logs_tail"], "abc")
        self.assertTrue(job["updated_at"])
        write.assert_called_once()

    def test_parse_agent_result(self):
        self.assertTrue(main._parse_agent_result(
            'noise\nSCV_RESULT: {"verified": true}\n'))
        self.assertFalse(main._parse_agent_result(
            'SCV_RESULT: {"verified": false}\n'))
        self.assertFalse(main._parse_agent_result("nothing"))
        self.assertFalse(main._parse_agent_result('SCV_RESULT: not-json\n'))

    def test_sync_without_local_credentials_is_a_noop(self):
        with mock.patch.object(main, "_load_firebase_config", return_value={}), \
             mock.patch.object(main, "_get_ssh_client") as ssh:
            self.assertEqual(main._sync_firebase_to_pi("host", 22, "admin"), "")
        ssh.assert_not_called()

    def test_sync_rejects_placeholder_credentials(self):
        placeholder = {
            "type": "service_account", "project_id": "sim-only",
            "client_email": "sim@example.iam.gserviceaccount.com",
            "private_key": "-----BEGIN PRIVATE KEY-----\nnotakey\n-----END PRIVATE KEY-----\n",
        }
        self.assertFalse(main._firebase_config_is_usable(placeholder))
        with mock.patch.object(main, "_load_firebase_config", return_value=placeholder), \
             mock.patch.object(main, "_get_ssh_client") as ssh:
            self.assertEqual(main._sync_firebase_to_pi("host", 22, "admin"), "")
        ssh.assert_not_called()


if __name__ == "__main__":
    unittest.main()
