"""End-to-end integration tests for Media-Harvester integration across US1-US6."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from media_cron.config import MediaCronConfig
from media_cron.harvester.coordinator import HarvesterCoordinator
from media_cron.harvester.listener import (
    HarvesterWebhookServer,
    compute_webhook_signature,
    run_polling_worker,
)
from media_cron.harvester.models import (
    AdhocHandoffMode,
    HarvesterAdhocConfig,
    HarvesterDeconflictionConfig,
    HarvesterInstanceConfig,
    HarvesterIntegrationConfig,
    HarvesterListenerConfig,
    PathPrefixMapping,
)
from media_cron.models import EXIT_PARTIAL_OR_LOCKED, EXIT_SUCCESS
from media_cron.pipeline import Pipeline
from media_cron.review.manager import ReviewManager
from media_cron.review.models import ReviewAction, UserAnnotation
from media_cron.torrent.base import TorrentClientRegistry
from media_cron.torrent.models import TorrentClientConfig, TorrentItem, TorrentState

EBML_HEADER = b"\x1a\x45\xdf\xa3" + b"\x00" * 64


class InProcessHarvesterServer:
    """In-process Protocol v1 Media-Harvester mock server recording all calls."""

    def __init__(
        self,
        *,
        instance_id: str = "harvester-01",
        enabled_media_types: list[str] | None = None,
        delegated_media_types: list[str] | None = None,
    ) -> None:
        self.instance_id = instance_id
        self.enabled_media_types = enabled_media_types or ["movies", "tv", "books"]
        self.delegated_media_types = delegated_media_types or ["movies", "books"]
        self.pending_jobs: list[dict[str, Any]] = []
        self.managed_categories: list[str] = []
        self.active_hashes: list[str] = []
        self.completions: list[dict[str, Any]] = []
        self.failures: list[dict[str, Any]] = []
        self.adhoc_intakes: list[dict[str, Any]] = []
        self.review_events: list[dict[str, Any]] = []
        self.review_status_updates: list[dict[str, Any]] = []
        self.heartbeats: list[dict[str, Any]] = []
        self.offline = False
        self.fail_callbacks = False
        self.adhoc_notifies_media_server = True

        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def _send(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                if parent.offline:
                    self._send(503, {"error": "offline"})
                    return
                if self.path.endswith("/handshake"):
                    self._send(
                        200,
                        {
                            "instance_id": parent.instance_id,
                            "protocol_version": 1,
                            "harvester_version": "0.5.0",
                            "enabled_media_types": parent.enabled_media_types,
                            "delegated_media_types": parent.delegated_media_types,
                            "default_lease_seconds": 900,
                        },
                    )
                    return
                if self.path.endswith("/managed-downloads"):
                    self._send(
                        200,
                        {
                            "managed_categories": parent.managed_categories,
                            "active_hashes": parent.active_hashes,
                            "managed_source_paths": [],
                        },
                    )
                    return
                self._send(404, {"error": "not found"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                body = json.loads(raw.decode("utf-8")) if raw else {}

                if parent.offline:
                    self._send(503, {"error": "offline"})
                    return

                if self.path.endswith("/workers/heartbeat"):
                    parent.heartbeats.append(body)
                    self._send(200, {"ok": True})
                    return
                if self.path.endswith("/jobs/claim"):
                    if body.get("dry_run"):
                        self._send(200, {"jobs": list(parent.pending_jobs)})
                    else:
                        max_n = int(body.get("max_jobs", 10))
                        claimed = parent.pending_jobs[:max_n]
                        parent.pending_jobs = parent.pending_jobs[max_n:]
                        self._send(200, {"jobs": claimed})
                    return
                if self.path.endswith("/complete"):
                    if parent.fail_callbacks:
                        self._send(503, {"error": "callback outage"})
                        return
                    parent.completions.append(body)
                    self._send(200, {"ok": True})
                    return
                if self.path.endswith("/fail"):
                    if parent.fail_callbacks:
                        self._send(503, {"error": "callback outage"})
                        return
                    parent.failures.append(body)
                    self._send(200, {"ok": True})
                    return
                if self.path.endswith("/adhoc-intake"):
                    parent.adhoc_intakes.append(body)
                    self._send(
                        200,
                        {
                            "ok": True,
                            "media_server_notified": parent.adhoc_notifies_media_server,
                        },
                    )
                    return
                if self.path.endswith("/review-events"):
                    parent.review_events.append(body)
                    self._send(200, {"ok": True})
                    return
                if "/review-events/" in self.path and self.path.endswith("/status"):
                    parent.review_status_updates.append({"path": self.path, **body})
                    self._send(200, {"ok": True})
                    return
                self._send(404, {"error": "not found"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_standalone_disabled_makes_zero_harvester_calls(tmp_path: Path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    (src / "Arrival.2016.1080p.mkv").write_bytes(EBML_HEADER + b"movie")
    dest = tmp_path / "lib"
    dest.mkdir()

    cfg = MediaCronConfig()
    cfg.paths.source_dir = src
    cfg.paths.staging_dir = tmp_path / "staging"
    cfg.paths.destination_dir = dest
    cfg.general.mode = "copy"
    assert cfg.harvester.enabled is False

    import urllib.request

    def _forbid_http(*_args, **_kwargs):
        raise AssertionError("HTTP call must not be made when harvester.enabled=false")

    monkeypatch.setattr(urllib.request, "urlopen", _forbid_http)

    summary = Pipeline(config=cfg).run()
    assert summary.exit_code == EXIT_SUCCESS
    assert summary.processed_count == 1
    assert summary.harvester_summary is None


def test_us1_delegated_job_dry_run_live_and_zero_duplicate_rescan(tmp_path: Path, monkeypatch):
    srv = InProcessHarvesterServer()
    try:
        dl = tmp_path / "downloads" / "Dune.2021"
        dl.mkdir(parents=True)
        (dl / "Dune.2021.mkv").write_bytes(EBML_HEADER + b"dune-bytes")
        lib = tmp_path / "library"
        lib.mkdir()

        srv.pending_jobs.append(
            {
                "job_id": "job_dune_1",
                "attempt": 1,
                "lease_token": "tok_dune",
                "media_type": "movies",
                "source": {"source_path": "/downloads/Dune.2021"},
                "destination": {
                    "root_folder": "/media",
                    "file_mappings": [
                        {
                            "source_relative_path": "Dune.2021.mkv",
                            "destination_relative_path": "Movies/Dune (2021)/Dune (2021).mkv",
                            "media_role": "primary",
                        }
                    ],
                },
                "directives": {
                    "verify_integrity": True,
                    "transfer_mode": "copy",
                    "suppress_media_server_notify": True,
                },
            }
        )

        cfg = MediaCronConfig()
        cfg.paths.staging_dir = tmp_path / "staging"
        cfg.paths.cache_dir = tmp_path / "cache"
        cfg.video.enabled = True
        cfg.video.media_server.enabled = True
        cfg.harvester = HarvesterIntegrationConfig(
            enabled=True,
            instances=[
                HarvesterInstanceConfig(
                    id="default",
                    url=srv.url,
                    api_key="mh_key",
                    max_retries=0,
                    path_mappings=[
                        PathPrefixMapping("/downloads", str(tmp_path / "downloads")),
                        PathPrefixMapping("/media", str(lib)),
                    ],
                )
            ],
        )

        # Ensure Jellyfin/Emby/Plex client is never called
        from media_cron.metadata import media_servers

        ms_spy = MagicMock()
        monkeypatch.setattr(media_servers, "get_media_server_client", ms_spy)

        # Dry-run: previews job without claiming or writing files
        dry = Pipeline(config=cfg, harvester_only=True).run(dry_run=True)
        assert dry.exit_code == EXIT_SUCCESS
        assert len(srv.pending_jobs) == 1
        assert not (lib / "Movies/Dune (2021)/Dune (2021).mkv").exists()

        # Live execution
        live = Pipeline(config=cfg, harvester_only=True).run(dry_run=False)
        assert live.exit_code == EXIT_SUCCESS
        assert live.harvester_summary.jobs_claimed == 1
        assert live.harvester_summary.jobs_completed == 1
        assert live.harvester_summary.media_server_rescans_suppressed == 1
        assert (lib / "Movies/Dune (2021)/Dune (2021).mkv").exists()
        assert len(srv.completions) == 1
        assert srv.completions[0]["idempotency_key"] == "complete:job_dune_1:1"
        ms_spy.assert_not_called()
    finally:
        srv.close()


def test_us2_deconfliction_fail_closed_exit_1_and_outbox_replay(tmp_path: Path, monkeypatch):
    srv = InProcessHarvesterServer()
    try:
        dl = tmp_path / "downloads"
        dl.mkdir()
        harvester_mkv = dl / "HarvesterMovie.2022.mkv"
        harvester_mkv.write_bytes(EBML_HEADER + b"harvester-owned")
        unmanaged_mkv = dl / "UnmanagedMovie.2023.mkv"
        unmanaged_mkv.write_bytes(EBML_HEADER + b"unmanaged-owned")

        lib = tmp_path / "library"
        lib.mkdir()

        srv.managed_categories = ["harvester-movies"]
        srv.active_hashes = ["hash_harvester_1"]

        mock_qb = MagicMock()
        mock_qb.test_connection.return_value = True
        mock_qb.relocate_storage.return_value = True
        mock_qb.apply_completion_state.return_value = True
        mock_qb.list_completed_torrents.return_value = [
            TorrentItem(
                info_hash="hash_harvester_1",
                name="HarvesterMovie.2022.mkv",
                total_size=harvester_mkv.stat().st_size,
                progress=1.0,
                state=TorrentState.SEEDING,
                save_path=str(dl),
                content_path=str(harvester_mkv),
                category="harvester-movies",
            ),
            TorrentItem(
                info_hash="hash_unmanaged_2",
                name="UnmanagedMovie.2023.mkv",
                total_size=unmanaged_mkv.stat().st_size,
                progress=1.0,
                state=TorrentState.SEEDING,
                save_path=str(dl),
                content_path=str(unmanaged_mkv),
                category="personal",
            ),
        ]
        monkeypatch.setattr(TorrentClientRegistry, "create_client", lambda _cfg: mock_qb)

        cfg = MediaCronConfig()
        cfg.paths.staging_dir = tmp_path / "staging"
        cfg.paths.destination_dir = lib
        cfg.paths.cache_dir = tmp_path / "cache"
        cfg.general.mode = "copy"
        cfg.active_torrent_client = "qbittorrent"
        cfg.torrent_clients["qbittorrent"] = TorrentClientConfig(client_type="qbittorrent")
        cfg.harvester = HarvesterIntegrationConfig(
            enabled=True,
            instances=[
                HarvesterInstanceConfig(id="default", url=srv.url, api_key="k", max_retries=0)
            ],
            deconfliction=HarvesterDeconflictionConfig(enabled=True, fail_closed=True),
        )

        # 1. Online deconfliction skips Harvester torrent and processes unmanaged torrent
        res1 = Pipeline(config=cfg).run(dry_run=False)
        assert res1.exit_code == EXIT_SUCCESS
        assert res1.harvester_summary.torrents_skipped_deconfliction == 1
        assert (lib / "Movies/UnmanagedMovie (2023)/UnmanagedMovie (2023).mkv").exists()
        assert not (lib / "Movies/HarvesterMovie (2022)/HarvesterMovie (2022).mkv").exists()

        # 2. Outage with no cache -> fail-closed skips ALL torrents & combined run returns exit code 1
        cache_file = cfg.paths.cache_dir / "harvester" / "deconfliction" / "default.json"
        cache_file.unlink()
        srv.offline = True
        local_src = tmp_path / "local_dir"
        local_src.mkdir()
        (local_src / "LocalFilm.2020.mkv").write_bytes(EBML_HEADER + b"local-film")
        cfg.paths.source_dir = local_src
        cfg.hybrid_ingest = True

        res2 = Pipeline(config=cfg).run(dry_run=False)
        assert res2.exit_code == EXIT_PARTIAL_OR_LOCKED
        assert res2.harvester_summary.instances_unreachable == 1
        assert (lib / "Movies/LocalFilm (2020)/LocalFilm (2020).mkv").exists()

        # 3. Callback outage buffers in outbox and replays FIFO on recovery
        srv.offline = False
        srv.fail_callbacks = True
        job_src = tmp_path / "job_src"
        job_src.mkdir()
        (job_src / "ReplayFilm.2024.mkv").write_bytes(EBML_HEADER + b"replay-payload")
        srv.pending_jobs.append(
            {
                "job_id": "job_outbox_1",
                "attempt": 1,
                "lease_token": "tok_out",
                "media_type": "movies",
                "source": {"source_path": str(job_src)},
                "destination": {
                    "root_folder": str(lib),
                    "file_mappings": [
                        {
                            "source_relative_path": "ReplayFilm.2024.mkv",
                            "destination_relative_path": "Movies/ReplayFilm (2024)/ReplayFilm (2024).mkv",
                        }
                    ],
                },
                "directives": {"transfer_mode": "copy"},
            }
        )
        res3 = Pipeline(config=cfg, harvester_only=True).run(dry_run=False)
        assert res3.harvester_summary.outbox_pending == 1
        assert len(srv.completions) == 0

        # Recover Harvester -> next sync replays outbox FIFO
        srv.fail_callbacks = False
        res4 = Pipeline(config=cfg, harvester_only=True).run(dry_run=False)
        assert res4.exit_code == EXIT_SUCCESS
        assert res4.harvester_summary.outbox_replayed == 1
        assert res4.harvester_summary.outbox_pending == 0
        assert len(srv.completions) == 1
        assert srv.completions[0]["idempotency_key"] == "complete:job_outbox_1:1"
    finally:
        srv.close()


def test_us4_us5_adhoc_handoff_non_rescan_and_review_escalation_sync(tmp_path: Path):
    srv = InProcessHarvesterServer(enabled_media_types=["movies"], delegated_media_types=[])
    try:
        src = tmp_path / "incoming"
        src.mkdir()
        (src / "Stalker.1979.1080p.mkv").write_bytes(EBML_HEADER + b"stalker-data")
        (src / "unknown_blob.xyz").write_bytes(b"unrecognized-random-bytes-123456")

        lib = tmp_path / "library"
        lib.mkdir()
        review_dir = tmp_path / "review"

        cfg = MediaCronConfig()
        cfg.paths.source_dir = src
        cfg.paths.staging_dir = tmp_path / "staging"
        cfg.paths.destination_dir = lib
        cfg.paths.review_dir = review_dir
        cfg.paths.cache_dir = tmp_path / "cache"
        cfg.general.mode = "move"
        cfg.harvester = HarvesterIntegrationConfig(
            enabled=True,
            instances=[
                HarvesterInstanceConfig(id="default", url=srv.url, api_key="k", max_retries=0)
            ],
            adhoc_handoff=HarvesterAdhocConfig(
                mode=AdhocHandoffMode.STAGED_FOR_IMPORT,
                escalate_review_items=True,
            ),
        )

        # Run 1: movie handed off to .harvester-handoff, unknown staged to review_dir + escalated
        res1 = Pipeline(config=cfg).run(dry_run=False)
        assert res1.exit_code == EXIT_SUCCESS
        assert res1.harvester_summary.adhoc_items_submitted == 1
        assert res1.harvester_summary.review_events_escalated == 1
        assert len(srv.adhoc_intakes) == 1
        assert len(srv.review_events) == 1
        assert not (lib / "Movies/Stalker (1979)/Stalker (1979).mkv").exists()

        # Run 2: subsequent run MUST NOT re-scan or re-submit files waiting in .harvester-handoff
        res2 = Pipeline(config=cfg).run(dry_run=False)
        assert res2.exit_code == EXIT_SUCCESS
        assert len(srv.adhoc_intakes) == 1  # Unchanged!

        # Resolve review item locally -> syncs 'resolved' status to Media-Harvester
        review_mgr = ReviewManager(review_dir)
        pending = review_mgr.list_items()
        assert len(pending) == 1
        review_mgr.resolve_item(
            item_id=pending[0].item_id,
            annotation=UserAnnotation(category="movie", title="Mystery Film", year=1980),
            action=ReviewAction.ORGANIZE_NOW,
            config=cfg,
        )
        assert len(srv.review_status_updates) == 1
        assert srv.review_status_updates[0]["status"] == "resolved"
    finally:
        srv.close()


def test_us3_and_us6_webhook_burst_worker_and_multi_instance_fleet(tmp_path: Path):
    movies_srv = InProcessHarvesterServer(
        instance_id="harvester-movies",
        enabled_media_types=["movies"],
        delegated_media_types=["movies"],
    )
    books_srv = InProcessHarvesterServer(
        instance_id="harvester-books",
        enabled_media_types=["books"],
        delegated_media_types=["books"],
    )
    try:
        lib_movies = tmp_path / "lib_movies"
        lib_books = tmp_path / "lib_books"
        lib_movies.mkdir()
        lib_books.mkdir()

        dl_m = tmp_path / "dl_movies"
        dl_m.mkdir()
        (dl_m / "Heat.1995.mkv").write_bytes(EBML_HEADER + b"heat-data")

        movies_srv.pending_jobs.append(
            {
                "job_id": "job_heat",
                "attempt": 1,
                "lease_token": "tok_heat",
                "media_type": "movies",
                "source": {"source_path": "/m_dl"},
                "destination": {
                    "root_folder": "/m_lib",
                    "file_mappings": [
                        {
                            "source_relative_path": "Heat.1995.mkv",
                            "destination_relative_path": "Heat (1995)/Heat (1995).mkv",
                        }
                    ],
                },
                "directives": {"transfer_mode": "copy"},
            }
        )

        cfg = MediaCronConfig()
        cfg.paths.staging_dir = tmp_path / "staging"
        cfg.paths.cache_dir = tmp_path / "cache"
        cfg.harvester = HarvesterIntegrationConfig(
            enabled=True,
            worker_id="fleet-worker",
            instances=[
                HarvesterInstanceConfig(
                    id="harvester-movies",
                    url=movies_srv.url,
                    api_key="key_movies",
                    media_types=["movies"],
                    max_retries=0,
                    path_mappings=[
                        PathPrefixMapping("/m_dl", str(dl_m)),
                        PathPrefixMapping("/m_lib", str(lib_movies)),
                    ],
                ),
                HarvesterInstanceConfig(
                    id="harvester-books",
                    url=books_srv.url,
                    api_key="key_books",
                    media_types=["books"],
                    max_retries=0,
                    path_mappings=[PathPrefixMapping("/b_lib", str(lib_books))],
                ),
            ],
            listener=HarvesterListenerConfig(
                host="127.0.0.1",
                port=0,
                webhook_secret="whsec_fleet",
                poll_interval_seconds=60,
            ),
        )

        # Multi-instance test_instances diagnostic
        coord = HarvesterCoordinator(config=cfg)
        test_res = coord.test_instances()
        assert test_res["ok"] is True
        assert len(test_res["instances"]) == 2

        # Webhook listener triggers drain and completes delegated job within 2s
        done_evt = threading.Event()

        def _drain(inst_id: str | None) -> None:
            HarvesterCoordinator(config=cfg).sync(instance_id=inst_id, dry_run=False)
            done_evt.set()

        wh_srv = HarvesterWebhookServer(
            config=cfg.harvester.listener,
            worker_id=cfg.harvester.worker_id,
            drain_callback=_drain,
        )
        wh_srv.start_background()
        try:
            import urllib.request

            body = json.dumps({"instance_id": "harvester-movies"}).encode("utf-8")
            ts = str(int(time.time()))
            sig = compute_webhook_signature("whsec_fleet", ts, body)
            req = urllib.request.Request(
                f"http://127.0.0.1:{wh_srv.port}/hooks/harvester",
                data=body,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-Harvester-Timestamp": ts,
                    "X-Harvester-Signature": sig,
                    "X-Harvester-Event": "media_cron.job_available",
                },
            )
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                assert resp.status == 202
            assert done_evt.wait(timeout=2.0) is True
            assert (lib_movies / "Heat (1995)/Heat (1995).mkv").exists()
            assert len(movies_srv.completions) == 1
        finally:
            wh_srv.stop()

        # Continuous polling worker exits cleanly on stop_event
        stop_evt = threading.Event()
        poll_count = 0

        def _poll() -> None:
            nonlocal poll_count
            poll_count += 1
            stop_evt.set()

        run_polling_worker(poll_callback=_poll, poll_interval_seconds=1, stop_event=stop_evt)
        assert poll_count == 1
    finally:
        movies_srv.close()
        books_srv.close()
