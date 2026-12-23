"""Contract tests for optional Media-Harvester webhook listener (HMAC, replay window, coalescing)."""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
import urllib.error
import urllib.request

import pytest

from media_cron.harvester.listener import (
    HarvesterWebhookServer,
    SingleFlightDrainCoordinator,
    compute_webhook_signature,
)
from media_cron.harvester.models import HarvesterConfigError, HarvesterListenerConfig


def _send_webhook(
    url: str,
    body: dict,
    *,
    secret: str,
    event: str = "media_cron.job_available",
    timestamp: int | None = None,
    override_sig: str | None = None,
) -> tuple[int, dict]:
    raw = json.dumps(body).encode("utf-8")
    ts = str(int(time.time()) if timestamp is None else timestamp)
    sig = override_sig if override_sig is not None else compute_webhook_signature(secret, ts, raw)
    req = urllib.request.Request(
        url,
        data=raw,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Harvester-Timestamp": ts,
            "X-Harvester-Signature": sig,
            "X-Harvester-Event": event,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def test_empty_webhook_secret_refuses_to_start():
    cfg = HarvesterListenerConfig(host="127.0.0.1", port=0, webhook_secret="")
    with pytest.raises(HarvesterConfigError, match="webhook_secret"):
        HarvesterWebhookServer(
            config=cfg,
            worker_id="w1",
            drain_callback=lambda _inst: None,
        )


def test_webhook_auth_replay_healthz_and_burst_coalescing():
    drain_calls: list[str | None] = []
    drain_started = threading.Event()
    release_drain = threading.Event()
    second_done = threading.Event()

    def _drain(inst_id: str | None) -> None:
        drain_calls.append(inst_id)
        if len(drain_calls) == 1:
            drain_started.set()
            release_drain.wait(timeout=2.0)
        else:
            second_done.set()

    secret = "whsec_contract_secret_123"
    cfg = HarvesterListenerConfig(
        host="127.0.0.1",
        port=0,
        webhook_secret=secret,
        replay_window_seconds=300,
        poll_interval_seconds=60,
    )
    server = HarvesterWebhookServer(config=cfg, worker_id="worker-test", drain_callback=_drain)
    server.start_background()
    base = f"http://127.0.0.1:{server.port}"
    try:
        # 1. GET /healthz
        with urllib.request.urlopen(f"{base}/healthz", timeout=3.0) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data["ok"] is True
            assert data["worker_id"] == "worker-test"

        # 2. Stale timestamp -> 401
        stale_ts = int(time.time()) - 600
        status, _ = _send_webhook(
            f"{base}/hooks/harvester",
            {"instance_id": "default"},
            secret=secret,
            timestamp=stale_ts,
        )
        assert status == 401

        # 3. Invalid HMAC signature -> 403
        status, _ = _send_webhook(
            f"{base}/hooks/harvester",
            {"instance_id": "default"},
            secret=secret,
            override_sig="sha256=" + hmac.new(b"wrong", b"body", hashlib.sha256).hexdigest(),
        )
        assert status == 403

        # 4. media_cron.test -> 200
        status, body = _send_webhook(
            f"{base}/hooks/harvester",
            {"ping": True},
            secret=secret,
            event="media_cron.test",
        )
        assert status == 200
        assert body["event"] == "media_cron.test"
        assert drain_calls == []

        # 5. Unknown event -> 202 ignored
        status, body = _send_webhook(
            f"{base}/hooks/harvester",
            {},
            secret=secret,
            event="media_cron.unknown_event",
        )
        assert status == 202
        assert body["ignored"] is True

        # 6. Burst of 5 valid job_available signals -> coalesces into at most 2 drains (active + 1 follow-up)
        t0 = time.monotonic()
        status, body = _send_webhook(
            f"{base}/hooks/harvester",
            {"instance_id": "default"},
            secret=secret,
            event="media_cron.job_available",
        )
        assert status == 202
        assert body["accepted"] is True
        assert drain_started.wait(timeout=2.0) is True
        assert (time.monotonic() - t0) < 2.0

        for _ in range(4):
            st, _ = _send_webhook(
                f"{base}/hooks/harvester",
                {"instance_id": "default"},
                secret=secret,
                event="media_cron.job_available",
            )
            assert st == 202

        release_drain.set()
        assert second_done.wait(timeout=2.0) is True
        time.sleep(0.05)
        assert len(drain_calls) == 2
    finally:
        release_drain.set()
        server.stop()


def test_single_flight_coordinator_unit():
    ran = threading.Event()
    coord = SingleFlightDrainCoordinator(
        drain_callback=lambda _inst: ran.set(),
        poll_interval_seconds=60,
    )
    coord.start()
    try:
        coord.request_drain("default")
        assert ran.wait(timeout=1.0) is True
    finally:
        coord.stop()
