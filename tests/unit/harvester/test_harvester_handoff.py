"""Unit tests for AdhocHandoffManager (staged_for_import, offline outbox, multi-instance routing, review sync)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

from media_cron.config import MediaCronConfig
from media_cron.harvester.handoff import AdhocHandoffManager
from media_cron.harvester.models import (
    AdhocHandoffMode,
    HandshakeResult,
    HarvesterAdhocConfig,
    HarvesterConnectionError,
    HarvesterInstanceConfig,
    HarvesterIntegrationConfig,
    PathPrefixMapping,
)
from media_cron.harvester.outbox import DurableOutbox
from media_cron.harvester.paths import PathTranslator
from media_cron.models import MediaAsset, MediaCategory
from media_cron.review.models import ReviewAction, ReviewManifest, ReviewStatus, UnrecognizedFile


def _make_config(tmp_path: Path, *, mode: AdhocHandoffMode = AdhocHandoffMode.STAGED_FOR_IMPORT):
    cfg = MediaCronConfig()
    cfg.paths.staging_dir = tmp_path / "staging"
    cfg.paths.cache_dir = tmp_path / "cache"
    cfg.harvester = HarvesterIntegrationConfig(
        enabled=True,
        instances=[
            HarvesterInstanceConfig(
                id="harvester-movies",
                url="http://movies:8989",
                api_key="k1",
                media_types=["movies"],
                path_mappings=[PathPrefixMapping("/staging", str(tmp_path / "staging"))],
            ),
            HarvesterInstanceConfig(
                id="harvester-books",
                url="http://books:8989",
                api_key="k2",
                media_types=["books"],
                path_mappings=[PathPrefixMapping("/staging", str(tmp_path / "staging"))],
            ),
        ],
        adhoc_handoff=HarvesterAdhocConfig(
            mode=mode,
            per_media_mode={"music": AdhocHandoffMode.DISABLED},
            escalate_review_items=True,
        ),
    )
    return cfg


def test_multi_instance_domain_routing_and_staged_handoff(tmp_path: Path):
    cfg = _make_config(tmp_path)
    cfg.paths.staging_dir.mkdir(parents=True)
    movie_file = cfg.paths.staging_dir / "Solaris.1972.mkv"
    movie_file.write_bytes(b"\x1a\x45\xdf\xa3" + b"payload")

    movies_client = MagicMock()
    movies_client.submit_adhoc_intake.return_value = {
        "accepted": True,
        "media_server_notified": True,
    }
    books_client = MagicMock()

    outbox = DurableOutbox(cache_dir=cfg.paths.cache_dir)
    mgr = AdhocHandoffManager(
        config=cfg,
        clients={"harvester-movies": movies_client, "harvester-books": books_client},
        translators={
            "harvester-movies": PathTranslator(cfg.harvester.instances[0].path_mappings),
            "harvester-books": PathTranslator(cfg.harvester.instances[1].path_mappings),
        },
        handshakes={
            "harvester-movies": HandshakeResult(
                "harvester-movies", 1, enabled_media_types=["movies"]
            ),
            "harvester-books": HandshakeResult("harvester-books", 1, enabled_media_types=["books"]),
        },
        outbox=outbox,
    )

    asset = MediaAsset(
        path=movie_file,
        category=MediaCategory.VIDEO_MOVIE,
        raw_title=movie_file.name,
        clean_title="Solaris",
        extension=".mkv",
        file_size=movie_file.stat().st_size,
        year=1972,
    )

    result = mgr.handoff_staged_item(asset, dry_run=False)
    assert result.handled is True
    assert result.instance_id == "harvester-movies"
    assert result.media_server_notified is True
    assert not movie_file.exists()  # Moved into scanner-excluded handoff_dir
    handoff_dir = cfg.paths.staging_dir / ".harvester-handoff"
    assert handoff_dir.exists()
    staged_files = list(handoff_dir.rglob("Solaris.1972.mkv"))
    assert len(staged_files) == 1
    movies_client.submit_adhoc_intake.assert_called_once()
    sent_payload = movies_client.submit_adhoc_intake.call_args[0][0]
    assert sent_payload["disposition"] == "staged_for_import"
    assert sent_payload["files"][0]["path"].startswith("/staging/.harvester-handoff/")

    # Music is disabled via per_media_mode -> not handled (falls back to standalone)
    assert mgr.resolve_mode_and_instance("music") == (AdhocHandoffMode.DISABLED, None)
    # TV is not enabled on any instance -> not handled (falls back to standalone)
    assert mgr.resolve_mode_and_instance("tv") == (AdhocHandoffMode.STAGED_FOR_IMPORT, None)


def test_staged_handoff_buffers_in_outbox_when_harvester_offline(tmp_path: Path):
    cfg = _make_config(tmp_path)
    cfg.paths.staging_dir.mkdir(parents=True)
    book_file = cfg.paths.staging_dir / "Dune.epub"
    book_file.write_bytes(b"PK\x03\x04bookdata")

    books_client = MagicMock()
    books_client.submit_adhoc_intake.side_effect = HarvesterConnectionError("offline")
    outbox = DurableOutbox(cache_dir=cfg.paths.cache_dir)

    mgr = AdhocHandoffManager(
        config=cfg,
        clients={"harvester-movies": MagicMock(), "harvester-books": books_client},
        translators={
            "harvester-movies": PathTranslator(),
            "harvester-books": PathTranslator(),
        },
        handshakes={},
        outbox=outbox,
    )

    asset = MediaAsset(
        path=book_file,
        category=MediaCategory.BOOK_EBOOK,
        raw_title=book_file.name,
        clean_title="Dune",
        extension=".epub",
        file_size=book_file.stat().st_size,
        author="Frank Herbert",
    )

    result = mgr.handoff_staged_item(asset, dry_run=False)
    assert result.handled is True
    assert result.queued_in_outbox is True
    assert outbox.count() == 1
    # Prepared file stays in handoff_dir (NOT organized locally)
    assert len(list((cfg.paths.staging_dir / ".harvester-handoff").rglob("Dune.epub"))) == 1


def test_review_escalation_and_status_sync_including_reingest_no_terminal_sync(tmp_path: Path):
    cfg = _make_config(tmp_path)
    cfg.paths.review_dir = tmp_path / "review"
    movies_client = MagicMock()
    movies_client.submit_review_event.return_value = {"ok": True}
    movies_client.sync_review_status.return_value = {"ok": True}

    outbox = DurableOutbox(cache_dir=cfg.paths.cache_dir)
    mgr = AdhocHandoffManager(
        config=cfg,
        clients={"harvester-movies": movies_client, "harvester-books": MagicMock()},
        translators={
            "harvester-movies": PathTranslator(
                [PathPrefixMapping("/review", str(cfg.paths.review_dir))]
            ),
            "harvester-books": PathTranslator(),
        },
        handshakes={},
        outbox=outbox,
    )

    manifest = ReviewManifest(
        item_id="mystery_1234",
        created_at=datetime.now(UTC),
        original_path="mystery.mkv",
        is_directory=False,
        total_size_bytes=512,
        files=[
            UnrecognizedFile(relative_path=Path("mystery.mkv"), size_bytes=512, extension=".mkv")
        ],
        detected_category_hint="movie",
        failure_reasons=["Unrecognized media"],
        status=ReviewStatus.PENDING,
    )

    escalated = mgr.escalate_review_item(
        manifest=manifest,
        review_path=cfg.paths.review_dir / "mystery_1234",
        source_path=cfg.paths.staging_dir / "mystery.mkv",
    )
    assert escalated is True
    movies_client.submit_review_event.assert_called_once()
    ev_payload = movies_client.submit_review_event.call_args[0][0]
    assert ev_payload["review_item_id"] == "mystery_1234"
    assert ev_payload["review_path"] == "/review/mystery_1234"

    # REINGEST must NOT emit terminal sync
    assert mgr.sync_review_status(manifest, ReviewAction.REINGEST) is False
    movies_client.sync_review_status.assert_not_called()

    # ORGANIZE_NOW -> resolved
    assert mgr.sync_review_status(manifest, ReviewAction.ORGANIZE_NOW) is True
    assert movies_client.sync_review_status.call_args[0][1]["status"] == "resolved"

    # DISCARD -> dismissed (and buffers in outbox if offline)
    movies_client.sync_review_status.side_effect = HarvesterConnectionError("offline")
    assert mgr.sync_review_status(manifest, ReviewAction.DISCARD) is True
    assert outbox.count() == 1
    assert outbox.list_entries()[0].payload["status"] == "dismissed"
