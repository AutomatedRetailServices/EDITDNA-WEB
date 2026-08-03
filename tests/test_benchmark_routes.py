import os
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from benchmark_routes import create_router


class FakeConnection:
    def __init__(self):
        self.values = {}
        self.before_eval = None

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True

    def delete(self, key):
        self.values.pop(key, None)

    def eval(self, script, numkeys, key, expected):
        if self.before_eval:
            callback, self.before_eval = self.before_eval, None
            callback(self, key)
        current = self.values.get(key)
        current = current.decode() if isinstance(current, bytes) else current
        if current == expected:
            self.values.pop(key, None)
            return 1
        return 0


class FakeJob:
    def __init__(self, job_id, status="queued", meta=None, result=None):
        self.id = job_id
        self._status = status
        self.meta = meta or {}
        self.result = result

    def get_status(self, refresh=False):
        return self._status


class FakeQueue:
    def __init__(self):
        self.connection = FakeConnection()
        self.jobs = {}
        self.last_enqueue = None

    def enqueue(self, func, *args, **kwargs):
        job_id = kwargs["job_id"]
        self.last_enqueue = (func, args, kwargs)
        job = FakeJob(job_id, meta=kwargs.get("meta"))
        self.jobs[job_id] = job
        return job

    def fetch_job(self, job_id):
        return self.jobs.get(job_id)


def build_client(queue):
    app = FastAPI()
    app.include_router(create_router(queue))
    return TestClient(app)


class BenchmarkRouteTests(unittest.TestCase):
    def setUp(self):
        self.queue = FakeQueue()
        self.env = patch.dict(
            os.environ,
            {
                "BENCHMARK_INTERNAL_API_KEY": "secret-key",
                "S3_BUCKET": "private-bucket",
            },
            clear=False,
        )
        self.env.start()
        self.client = build_client(self.queue)
        self.headers = {"X-Internal-API-Key": "secret-key"}
        self.body = {
            "source_prefixes": ["Editdna bloopers videos/", "Editdna good videos/"],
            "dataset_key": "editdna/training/take_judge_dataset.jsonl",
            "mode": "inventory_only",
            "limit": 3,
            "render_outputs": False,
            "use_semantic_v2": False,
            "use_take_judge_v2": False,
        }

    def tearDown(self):
        self.env.stop()

    def test_authentication_fails_closed(self):
        response = self.client.post("/benchmark/run", json=self.body)
        self.assertEqual(response.status_code, 401)

    def test_enqueue_returns_202_and_worker_task(self):
        response = self.client.post("/benchmark/run", json=self.body, headers=self.headers)
        self.assertEqual(response.status_code, 202)
        payload = response.json()
        self.assertRegex(payload["job_id"], r"^benchmark-[0-9a-f]{32}$")
        self.assertEqual(self.queue.last_enqueue[0], "tasks.job_benchmark")
        self.assertEqual(self.queue.last_enqueue[1][0], payload["job_id"])
        self.assertEqual(self.queue.last_enqueue[1][1]["mode"], "inventory_only")

    def test_single_attempt_omits_retry_argument(self):
        with patch.dict(
            os.environ,
            {"BENCHMARK_SESSION_MAX_ATTEMPTS": "1", "BENCHMARK_RQ_MAX_RETRIES": "0"},
            clear=False,
        ):
            response = self.client.post("/benchmark/run", json=self.body, headers=self.headers)
        self.assertEqual(response.status_code, 202)
        self.assertNotIn("retry", self.queue.last_enqueue[2])

    def test_compare_delete_does_not_remove_replaced_lock(self):
        stale_id = "benchmark-" + "1" * 32
        replacement_id = "benchmark-" + "2" * 32
        payload_response = self.client.post("/benchmark/run", json=self.body, headers=self.headers)
        self.assertEqual(payload_response.status_code, 202)

        # Reset the fake queue to model a terminal stale job already recorded in Redis.
        self.queue.jobs.clear()
        from benchmark_routes import _fingerprint
        lock_key = f"editdna:benchmark:active:{_fingerprint(self.body)}"
        self.queue.connection.values[lock_key] = stale_id
        self.queue.jobs[stale_id] = FakeJob(stale_id, status="finished")
        self.queue.jobs[replacement_id] = FakeJob(replacement_id, status="queued")
        self.queue.connection.before_eval = lambda connection, key: connection.values.__setitem__(key, replacement_id)

        response = self.client.post("/benchmark/run", json=self.body, headers=self.headers)
        self.assertEqual(response.status_code, 202)
        self.assertTrue(response.json()["duplicate"])
        self.assertEqual(response.json()["job_id"], replacement_id)
        self.assertEqual(self.queue.connection.values[lock_key], replacement_id)

    def test_invalid_prefix_and_json_are_rejected(self):
        invalid = dict(self.body)
        invalid["source_prefixes"] = ["other-bucket/"]
        self.assertEqual(
            self.client.post("/benchmark/run", json=invalid, headers=self.headers).status_code,
            422,
        )
        invalid = dict(self.body)
        invalid["dataset_key"] = "editdna/training/data.json"
        self.assertEqual(
            self.client.post("/benchmark/run", json=invalid, headers=self.headers).status_code,
            422,
        )

    def test_status_reports_session_metadata(self):
        job_id = "benchmark-" + "a" * 32
        self.queue.jobs[job_id] = FakeJob(
            job_id,
            status="started",
            meta={
                "stage": "processing",
                "total_sessions": 10,
                "processed_sessions": 4,
                "successful_sessions": 3,
                "failed_sessions": 1,
                "unresolved_sessions": 2,
                "progress_percent": 40.0,
            },
        )
        response = self.client.get(f"/benchmark/jobs/{job_id}", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["processed_sessions"], 4)
        self.assertEqual(response.json()["stage"], "processing")

    @patch("benchmark_routes.boto3.client")
    def test_results_presign_only_job_confined_keys(self, boto_client):
        job_id = "benchmark-" + "b" * 32
        key = f"editdna/benchmarks/{job_id}/summary.json"
        self.queue.jobs[job_id] = FakeJob(
            job_id,
            status="finished",
            result={"summary": {"ok": True}, "result_keys": [key]},
        )
        boto_client.return_value.generate_presigned_url.return_value = "https://signed.example/result"
        response = self.client.get(f"/benchmark/jobs/{job_id}/results", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["urls"][key], "https://signed.example/result")
        boto_client.return_value.generate_presigned_url.assert_called_once_with(
            "get_object",
            Params={"Bucket": "private-bucket", "Key": key},
            ExpiresIn=3600,
        )

    def test_unfinished_and_escaped_results_are_rejected(self):
        job_id = "benchmark-" + "c" * 32
        self.queue.jobs[job_id] = FakeJob(job_id, status="started")
        self.assertEqual(
            self.client.get(f"/benchmark/jobs/{job_id}/results", headers=self.headers).status_code,
            409,
        )
        self.queue.jobs[job_id] = FakeJob(
            job_id,
            status="finished",
            result={"result_keys": ["editdna/benchmarks/another-job/summary.json"]},
        )
        self.assertEqual(
            self.client.get(f"/benchmark/jobs/{job_id}/results", headers=self.headers).status_code,
            500,
        )


if __name__ == "__main__":
    unittest.main()
