"""Contract tests for Media-Harvester Protocol v1 stdlib HTTP client."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from media_cron.harvester.client import HarvesterHttpClient
from media_cron.harvester.models import (
    HarvesterHttpError,
    HarvesterInstanceConfig,
    HarvesterProtocolMismatchError,
)


class _MockHarvesterServer:
    def __init__(self, handler_fn):
        self.handler_fn = handler_fn
        self.requests: list[dict[str, Any]] = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def _dispatch(self, method: str) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b""
                body = json.loads(raw.decode("utf-8")) if raw else None
                req_info = {
                    "method": method,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                }
                parent.requests.append(req_info)
                status, resp_body = parent.handler_fn(req_info)
                encoded = json.dumps(resp_body).encode("utf-8") if resp_body is not None else b""
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                if encoded:
                    self.wfile.write(encoded)

            def do_GET(self) -> None:
                self._dispatch("GET")

            def do_POST(self) -> None:
                self._dispatch("POST")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_handshake_headers_and_parsing():
    def handler(req: dict[str, Any]):
        assert req["path"] == "/api/v1/integrations/media-cron/handshake"
        return 200, {
            "instance_id": "harvester-combined-01",
            "protocol_version": 1,
            "harvester_version": "0.5.0",
            "enabled_media_types": ["movies", "tv", "books"],
            "delegated_media_types": ["movies", "books"],
            "default_lease_seconds": 900,
        }

    srv = _MockHarvesterServer(handler)
    try:
        cfg = HarvesterInstanceConfig(
            id="default",
            url=srv.url,
            api_key="mh_live_secret",
            timeout_seconds=5.0,
            max_retries=1,
        )
        client = HarvesterHttpClient(cfg)
        hs = client.handshake()
        assert hs.instance_id == "harvester-combined-01"
        assert hs.protocol_version == 1
        assert hs.delegated_media_types == ["movies", "books"]
        assert hs.default_lease_seconds == 900

        sent_headers = srv.requests[0]["headers"]
        assert sent_headers["x-api-key"] == "mh_live_secret"
        assert sent_headers["x-integration-protocol"] == "1"
        assert sent_headers["accept"] == "application/json"
        assert sent_headers["user-agent"].startswith("media-cron/")
    finally:
        srv.close()


def test_protocol_mismatch_426_aborts_immediately():
    calls = 0

    def handler(_req: dict[str, Any]):
        nonlocal calls
        calls += 1
        return 426, {"error": "Protocol version 2 required"}

    srv = _MockHarvesterServer(handler)
    try:
        cfg = HarvesterInstanceConfig(
            id="default", url=srv.url, api_key="mh_key", max_retries=3, timeout_seconds=2.0
        )
        client = HarvesterHttpClient(cfg, backoff_base=0.01)
        with pytest.raises(HarvesterProtocolMismatchError):
            client.handshake()
        assert calls == 1  # No retries on 426
    finally:
        srv.close()


def test_exponential_backoff_retries_on_503_and_succeeds():
    attempts = 0

    def handler(_req: dict[str, Any]):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return 503, {"error": "temporarily unavailable"}
        return 200, {
            "instance_id": "harvester-01",
            "protocol_version": 1,
            "harvester_version": "1.0.0",
            "enabled_media_types": ["movies"],
            "delegated_media_types": ["movies"],
            "default_lease_seconds": 600,
        }

    srv = _MockHarvesterServer(handler)
    try:
        cfg = HarvesterInstanceConfig(
            id="default", url=srv.url, api_key="mh_key", max_retries=3, timeout_seconds=2.0
        )
        client = HarvesterHttpClient(cfg, backoff_base=0.01)
        hs = client.handshake()
        assert hs.instance_id == "harvester-01"
        assert attempts == 3
    finally:
        srv.close()


def test_401_does_not_retry():
    attempts = 0

    def handler(_req: dict[str, Any]):
        nonlocal attempts
        attempts += 1
        return 401, {"error": "unauthorized"}

    srv = _MockHarvesterServer(handler)
    try:
        cfg = HarvesterInstanceConfig(
            id="default", url=srv.url, api_key="bad_key", max_retries=3, timeout_seconds=2.0
        )
        client = HarvesterHttpClient(cfg, backoff_base=0.01)
        with pytest.raises(HarvesterHttpError) as exc_info:
            client.handshake()
        assert exc_info.value.status_code == 401
        assert attempts == 1
    finally:
        srv.close()


def test_claim_heartbeat_409_complete_and_fail_contract():
    from media_cron.harvester.models import HarvesterLeaseLostError

    def handler(req: dict[str, Any]):
        p = req["path"]
        if p.endswith("/workers/heartbeat"):
            return 200, {"ok": True}
        if p.endswith("/jobs/claim"):
            if req["body"].get("dry_run"):
                return 200, {"jobs": [{"job_id": "job_preview", "lease_token": ""}]}
            return 200, {"jobs": [{"job_id": "job_live", "lease_token": "tok_1"}]}
        if p.endswith("/jobs/job_live/heartbeat"):
            return 409, {"error": "lease superseded"}
        if p.endswith("/jobs/job_live/complete"):
            return 200, {"ok": True}
        if p.endswith("/jobs/job_live/fail"):
            return 200, {"ok": True}
        return 404, {"error": "not found"}

    srv = _MockHarvesterServer(handler)
    try:
        cfg = HarvesterInstanceConfig(id="default", url=srv.url, api_key="mh_key", max_retries=1)
        client = HarvesterHttpClient(cfg, backoff_base=0.01)

        assert client.send_worker_heartbeat({"worker_id": "w1"})["ok"] is True
        preview = client.claim_jobs("w1", dry_run=True)
        assert preview[0]["job_id"] == "job_preview"

        claimed = client.claim_jobs("w1", dry_run=False)
        assert claimed[0]["lease_token"] == "tok_1"

        with pytest.raises(HarvesterLeaseLostError):
            client.heartbeat_job("job_live", "tok_1", progress_bytes=1024, total_bytes=2048)

        assert client.complete_job("job_live", {"idempotency_key": "complete:job_live:1"})["ok"]
        assert client.fail_job("job_live", {"idempotency_key": "fail:job_live:1"})["ok"]
    finally:
        srv.close()
