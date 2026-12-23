# Implementation Plan: Media-Harvester Integration & Delegated Worker Mode

**Branch**: `013-media-harvester-integration` | **Date**: 2026-12-22 | **Spec**: [spec.md](spec.md)

**Input**: Feature specification from `/specs/013-media-harvester-integration/spec.md`

## Summary

Integrate **Media-Cron** as an optional delegated post-download execution engine and ad-hoc media feeder for **Media-Harvester** (single combined instance or 5-instance domain-isolated fleet) while preserving 100% standalone independence when `harvester.enabled` is `false` (default). The implementation adds a dedicated, zero-dependency stdlib package (`media_cron/harvester/`) covering:
1. **Protocol v1 HTTP Client & Fleet Coordinator** (`client.py`, `coordinator.py`): Handshake & version verification (`426` fast-fail), worker heartbeats, multi-instance domain routing, bidirectional longest-prefix path translation with traversal guards, and exponential backoff retries using Python stdlib `urllib.request`/`ssl`.
2. **Delegated Job Executor & Lease Fencing** (`executor.py`): Claims leased jobs, runs a background `LeaseHeartbeatWorker` thread (`max(60, lease_seconds // 2)` interval) that immediately fences on `409 Conflict`, reuses Media-Cron's integrity validator, clutter/sample cleaner, Calibre/Python EPUB converter + OPF/UDC injector, atomic Recycle Bin swap, `FileTransferExecutor`, `TransferVerifier` SHA-256 resume, and torrent relocation—bypassing external metadata lookups and suppressing duplicate media-server rescans.
3. **Deconfliction Cache & Durable Local Outbox** (`deconfliction.py`, `outbox.py`): Persists state atomically under a new top-level `paths.cache_dir` (`MEDIA_CRON_CACHE_DIR`, default `~/.media-cron/cache`, container default `/cache`) → `<cache_dir>/harvester/`, enforces fail-closed torrent deconfliction during Harvester outages, and replays unsent completion/failure/ad-hoc/review callbacks in FIFO order with configurable expiry (`max_age_hours`).
4. **Ad-Hoc Handoff & Unified Review Escalation** (`handoff.py`): Stages `staged_for_import` unmanaged items atomically into a scanner-excluded `adhoc_handoff.handoff_dir` (default `<staging_dir>/.harvester-handoff/`), queues offline submissions in the durable outbox without local fallback, escalates `review_dir` and corrupt-container items via `POST /review-events`, and syncs local `media-cron review` resolutions back to Media-Harvester.
5. **Hybrid Execution CLI & Optional Webhook Listener** (`listener.py`, `cli.py`): Adds `media-cron harvester {test,status,sync,worker,listen}` plus `--harvester-url`, `--harvester-api-key`, `--no-harvester`, `--harvester-only` on `run`/`organize`/`process`, with combined-run unreachable exit code `EXIT_PARTIAL_OR_LOCKED (1)` and an HMAC-SHA256 / replay-protected stdlib `ThreadingHTTPServer` listener defaulting to `127.0.0.1:8990` (refusing startup with `EXIT_CONFIG_ERROR (2)` if `webhook_secret` is empty).

## Technical Context

**Language/Version**: Python 3.11+

**Primary Dependencies**: Python Standard Library (`urllib.request`, `urllib.error`, `http.server`, `ssl`, `hmac`, `hashlib`, `threading`, `signal`, `socket`, `json`, `pathlib`, `dataclasses`, `enum`, `datetime`, `uuid`), `typer>=0.9.0` (CLI), `pyyaml>=6.0` (YAML config), `tinytag>=1.10.0` (existing audio tags) — zero new third-party dependencies.

**Storage**: Local POSIX / shared NAS filesystem mounts (`paths.staging_dir`, `paths.destination_dir`, `paths.review_dir`, `adhoc_handoff.handoff_dir`, `recycle_bin_path`) and atomic JSON persistence under `<paths.cache_dir>/harvester/{deconfliction,outbox}/`.

**Testing**: `pytest>=7.0.0`, `pytest-mock>=3.10.0`, `ruff>=0.1.0` (with stdlib `http.server` in-process mock Harvester servers for contract and integration tests).

**Target Platform**: Linux / POSIX hosts, Docker/Podman containers (`UID 10001`, `/cache` mount), Kubernetes `CronJob` (pull) and `Deployment` (continuous `worker` / `listen`).

**Project Type**: Library + CLI batch media automation tool with optional lightweight HTTP wake-up listener (`media-cron`).

**Performance Goals**: Validly signed webhook wake-up triggers initiate job claiming within `<2s` (`SC-005`); webhook endpoint acknowledges `202 Accepted` in `<50ms`; delegated transfers preserve full OS-native/custom transfer throughput and SHA-256 resume savings.

**Constraints**: Zero third-party HTTP/web dependencies; zero HTTP calls when `harvester.enabled: false`; zero unredacted API keys or webhook secrets in `stdout`, `stderr`, or rotating log files (`SC-006`); single-writer concurrency enforced by `StagingLock` (`.media-cron.lock`); side-effect-free `--dry-run`.

**Scale/Scope**: 1 new core package (`media_cron/harvester/`), extensions to `media_cron/config.py`, `media_cron/models.py`, `media_cron/pipeline.py`, `media_cron/cli.py`, `media_cron/plugins/input/directory.py`, `media_cron/plugins/input/torrent.py`, `media_cron/routing/engine.py`, `media_cron/review/manager.py`, `media_cron/logging/sanitizer.py`, `Dockerfile`, comprehensive unit/contract/integration tests, and documentation updates (`docs/` and `README.md`).

## Constitution Check

*GATE: Must pass before Phase 0 research. Re-check after Phase 1 design.*

| Principle | Gate Assessment | Status |
|-----------|-----------------|--------|
| **I. Library-First & CLI-Driven** | All integration logic is encapsulated in standalone reusable modules under `media_cron/harvester/` decoupled from cron/CLI. Exposed via `media-cron harvester {test,status,sync,worker,listen}` and existing pipeline flags with strict `stdout` (JSON/text) vs `stderr` (logs) UNIX stream isolation and zero third-party networking dependencies. | **PASS** |
| **II. Test-First & Contract Verification (NON-NEGOTIABLE)** | TDD unit tests (config/precedence, path mapping/traversal, deconfliction/fail-closed, outbox FIFO/expiry, lease fencing, Recycle Bin swap, HMAC/replay listener), Protocol v1 contract tests against an in-process mock Harvester server, and end-to-end pipeline/CLI integration tests will be authored before implementation. | **PASS** |
| **III. Idempotency & Failure Resilience** | Deterministic idempotency keys (`complete:<job_id>:<attempt>`, `fail:<job_id>:<attempt>`), atomic `.tmp` + `os.replace` writes for cache/outbox/handoff bundles, two-phase rollback-safe Recycle Bin swap, `409 Conflict` lease fencing, SHA-256 resume reuse, exclusive `StagingLock`, and verified read-only `--dry-run`. | **PASS** |
| **IV. Structured Observability & Diagnosability** | Structured `HarvesterBatchSummary` attached to `BatchSummary`, deterministic exit codes (`0`, `1` for partial/locked/combined-run unreachable, `2` for config/protocol `426`/missing webhook secret, `3` for fatal/connectivity failure in `test`), and full secret redaction (`***REDACTED***`) in `SensitiveDataFilter` and dataclass `__repr__`. | **PASS** |
| **V. Container-Native & Environment Isolation** | Declarative YAML + `MEDIA_CRON_HARVESTER_*` and `MEDIA_CRON_CACHE_DIR` env vars; all persistent Harvester state isolated under `<paths.cache_dir>/harvester/` (container `/cache` PVC); supports both Kubernetes `CronJob` (`harvester sync` / `organize`) and `Deployment` (`harvester worker` / `harvester listen`). | **PASS** |
| **VI. Documentation Required** | Dedicated documentation update scope planned for `docs/configuration.md`, `docs/workflows.md`, `docs/operations.md`, and `README.md` covering all new YAML/env/CLI options, delegated/ad-hoc/fleet workflows, and operational runbooks. | **PASS** |

*Post-Phase 1 Re-Check*: All Phase 0 and Phase 1 design artifacts (`research.md`, `data-model.md`, `contracts/media-harvester-integration-api.md`, `contracts/config-and-cli-schema.md`, `quickstart.md`) satisfy all six constitutional principles with zero violations.

## Project Structure

### Documentation (this feature)

```text
specs/013-media-harvester-integration/
├── plan.md                                      # This file (/speckit-plan command output)
├── research.md                                  # Phase 0 architecture & design decisions
├── data-model.md                                # Phase 1 entities, validation rules, state machines
├── quickstart.md                                # Phase 1 runnable end-to-end validation guide
├── checklists/
│   └── requirements.md                          # Spec quality checklist (16/16 passing)
├── contracts/
│   ├── media-harvester-integration-api.md       # Protocol v1 client, webhook listener, outbox & cache schemas
│   └── config-and-cli-schema.md                 # YAML, env vars, CLI commands/flags, telemetry schema
└── tasks.md                                     # Phase 2 output (/speckit-tasks - NOT created by /speckit-plan)
```

### Source Code (repository root)

```text
media_cron/
├── config.py                                    # Add PathsConfig.cache_dir (MEDIA_CRON_CACHE_DIR) + HarvesterIntegrationConfig parsing & env overrides
├── models.py                                    # Attach HarvesterBatchSummary to BatchSummary
├── pipeline.py                                  # Integrate Harvester sync, deconfliction filtering, ad-hoc handoff, review escalation, rescan suppression & exit code 1 on unreachable
├── cli.py                                       # Add `harvester` command group (test, status, sync, worker, listen) + pipeline flags (--harvester-url, --harvester-api-key, --no-harvester, --harvester-only)
├── logging/
│   └── sanitizer.py                             # Ensure X-Api-Key, X-Harvester-Signature, api_key, webhook_secret patterns are scrubbed
├── plugins/
│   └── input/
│       ├── directory.py                         # Exclude adhoc_handoff.handoff_dir (and dot-prefixed dirs) from scanning
│       └── torrent.py                           # Accept deconfliction filter (skip managed categories/hashes; fail-closed skip)
├── routing/
│   └── engine.py                                # Apply Harvester deconfliction filter & fail-closed guard on per-media torrent routes
├── review/
│   └── manager.py                               # Optional Harvester status sync hook on resolve/discard
└── harvester/                                   # NEW: Zero-dependency Media-Harvester integration subsystem
    ├── __init__.py                              # Public exports
    ├── models.py                                # Config dataclasses, HandshakeResult, DelegatedJobContext, DeconflictionSnapshot, CallbackOutboxEntry, HarvesterBatchSummary, custom exceptions
    ├── paths.py                                 # Bidirectional longest-prefix PathTranslator + traversal guard + mount safety check
    ├── client.py                                # Stdlib urllib HTTP client (Protocol v1 headers, TLS toggle, exponential backoff retry, 426 mismatch detection)
    ├── deconfliction.py                         # DeconflictionManager (multi-instance union, atomic cache read/write, TTL, fail-closed gate)
    ├── outbox.py                                # DurableOutbox (atomic JSON queue under <cache_dir>/harvester/outbox/, FIFO drain, max_age_hours pruning)
    ├── executor.py                              # DelegatedJobExecutor + LeaseHeartbeatWorker (409 fencing, integrity, cleanup, EPUB/OPF/UDC, atomic Recycle Bin swap, transfer/resume, torrent relocation)
    ├── handoff.py                               # AdhocHandoffManager (scanner-excluded handoff staging, multi-instance routing, offline outbox queuing, review escalation & status sync)
    ├── coordinator.py                           # HarvesterCoordinator (fleet handshake, outbox-first drain, worker heartbeat, sync orchestration, dry-run preview)
    └── listener.py                              # Stdlib ThreadingHTTPServer webhook listener (HMAC-SHA256, replay window, /healthz, SingleFlightDrainCoordinator, SIGTERM graceful shutdown)

Dockerfile                                       # Add ENV MEDIA_CRON_CACHE_DIR=/cache

docs/
├── configuration.md                             # Update with paths.cache_dir, harvester.* schema, and MEDIA_CRON_HARVESTER_* / MEDIA_CRON_CACHE_DIR env vars
├── workflows.md                                 # Add Delegated Worker, Ad-Hoc Feeder, and Multi-Instance Fleet workflow patterns
└── operations.md                                # Add `harvester` CLI commands, listener Deployment config, and deconfliction/outbox troubleshooting runbooks
README.md                                        # Highlight Media-Harvester integration and link updated docs

tests/
├── contract/
│   ├── test_harvester_protocol_contract.py      # Protocol v1 HTTP headers, handshake, 426 mismatch, claim/heartbeat/409/complete/fail, adhoc-intake, review-events
│   ├── test_harvester_webhook_contract.py       # HMAC-SHA256 verification, replay window (401/403), media_cron.test, media_cron.job_available coalescing, /healthz
│   └── test_harvester_config_cli_contract.py    # Single vs multi-instance validation, precedence, env overrides, CLI exit codes, JSON stdout/stderr & secret redaction
├── unit/
│   └── harvester/
│       ├── test_harvester_models.py             # Config validation, repr redaction, summary serialization
│       ├── test_harvester_paths.py              # Bidirectional longest-prefix mapping, traversal rejection, mount checks
│       ├── test_harvester_deconfliction.py      # Multi-instance snapshot union, TTL expiry, fail-closed gating
│       ├── test_harvester_outbox.py             # Atomic enqueue, FIFO replay, terminal vs retryable responses, max_age_hours expiry
│       ├── test_harvester_executor.py           # Delegated directives, heartbeat 409 fencing, Recycle Bin swap & rollback, ENOSPC, EPUB conversion, torrent relocation
│       └── test_harvester_handoff.py            # Scanner-excluded handoff staging, offline outbox fallback, multi-instance domain tie-breaking, review status sync
└── integration/
    └── test_harvester_integration.py            # End-to-end tests with in-process mock Harvester server (standalone regression, combined sync, outage + recovery, webhook burst, review lifecycle)
```

**Structure Decision**: Single-project library + CLI package layout (`media_cron/` and `tests/`). Isolating all Media-Harvester integration concerns inside `media_cron/harvester/` keeps the standalone pipeline untouched when `harvester.enabled: false` while reusing `FileTransferExecutor`, `TransferVerifier`, `validate_container_integrity`, `BookLookupPlugin`/converters, `TorrentClientRegistry`, `ReviewManager`, and `StagingLock` directly without duplication.

## Complexity Tracking

> **Fill ONLY if Constitution Check has violations that must be justified**

No constitutional violations. All six gates pass without exception.
