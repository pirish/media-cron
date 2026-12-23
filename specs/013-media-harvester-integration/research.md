# Phase 0 Research: Media-Harvester Integration & Delegated Worker Mode

**Feature**: `013-media-harvester-integration`
**Date**: 2026-12-22
**Spec**: [spec.md](spec.md)

This document resolves architectural, transport, concurrency, persistence, and safety design decisions for integrating **Media-Cron** with **Media-Harvester** while maintaining 100% standalone independence and zero new third-party runtime dependencies.

---

## 1. Zero-Dependency HTTP Client & Retry Transport

- **Decision**: Implement `HarvesterHttpClient` (`media_cron/harvester/client.py`) strictly using Python 3.11+ standard library modules (`urllib.request`, `urllib.error`, `ssl`, `json`, `time`, `socket`, `http.client`).
- **Rationale**:
  - Satisfies Constitution Principle I & Out of Scope ("zero third-party HTTP client or web server framework dependencies").
  - Matches existing Media-Cron network adapters (`media_cron/torrent/clients/qbittorrent.py`, `media_cron/metadata/media_servers/`).
  - Supports custom `ssl.SSLContext` when `verify_tls: false` is configured for self-signed homelab certs, while defaulting to `ssl.create_default_context()` (`verify_tls: true`).
  - Retry policy: exponential backoff (`0.5s`, `1.0s`, `2.0s`, capped) on HTTP `429`, `502`, `503`, `504`, `urllib.error.URLError`, `TimeoutError`, and `OSError` (default `3` retries). Non-retryable `400`, `401`, `403`, `404`, `409`, `422` fail immediately; `426 Upgrade Required` raises `HarvesterProtocolMismatchError` mapped to `EXIT_CONFIG_ERROR (2)`.
- **Alternatives Considered**:
  - `httpx` / `requests`: Rejected because adding third-party HTTP dependencies violates the spec Out of Scope and bloats the minimal container runtime.

---

## 2. Background Lease Heartbeat & `409 Conflict` Lease Fencing

- **Decision**: During delegated job execution (`DelegatedJobExecutor`), run a daemon `threading.Thread` (`LeaseHeartbeatWorker`) guarded by a `threading.Event` stop signal and a shared `lease_lost: threading.Event` flag.
- **Rationale**:
  - Multi-gigabyte transfers over NFS/SMB can run for several minutes; sending `POST /jobs/{job_id}/heartbeat` every `max(60, lease_seconds // 2)` seconds keeps leases alive without blocking file transfer subprocesses.
  - If a heartbeat receives HTTP `409 Conflict`, `lease_lost.set()` triggers immediately. Between discrete phases (integrity check -> cleanup -> conversion -> Recycle Bin swap -> transfer -> torrent relocation -> completion callback) and via subprocess cancellation check, the executor halts cleanly without mutating committed destination files and without queuing a completion/failure callback in the outbox.
  - Using `threading.Event.wait(timeout)` allows instant clean shutdown (<10 ms) when the job finishes.
- **Alternatives Considered**:
  - `asyncio` event loop: Rejected because `Pipeline`, `FileTransferExecutor`, `StagingLock`, and `Typer` CLI commands are synchronous; introducing an async runtime would complicate lock handling and testing.

---

## 3. Atomic Upgrade Recycle Bin Swap Semantics

- **Decision**: For delegated jobs specifying `upgrade_existing_files` and `recycle_bin_path`, execute a safe 3-step swap per destination file:
  1. Transfer the new file to a temporary hidden sibling (`<dest_dir>/.media-cron-upgrade-<uuid>.tmp`) or verify destination integrity via `TransferVerifier`.
  2. Move each `existing_path` listed in `upgrade_existing_files` into `<recycle_bin_path>/<rel_path_from_root_folder>` (using `FileTransferExecutor.move`), recording `(original_path, recycled_path)` in a rollback stack.
  3. Atomically promote the temporary upgraded file to final `destination_path` (`os.replace`). If step 2 or step 3 fails, roll back any already-recycled files back to their original paths and purge the temporary file so the library is never left without a playable file.
- **Rationale**:
  - Directly satisfies Edge Cases ("falling back safely without destroying the old file if the transfer of the new file fails") and Constitution Principle III (Idempotency & Failure Resilience).
  - Preserves relative folder hierarchy beneath `destination.root_folder` inside `recycle_bin_path`.
- **Alternatives Considered**:
  - Moving old files to Recycle Bin before copying the new file: Rejected because a disk-full or I/O error mid-transfer could leave the destination without the original file if rollback fails.

---

## 4. Durable Local State Layout (`paths.cache_dir`) & Outbox Pruning

- **Decision**: Introduce top-level `paths.cache_dir` (YAML `paths.cache_dir`, env `MEDIA_CRON_CACHE_DIR`, default `~/.media-cron/cache`, container default `ENV MEDIA_CRON_CACHE_DIR=/cache` in `Dockerfile`), storing Harvester state under `<paths.cache_dir>/harvester/`:
  - `<paths.cache_dir>/harvester/deconfliction/<instance_id>.json`
  - `<paths.cache_dir>/harvester/outbox/<epoch_ms>_<entry_id>.json`
- **Outbox Expiry & Bounds**:
  - Entries are written atomically via `.tmp` + `os.replace()`.
  - Drained in lexicographical FIFO order (`<epoch_ms>_<entry_id>.json`) before claiming new delegated jobs.
  - Removed immediately on HTTP `2xx` or terminal client rejection (`400`, `404`, `409`, `422`).
  - Retained with incremented `attempts` and updated `last_error` on `5xx`, `429`, or connection errors.
  - Entries older than `harvester.outbox.max_age_hours` (default `168` hours = 7 days) are expired and removed with a structured `WARNING` log (and counted in telemetry) to guarantee bounded disk usage on `/cache`.
- **Rationale**:
  - Aligns with Clarification #5, Constitution Principle V, and existing Helm/Docker `/cache` PVC mounts while leaving existing per-domain `.media-cron-cache/*.json` paths 100% backward-compatible.
- **Alternatives Considered**:
  - SQLite database in `/cache`: Rejected to avoid SQLite locking quirks on NFS/SMB-backed Kubernetes RWX PVCs; atomic JSON-per-entry files are POSIX-safe, trivially inspectable via `harvester status`, and match `ReviewManager`'s proven manifest pattern.

---

## 5. Multi-Instance Fleet Routing & Tie-Breaking Rules

- **Decision**: Support both single-instance shorthand (`harvester.url` + `harvester.api_key`) and multi-instance fleet list (`harvester.instances: [...]`), rejecting configs that specify both with `EXIT_CONFIG_ERROR (2)`.
  - **Domain discovery**: For each instance, effective domains equal explicit `instance.media_types` if non-empty, otherwise auto-discovered from `GET /handshake` (`delegated_media_types` for job claiming; `enabled_media_types` for ad-hoc intake and review escalations).
  - **Overlapping domain tie-breaking**:
    - For delegated job claiming: poll every instance whose `delegated_media_types` (or explicit `media_types`) is non-empty, bounded per instance by `max_jobs_per_run`.
    - For ad-hoc intake and review escalations (single target required): prefer an instance with an explicit `media_types` match first; if multiple instances still match the same domain, select the first-configured instance in YAML order and log a `WARNING` noting the duplicate domain assignment.
  - **Deconfliction aggregation**: Union `managed_categories`, `active_hashes`, and `managed_source_paths` across **all** configured instances. If any instance is unreachable and lacks a non-expired cached snapshot while `deconfliction.fail_closed: true`, skip standalone torrent ingestion across all torrent sources for safety (while still processing reachable instances' delegated jobs and non-torrent directory sources).
- **Rationale**:
  - Guarantees `SC-003` (0% Harvester-managed torrents hijacked even when 1 of 5 fleet instances is temporarily offline) while keeping single-instance and 5-instance fleet setups deterministic.
- **Alternatives Considered**:
  - Per-category fail-closed skip: Rejected because when an instance has never been cached, Media-Cron cannot know which torrent categories that offline instance owns.

---

## 6. Ad-Hoc `staged_for_import` Isolation & Offline Queueing

- **Decision**:
  - Add `adhoc_handoff.handoff_dir` (optional path; defaults to `<paths.staging_dir>/.harvester-handoff`).
  - Because `DirectoryScannerInput` already skips files whose names start with `.` — and we will also explicitly skip any path under `handoff_dir` (even if configured inside `staging_dir` without a leading dot) — prepared ad-hoc bundles placed at `<handoff_dir>/<item_id>/` are never re-scanned on subsequent runs.
  - Each handoff bundle is staged in `.tmp_<item_id>` and promoted atomically via `os.replace` to `<handoff_dir>/<item_id>/` before submitting `POST /adhoc-intake`.
  - If the target Media-Harvester instance is unreachable during submission, the prepared bundle stays safely in `<handoff_dir>/<item_id>/` and the `POST /adhoc-intake` payload is persisted to the durable local outbox for FIFO replay on recovery (never falling back to local library organization).
- **Rationale**:
  - Implements Clarifications #1 and #4 cleanly with zero split-brain duplication.
- **Alternatives Considered**:
  - Tracking handed-off paths inside `staging_dir` via a sidecar JSON file: Rejected due to drift when Media-Harvester deletes/moves files out of the handoff path after import.

---

## 7. Optional Webhook Listener (`harvester listen`) & Single-Flight Coalescing

- **Decision**: Build `HarvesterWebhookServer` (`media_cron/harvester/listener.py`) on Python stdlib `http.server.ThreadingHTTPServer` paired with a `SingleFlightDrainCoordinator` (`threading.Lock` + `threading.Condition` / `threading.Event`):
  - **Startup security validation**: Default bind host `127.0.0.1` (overridable via `harvester.listener.host`, `MEDIA_CRON_HARVESTER_LISTEN_HOST`, or `--host`), port `8990`. Refuse startup with `EXIT_CONFIG_ERROR (2)` if `webhook_secret` is empty or whitespace-only.
  - **HMAC & replay protection**: Require `X-Harvester-Timestamp`, `X-Harvester-Signature`, and `X-Harvester-Event`. Reject missing headers or timestamps outside `±replay_window_seconds` (default `300`) with `401 Unauthorized`; reject signature mismatch (`hmac.compare_digest` over `f"{timestamp}.".encode() + raw_body`) with `403 Forbidden`.
  - **Single-flight burst coalescing**: A background drain worker thread waits on an event (with `poll_interval_seconds` timeout as safety-net pull fallback). Inbound `media_cron.job_available` requests set a `pending_drain` flag, wake the drain thread, and return `202 Accepted` immediately (<50 ms). While a drain cycle holds `StagingLock`, any number of additional wake-up bursts coalesce into at most one follow-up drain cycle once the active run finishes.
  - **Graceful shutdown**: Both `harvester worker` and `harvester listen` install `SIGTERM` and `SIGINT` handlers that stop accepting new work and exit cleanly after finishing the active job.
- **Rationale**:
  - Satisfies `SC-005` (<2s reaction time, 100% rejection of unsigned/tampered/replayed payloads), Clarification #3, and Constitution Principle III (single-writer lock protection).
- **Alternatives Considered**:
  - FastAPI / uvicorn: Rejected (violates zero third-party web framework constraint).

---

## 8. Torrent Client Selection for Delegated Seeding Relocation

- **Decision**: When a delegated job enables torrent seeding relocation (`seeding_relocate: true`) and specifies `torrent_client_profile` (or client metadata), resolve the torrent client from `config.torrent_clients` in this order:
  1. Exact profile key match in `config.torrent_clients` (if provided in job payload).
  2. `config.active_torrent_client` profile.
  3. Sole configured profile in `config.torrent_clients` (if `len == 1`).
  If no matching torrent client is configured, log a warning, complete the file transfer, and report `torrent_relocated: false` with a diagnostic note in the completion callback rather than failing an already-completed library transfer.
- **Rationale**:
  - Supports both single-client and multi-client configurations gracefully without throwing away completed multi-gigabyte transfers.
- **Alternatives Considered**:
  - Failing the entire job if torrent client profile is absent: Rejected because files are already verified at destination; Media-Harvester can still register the import and surface the relocation warning.

---

## 9. Documentation Deliverables (Constitution Principle VI)

- **Decision**: Per Constitution Principle VI ("Documentation should be added or updated for each new feature or development"), implementation MUST update:
  - `docs/configuration.md` — Document `paths.cache_dir`, `harvester.*` (single & multi-instance), and all `MEDIA_CRON_HARVESTER_*` / `MEDIA_CRON_CACHE_DIR` env vars.
  - `docs/workflows.md` — Add the Media-Harvester Delegated Worker, Ad-Hoc Feeder, and Multi-Instance Fleet workflow patterns.
  - `docs/operations.md` — Document `media-cron harvester {test,status,sync,worker,listen}`, webhook HMAC/listener Deployment setup, deconfliction/outbox troubleshooting runbooks, and `/cache` PVC requirements.
  - `README.md` — Highlight Media-Harvester integration capabilities and link to the new doc sections.
  - `Dockerfile` — Add `MEDIA_CRON_CACHE_DIR=/cache` to runtime `ENV`.
- **Rationale**: Ensures full compliance with Constitution Principle VI alongside TDD unit/contract/integration tests.
