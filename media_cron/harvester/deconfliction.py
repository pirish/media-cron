"""Harvester torrent deconfliction snapshot manager with atomic caching and fail-closed safety."""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from media_cron.harvester.models import (
    DeconflictionSnapshot,
    HarvesterDeconflictionConfig,
)
from media_cron.harvester.paths import PathTranslator
from media_cron.torrent.models import TorrentItem

logger = logging.getLogger(__name__)


class DeconflictionManager:
    """Manages cached Harvester download snapshots to prevent hijacking Harvester-owned torrents."""

    def __init__(
        self,
        cache_dir: Path,
        config: HarvesterDeconflictionConfig | None = None,
    ) -> None:
        self.config = config or HarvesterDeconflictionConfig()
        self.deconfliction_dir = Path(cache_dir) / "harvester" / "deconfliction"
        self._snapshots: dict[str, DeconflictionSnapshot] = {}

    def _snapshot_path(self, instance_id: str) -> Path:
        safe_id = "".join(c if c.isalnum() or c in ("-", "_", ".") else "_" for c in instance_id)
        return self.deconfliction_dir / f"{safe_id}.json"

    def save_snapshot(self, snapshot: DeconflictionSnapshot) -> Path:
        """Persists a deconfliction snapshot atomically to disk."""
        self.deconfliction_dir.mkdir(parents=True, exist_ok=True)
        target = self._snapshot_path(snapshot.instance_id)
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(snapshot.to_dict(), indent=2), encoding="utf-8")
        os.replace(tmp, target)
        self._snapshots[snapshot.instance_id] = snapshot
        return target

    def load_snapshot(self, instance_id: str) -> DeconflictionSnapshot | None:
        """Loads a single instance snapshot from disk if present and parseable."""
        path = self._snapshot_path(instance_id)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            snap = DeconflictionSnapshot.from_dict(data)
            self._snapshots[instance_id] = snap
            return snap
        except Exception as err:
            logger.warning("Failed to load deconfliction cache for '%s': %s", instance_id, err)
            return None

    def load_cached(self, instance_ids: list[str]) -> dict[str, DeconflictionSnapshot]:
        """Loads cached snapshots for all specified instance IDs."""
        loaded: dict[str, DeconflictionSnapshot] = {}
        for iid in instance_ids:
            snap = self.load_snapshot(iid)
            if snap is not None:
                loaded[iid] = snap
        return loaded

    def update_from_response(
        self,
        instance_id: str,
        payload: dict[str, Any],
        translator: PathTranslator | None = None,
    ) -> DeconflictionSnapshot:
        """Parses a GET /managed-downloads response and persists it atomically."""
        categories: set[str] = set()
        for c in payload.get("managed_categories", []):
            if c and str(c).strip():
                categories.add(str(c).strip().lower())

        hashes: set[str] = set()
        for h in payload.get("active_hashes", []):
            if h and str(h).strip():
                hashes.add(str(h).strip().lower())
        for dl in payload.get("active_downloads", []):
            if isinstance(dl, dict):
                h = dl.get("hash") or dl.get("info_hash") or dl.get("download_id")
                if h and str(h).strip():
                    hashes.add(str(h).strip().lower())
                cat = dl.get("category")
                if cat and str(cat).strip():
                    categories.add(str(cat).strip().lower())
            elif isinstance(dl, str) and dl.strip():
                hashes.add(dl.strip().lower())

        source_paths: list[str] = []
        for raw_p in payload.get("managed_source_paths", []):
            if not raw_p:
                continue
            if translator is not None:
                try:
                    source_paths.append(str(translator.to_local(str(raw_p))))
                except Exception:
                    source_paths.append(str(raw_p))
            else:
                source_paths.append(str(raw_p))

        snapshot = DeconflictionSnapshot(
            instance_id=instance_id,
            fetched_at=datetime.now(UTC),
            ttl_seconds=self.config.cache_ttl_seconds,
            managed_categories=sorted(categories),
            active_hashes=sorted(hashes),
            managed_source_paths=source_paths,
        )
        self.save_snapshot(snapshot)
        return snapshot

    def get_snapshot(self, instance_id: str) -> DeconflictionSnapshot | None:
        return self._snapshots.get(instance_id)

    def should_skip_all_torrents(
        self,
        instance_ids: list[str],
        *,
        now: datetime | None = None,
    ) -> bool:
        """Returns True if fail-closed mode is active and any instance lacks a valid snapshot."""
        if not self.config.enabled or not self.config.fail_closed:
            return False
        ref = now or datetime.now(UTC)
        for iid in instance_ids:
            snap = self._snapshots.get(iid) or self.load_snapshot(iid)
            if snap is None or not snap.is_valid(ref):
                logger.warning(
                    "Deconfliction fail-closed active: instance '%s' has no valid cached snapshot; "
                    "skipping standalone torrent ingestion.",
                    iid,
                )
                return True
        return False

    def all_managed_categories(self) -> set[str]:
        cats: set[str] = set()
        for snap in self._snapshots.values():
            cats.update(snap.managed_categories)
        return cats

    def all_active_hashes(self) -> set[str]:
        hashes: set[str] = set()
        for snap in self._snapshots.values():
            hashes.update(snap.active_hashes)
        return hashes

    def all_managed_source_paths(self) -> list[Path]:
        paths: list[Path] = []
        for snap in self._snapshots.values():
            for p in snap.managed_source_paths:
                paths.append(Path(p))
        return paths

    def should_skip_torrent(self, torrent: TorrentItem) -> bool:
        """Evaluates whether a torrent is owned by any Media-Harvester instance."""
        if not self.config.enabled:
            return False
        t_hash = (torrent.info_hash or "").strip().lower()
        t_cat = (torrent.category or "").strip().lower()

        if t_hash and t_hash in self.all_active_hashes():
            return True
        if t_cat and t_cat in self.all_managed_categories():
            return True
        return False

    def status_summary(self, instance_ids: list[str]) -> dict[str, Any]:
        """Returns diagnostic summary of cached deconfliction snapshots."""
        now = datetime.now(UTC)
        self.load_cached(instance_ids)
        per_instance: dict[str, Any] = {}
        for iid in instance_ids:
            snap = self._snapshots.get(iid)
            if snap is None:
                per_instance[iid] = {"cached": False, "valid": False}
            else:
                per_instance[iid] = {
                    "cached": True,
                    "valid": snap.is_valid(now),
                    "fetched_at": snap.fetched_at.isoformat(),
                    "managed_categories": len(snap.managed_categories),
                    "active_hashes": len(snap.active_hashes),
                }
        return {
            "enabled": self.config.enabled,
            "fail_closed": self.config.fail_closed,
            "instances": per_instance,
        }
