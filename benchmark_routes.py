"""Internal HTTP routes for private-S3 historical benchmark jobs."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from typing import Any, Literal
from uuid import uuid4

import boto3
from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel, Field, field_validator
from rq import Retry
from rq.job import Job


JOB_ID_RE = re.compile(r"benchmark-[0-9a-f]{32}")
SAFE_S3_KEY_RE = re.compile(r"^[A-Za-z0-9._/ -]+$")
_COMPARE_AND_DELETE = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
end
return 0
"""


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    value = int(os.getenv(name, str(default)))
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    return value


def _configured_prefixes() -> tuple[str, ...]:
    defaults = (
        os.getenv("BENCHMARK_BLOOPERS_PREFIX", "Editdna bloopers videos/"),
        os.getenv("BENCHMARK_GOOD_VIDEOS_PREFIX", "Editdna good videos/"),
        os.getenv("BENCHMARK_TRAINING_PREFIX", "editdna/training/"),
        os.getenv("BENCHMARK_HISTORICAL_OUTPUTS_PREFIX", "editdna/outputs/"),
    )
    prefixes: list[str] = []
    for value in defaults:
        if not value or value.startswith("/") or ".." in value or not value.endswith("/"):
            raise RuntimeError("Invalid benchmark prefix configuration")
        prefixes.append(value)
    return tuple(prefixes)


def _safe_s3_key(value: str) -> str:
    if not value or value.startswith("/") or ".." in value or "\\" in value:
        raise ValueError("Unsafe S3 key")
    if not SAFE_S3_KEY_RE.fullmatch(value):
        raise ValueError("Unsafe S3 key")
    return value


def _delete_lock_if_matches(connection, lock_key: str, expected_id: str) -> bool:
    """Delete a stale lock only when it still contains the inspected job ID."""
    deleted = connection.eval(_COMPARE_AND_DELETE, 1, lock_key, expected_id)
    return bool(deleted)


def require_internal_key(x_internal_api_key: str | None = Header(default=None)) -> None:
    configured = os.getenv("BENCHMARK_INTERNAL_API_KEY")
    if not configured or not x_internal_api_key or not secrets.compare_digest(configured, x_internal_api_key):
        raise HTTPException(status_code=401, detail="Internal authentication required")


class BenchmarkRequest(BaseModel):
    source_prefixes: list[str] = Field(min_length=1, max_length=4)
    dataset_key: str
    mode: Literal["old_vs_new", "inventory_only"] = "old_vs_new"
    limit: int | None = Field(default=None, ge=1, le=1000)
    render_outputs: bool = False
    use_semantic_v2: bool = False
    use_take_judge_v2: bool = False

    @field_validator("source_prefixes")
    @classmethod
    def validate_prefixes(cls, values: list[str]) -> list[str]:
        allowed = set(_configured_prefixes())
        normalized: list[str] = []
        for value in values:
            if value not in allowed:
                raise ValueError("Source prefix is not allowed")
            normalized.append(value)
        return normalized

    @field_validator("dataset_key")
    @classmethod
    def validate_dataset(cls, value: str) -> str:
        value = _safe_s3_key(value)
        training_prefix = os.getenv("BENCHMARK_TRAINING_PREFIX", "editdna/training/")
        if not value.startswith(training_prefix) or not value.lower().endswith(".jsonl"):
            raise ValueError("Dataset must be a .jsonl object under the configured training prefix")
        return value


def _fingerprint(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _status_value(job: Job) -> str:
    current = job.get_status(refresh=True)
    return getattr(current, "value", str(current))


def _fetch_job(queue, job_id: str) -> Job:
    if not JOB_ID_RE.fullmatch(job_id):
        raise HTTPException(status_code=404, detail="Benchmark job not found")
    job = queue.fetch_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Benchmark job not found")
    return job


def create_router(queue) -> APIRouter:
    router = APIRouter(
        prefix="/benchmark",
        tags=["benchmark"],
        dependencies=[Depends(require_internal_key)],
    )

    @router.post("/run", status_code=status.HTTP_202_ACCEPTED)
    def run_benchmark(request: BenchmarkRequest):
        payload = request.model_dump()
        connection = queue.connection
        fingerprint = _fingerprint(payload)
        lock_key = f"editdna:benchmark:active:{fingerprint}"

        existing_id = connection.get(lock_key)
        if existing_id:
            existing_id = existing_id.decode() if isinstance(existing_id, bytes) else str(existing_id)
            existing = queue.fetch_job(existing_id)
            if existing is not None and _status_value(existing) in {"queued", "started", "deferred", "scheduled"}:
                return {"job_id": existing.id, "status": "queued", "duplicate": True}
            _delete_lock_if_matches(connection, lock_key, existing_id)

        job_id = f"benchmark-{uuid4().hex}"
        duplicate_ttl = _env_int("BENCHMARK_DUPLICATE_TTL", 86400, minimum=1)
        if not connection.set(lock_key, job_id, nx=True, ex=duplicate_ttl):
            winner = connection.get(lock_key)
            winner_id = winner.decode() if isinstance(winner, bytes) else str(winner)
            winner_job = queue.fetch_job(winner_id)
            if winner_job is None:
                raise HTTPException(status_code=503, detail="Unable to resolve active benchmark job")
            return {"job_id": winner_job.id, "status": "queued", "duplicate": True}

        attempts = _env_int("BENCHMARK_SESSION_MAX_ATTEMPTS", 3, minimum=1)
        required_retries = attempts - 1
        configured_retries = _env_int("BENCHMARK_RQ_MAX_RETRIES", required_retries)
        if configured_retries < required_retries:
            _delete_lock_if_matches(connection, lock_key, job_id)
            raise HTTPException(status_code=500, detail="Invalid benchmark retry configuration")

        enqueue_kwargs = {
            "job_id": job_id,
            "meta": {
                "stage": "queued",
                "preflight_passed": None,
                "total_sessions": 0,
                "processed_sessions": 0,
                "successful_sessions": 0,
                "failed_sessions": 0,
                "unresolved_sessions": 0,
                "errors_count": 0,
            },
            "job_timeout": _env_int("BENCHMARK_JOB_TIMEOUT", 86400, minimum=1),
            "result_ttl": _env_int("RESULT_TTL", 86400),
            "failure_ttl": _env_int("FAILURE_TTL", 86400),
        }
        if configured_retries > 0:
            enqueue_kwargs["retry"] = Retry(max=configured_retries, interval=30)

        try:
            job = queue.enqueue(
                "tasks.job_benchmark",
                job_id,
                payload,
                **enqueue_kwargs,
            )
        except Exception:
            _delete_lock_if_matches(connection, lock_key, job_id)
            raise

        return {"job_id": job.id, "status": "queued", "duplicate": False}

    @router.get("/jobs/{job_id}")
    def benchmark_status(job_id: str):
        job = _fetch_job(queue, job_id)
        meta = job.meta or {}
        total = int(meta.get("total_sessions", 0))
        processed = int(meta.get("processed_sessions", 0))
        failed = int(meta.get("failed_sessions", 0))
        return {
            "job_id": job.id,
            "status": _status_value(job),
            "stage": meta.get("stage", "queued"),
            "preflight_passed": meta.get("preflight_passed"),
            "total_sessions": total,
            "processed_sessions": processed,
            "successful_sessions": int(meta.get("successful_sessions", max(0, processed - failed))),
            "failed_sessions": failed,
            "unresolved_sessions": int(meta.get("unresolved_sessions", 0)),
            "current_session": meta.get("current_session"),
            "progress_percent": meta.get(
                "progress_percent",
                round(processed * 100 / total, 1) if total else 0,
            ),
            "errors_count": int(meta.get("errors_count", 0)),
            "output_prefix": meta.get("output_prefix", f"editdna/benchmarks/{job_id}/"),
        }

    @router.get("/jobs/{job_id}/results")
    def benchmark_results(job_id: str):
        job = _fetch_job(queue, job_id)
        if _status_value(job) != "finished":
            raise HTTPException(status_code=409, detail="Benchmark is not finished")

        result = job.result or {}
        result_keys = result.get("result_keys") or []
        if not isinstance(result_keys, list):
            raise HTTPException(status_code=500, detail="Benchmark result manifest is invalid")

        output_prefix = f"editdna/benchmarks/{job_id}/"
        validated_keys: list[str] = []
        for key in result_keys:
            if not isinstance(key, str):
                raise HTTPException(status_code=500, detail="Benchmark result manifest is invalid")
            key = _safe_s3_key(key)
            if not key.startswith(output_prefix):
                raise HTTPException(status_code=500, detail="Benchmark result key escaped its job prefix")
            validated_keys.append(key)

        bucket = os.getenv("S3_BUCKET")
        if not bucket:
            raise HTTPException(status_code=503, detail="S3 result access is not configured")
        region = os.getenv("AWS_REGION", "us-east-1")
        s3 = boto3.client("s3", region_name=region)
        urls = {
            key: s3.generate_presigned_url(
                "get_object",
                Params={"Bucket": bucket, "Key": key},
                ExpiresIn=3600,
            )
            for key in validated_keys
        }
        return {
            "summary": result.get("summary", {}),
            "result_keys": validated_keys,
            "urls": urls,
        }

    return router
