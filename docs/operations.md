# Operations Patterns, Deployment & Runbooks

This guide covers day-2 operations for running **Media-Cron** reliably in production: CLI interfaces and exit codes, scheduling and container deployments, storage topology, fast failure recovery, observability, security, troubleshooting runbooks, and plugin extensibility.

---

## CLI Command & Exit Code Reference

### Command Map

| Command | Aliases / Subcommands | Purpose |
|---|---|---|
| `media-cron organize` | `run`, `process` | Main pipeline execution (ingestion, sanitization, integrity checks, routing, placement, seeding relocation, media server rescan). |
| `media-cron routes list` | — | Display resolved per-media routing table (`text` or `--json` / `--format json`). |
| `media-cron routes validate` | — | Verify mount safety and accessibility of all resolved destination roots (`0` if all valid, `1` if any missing/unmounted, `2` on config error). |
| `media-cron harvester test` | `--instance`, `--format text\|json` | Validate Protocol v1 handshake, auth, enabled/delegated domains, and path mapping mount safety (`0` OK, `2` config/protocol `426`, `3` unreachable). |
| `media-cron harvester status` | `--instance`, `--format text\|json` | Display configured instances, deconfliction cache validity, pending outbox queue, and pending delegated job counts. |
| `media-cron harvester sync` | `--instance`, `--media-type`, `--max-jobs`, `--dry-run` | One-shot CronJob-friendly cycle: drain outbox FIFO -> refresh deconfliction -> send worker heartbeat -> claim & execute delegated jobs. |
| `media-cron harvester worker` | `--poll-interval` | Continuous pull-only polling worker for Kubernetes `Deployment` (graceful `SIGTERM`/`SIGINT` shutdown). |
| `media-cron harvester listen` | `--host`, `--port`, `--poll-interval` | Lightweight stdlib HMAC-SHA256 webhook listener (`POST /hooks/harvester`, `GET /healthz`, default `127.0.0.1:8990`, requires non-empty `webhook_secret`). |
| `media-cron review` | Interactive TTY callback | Launch guided interactive triage for pending items in `review_dir`. |
| `media-cron review list` | `--status pending\|resolved\|reingested\|discarded\|all` | List staged review items (`text` or `json`). |
| `media-cron review show <id>` | — | Show full manifest diagnostics and file list for one review item. |
| `media-cron review resolve <id>` | `--category`, `--title`, `--action organize\|reingest` | Apply user metadata and immediately organize or return to staging with `.media-cron-hint.json`. |
| `media-cron review discard <id>` | `--force`, `--dry-run` | Delete an unwanted review item (`--force` required when non-interactive). |
| `media-cron review purge` | `--older-than <days>`, `--force`, `--dry-run` | Batch-delete staged items older than `<days>` (`--force` required when non-interactive). |
| `media-cron test-client` | `--torrent-client` | Test connectivity and authentication against the configured torrent client Web API. |
| `media-cron test-book-lookup <title>` | `--author`, `--provider openlibrary\|audnexus` | Test external book/audiobook provider search, scoring, and cache latency. |
| `media-cron test-book-identify <file_or_title>` | `--author`, `--udc/--no-udc` | Inspect embedded book metadata, external match confidence, and UDC resolution. |
| `media-cron test-book-convert <file>` | `--output-dir`, `--engine auto\|calibre\|python`, `--dry-run` | Test single-file e-book conversion to EPUB. |
| `media-cron test-music-identify <path>` | `--lookup/--no-lookup` | Inspect embedded audio tags, release bundling, and optional MusicBrainz/Discogs match. |
| `media-cron test-music-spool <src>` | `--spool-dir`, `--post-command`, `--dry-run/--no-dry-run` | Simulate (default `--dry-run`) or execute atomic music release spooling. |
| `media-cron test-video-identify <path>` | — | Inspect scene title/year/episode parsing, resolution, quality, and companion assets. |
| `media-cron test-video-spool <src>` | `--spool-dir`, `--post-command`, `--dry-run/--no-dry-run` | Simulate (default `--dry-run`) or execute atomic video release spooling. |
| `media-cron test-media-server-notify` | `--provider jellyfin\|emby\|plex`, `--url`, `--token`, `--library-id`, `--dry-run/--no-dry-run` | Verify media server rescan endpoint and authentication. |
| `media-cron version` | — | Print installed CLI version. |

### Pipeline Exit Codes

| Exit Code | Constant | Meaning | Recommended Scheduler Action |
|---|---|---|---|
| `0` | `EXIT_SUCCESS` | Batch completed with zero errors (including dry-runs and empty scans). | Normal completion. |
| `1` | `EXIT_PARTIAL_OR_LOCKED` | Either (a) one or more operations failed (e.g., corrupt file, single transfer error) while other items completed, **or** (b) `LockContentionError` because another run already holds `<staging_dir>/.media-cron.lock`. | Inspect JSON summary `errors` / logs. If lock contention, no action needed; if partial errors, inspect affected files. |
| `2` | `EXIT_CONFIG_ERROR` | Invalid or incomplete configuration (missing source/destination, invalid `logging.*` or `transfer.*` settings). | Fix configuration immediately; do not retry blindly. |
| `3` | `EXIT_FATAL_ERROR` | Unhandled fatal runtime exception (or torrent client connectivity failure in `test-client`). | Alert operator and check stderr / log file tracebacks. |

### Stream Isolation Contract (`stdout` vs `stderr`)

- **`stdout`** is strictly reserved for primary command output: human-readable `BatchSummary` (`--format text`) or pure machine-readable JSON (`--format json` / `--json`).
- **`stderr`** receives all console diagnostic logs (`logging.destination: console` or `both`).
- Because logs never pollute `stdout`, you can always pipe JSON output safely into `jq` or monitoring scripts:
  ```bash
  media-cron organize --config /etc/media-cron/config.yaml --format json \
    2>> /var/log/media-cron.err \
    | jq '{exit_code, processed: .processed_count, errors: .error_count, saved_bytes: .recovery.bytes_saved}'
  ```

---

## Storage & Filesystem Layout Best Practices

### The Single-Mount Rule for Instant Hardlinks & Reflinks

Hardlinks (`os.link`) and Copy-on-Write reflinks (`cp --reflink=auto`) only work **within the same filesystem mount**. Crossing mount boundaries triggers `EXDEV` (`Invalid cross-device link`), forcing Media-Cron to fall back to a full byte-for-byte copy (doubling disk I/O and storage usage).

**Correct layout (single shared mount `/data`):**

```text
/data
├── downloads/
│   ├── completed/       <-- Torrent client completed downloads
│   └── seeding/         <-- seed_dir (hardlinked / setLocation target)
├── staging/             <-- staging_dir (.media-cron.lock)
├── spool/
│   ├── beets/           <-- Music spool drop folder
│   └── arr/             <-- Video spool drop folder
├── review/              <-- review_dir (unrecognized items)
└── media/
    ├── Movies/          <-- Organized libraries (zero-copy hardlinks!)
    ├── TV/
    ├── Music/
    ├── Books/
    └── Audiobooks/
```

**Anti-pattern to avoid in Docker / Kubernetes:**

```bash
# BAD: Separate bind mounts appear as separate devices inside the container -> breaks hardlinks!
-v /mnt/pool/downloads:/downloads \
-v /mnt/pool/media:/media

# GOOD: Single parent mount preserves inode/device identity -> instant hardlinks!
-v /mnt/pool/data:/data
```

### Mount Safety Pre-Flight Checks

When writing to remote mounts (NFS, SMB/CIFS, rclone FUSE), a dropped mount can leave an empty local directory or missing path.
- `RouteResolver.validate_mount_safety()` checks that every routed `destination.path` exists before planning transfers; unmounted routes are skipped rather than creating local stub folders.
- Run `media-cron routes validate --config /config/config.yaml` as a pre-flight check in wrapper scripts or init containers:
  ```bash
  media-cron routes validate --config /config/config.yaml && \
    media-cron organize --config /config/config.yaml
  ```

---

## Deployment Patterns

### 1. Linux Cron

Run every 15 minutes with structured JSON logs written to a rotating log file and JSON batch summaries captured cleanly:

```cron
# /etc/cron.d/media-cron
SHELL=/bin/bash
PATH=/usr/local/bin:/usr/bin:/bin

*/15 * * * * media media-cron organize \
  --config /etc/media-cron/config.yaml \
  --log-file /var/log/media-cron/runtime.log \
  --log-format json \
  --format json \
  >> /var/log/media-cron/batches.jsonl
```

Add a weekly cron job to purge old unreviewed items if `review_dir` is enabled:

```cron
0 4 * * 0 media media-cron review purge \
  --config /etc/media-cron/config.yaml \
  --older-than 30 --force \
  --format json >> /var/log/media-cron/review-purge.jsonl
```

> **Concurrency Safety:** Even if a large 4K batch takes longer than 15 minutes, `StagingLock` prevents overlapping cron runs from touching `staging_dir` simultaneously. The overlapping run exits immediately with code `1`.

### 2. Systemd Service & Timer (Recommended on Linux Hosts)

`/etc/systemd/system/media-cron.service`:

```ini
[Unit]
Description=Media-Cron Library Organization Pipeline
After=network-online.target local-fs.target remote-fs.target
Wants=network-online.target

[Service]
Type=oneshot
User=media
Group=media
EnvironmentFile=/etc/media-cron/secrets.env
ExecStartPre=/usr/local/bin/media-cron routes validate --config /etc/media-cron/config.yaml
ExecStart=/usr/local/bin/media-cron organize --config /etc/media-cron/config.yaml --log-format json
# Exit code 1 can represent lock contention; treat 0 as clean, inspect journal on failure
StandardOutput=journal
StandardError=journal
```

`/etc/systemd/system/media-cron.timer`:

```ini
[Unit]
Description=Run Media-Cron every 15 minutes

[Timer]
OnCalendar=*:0/15
Persistent=true
RandomizedDelaySec=30

[Install]
WantedBy=timers.target
```

Enable with:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now media-cron.timer
```

### 3. Docker / Podman

The official multi-arch image (`ghcr.io/pirish/media-cron`, `linux/amd64` and `linux/arm64`) runs as non-root UID/GID `10001:10001` (`appuser`) with `MEDIA_CRON_CONFIG=/config/config.yaml` and pre-created `/data`, `/config`, and `/cache` directories.

```bash
docker run --rm \
  --user 10001:10001 \
  -v /mnt/pool/data:/data \
  -v /etc/media-cron/config.yaml:/config/config.yaml:ro \
  -v /var/cache/media-cron:/cache \
  -e MEDIA_CRON_QBITTORRENT_PASSWORD="${QBIT_PASS}" \
  -e MEDIA_CRON_MEDIA_SERVER_TOKEN="${JELLYFIN_TOKEN}" \
  -e MEDIA_CRON_LOG_FORMAT=json \
  ghcr.io/pirish/media-cron:latest organize --format json
```

> **Permissions Tip:** Ensure `/mnt/pool/data` and `/var/cache/media-cron` are writable by UID/GID `10001` (or override `--user <uid>:<gid>` to match your NAS/host media user).

### 4. Kubernetes Helm Chart

The official OCI Helm chart (`oci://ghcr.io/pirish/charts/media-cron`, source in [`charts/media-cron/`](../charts/media-cron/)) supports three workload topologies via `workloadType`:

1. **`CronJob` (Default & Recommended):** Runs `media-cron organize` on a schedule with `concurrencyPolicy: Forbid` (Kubernetes-level lock complement to `.media-cron.lock`).
2. **`CronWorkflow`:** Renders an Argo Workflows `argoproj.io/v1alpha1` `CronWorkflow` with configurable `schedule`/`schedules`, `timezone`, `ttlStrategy`, `podGC`, `retryStrategy`, and `workflowMetadata`.
3. **`Deployment`:** Runs a single-replica (`strategy.type: Recreate`) pod for custom entrypoint scripts or continuous loop wrappers.

#### Production `values-prod.yaml` Example

```yaml
workloadType: CronJob

image:
  repository: ghcr.io/pirish/media-cron
  tag: "0.4.0"
  pullPolicy: IfNotPresent

cronjob:
  schedule: "*/15 * * * *"
  concurrencyPolicy: Forbid
  successfulJobsHistoryLimit: 3
  failedJobsHistoryLimit: 2
  restartPolicy: OnFailure
  startingDeadlineSeconds: 600
  command: ["media-cron"]
  args: ["organize", "--format", "json", "--log-format", "json"]

podSecurityContext:
  runAsUser: 10001
  runAsGroup: 10001
  fsGroup: 10001

# Inject sensitive credentials (QBIT password, Jellyfin token, Discogs token) from a Secret
envFromSecret: media-cron-secrets

env:
  - name: MEDIA_CRON_LOG_LEVEL
    value: "info"

persistence:
  data:
    enabled: true
    existingClaim: shared-media-pvc     # Single shared PVC for downloads + staging + libraries
    mountPath: /data
  config:
    enabled: true
    mountPath: /config
  cache:
    enabled: true
    existingClaim: media-cron-cache-pvc
    mountPath: /cache

configmap:
  enabled: true
  data:
    config.yaml: |
      paths:
        staging_dir: "/data/staging"
        destination_dir: "/data/media"
        seed_dir: "/data/downloads/seeding"
        review_dir: "/data/review"
      general:
        mode: "hardlink"
      active_torrent_client: "qbittorrent"
      torrent_clients:
        qbittorrent:
          host: "qbittorrent.media.svc.cluster.local"
          port: 8080
          username: "admin"
          path_mappings:
            - remote_prefix: "/downloads"
              local_prefix: "/data/downloads"

resources:
  requests:
    cpu: 100m
    memory: 128Mi
  limits:
    cpu: 1000m
    memory: 1Gi
```

Deploy with:

```bash
# Create secret for credentials
kubectl create secret generic media-cron-secrets \
  --from-literal=MEDIA_CRON_QBITTORRENT_PASSWORD='...' \
  --from-literal=MEDIA_CRON_MEDIA_SERVER_TOKEN='...'

# Install or upgrade release
helm upgrade --install media-cron oci://ghcr.io/pirish/charts/media-cron \
  -f values-prod.yaml
```

---

## Fast Failure Recovery & Transfer Resumption

Media-Cron is engineered to recover automatically and cheaply from mid-transfer crashes (power loss, OOM kills, container restarts, network interruptions, or disk-full aborts) without operator intervention.

### How `TransferVerifier` Evaluates Leftover Files

Whenever a candidate file or release directory already exists in `staging_dir`, a destination library, or a video spool directory, `TransferVerifier` executes a strict 3-step check:

1. **Inode Short-Circuit**: If `st_ino` and `st_dev` match (already hardlinked), immediately returns `MATCH` with zero bytes read.
2. **Size-First Fast Rejection**: If byte sizes differ (or a directory bundle has missing/extraneous files), immediately rejects as `SIZE_MISMATCH` without reading the file.
3. **Streaming SHA-256 Verification**: Computes SHA-256 in 1 MiB chunks (`chunk_size=1048576`) to confirm byte-for-byte identity (`MATCH` vs `HASH_MISMATCH`).

### Recovery Outcomes by Pipeline Stage

| Stage | Existing Candidate Matches Source (`MATCH`) | Existing Candidate Is Truncated / Corrupt (`SIZE_MISMATCH` / `HASH_MISMATCH`) |
|---|---|---|
| **Staging Ingestion** (`DirectoryScannerInput` / `TorrentInputPlugin`) | **Resumes** existing staged file without re-copying (`items_resumed += 1`, `bytes_saved += size`). In directory mode, cleans up the already-staged source file. | **Purges** corrupt staged artifact (bounded strictly inside `staging_dir`) and restarts a clean transfer (`items_purged += 1`). |
| **Library Placement** (`LibraryOrganizerOutput`) | **Bypasses redundant write** (`transfers_bypassed += 1`, `bytes_saved += size`), cleans up staging source in `move` mode, and still runs post-transfer torrent relocation/tagging. | **Purges** corrupted destination file (bounded strictly inside destination parent) before transferring a clean copy. Permission/I/O purge errors halt the write cleanly to prevent dirty state. |
| **Video Spooling** (`VideoSpoolEngine`) | **Bypasses transfer** (`transfers_bypassed += 1`, `bytes_saved += size`) and still executes `post_ingest_command`. | Safely skips (`SKIP_COLLISION`) to avoid clobbering a distinct existing spool release. |

### Bounded Purge Safety Invariant

`TransferVerifier.purge_item()` enforces strict containment before deleting anything:
- Rejects `/` and rejects deleting any `allowed_parent_roots` directory itself.
- Verifies `target.resolve().relative_to(allowed_root.resolve())` succeeds before unlinking or calling `shutil.rmtree`.
- In `--dry-run` mode, simulates verification and reports projected `items_resumed`, `items_purged`, and `bytes_saved` without deleting anything.

---

## Logging, Telemetry & Secret Security

### JSON Log Record Schema (`--log-format json`)

Every line emitted under `logging.format: json` conforms to:

```json
{
  "timestamp": "2026-12-22T23:01:32.123456+00:00",
  "level": "INFO",
  "logger": "media_cron.pipeline",
  "message": "Completed copy transfer: Movie.mkv -> /data/media/Movies/...",
  "context": {},
  "exception": null
}
```

### Batch Summary Telemetry (`--format json`)

The `stdout` JSON `BatchSummary` provides complete run metrics suitable for Prometheus pushgateways, Loki/Vector pipelines, or webhook alerts:

- Top-level counters: `batch_id`, `started_at`, `completed_at`, `dry_run`, `total_scanned`, `processed_count`, `upgraded_count`, `junk_purged_count`, `skipped_count`, `error_count`, `unrecognized_count`, `review_staged_count`, `exit_code`.
- `recovery`: `items_scanned`, `items_resumed`, `transfers_bypassed`, `items_purged`, `bytes_saved`, `purge_errors`.
- `transfer_summary`: `native_count`, `custom_count`, `builtin_count`, `fallback_count`, `total_bytes_transferred`, `total_duration_ms`.
- `routing_summary`: per-media-type counts (`source_count`, `destination_path`, `destination_type`, `transfer_mode`, `scanned_count`, `processed_count`, `spooled_count`, `review_staged_count`, `skipped_count`, `error_count`, `errors`).
- Domain summaries (present when active): `torrent_summary`, `video_summary`, `music_summary`, `books_summary`, `audiobook_summary`.

### Secret Handling & Automatic Log Redaction

- **Best Practice**: Do not store passwords or API tokens in `config.yaml` (especially ConfigMaps or Git repos). Inject them at runtime via environment variables or Kubernetes `envFromSecret`:
  - `MEDIA_CRON_QBITTORRENT_PASSWORD`
  - `MEDIA_CRON_MEDIA_SERVER_TOKEN`
  - `MEDIA_CRON_DISCOGS_TOKEN`
  - `MEDIA_CRON_HARVESTER_API_KEY` (or per-instance `${ENV_VAR}` placeholders)
  - `MEDIA_CRON_HARVESTER_WEBHOOK_SECRET`
- **Defense in Depth**: `SensitiveDataFilter` inspects every log message and argument (including nested dicts/lists) and masks:
  - Key-value pairs matching `password`, `token`, `secret`, `webhook_secret`, `x-api-key`, `x-harvester-signature`, `api_key`, `api-key`, `auth`, `pass`
  - URL credentials (`http://user:pass@host` -> `http://user:***REDACTED***@host`)
  - `Bearer <token>` and `Basic <credentials>` headers

---

## Troubleshooting Runbooks

### Runbook 1: Staging Lock Contention (Exit Code `1`)

**Symptom:**
`Staging directory '/data/staging' is currently locked by another process.`

**Diagnosis & Resolution:**
1. Check the PID recorded in the lockfile:
   ```bash
   cat /data/staging/.media-cron.lock
   ps -p $(cat /data/staging/.media-cron.lock) -f
   ```
2. Because `StagingLock` uses POSIX `fcntl.flock`, the kernel automatically releases the lock when a process exits or crashes. If `ps` shows an active `media-cron` process, let it finish (and consider widening your cron interval or tuning `transfer.strategy` / hardlink layout).
3. On some NFSv3 mounts without working `rpc.statd`/NLM locking, move `paths.staging_dir` to a local POSIX filesystem or enable NFSv4 locking.

### Runbook 2: Hardlinks Are Silently Falling Back to Full Copies

**Symptom:** Disk usage doubles, transfers take minutes instead of milliseconds, and `transfer_summary` shows high `bytes_transferred`.

**Diagnosis & Resolution:**
1. Verify device IDs of `staging_dir`, `destination_dir`, and `seed_dir`:
   ```bash
   stat -c '%d %n' /data/downloads /data/staging /data/media /data/downloads/seeding
   ```
2. If the device numbers (`%d`) differ, consolidate into a single shared filesystem/volume mount (see [The Single-Mount Rule](#the-single-mount-rule-for-instant-hardlinks--reflinks)).
3. For intentionally separate mounts, explicitly set `transfer_mode: "copy"` on that route and configure `destination.transfer` (e.g., `rsync`) for controlled I/O.

### Runbook 3: Route Skipped / Mount Safety Failure

**Symptom:** Files for one media type are ignored, or `media-cron routes validate` exits `1`.

**Diagnosis & Resolution:**
1. Run:
   ```bash
   media-cron routes list --config /config/config.yaml
   media-cron routes validate --config /config/config.yaml
   ```
2. Confirm the destination root mount is online and readable by UID/GID `10001` (or your service user).
3. Remember: Media-Cron intentionally refuses to create missing route destination roots to prevent filling your host root disk when a NAS disconnects.

### Runbook 4: qBittorrent Connected, But Zero Torrents Ingested

**Symptom:** `test-client` succeeds, but `discovered_torrents` is `0` or logs show `Torrent payload could not be resolved`.

**Diagnosis & Resolution:**
1. Test connectivity:
   ```bash
   media-cron test-client --config /config/config.yaml --format json
   ```
2. Run with verbose logging in dry-run mode:
   ```bash
   media-cron organize --config /config/config.yaml --dry-run -v
   ```
3. Check the 3 most common causes:
   - **Path mapping mismatch**: Verify qBittorrent's reported `content_path` / `save_path` matches `torrent_clients.qbittorrent.path_mappings[].remote_prefix` and resolves to an existing file under `local_prefix`.
   - **Already tagged/categorized**: Torrents with `media-cron-processed` tag or `media-cron-done` category are automatically excluded. Remove the tag/category in qBittorrent (or pass `--torrent-hash <hash>`) to reprocess.
   - **Incomplete or checking state**: Only torrents at `progress >= min_progress` (`1.0`) in `SEEDING`, `COMPLETED`, or `PAUSED` state are eligible.

### Runbook 5: Disk Full (`ENOSPC`) During Transfer

**Symptom:** `TransferDiskFullError: No space left on device` in error output; partial files removed.

**Diagnosis & Resolution:**
1. Free space on the destination filesystem or expand the PVC.
2. Re-run `media-cron organize`: `TransferVerifier` will verify any previously staged files and resume cleanly without re-copying healthy items.
3. Note: Media-Cron deliberately disables `builtin` fallback on `ENOSPC` so it fails fast rather than thrashing a full disk.

### Runbook 6: Review Queue Growing Large

**Symptom:** `review_staged_count` increases across runs.

**Diagnosis & Resolution:**
1. Inspect pending items and failure reasons:
   ```bash
   media-cron review list --status pending
   media-cron review show <item_id>
   ```
2. Look for systemic patterns in `failure_reasons`:
   - `Mismatched media type`: Downloads are landing in the wrong route source folder or torrent category.
   - Unrecognized extension: Add junk extensions to `general.junk_extensions` if they are release clutter.
3. Triage interactively (`media-cron review`) or schedule `media-cron review purge --older-than 30 --force`.

### Runbook 7: Media Server Not Showing Newly Organized Videos

**Symptom:** Files appear in `/data/media/Movies`, but Jellyfin/Emby/Plex does not refresh automatically.

**Diagnosis & Resolution:**
1. Verify `video.enabled: true` and `video.media_server.enabled: true`.
2. Run the diagnostic probe live:
   ```bash
   media-cron test-media-server-notify \
     --provider jellyfin \
     --url http://jellyfin:8096 \
     --token "$JELLYFIN_TOKEN" \
     --no-dry-run
   ```
3. Check `video_summary.rescan_errors` in the JSON batch output. Increase `video.media_server.max_retries` (e.g., `2`) if the media server occasionally restarts during cron windows.

### Runbook 8: External Metadata Lookups Slow or Rate-Limited

**Symptom:** Batch duration spikes when importing large book/music backlogs.

**Diagnosis & Resolution:**
1. Ensure cache files (`books.cache.cache_file`, `audiobook.cache.cache_file`, `music.cache.cache_file`) are on persistent storage (e.g., `/cache` PVC in Kubernetes) so repeated runs hit disk cache instead of upstream APIs.
2. Adjust `rate_limit_delay` and `timeout_seconds` per provider under `*.providers.<name>`.
3. For air-gapped or strictly offline operation, disable external lookups:
   - `books.enable_external_lookup: false`
   - `audiobook.enable_external_lookup: false`
   - `music.enable_external_lookup: false`

### Runbook 9: Media-Harvester Outage, Deconfliction Fail-Closed & Outbox Backlog

**Symptom:** Combined `media-cron organize` returns exit code `1` with `harvester_summary.instances_unreachable > 0`, standalone torrents are skipped, or `harvester_summary.outbox_pending > 0`.

**Diagnosis & Resolution:**
1. Inspect live connectivity, deconfliction cache validity, and pending outbox entries:
   ```bash
   media-cron harvester test --config /config/config.yaml --format json
   media-cron harvester status --config /config/config.yaml --format json
   ```
2. Verify `/cache` (`paths.cache_dir` / `MEDIA_CRON_CACHE_DIR`) is backed by persistent storage (not ephemeral pod storage) so `<cache_dir>/harvester/deconfliction/` and `<cache_dir>/harvester/outbox/` survive container restarts.
3. Once Media-Harvester is reachable again, run `media-cron harvester sync` (or wait for the next cron cycle) to replay all queued callbacks FIFO without re-transferring files.
4. For webhook listener deployments in Kubernetes (`workloadType: Deployment`), bind `MEDIA_CRON_HARVESTER_LISTEN_HOST=0.0.0.0`, inject `MEDIA_CRON_HARVESTER_WEBHOOK_SECRET` from `envFromSecret`, and configure liveness/readiness probes against `GET /healthz` on port `8990`.

---

## Extending Media-Cron (Plugin & Client Registration)

Media-Cron is built around runtime-checkable Python `Protocol` interfaces and global registries so custom integrations require no edits to core pipeline code:

- **Input / Lookup / Output Plugins** ([`media_cron/plugins/base.py`](../media_cron/plugins/base.py), [`media_cron/plugins/registry.py`](../media_cron/plugins/registry.py)):
  - Implement `InputPlugin`, `LookupPlugin`, or `OutputPlugin`.
  - Register via `default_registry.register_input(name, cls)`, `register_lookup(name, cls)`, or `register_output(name, cls)`.
  - Reference the registered name in `config.yaml` under `plugins.input`, `plugins.lookups`, or `plugins.outputs`.
- **Torrent Client Adapters** ([`media_cron/torrent/base.py`](../media_cron/torrent/base.py)):
  - Implement `TorrentClientProtocol` (`client_type`, `test_connection`, `list_completed_torrents`, `get_torrent`, `relocate_storage`, `apply_completion_state`).
  - Register via `TorrentClientRegistry.register("transmission", TransmissionClient)`.
  - Configure under `torrent_clients.<profile>` and set `active_torrent_client`.
- **Metadata & Media Server Providers**:
  - Register custom metadata providers via `default_provider_registry` ([`media_cron/metadata/base.py`](../media_cron/metadata/base.py)).
  - Register custom book converters via `default_converter_registry` ([`media_cron/metadata/converter.py`](../media_cron/metadata/converter.py)).
