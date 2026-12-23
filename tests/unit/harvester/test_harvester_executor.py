"""Unit tests for DelegatedJobExecutor and LeaseHeartbeatWorker."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

from media_cron.config import MediaCronConfig
from media_cron.harvester.executor import DelegatedJobExecutor, LeaseHeartbeatWorker
from media_cron.harvester.models import (
    DelegatedFailureCode,
    DelegatedFileMapping,
    DelegatedJobContext,
    DelegatedJobDirectives,
    HarvesterLeaseLostError,
    PathPrefixMapping,
    UpgradeExistingFile,
)
from media_cron.harvester.paths import PathTranslator
from media_cron.models import TransferMode
from media_cron.torrent.models import TorrentClientConfig
from media_cron.transfer.models import TransferDiskFullError

EBML_HEADER = b"\x1a\x45\xdf\xa3" + b"\x00" * 64


def _make_job(
    src_root: Path,
    dest_root: Path,
    file_mappings: list[DelegatedFileMapping],
    *,
    media_type: str = "movies",
    directives: DelegatedJobDirectives | None = None,
    upgrade_existing: list[UpgradeExistingFile] | None = None,
    recycle_bin: Path | None = None,
    metadata: dict | None = None,
) -> DelegatedJobContext:
    return DelegatedJobContext(
        job_id="job_01",
        instance_id="default",
        attempt=1,
        lease_token="lease_abc",
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=15),
        media_type=media_type,
        local_source_path=src_root,
        local_root_folder=dest_root,
        file_mappings=file_mappings,
        metadata=metadata or {"title": "Dune", "year": 2021},
        upgrade_existing_files=upgrade_existing or [],
        local_recycle_bin_path=recycle_bin,
        directives=directives or DelegatedJobDirectives(),
    )


def test_lease_heartbeat_worker_sets_fencing_on_409():
    client = MagicMock()
    client.heartbeat_job.side_effect = HarvesterLeaseLostError("superseded")

    worker = LeaseHeartbeatWorker(
        client=client,
        job_id="job_01",
        lease_token="lease_abc",
        interval_seconds=0.02,
    )
    worker.start()
    try:
        assert worker.lease_lost.wait(timeout=1.0) is True
    finally:
        worker.stop()


def test_delegated_movie_job_cleans_junk_validates_and_transfers(tmp_path: Path):
    src = tmp_path / "downloads" / "Dune.2021"
    src.mkdir(parents=True)
    video = src / "Dune.2021.mkv"
    video.write_bytes(EBML_HEADER + b"video-data")
    junk = src / "release.nfo"
    junk.write_text("nfo clutter", encoding="utf-8")
    sample = src / "dune.sample.mkv"
    sample.write_bytes(EBML_HEADER + b"tiny")

    lib = tmp_path / "library"
    lib.mkdir()

    cfg = MediaCronConfig()
    cfg.paths.staging_dir = tmp_path / "staging"
    cfg.transfer.strategy = "builtin"  # type: ignore[assignment]

    job = _make_job(
        src_root=src,
        dest_root=lib,
        file_mappings=[DelegatedFileMapping("Dune.2021.mkv", "Movies/Dune (2021)/Dune (2021).mkv")],
        directives=DelegatedJobDirectives(
            verify_integrity=True,
            clean_junk_and_samples=True,
            transfer_mode=TransferMode.COPY,
            preserve_seeding=False,
        ),
    )

    translator = PathTranslator([PathPrefixMapping("/media", str(lib))])
    executor = DelegatedJobExecutor(config=cfg)
    outcome = executor.execute(job, translator=translator, client=None)

    assert outcome.success is True
    dest_file = lib / "Movies/Dune (2021)/Dune (2021).mkv"
    assert dest_file.exists()
    assert dest_file.read_bytes() == video.read_bytes()
    assert not junk.exists()
    assert not sample.exists()
    assert len(outcome.purged_files) == 2
    assert (
        outcome.imported_files[0]["destination_path"] == "/media/Movies/Dune (2021)/Dune (2021).mkv"
    )


def test_corrupt_container_returns_corrupt_failure_code(tmp_path: Path):
    src = tmp_path / "downloads"
    src.mkdir()
    bad_mkv = src / "Broken.mkv"
    bad_mkv.write_bytes(b"NOT_EBML_HEADER_1234567890")
    lib = tmp_path / "library"
    lib.mkdir()

    cfg = MediaCronConfig()
    job = _make_job(
        src_root=src,
        dest_root=lib,
        file_mappings=[DelegatedFileMapping("Broken.mkv", "Movies/Broken.mkv")],
    )
    executor = DelegatedJobExecutor(config=cfg)
    outcome = executor.execute(job, translator=PathTranslator(), client=None)

    assert outcome.success is False
    assert outcome.failure_code == DelegatedFailureCode.CORRUPT_CONTAINER
    assert not (lib / "Movies/Broken.mkv").exists()


def test_upgrade_recycle_bin_swap_and_rollback(tmp_path: Path):
    src = tmp_path / "downloads"
    src.mkdir()
    new_file = src / "Dune.2160p.mkv"
    new_file.write_bytes(EBML_HEADER + b"new-4k-payload")

    lib = tmp_path / "library"
    old_dir = lib / "Movies" / "Dune (2021)"
    old_dir.mkdir(parents=True)
    old_file = old_dir / "Dune (2021) [720p].mkv"
    old_file.write_bytes(EBML_HEADER + b"old-720p-payload")

    recycle = tmp_path / "recycle"
    recycle.mkdir()

    cfg = MediaCronConfig()
    job = _make_job(
        src_root=src,
        dest_root=lib,
        file_mappings=[
            DelegatedFileMapping("Dune.2160p.mkv", "Movies/Dune (2021)/Dune (2021) [2160p].mkv")
        ],
        upgrade_existing=[
            UpgradeExistingFile(old_file, "/media/Movies/Dune (2021)/Dune (2021) [720p].mkv")
        ],
        recycle_bin=recycle,
        directives=DelegatedJobDirectives(transfer_mode=TransferMode.COPY),
    )

    executor = DelegatedJobExecutor(config=cfg)
    outcome = executor.execute(job, translator=PathTranslator(), client=None)

    assert outcome.success is True
    assert not old_file.exists()
    recycled_target = recycle / "Movies" / "Dune (2021)" / "Dune (2021) [720p].mkv"
    assert recycled_target.exists()
    assert (
        lib / "Movies/Dune (2021)/Dune (2021) [2160p].mkv"
    ).read_bytes() == new_file.read_bytes()
    assert len(outcome.recycled_files) == 1


def test_enospc_maps_to_retryable_disk_full(tmp_path: Path):
    src = tmp_path / "downloads"
    src.mkdir()
    movie = src / "Big.mkv"
    movie.write_bytes(EBML_HEADER + b"0123456789abcdef")
    lib = tmp_path / "library"
    lib.mkdir()

    cfg = MediaCronConfig()
    mock_tx = MagicMock()
    mock_tx.copy.side_effect = TransferDiskFullError("No space left on device")

    job = _make_job(
        src_root=src,
        dest_root=lib,
        file_mappings=[DelegatedFileMapping("Big.mkv", "Movies/Big.mkv")],
        directives=DelegatedJobDirectives(transfer_mode=TransferMode.COPY),
    )
    executor = DelegatedJobExecutor(config=cfg, transfer_executor=mock_tx)
    outcome = executor.execute(job, translator=PathTranslator(), client=None)

    assert outcome.success is False
    assert outcome.failure_code == DelegatedFailureCode.DISK_FULL
    assert outcome.retryable is True


def test_book_conversion_changes_extension_and_injects_metadata(tmp_path: Path):
    src = tmp_path / "downloads"
    src.mkdir()
    txt_book = src / "Foundation.txt"
    txt_book.write_text("Chapter 1\nThe Psychohistorians.\n", encoding="utf-8")
    lib = tmp_path / "library"
    lib.mkdir()

    cfg = MediaCronConfig()
    cfg.books.conversion.preferred_engine = "python_fallback"
    job = _make_job(
        src_root=src,
        dest_root=lib,
        media_type="books",
        file_mappings=[DelegatedFileMapping("Foundation.txt", "Books/Isaac Asimov/Foundation.txt")],
        metadata={"title": "Foundation", "author": "Isaac Asimov", "udc_code": "82-311.9"},
        directives=DelegatedJobDirectives(
            verify_integrity=True,
            transfer_mode=TransferMode.COPY,
            ebook_convert_epub=True,
            ebook_inject_opf_udc=True,
        ),
    )

    executor = DelegatedJobExecutor(config=cfg)
    outcome = executor.execute(job, translator=PathTranslator(), client=None)

    assert outcome.success is True
    dest_epub = lib / "Books/Isaac Asimov/Foundation.epub"
    assert dest_epub.exists()
    assert outcome.imported_files[0]["original_format"] == "txt"
    assert outcome.imported_files[0]["converted_format"] == "epub"


def test_sha256_resume_bypasses_redundant_destination_transfer(tmp_path: Path):
    src = tmp_path / "downloads"
    src.mkdir()
    payload = EBML_HEADER + b"identical-media-payload"
    src_file = src / "Movie.mkv"
    src_file.write_bytes(payload)

    lib = tmp_path / "library"
    dest_file = lib / "Movies/Movie.mkv"
    dest_file.parent.mkdir(parents=True)
    dest_file.write_bytes(payload)

    cfg = MediaCronConfig()
    job = _make_job(
        src_root=src,
        dest_root=lib,
        file_mappings=[DelegatedFileMapping("Movie.mkv", "Movies/Movie.mkv")],
        directives=DelegatedJobDirectives(transfer_mode=TransferMode.COPY),
    )
    executor = DelegatedJobExecutor(config=cfg)
    outcome = executor.execute(job, translator=PathTranslator(), client=None)

    assert outcome.success is True
    assert executor.verifier.summary.transfers_bypassed == 1
    assert executor.verifier.summary.bytes_saved == len(payload)


def test_delegated_seeding_relocation_uses_matching_torrent_profile(tmp_path: Path, monkeypatch):
    src = tmp_path / "downloads"
    src.mkdir()
    movie = src / "Seeded.mkv"
    movie.write_bytes(EBML_HEADER + b"seeded-payload")
    lib = tmp_path / "library"
    lib.mkdir()
    seed_dir = tmp_path / "seeding"
    seed_dir.mkdir()

    cfg = MediaCronConfig()
    cfg.paths.seed_dir = seed_dir
    cfg.active_torrent_client = "qbittorrent"
    cfg.torrent_clients["qbittorrent"] = TorrentClientConfig(client_type="qbittorrent")

    mock_client = MagicMock()
    mock_client.relocate_storage.return_value = True
    mock_client.apply_completion_state.return_value = True

    from media_cron.torrent.base import TorrentClientRegistry

    monkeypatch.setattr(TorrentClientRegistry, "create_client", lambda _cfg: mock_client)

    job = _make_job(
        src_root=src,
        dest_root=lib,
        file_mappings=[DelegatedFileMapping("Seeded.mkv", "Movies/Seeded.mkv")],
        directives=DelegatedJobDirectives(
            transfer_mode=TransferMode.COPY,
            seeding_relocate=True,
            torrent_client_profile="qbittorrent",
            torrent_info_hash="deadbeef1234",
            seeding_target_location=seed_dir,
            completion_tag="harvester-done",
            completion_category="seeding",
            pause_after_process=True,
        ),
    )

    executor = DelegatedJobExecutor(config=cfg)
    outcome = executor.execute(job, translator=PathTranslator(), client=None)

    assert outcome.success is True
    assert outcome.torrent_relocated is True
    mock_client.relocate_storage.assert_called_once_with("deadbeef1234", seed_dir)
    mock_client.apply_completion_state.assert_called_once_with(
        info_hash="deadbeef1234",
        tag="harvester-done",
        category="seeding",
        pause=True,
    )
    # Keep flake/time import used cleanly
    assert time.time() > 0
