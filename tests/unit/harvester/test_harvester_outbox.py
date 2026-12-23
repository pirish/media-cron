"""Unit tests for DurableOutbox (atomic JSON queue, FIFO replay, terminal vs retryable, expiry)."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

from media_cron.harvester.models import (
    HarvesterConnectionError,
    HarvesterHttpError,
    HarvesterLeaseLostError,
    HarvesterOutboxConfig,
)
from media_cron.harvester.outbox import DurableOutbox


def test_fifo_enqueue_and_replay_on_2xx(tmp_path: Path):
    outbox = DurableOutbox(cache_dir=tmp_path / "cache", config=HarvesterOutboxConfig())
    e1 = outbox.enqueue(
        instance_id="default",
        endpoint="/api/v1/integrations/media-cron/jobs/j1/complete",
        idempotency_key="complete:j1:1",
        payload={"job_id": "j1"},
        last_error="conn refused",
    )
    time.sleep(0.005)
    e2 = outbox.enqueue(
        instance_id="default",
        endpoint="/api/v1/integrations/media-cron/jobs/j2/complete",
        idempotency_key="complete:j2:1",
        payload={"job_id": "j2"},
        last_error="conn refused",
    )
    assert outbox.count() == 2

    delivered: list[str] = []
    client = MagicMock()

    def _req(method: str, endpoint: str, payload: dict):
        delivered.append(payload["job_id"])
        return 200, {"ok": True}

    client.request_json.side_effect = _req
    result = outbox.drain({"default": client})

    assert delivered == ["j1", "j2"]
    assert result.replayed == 2
    assert result.pending == 0
    assert result.expired == 0
    assert outbox.count() == 0
    assert e1.entry_id != e2.entry_id


def test_terminal_4xx_and_409_dropped_while_5xx_retained(tmp_path: Path):
    outbox = DurableOutbox(cache_dir=tmp_path / "cache", config=HarvesterOutboxConfig())
    outbox.enqueue(
        instance_id="default",
        endpoint="/jobs/j_conflict/complete",
        idempotency_key="complete:j_conflict:1",
        payload={"job_id": "j_conflict"},
    )
    time.sleep(0.005)
    outbox.enqueue(
        instance_id="default",
        endpoint="/jobs/j_503/complete",
        idempotency_key="complete:j_503:1",
        payload={"job_id": "j_503"},
    )
    time.sleep(0.005)
    outbox.enqueue(
        instance_id="default",
        endpoint="/jobs/j_400/complete",
        idempotency_key="complete:j_400:1",
        payload={"job_id": "j_400"},
    )

    client = MagicMock()

    def _req(_method: str, endpoint: str, _payload: dict):
        if "j_conflict" in endpoint:
            raise HarvesterLeaseLostError("stale lease")
        if "j_503" in endpoint:
            raise HarvesterConnectionError("still down")
        if "j_400" in endpoint:
            raise HarvesterHttpError(400, "bad request", endpoint)
        return 200, {}

    client.request_json.side_effect = _req
    result = outbox.drain({"default": client})

    assert result.replayed == 0
    assert result.pending == 1  # Only j_503 remains
    entries = outbox.list_entries()
    assert len(entries) == 1
    assert entries[0].payload["job_id"] == "j_503"
    assert entries[0].attempts == 2


def test_expired_outbox_entries_pruned(tmp_path: Path):
    outbox = DurableOutbox(
        cache_dir=tmp_path / "cache", config=HarvesterOutboxConfig(max_age_hours=24)
    )
    outbox.enqueue(
        instance_id="default",
        endpoint="/jobs/old/complete",
        idempotency_key="complete:old:1",
        payload={"job_id": "old"},
        created_at=datetime.now(UTC) - timedelta(hours=30),
    )

    client = MagicMock()
    result = outbox.drain({"default": client})
    assert result.expired == 1
    assert result.pending == 0
    client.request_json.assert_not_called()
