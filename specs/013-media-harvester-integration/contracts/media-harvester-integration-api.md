# Contract: Media-Harvester Integration Protocol v1 (Client, Webhook Listener & Outbox)

**Feature**: `013-media-harvester-integration`
**Protocol Version**: `1` (`X-Integration-Protocol: 1`)
**Companion Contract**: `media-harvester/specs/014-media-cron-integration/contracts/media-cron-integration-api.md`
**Modules**: `media_cron.harvester.client`, `media_cron.harvester.executor`, `media_cron.harvester.deconfliction`, `media_cron.harvester.outbox`, `media_cron.harvester.listener`

---

## 1. HTTP Client Transport & Common Headers

- Implemented strictly with Python stdlib (`urllib.request`, `ssl`, `hmac`, `hashlib`, `json`) — zero third-party HTTP dependencies.
- Every outbound request to a configured Media-Harvester instance includes:
  - `X-Api-Key: <instance.api_key>` (strictly redacted by `SensitiveDataFilter`)
  - `X-Integration-Protocol: 1`
  - `User-Agent: media-cron/<version>`
  - `Accept: application/json`
  - `Content-Type: application/json` (for `POST` requests)
- **Timeout & Retry**: Configurable `timeout_seconds` (default `30.0`), exponential backoff retries on `429`, `502`, `503`, `504`, and transient socket errors (default `3` retries).
- **Protocol Mismatch**: HTTP `426 Upgrade Required` MUST abort immediately with `HarvesterProtocolMismatchError` (mapped to `EXIT_CONFIG_ERROR (2)`).

---

## 2. Consumed Media-Harvester Endpoints (`/api/v1/integrations/media-cron`)

| Operation | Method & Path | Purpose & Failure Semantics |
|---|---|---|
| Handshake | `GET /handshake` | Validates auth + protocol version; discovers `instance_id`, `enabled_media_types`, `delegated_media_types`, `default_lease_seconds`. |
| Worker Heartbeat | `POST /workers/heartbeat` | Reports `worker_id`, `hostname`, `version`, `mode`, `supported_media_types`, `capabilities`, `active_job_ids`. |
| Deconfliction Snapshot | `GET /managed-downloads` | Retrieves `managed_categories`, `active_downloads`, `managed_source_paths`; cached locally under `<cache_dir>/harvester/deconfliction/<instance_id>.json`. |
| Claim Delegated Jobs | `POST /jobs/claim` | Claims up to `max_jobs` (`dry_run: true` previews without mutating leases). |
| Job Lease Heartbeat | `POST /jobs/{job_id}/heartbeat` | Extends `lease_expires_at` every `lease_seconds / 2` (or `60s` minimum) during long transfers. `409 Conflict` aborts job execution immediately. |
| Job Completion Callback | `POST /jobs/{job_id}/complete` | Idempotent completion report (`idempotency_key: "complete:<job_id>:<attempt>"`). On transient outage -> persisted to local outbox. `409 Conflict` -> drop stale lease safely. |
| Job Failure Callback | `POST /jobs/{job_id}/fail` | Structured failure report (`corrupt_container`, `disk_full`, `permission_denied`, `transfer_failed`, `conversion_failed`, `source_missing`, `timeout`, `unrecognized`). On transient outage -> persisted to local outbox. |
| Ad-Hoc Intake | `POST /adhoc-intake` | Submits cleaned/verified unmanaged items (`disposition: "staged_for_import" \| "already_organized"`). Suppresses local Jellyfin/Emby/Plex rescan when response has `media_server_notified: true`. |
| Review Escalation | `POST /review-events` | Reports newly staged `review_dir` items or corrupt quarantines for unmanaged items. |
| Review Status Sync | `POST /review-events/{review_item_id}/status` | Syncs `resolved` or `dismissed` status when operator acts via `media-cron review`. |

---

## 3. Bidirectional Path Translation Contract

Every path crossing the Media-Harvester boundary is translated using longest-prefix matching over the instance's `path_mappings`:

```json
[
  {"harvester_prefix": "/downloads", "local_prefix": "/data/downloads"},
  {"harvester_prefix": "/media", "local_prefix": "/data/library"}
]
```

- **Inbound (`harvester -> local`)**: Applied to `source.source_path`, `destination.root_folder`, `destination.upgrade_existing_files[].existing_path`, `destination.recycle_bin_path`, and `managed_source_paths`.
- **Outbound (`local -> harvester`)**: Applied to `imported_files[].source_path`, `imported_files[].destination_path`, `recycled_files[].*`, `purged_files[].path`, `quarantine_path`, `adhoc-intake.files[].path`, and `review-events.{source_path,review_path}`.
- **Traversal Guard**: Any incoming relative path containing `..` or resolving outside the translated `root_folder` / `source_path` is rejected before touching disk (`failure_code: "transfer_failed"`).

---

## 4. Optional Inbound Webhook Listener Contract (`media-cron harvester listen`)

- **Endpoint**: `POST /hooks/harvester` (and `GET /healthz` returning `200 OK {"ok": true, "worker_id": "..."}`).
- **Transport**: Python stdlib `http.server.ThreadingHTTPServer` bound to configured `listener.host` (default `127.0.0.1`) and `listener.port` (default `8990`).
- **Authentication & Replay Protection**:
  1. Require headers `X-Harvester-Timestamp`, `X-Harvester-Signature`, and `X-Harvester-Event`.
  2. Reject if `abs(now_unix - int(X-Harvester-Timestamp)) > replay_window_seconds` (default `300`) -> `401 Unauthorized`.
  3. Compute expected signature: `"sha256=" + hmac.new(webhook_secret.encode(), f"{timestamp}.".encode() + raw_body, hashlib.sha256).hexdigest()`.
  4. Compare with `hmac.compare_digest` -> mismatch returns `403 Forbidden`.
- **Event Handling**:
  - `media_cron.test`: Immediately returns `200 OK {"ok": true, "event": "media_cron.test", "worker_id": "..."}`.
  - `media_cron.job_available`: Signals the single-flight drain coordinator (coalescing overlapping bursts into at most one queued follow-up cycle under `StagingLock`) and immediately returns `202 Accepted {"ok": true, "accepted": true}`.
  - Unknown event types: Returns `202 Accepted {"ok": true, "ignored": true}`.

---

## 5. Local Durable State Schemas (Cache Directory)

All persistent state lives strictly inside `<cache_dir>/harvester/` (volume-mountable per Constitution Principle V):

### 5.1 Deconfliction Cache (`<cache_dir>/harvester/deconfliction/<instance_id>.json`)
```json
{
  "instance_id": "harvester-combined-01",
  "fetched_at": "2026-12-18T22:46:05Z",
  "ttl_seconds": 3600,
  "managed_categories": ["harvester-movies", "harvester-books"],
  "active_hashes": ["9f86d081884c7d659a2feaa0c55ad015a3bf4f1b"],
  "managed_source_paths": ["/data/downloads/complete/harvester-movies"]
}
```
- Written atomically (`.tmp` + `os.replace`).

### 5.2 Durable Callback Outbox (`<cache_dir>/harvester/outbox/<timestamp>_<uuid>.json`)
```json
{
  "entry_id": "out_01J...",
  "instance_id": "harvester-combined-01",
  "method": "POST",
  "endpoint": "/api/v1/integrations/media-cron/jobs/job_01JXYZ/complete",
  "idempotency_key": "complete:job_01JXYZ:1",
  "payload": { "...": "..." },
  "created_at": "2026-12-18T22:47:10Z",
  "attempts": 1,
  "last_error": "Connection refused"
}
```
- Drained FIFO at the start of every sync cycle before claiming new jobs.
- Removed on `2xx` or terminal `400`/`404`/`409`/`422`; retained with incremented `attempts` on `5xx`/network failure up to `outbox.max_age_hours` (default `168` = 7 days).
