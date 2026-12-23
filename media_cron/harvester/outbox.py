"""Durable local FIFO callback outbox stored atomically under <cache_dir>/harvester/outbox/."""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from media_cron.harvester.models import (
    CallbackOutboxEntry,
    HarvesterConnectionError,
    HarvesterHttpError,
    HarvesterLeaseLostError,
    HarvesterOutboxConfig,
)

logger = logging.getLogger(__name__)

TERMINAL_CLIENT_STATUS_CODES = {400, 404, 409, 422}


@dataclass
class OutboxDrainResult:
    replayed: int = 0
    pending: int = 0
    expired: int = 0
    dropped_terminal: int = 0


class DurableOutbox:
    """Persists unsent Harvester callbacks atomically and drains them FIFO on recovery."""

    def __init__(
        self,
        cache_dir: Path,
        config: HarvesterOutboxConfig | None = None,
    ) -> None:
        self.config = config or HarvesterOutboxConfig()
        self.outbox_dir = Path(cache_dir) / "harvester" / "outbox"

    def enqueue(
        self,
        *,
        instance_id: str,
        endpoint: str,
        idempotency_key: str,
        payload: dict[str, Any],
        method: str = "POST",
        last_error: str | None = None,
        created_at: datetime | None = None,
    ) -> CallbackOutboxEntry:
        """Atomically writes a callback payload to the durable local outbox."""
        self.outbox_dir.mkdir(parents=True, exist_ok=True)
        entry_id = f"out_{uuid.uuid4().hex[:12]}"
        ts_dt = created_at or datetime.now(UTC)
        epoch_ms = int(ts_dt.timestamp() * 1000) if created_at else int(time.time() * 1000)

        entry = CallbackOutboxEntry(
            entry_id=entry_id,
            instance_id=instance_id,
            method=method.upper(),
            endpoint=endpoint,
            idempotency_key=idempotency_key,
            payload=payload,
            created_at=ts_dt,
            attempts=1,
            last_error=last_error,
        )
        filename = f"{epoch_ms:016d}_{entry_id}.json"
        target = self.outbox_dir / filename
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(entry.to_dict(), indent=2), encoding="utf-8")
        os.replace(tmp, target)
        return entry

    def _entry_files(self) -> list[Path]:
        if not self.outbox_dir.exists():
            return []
        return sorted(
            p
            for p in self.outbox_dir.iterdir()
            if p.is_file() and p.suffix == ".json" and not p.name.startswith(".")
        )

    def list_entries(self) -> list[CallbackOutboxEntry]:
        entries: list[CallbackOutboxEntry] = []
        for path in self._entry_files():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                entries.append(CallbackOutboxEntry.from_dict(data))
            except Exception as err:
                logger.warning("Failed to parse outbox entry '%s': %s", path.name, err)
        return entries

    def count(self) -> int:
        return len(self._entry_files())

    def _update_entry_file(self, path: Path, entry: CallbackOutboxEntry) -> None:
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(entry.to_dict(), indent=2), encoding="utf-8")
        os.replace(tmp, path)

    def drain(
        self,
        clients: dict[str, Any],
        *,
        instance_filter: str | None = None,
        now: datetime | None = None,
    ) -> OutboxDrainResult:
        """Replays queued entries in FIFO order, pruning expired and terminal entries."""
        result = OutboxDrainResult()
        ref = now or datetime.now(UTC)
        cutoff = ref - timedelta(hours=self.config.max_age_hours)

        for path in self._entry_files():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                entry = CallbackOutboxEntry.from_dict(data)
            except Exception as err:
                logger.warning("Removing corrupted outbox file '%s': %s", path.name, err)
                path.unlink(missing_ok=True)
                continue

            if entry.created_at < cutoff:
                logger.warning(
                    "Pruning expired Harvester outbox entry '%s' (endpoint=%s, age>%dh)",
                    entry.entry_id,
                    entry.endpoint,
                    self.config.max_age_hours,
                )
                path.unlink(missing_ok=True)
                result.expired += 1
                continue

            if instance_filter and entry.instance_id != instance_filter:
                result.pending += 1
                continue

            client = clients.get(entry.instance_id)
            if client is None:
                logger.warning(
                    "Outbox entry '%s' targets unconfigured instance '%s'; keeping pending",
                    entry.entry_id,
                    entry.instance_id,
                )
                result.pending += 1
                continue

            try:
                client.request_json(entry.method, entry.endpoint, entry.payload)
                path.unlink(missing_ok=True)
                result.replayed += 1
            except HarvesterLeaseLostError as err:
                logger.warning(
                    "Dropping outbox entry '%s' after terminal 409 lease conflict: %s",
                    entry.entry_id,
                    err,
                )
                path.unlink(missing_ok=True)
                result.dropped_terminal += 1
            except HarvesterHttpError as err:
                if err.status_code in TERMINAL_CLIENT_STATUS_CODES:
                    logger.warning(
                        "Dropping outbox entry '%s' after terminal HTTP %d: %s",
                        entry.entry_id,
                        err.status_code,
                        err,
                    )
                    path.unlink(missing_ok=True)
                    result.dropped_terminal += 1
                else:
                    entry.attempts += 1
                    entry.last_error = str(err)
                    self._update_entry_file(path, entry)
                    result.pending += 1
            except (HarvesterConnectionError, Exception) as err:
                entry.attempts += 1
                entry.last_error = str(err)
                self._update_entry_file(path, entry)
                result.pending += 1

        return result
