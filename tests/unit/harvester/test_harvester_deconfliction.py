"""Unit tests for DeconflictionManager (multi-instance union, caching, TTL, fail-closed)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from media_cron.harvester.deconfliction import DeconflictionManager
from media_cron.harvester.models import (
    DeconflictionSnapshot,
    HarvesterDeconflictionConfig,
    PathPrefixMapping,
)
from media_cron.harvester.paths import PathTranslator
from media_cron.torrent.models import TorrentItem, TorrentState


def _torrent(
    *,
    info_hash: str = "abc123",
    category: str = "movies",
    save_path: str = "/data/downloads/movies",
    name: str = "Movie.mkv",
) -> TorrentItem:
    return TorrentItem(
        info_hash=info_hash,
        name=name,
        total_size=1024,
        progress=1.0,
        state=TorrentState.SEEDING,
        save_path=save_path,
        content_path=f"{save_path}/{name}",
        category=category,
    )


def test_atomic_cache_roundtrip_and_multi_instance_union(tmp_path: Path):
    mgr = DeconflictionManager(
        cache_dir=tmp_path / "cache",
        config=HarvesterDeconflictionConfig(enabled=True, cache_ttl_seconds=3600, fail_closed=True),
    )

    mgr.update_from_response(
        instance_id="harvester-movies",
        payload={
            "managed_categories": ["harvester-movies"],
            "active_downloads": [{"hash": "AABBCC"}],
            "managed_source_paths": ["/downloads/movies"],
        },
        translator=PathTranslator([PathPrefixMapping("/downloads", "/data/downloads")]),
    )
    mgr.update_from_response(
        instance_id="harvester-books",
        payload={
            "managed_categories": ["harvester-books"],
            "active_hashes": ["ddeeff"],
            "managed_source_paths": ["/downloads/books"],
        },
        translator=PathTranslator([PathPrefixMapping("/downloads", "/data/downloads")]),
    )

    assert (tmp_path / "cache" / "harvester" / "deconfliction" / "harvester-movies.json").exists()
    assert (tmp_path / "cache" / "harvester" / "deconfliction" / "harvester-books.json").exists()

    # Reload into a fresh manager instance to prove disk persistence
    mgr2 = DeconflictionManager(
        cache_dir=tmp_path / "cache",
        config=HarvesterDeconflictionConfig(enabled=True, cache_ttl_seconds=3600, fail_closed=True),
    )
    mgr2.load_cached(["harvester-movies", "harvester-books"])

    assert mgr2.should_skip_all_torrents(["harvester-movies", "harvester-books"]) is False
    assert mgr2.should_skip_torrent(_torrent(category="harvester-movies")) is True
    assert mgr2.should_skip_torrent(_torrent(info_hash="aabbcc", category="other")) is True
    assert mgr2.should_skip_torrent(_torrent(info_hash="DDEEFF", category="other")) is True
    assert mgr2.should_skip_torrent(_torrent(info_hash="999999", category="unmanaged")) is False


def test_fail_closed_when_cache_missing_or_expired(tmp_path: Path):
    mgr = DeconflictionManager(
        cache_dir=tmp_path / "cache",
        config=HarvesterDeconflictionConfig(enabled=True, cache_ttl_seconds=60, fail_closed=True),
    )
    # No cache exists for unreachable instance
    assert mgr.should_skip_all_torrents(["harvester-movies"]) is True

    # Write an expired snapshot
    expired = DeconflictionSnapshot(
        instance_id="harvester-movies",
        fetched_at=datetime.now(UTC) - timedelta(seconds=120),
        ttl_seconds=60,
        managed_categories=["harvester-movies"],
    )
    mgr.save_snapshot(expired)
    mgr.load_cached(["harvester-movies"])
    assert mgr.should_skip_all_torrents(["harvester-movies"]) is True

    # When fail_closed is False, do not blanket-skip all torrents
    mgr_open = DeconflictionManager(
        cache_dir=tmp_path / "cache",
        config=HarvesterDeconflictionConfig(enabled=True, cache_ttl_seconds=60, fail_closed=False),
    )
    mgr_open.load_cached(["harvester-movies"])
    assert mgr_open.should_skip_all_torrents(["harvester-movies"]) is False
