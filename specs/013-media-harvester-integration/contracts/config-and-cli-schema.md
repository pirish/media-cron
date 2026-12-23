# Contract: Configuration, Environment Variables, CLI & Telemetry Schema

**Feature**: `013-media-harvester-integration`
**Modules**: `media_cron.config`, `media_cron.harvester.models`, `media_cron.cli`, `media_cron.models`

---

## 1. YAML Configuration Schema (`config.yaml`)

### 1.0 Persistent Cache Path (`paths.cache_dir`)
```yaml
paths:
  staging_dir: "/data/staging"
  cache_dir: "/cache"                          # Default: ~/.media-cron/cache (Container: /cache; env: MEDIA_CRON_CACHE_DIR)
```
All Media-Harvester integration state (`deconfliction/` snapshots and `outbox/` durable callback entries) is stored under `<paths.cache_dir>/harvester/`. Existing per-domain `.media-cron-cache/*.json` defaults remain backward-compatible.

### 1.1 Single-Instance Shorthand (Combined Homelab)
```yaml
harvester:
  enabled: true                                # Default: false (100% standalone when false)
  worker_id: "media-cron-nas-01"               # Default: hostname-based deterministic ID
  url: "http://media-harvester:8989"
  api_key: "mh_live_..."                       # Prefer MEDIA_CRON_HARVESTER_API_KEY env var
  timeout_seconds: 30.0
  max_jobs_per_run: 10
  lease_seconds: 900
  verify_tls: true
  path_mappings:
    - harvester_prefix: "/downloads"
      local_prefix: "/data/downloads"
    - harvester_prefix: "/media"
      local_prefix: "/data/library"
  deconfliction:
    enabled: true                              # Skip Harvester-managed torrents in standalone discovery
    cache_ttl_seconds: 3600
    fail_closed: true                          # Skip torrent intake if Harvester unreachable & cache invalid
  adhoc_handoff:
    mode: "staged_for_import"                  # "disabled" | "staged_for_import" | "already_organized"
    handoff_dir: null                          # Default: <paths.staging_dir>/.harvester-handoff (excluded from directory scanner)
    per_media_mode: {}                         # Optional overrides, e.g., {music: "disabled", books: "staged_for_import"}
    escalate_review_items: true                # Report review_dir & corrupt quarantines to Harvester
  outbox:
    max_age_hours: 168
  listener:
    host: "127.0.0.1"                          # Secure-by-default loopback; override to "0.0.0.0" in containers
    port: 8990
    webhook_secret: ""                         # Mandatory non-empty for `harvester listen` (EXIT_CONFIG_ERROR if empty); prefer MEDIA_CRON_HARVESTER_WEBHOOK_SECRET
    replay_window_seconds: 300
    poll_interval_seconds: 300                 # Periodic safety-net poll even in listener mode
```

### 1.2 Multi-Instance Fleet Configuration (5-Instance Harvester Topology)
```yaml
harvester:
  enabled: true
  worker_id: "media-cron-fleet-worker-01"
  deconfliction:
    enabled: true
    fail_closed: true
  adhoc_handoff:
    mode: "staged_for_import"
    escalate_review_items: true
  instances:
    - id: "harvester-movies"
      url: "http://harvester-movies:8989"
      api_key: "${HARVESTER_MOVIES_API_KEY}"
      media_types: ["movies"]                  # Optional explicit filter; otherwise auto-discovered via /handshake
      path_mappings:
        - harvester_prefix: "/media/movies"
          local_prefix: "/data/library/movies"
    - id: "harvester-books"
      url: "http://harvester-books:8989"
      api_key: "${HARVESTER_BOOKS_API_KEY}"
      media_types: ["books"]
```
- Defining `url`/`api_key` at top level and `instances:` simultaneously is a validation error (`EXIT_CONFIG_ERROR (2)`).
- `${ENV_VAR}` placeholders in `api_key` (single or per-instance) and `listener.webhook_secret` are expanded from `os.environ` during config loading; referencing an unset or empty environment variable when `harvester.enabled: true` raises a configuration error (`EXIT_CONFIG_ERROR (2)`).

---

## 2. Environment Variable Overrides

Follows Media-Cron's existing 6-tier precedence (CLI > Env > YAML > Defaults):

| Environment Variable | Type | Maps To |
|---|---|---|
| `MEDIA_CRON_CACHE_DIR` | `Path` | `paths.cache_dir` (Harvester state stored under `<cache_dir>/harvester/`) |
| `MEDIA_CRON_HARVESTER_ENABLED` | `bool` | `harvester.enabled` |
| `MEDIA_CRON_HARVESTER_URL` | `str` | `harvester.url` |
| `MEDIA_CRON_HARVESTER_API_KEY` | `str` | `harvester.api_key` (redacted in logs) |
| `MEDIA_CRON_HARVESTER_WORKER_ID` | `str` | `harvester.worker_id` |
| `MEDIA_CRON_HARVESTER_TIMEOUT_SECONDS` | `float` | `harvester.timeout_seconds` |
| `MEDIA_CRON_HARVESTER_MAX_JOBS` | `int` | `harvester.max_jobs_per_run` |
| `MEDIA_CRON_HARVESTER_ADHOC_MODE` | `str` | `harvester.adhoc_handoff.mode` |
| `MEDIA_CRON_HARVESTER_HANDOFF_DIR` | `Path` | `harvester.adhoc_handoff.handoff_dir` |
| `MEDIA_CRON_HARVESTER_FAIL_CLOSED` | `bool` | `harvester.deconfliction.fail_closed` |
| `MEDIA_CRON_HARVESTER_LISTEN_HOST` | `str` | `harvester.listener.host` |
| `MEDIA_CRON_HARVESTER_LISTEN_PORT` | `int` | `harvester.listener.port` |
| `MEDIA_CRON_HARVESTER_WEBHOOK_SECRET` | `str` | `harvester.listener.webhook_secret` (redacted in logs) |
| `MEDIA_CRON_HARVESTER_POLL_INTERVAL` | `int` | `harvester.listener.poll_interval_seconds` |

---

## 3. CLI Commands & Flags (`media-cron`)

### 3.1 New `media-cron harvester` Subcommand Group
| Command | Description |
|---|---|
| `media-cron harvester test [--instance ID] [--format text\|json]` | Runs `/handshake`, verifies protocol v1 compatibility, prints enabled/delegated domains, checks path mapping mount safety. Exit `0` on success, `2` on config/protocol error, `3` on connectivity failure. |
| `media-cron harvester status [--instance ID] [--format text\|json]` | Displays configured instances, cached deconfliction summary, pending outbox entries, and pending delegated job counts. |
| `media-cron harvester sync [--instance ID] [--media-type TYPE] [--max-jobs N] [--dry-run] [--format text\|json]` | One-shot CronJob-friendly cycle: drains outbox -> refreshes deconfliction cache -> sends worker heartbeat -> claims & executes delegated jobs -> prints `BatchSummary`. |
| `media-cron harvester worker [--poll-interval SEC]` | Continuous pull-only polling worker (for Kubernetes `Deployment` without inbound HTTP listener). Handles `SIGTERM`/`SIGINT` gracefully after finishing the active job. |
| `media-cron harvester listen [--host HOST] [--port PORT] [--poll-interval SEC]` | Lightweight stdlib HTTP webhook listener (`POST /hooks/harvester`, `GET /healthz`) defaulting to `127.0.0.1:8990` (refuses startup with `EXIT_CONFIG_ERROR (2)` if `webhook_secret` is empty), paired with periodic safety-net polling and single-flight coalesced draining. |

### 3.2 Extensions to Existing Pipeline Commands (`run`, `organize`, `process`)
| CLI Flag | Type | Description |
|---|---|---|
| `--harvester-url TEXT` | String | Override single-instance Media-Harvester URL (implicitly enables integration for this run if API key is provided). |
| `--harvester-api-key TEXT` | String | Override Media-Harvester API key (prefer env var in production). |
| `--no-harvester` | Flag | Force-disable Media-Harvester integration for this invocation (pure standalone override). |
| `--harvester-only` | Flag | Drain outbox and process delegated Media-Harvester jobs only, skipping standalone directory/torrent ingestion. |

> **Combined-Run Exit Code Semantics**: When `harvester.enabled == true` and a combined `run`/`organize`/`process` run completes safe standalone local work while one or more configured Media-Harvester instances are unreachable, Media-Cron MUST exit with `EXIT_PARTIAL_OR_LOCKED (1)` and report `instances_unreachable > 0` in `harvester_summary`.

---

## 4. Telemetry & `BatchSummary` Extension

`BatchSummary.to_dict()` adds an optional `harvester_summary` object (present whenever `harvester.enabled == true`):

```json
{
  "harvester_summary": {
    "enabled": true,
    "instances_contacted": 1,
    "instances_unreachable": 0,
    "jobs_claimed": 3,
    "jobs_completed": 2,
    "jobs_failed": 1,
    "leases_lost": 0,
    "torrents_skipped_deconfliction": 14,
    "adhoc_items_submitted": 1,
    "review_events_escalated": 1,
    "outbox_replayed": 0,
    "outbox_pending": 0,
    "outbox_expired": 0,
    "media_server_rescans_suppressed": 3
  }
}
```
