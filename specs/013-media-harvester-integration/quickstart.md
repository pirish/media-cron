# Quickstart Validation Guide: Media-Harvester Integration & Delegated Worker Mode

**Feature**: `013-media-harvester-integration`
**Spec**: [spec.md](spec.md) | **Data Model**: [data-model.md](data-model.md) | **API Contract**: [contracts/media-harvester-integration-api.md](contracts/media-harvester-integration-api.md) | **CLI/Config Contract**: [contracts/config-and-cli-schema.md](contracts/config-and-cli-schema.md)

This guide defines end-to-end runnable validation scenarios proving all acceptance criteria (`US1`–`US6` and `SC-001`–`SC-006`).

---

## Prerequisites

- Python `3.11+` virtual environment with `media-cron` installed in editable mode (`pip install -e ".[dev]"`).
- Shared test directory tree (e.g., `/tmp/mc-harvester-test/{downloads,staging,library,recycle,review,cache}`).
- Either a running Media-Harvester instance exposing Protocol v1 (`/api/v1/integrations/media-cron/*`) or a local mock server implementing [contracts/media-harvester-integration-api.md](contracts/media-harvester-integration-api.md).
- Environment secrets exported (never hardcode in config):
  ```bash
  export MEDIA_CRON_CACHE_DIR=/tmp/mc-harvester-test/cache
  export MEDIA_CRON_HARVESTER_API_KEY="mh_test_secret_key"
  export MEDIA_CRON_HARVESTER_WEBHOOK_SECRET="whsec_test_secret_key"
  ```

---

## Scenario 1: Standalone Independence Regression (`SC-001`)

Verify that disabling Media-Harvester integration (`harvester.enabled: false`, the default) makes zero HTTP calls and leaves standalone behavior untouched.

```bash
# Run full existing test suite
pytest -v

# Run standalone dry-run with --no-harvester override
media-cron organize \
  --source /tmp/mc-harvester-test/downloads \
  --staging /tmp/mc-harvester-test/staging \
  --destination /tmp/mc-harvester-test/library \
  --no-harvester \
  --dry-run \
  --format json
```

**Expected Outcome**:
- Exit code `0`.
- Zero HTTP requests attempted to Media-Harvester.
- `harvester_summary` omitted (or `enabled: false`).

---

## Scenario 2: Handshake, Protocol Check & Diagnostics (`US6`, `FR-003`, `FR-014`, `SC-006`)

Create `/tmp/mc-harvester-test/config.yaml` following [contracts/config-and-cli-schema.md](contracts/config-and-cli-schema.md) and validate connectivity, path mappings, and secret redaction:

```bash
media-cron harvester test --config /tmp/mc-harvester-test/config.yaml --format json
media-cron harvester status --config /tmp/mc-harvester-test/config.yaml --format json
```

**Expected Outcome**:
- `harvester test` exits `0` when protocol version is `1` and mount paths exist (`2` on `426 Upgrade Required` or invalid config; `3` on unreachable host).
- `stdout` contains pure JSON; `stderr` logs redact `mh_test_secret_key` and `whsec_test_secret_key` as `***REDACTED***`.

---

## Scenario 3: Delegated Job Dry-Run & Live Execution (`US1`, `FR-004`–`FR-008`, `SC-002`)

1. Queue a delegated movie or book job on Media-Harvester (including `suppress_media_server_notify: true`, optional `ebook_convert_epub: true`, and `upgrade_existing_files` + `recycle_bin_path`).
2. Preview read-only first:
   ```bash
   media-cron harvester sync --config /tmp/mc-harvester-test/config.yaml --dry-run --format json
   ```
   Verify exit `0`, zero leases claimed, zero filesystem changes, and zero completion callbacks.
3. Execute live:
   ```bash
   media-cron harvester sync --config /tmp/mc-harvester-test/config.yaml --format json
   ```

**Expected Outcome**:
- Exit code `0`; `harvester_summary.jobs_claimed >= 1`, `jobs_completed >= 1`, `media_server_rescans_suppressed >= 1`.
- Zero calls to OpenLibrary, Audnexus, MusicBrainz, Discogs, Jellyfin, Emby, or Plex.
- Junk/samples purged; container integrity verified; upgraded previous file preserved under `recycle_bin_path`; new file placed at exact translated destination path.
- If a pre-existing partial/intact file exists at destination, `recovery.bytes_saved > 0` or corrupt partial is purged and cleanly replaced.
- Completion callback submitted with idempotency key `complete:<job_id>:<attempt>` and translated Harvester paths.

---

## Scenario 4: Torrent Deconfliction, Offline Fail-Closed & Outbox Replay (`US2`, `FR-009`, `FR-010`, `SC-003`, `SC-004`)

1. Run once while Media-Harvester is online to populate `<cache_dir>/harvester/deconfliction/<instance_id>.json`.
2. Verify Harvester-managed torrent categories and active hashes are skipped during standalone ingestion (`harvester_summary.torrents_skipped_deconfliction > 0`), while unmanaged torrents process normally.
3. Simulate Media-Harvester outage:
   - Delete the deconfliction cache file (or let TTL expire) with `deconfliction.fail_closed: true` and run a combined `media-cron organize --config /tmp/mc-harvester-test/config.yaml --format json`.
   - Verify standalone torrent sources are skipped (0 Harvester torrents hijacked), safe non-torrent local work finishes, `instances_unreachable >= 1`, and exit code is `1` (`EXIT_PARTIAL_OR_LOCKED`).
4. Simulate outage during completion callback, verify an entry appears under `<cache_dir>/harvester/outbox/`, restore Media-Harvester, and re-run `media-cron harvester sync`:
   - Verify outbox entry replays in FIFO order (`outbox_replayed >= 1`, `outbox_pending == 0`) with zero duplicate file transfers.

---

## Scenario 5: Ad-Hoc `staged_for_import` Handoff & Review Escalation (`US4`, `US5`, `FR-011`, `FR-012`)

1. Drop one recognized unmanaged video and one unrecognized file into the standalone source directory with `adhoc_handoff.mode: "staged_for_import"` and `escalate_review_items: true`.
2. Run `media-cron organize --config /tmp/mc-harvester-test/config.yaml --format json`.
3. Verify:
   - Recognized item is cleaned, verified, atomically moved to `<staging_dir>/.harvester-handoff/<item_id>/` (ignored on subsequent runs), and submitted to `POST /adhoc-intake` (or buffered in outbox if Harvester is offline, without organizing locally).
   - Unrecognized item is quarantined to `review_dir` and reported to `POST /review-events`.
4. Resolve or discard the review item locally:
   ```bash
   media-cron review discard <review_item_id> --force --config /tmp/mc-harvester-test/config.yaml
   ```
   Verify status sync `POST /review-events/<review_item_id>/status` (`dismissed`) is delivered (or queued in outbox if offline).

---

## Scenario 6: Authenticated Webhook Listener & Burst Coalescing (`US3`, `FR-013`, `SC-005`)

1. Verify empty-secret refusal:
   ```bash
   MEDIA_CRON_HARVESTER_WEBHOOK_SECRET="" media-cron harvester listen --config /tmp/mc-harvester-test/config.yaml
   ```
   Confirm immediate exit with `EXIT_CONFIG_ERROR (2)`.
2. Start listener on loopback default (`127.0.0.1:8990`):
   ```bash
   media-cron harvester listen --config /tmp/mc-harvester-test/config.yaml
   ```
3. Verify:
   - `GET http://127.0.0.1:8990/healthz` returns `200 OK`.
   - `POST /hooks/harvester` with stale timestamp (>300s) returns `401 Unauthorized`.
   - `POST /hooks/harvester` with invalid `X-Harvester-Signature` returns `403 Forbidden`.
   - Validly signed `media_cron.test` returns `200 OK`.
   - Rapid burst of 5 validly signed `media_cron.job_available` webhooks returns `202 Accepted` immediately, initiates job claiming within 2 seconds, and coalesces under `StagingLock` without overlapping runs.
   - Sending `SIGTERM` drains the active job and exits cleanly (`0`).

---

## Automated Verification Suite

Once implemented, run all quality gates:

```bash
pytest -v
ruff check .
ruff format --check .
```
