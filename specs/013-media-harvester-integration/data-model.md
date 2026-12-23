# Phase 1 Data Model: Media-Harvester Integration & Delegated Worker Mode

**Feature**: `013-media-harvester-integration`
**Date**: 2026-12-22
**Modules**: `media_cron.config`, `media_cron.harvester.models`, `media_cron.models`

---

## 1. Configuration Entities

### 1.1 `PathsConfig` (Extended in `media_cron/config.py`)

Adds a shared top-level cache root for persistent cross-run state while preserving existing per-domain cache file defaults.

| Field | Type | Default | Validation / Notes |
|---|---|---|---|
| `source_dir` | `Path \| None` | `None` | Existing |
| `staging_dir` | `Path` | `~/.media-cron/staging` | Existing |
| `destination_dir` | `Path \| None` | `None` | Existing |
| `seed_dir` | `Path \| None` | `None` | Existing |
| `review_dir` | `Path \| None` | `None` | Existing |
| `cache_dir` | `Path` | `~/.media-cron/cache` (Container: `/cache`) | NEW. Overridden by `MEDIA_CRON_CACHE_DIR`. Harvester state lives under `<cache_dir>/harvester/`. |

### 1.2 `PathPrefixMapping`

Bidirectional longest-prefix path translator between Media-Harvester and Media-Cron storage namespaces.

| Field | Type | Default | Validation / Notes |
|---|---|---|---|
| `harvester_prefix` | `str` | Required | Non-empty absolute POSIX prefix (trailing `/` normalized). |
| `local_prefix` | `str` | Required | Non-empty absolute POSIX prefix (trailing `/` normalized). |

**Methods**:
- `to_local(harvester_path: str | Path) -> Path`: Longest-prefix match on `harvester_prefix`, raises `PathTraversalError` if any path component is `..`.
- `to_harvester(local_path: str | Path) -> str`: Longest-prefix match on `local_prefix`.

### 1.3 `HarvesterInstanceConfig`

Represents one Media-Harvester target instance (normalized from either top-level shorthand or `harvester.instances[]`).

| Field | Type | Default | Validation / Notes |
|---|---|---|---|
| `id` | `str` | `"default"` (shorthand) or required in `instances[]` | Unique non-empty slug across `instances`. |
| `url` | `str` | Required when enabled | Must begin with `http://` or `https://`; trailing `/` stripped. |
| `api_key` | `str` | Required when enabled | Non-empty secret string; masked as `***REDACTED***` in `__repr__` and logs. |
| `media_types` | `list[str]` | `[]` | Optional explicit domain scope (`movies`, `tv`, `music`, `books`, `audiobooks`). Empty = auto-discovered via `/handshake`. |
| `timeout_seconds` | `float` | `30.0` | Must be `> 0`. |
| `max_retries` | `int` | `3` | Must be `>= 0`. |
| `verify_tls` | `bool` | `true` | Controls SSL certificate verification. |
| `path_mappings` | `list[PathPrefixMapping]` | `[]` | Sorted internally by descending prefix length for deterministic longest-prefix matching. |

### 1.4 `HarvesterDeconflictionConfig`

| Field | Type | Default | Validation / Notes |
|---|---|---|---|
| `enabled` | `bool` | `true` | Skip Harvester-owned torrents in standalone discovery. |
| `cache_ttl_seconds` | `int` | `3600` | Must be `> 0`. |
| `fail_closed` | `bool` | `true` | If any instance is unreachable and lacks a non-expired cache, skip standalone torrent intake rather than hijacking Harvester-owned torrents. |

### 1.5 `AdhocHandoffMode` (`StrEnum`) & `HarvesterAdhocConfig`

- `AdhocHandoffMode`: `DISABLED = "disabled"`, `STAGED_FOR_IMPORT = "staged_for_import"`, `ALREADY_ORGANIZED = "already_organized"`.

| Field | Type | Default | Validation / Notes |
|---|---|---|---|
| `mode` | `AdhocHandoffMode` | `DISABLED` | Default handoff disposition for unmanaged media. |
| `per_media_mode` | `dict[str, AdhocHandoffMode]` | `{}` | Optional per-domain override (`movies`, `tv`, `music`, `books`, `audiobooks`). |
| `handoff_dir` | `Path \| None` | `None` (resolves to `<staging_dir>/.harvester-handoff`) | Scanner-excluded directory where `staged_for_import` bundles are atomically placed before calling `/adhoc-intake`. |
| `escalate_review_items` | `bool` | `true` | Post review escalations (`POST /review-events`) and sync local `media-cron review` resolutions. |

### 1.6 `HarvesterOutboxConfig`

| Field | Type | Default | Validation / Notes |
|---|---|---|---|
| `max_age_hours` | `int` | `168` (7 days) | Must be `> 0`. Expired entries are pruned with warning + telemetry count. |

### 1.7 `HarvesterListenerConfig`

| Field | Type | Default | Validation / Notes |
|---|---|---|---|
| `host` | `str` | `"127.0.0.1"` | Secure-by-default loopback bind; override to `"0.0.0.0"` in containers via config/env/`--host`. |
| `port` | `int` | `8990` | Must be in `1..65535`. |
| `webhook_secret` | `str` | `""` | **Mandatory non-empty** when running `media-cron harvester listen` (refuses startup with `EXIT_CONFIG_ERROR (2)` if blank). Redacted in `__repr__` and logs. |
| `replay_window_seconds` | `int` | `300` | Must be `> 0`. Rejects webhook timestamps older/newer than `±replay_window_seconds`. |
| `poll_interval_seconds` | `int` | `300` | Must be `>= 5`. Safety-net poll cadence in `worker` and `listen` modes. |

### 1.8 `HarvesterIntegrationConfig`

Root config block attached to `MediaCronConfig.harvester`.

| Field | Type | Default | Validation / Notes |
|---|---|---|---|
| `enabled` | `bool` | `false` | When `false`, zero HTTP calls are made and standalone pipeline is 100% unchanged. |
| `worker_id` | `str` | `f"media-cron-{socket.gethostname()}"` | Deterministic worker identity reported in heartbeats and claims. |
| `max_jobs_per_run` | `int` | `10` | Must be `>= 1`. |
| `lease_seconds` | `int` | `900` | Must be `>= 60`. Requested lease duration on `/jobs/claim`. |
| `instances` | `list[HarvesterInstanceConfig]` | `[]` | Normalized list of 1+ instances when `enabled=true`. Specifying both top-level `url`/`api_key` and `instances` raises `HarvesterConfigError` (`EXIT_CONFIG_ERROR (2)`). |
| `deconfliction` | `HarvesterDeconflictionConfig` | default | |
| `adhoc_handoff` | `HarvesterAdhocConfig` | default | |
| `outbox` | `HarvesterOutboxConfig` | default | |
| `listener` | `HarvesterListenerConfig` | default | |

---

## 2. Protocol & Execution Entities

### 2.1 `HandshakeResult`

Hydrated from `GET /api/v1/integrations/media-cron/handshake`.

| Field | Type | Notes |
|---|---|---|
| `instance_id` | `str` | Authoritative remote Harvester instance identifier. |
| `protocol_version` | `int` | Must equal `1`; mismatch or HTTP `426` raises `HarvesterProtocolMismatchError`. |
| `harvester_version` | `str` | Server software version for diagnostics. |
| `enabled_media_types` | `list[str]` | Domains active on this instance (routing target for ad-hoc intake & review events). |
| `delegated_media_types` | `list[str]` | Domains delegated to Media-Cron (eligible for `/jobs/claim`). |
| `default_lease_seconds` | `int` | Server-suggested default lease length. |

### 2.2 `DelegatedFileMapping` & `UpgradeExistingFile`

- `DelegatedFileMapping`: `source_relative_path: str`, `destination_relative_path: str`, `media_role: str` (`"primary" | "subtitle" | "companion"`).
- `UpgradeExistingFile`: `existing_path: Path` (translated local path), `harvester_existing_path: str`.

### 2.3 `DelegatedJobDirectives`

| Field | Type | Default | Notes |
|---|---|---|---|
| `verify_integrity` | `bool` | `true` | Run `validate_container_integrity`. |
| `clean_junk_and_samples` | `bool` | `true` | Purge `junk_extensions` & sub-threshold samples. |
| `transfer_mode` | `TransferMode` | `TransferMode.HARDLINK` | `hardlink`, `copy`, or `move`. |
| `preserve_seeding` | `bool` | `true` | Never delete source files while seeding is required. |
| `suppress_media_server_notify` | `bool` | `true` | Suppresses direct Jellyfin/Emby/Plex rescan. |
| `ebook_convert_epub` | `bool` | `false` | Run Calibre / Python EPUB converter for non-EPUB book jobs. |
| `ebook_inject_opf_udc` | `bool` | `false` | Inject authoritative metadata + UDC into EPUB OPF. |
| `seeding_relocate` | `bool` | `false` | Invoke torrent client `setLocation`/tag/category/pause on completion. |
| `torrent_client_profile` | `str \| None` | `None` | Optional profile hint matching `config.torrent_clients`. |
| `torrent_info_hash` | `str \| None` | `None` | Target torrent hash for relocation/tagging. |
| `seeding_target_location` | `Path \| None` | `None` | Translated local path for `setLocation` (defaults to `config.paths.seed_dir`). |
| `completion_tag` | `str \| None` | `None` | Optional completion tag override. |
| `completion_category` | `str \| None` | `None` | Optional completion category override. |
| `pause_after_process` | `bool` | `false` | Pause torrent after completion. |

### 2.4 `DelegatedJobContext`

In-memory execution envelope for a single claimed job.

| Field | Type | Notes |
|---|---|---|
| `job_id` | `str` | Unique Harvester job ID. |
| `instance_id` | `str` | Owning configured instance ID. |
| `attempt` | `int` | Attempt number (`>= 1`), used in deterministic idempotency keys (`complete:<job_id>:<attempt>` / `fail:<job_id>:<attempt>`). |
| `lease_token` | `str` | Fencing token attached to heartbeats and completion/failure callbacks. |
| `lease_expires_at` | `datetime` | UTC expiration timestamp updated on each heartbeat. |
| `media_type` | `str` | `movies`, `tv`, `music`, `books`, `audiobooks`. |
| `local_source_path` | `Path` | Translated local source path (validated against traversal). |
| `local_root_folder` | `Path` | Translated local destination root (validated for mount safety). |
| `file_mappings` | `list[DelegatedFileMapping]` | Explicit source-to-destination file mappings. |
| `metadata` | `dict[str, Any]` | Authoritative Harvester catalog metadata & external IDs (used for OPF injection & telemetry without re-querying providers). |
| `upgrade_existing_files` | `list[UpgradeExistingFile]` | Existing files to preserve in Recycle Bin on upgrade. |
| `local_recycle_bin_path` | `Path \| None` | Translated Recycle Bin directory root (if provided). |
| `directives` | `DelegatedJobDirectives` | Execution controls. |

### 2.5 `DelegatedFailureCode` (`StrEnum`)

Canonical failure codes aligned with Protocol v1:
`corrupt_container`, `disk_full`, `permission_denied`, `transfer_failed`, `conversion_failed`, `source_missing`, `timeout`, `unrecognized`.

---

## 3. Persistent Local State Entities

### 3.1 `DeconflictionSnapshot` (Persisted at `<paths.cache_dir>/harvester/deconfliction/<instance_id>.json`)

| Field | Type | Notes |
|---|---|---|
| `instance_id` | `str` | Instance identifier. |
| `fetched_at` | `datetime` (ISO-8601 UTC) | Snapshot retrieval timestamp. |
| `ttl_seconds` | `int` | Cache validity duration. |
| `managed_categories` | `list[str]` | Lowercase-normalized torrent categories owned by Harvester. |
| `active_hashes` | `list[str]` | Lowercase-normalized active download info-hashes owned by Harvester. |
| `managed_source_paths` | `list[str]` | Translated local source paths managed by Harvester. |

**Validity invariant**: `is_valid(now) -> bool` returns `(now - fetched_at).total_seconds() <= ttl_seconds`.

### 3.2 `CallbackOutboxEntry` (Persisted at `<paths.cache_dir>/harvester/outbox/<epoch_ms>_<entry_id>.json`)

| Field | Type | Notes |
|---|---|---|
| `entry_id` | `str` | Unique ID (`out_<uuid4_hex[:12]>`). |
| `instance_id` | `str` | Target configured instance ID. |
| `method` | `str` | HTTP method (`"POST"`). |
| `endpoint` | `str` | Relative API path (e.g., `/api/v1/integrations/media-cron/jobs/<id>/complete`). |
| `idempotency_key` | `str` | Stable idempotency key sent in payload/header. |
| `payload` | `dict[str, Any]` | Serialized JSON request body (never contains secrets). |
| `created_at` | `datetime` (ISO-8601 UTC) | Creation time used for `max_age_hours` expiration. |
| `attempts` | `int` | Delivery attempts so far (`>= 1`). |
| `last_error` | `str \| None` | Redacted summary of last failure. |

---

## 4. Telemetry Entity

### 4.1 `HarvesterBatchSummary` (Attached to `BatchSummary.harvester_summary`)

| Field | Type | Default |
|---|---|---|
| `enabled` | `bool` | `true` |
| `instances_contacted` | `int` | `0` |
| `instances_unreachable` | `int` | `0` |
| `jobs_claimed` | `int` | `0` |
| `jobs_completed` | `int` | `0` |
| `jobs_failed` | `int` | `0` |
| `leases_lost` | `int` | `0` |
| `torrents_skipped_deconfliction` | `int` | `0` |
| `adhoc_items_submitted` | `int` | `0` |
| `review_events_escalated` | `int` | `0` |
| `outbox_replayed` | `int` | `0` |
| `outbox_pending` | `int` | `0` |
| `outbox_expired` | `int` | `0` |
| `media_server_rescans_suppressed` | `int` | `0` |

---

## 5. State Transition Diagrams

### 5.1 Delegated Job Lifecycle (Worker Perspective)

```mermaid
stateDiagram-v2
    [*] --> Claimed: POST /jobs/claim (lease_token)
    Claimed --> Executing: Start LeaseHeartbeatWorker
    Executing --> LeaseLost: Heartbeat returns 409 Conflict
    Executing --> CompletedLocal: Integrity + Clean + Convert + RecycleSwap + Transfer + SeedRelocate OK
    Executing --> FailedLocal: Validation / ENOSPC / Transfer / Conversion Error
    CompletedLocal --> Reported: POST /jobs/{id}/complete -> 2xx
    CompletedLocal --> LeaseLost: POST /jobs/{id}/complete -> 409 Conflict
    CompletedLocal --> OutboxQueued: Network / 5xx error -> write outbox entry
    FailedLocal --> Reported: POST /jobs/{id}/fail -> 2xx
    FailedLocal --> OutboxQueued: Network / 5xx error -> write outbox entry
    OutboxQueued --> Reported: Next cycle FIFO replay -> 2xx
    OutboxQueued --> DroppedTerminal: Replay -> 400/404/409/422 or expired (> max_age_hours)
    LeaseLost --> [*]: Stop immediately (no outbox retry)
    Reported --> [*]
    DroppedTerminal --> [*]
```

### 5.2 Ad-Hoc Item Handoff Lifecycle

```mermaid
stateDiagram-v2
    [*] --> Discovered: Directory / Unmanaged Torrent (post-deconfliction)
    Discovered --> Prepared: Clean Junk/Samples + Integrity + Optional EPUB Convert
    Prepared --> Standalone: Domain not owned by Harvester OR mode=disabled
    Prepared --> HandoffStaged: mode=staged_for_import -> atomic move to handoff_dir/<item_id>
    Prepared --> LibraryPlaced: mode=already_organized -> place in destination library
    HandoffStaged --> Submitted: POST /adhoc-intake -> 2xx
    HandoffStaged --> OutboxQueued: Harvester unreachable -> keep in handoff_dir + queue outbox
    LibraryPlaced --> Submitted: POST /adhoc-intake -> 2xx (suppress local rescan if media_server_notified)
    LibraryPlaced --> OutboxQueued: Harvester unreachable -> queue outbox
    Submitted --> [*]
    OutboxQueued --> [*]
    Standalone --> [*]
```
