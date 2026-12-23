---

description: "Dependency-ordered TDD implementation tasks for Media-Harvester Integration & Delegated Worker Mode"
---

# Tasks: Media-Harvester Integration & Delegated Worker Mode

**Input**: Design documents from `/specs/013-media-harvester-integration/`
**Prerequisites**: [plan.md](plan.md), [spec.md](spec.md), [research.md](research.md), [data-model.md](data-model.md), [contracts/media-harvester-integration-api.md](contracts/media-harvester-integration-api.md), [contracts/config-and-cli-schema.md](contracts/config-and-cli-schema.md), [quickstart.md](quickstart.md)

**Tests**: Mandatory per Media-Cron Constitution Principle II (*Test-First & Contract Verification*). Within every foundational and user story phase, unit/contract/integration tests MUST be written first and observed failing before implementation code is authored.

**Organization**: Tasks are grouped by user story (P1 → P2 → P3) so each story can be implemented, tested, and verified independently.

## Format: `[ID] [P?] [Story] Description`

- **[P]**: Can run in parallel (different files, no dependencies on incomplete tasks)
- **[Story]**: User story label (`[US1]`–`[US6]`) for user story phases only
- Exact repository-relative file paths are included in every task description

---

## Phase 1: Setup (Shared Infrastructure)

**Purpose**: Initialize the `media_cron/harvester/` package, container cache default, and log secret redaction rules.

- [X] T001 Create `media_cron/harvester/` package skeleton (`media_cron/harvester/__init__.py`) and unit test package (`tests/unit/harvester/__init__.py`)
- [X] T002 [P] Add `MEDIA_CRON_CACHE_DIR=/cache` runtime environment default in `Dockerfile`
- [X] T003 [P] Add redaction patterns for `X-Api-Key`, `X-Harvester-Signature`, and `webhook_secret` in `media_cron/logging/sanitizer.py`

---

## Phase 2: Foundational (Blocking Prerequisites)

**Purpose**: Core configuration, data models, bidirectional path translation, and stdlib Protocol v1 HTTP transport required by all user stories.

**⚠️ CRITICAL**: No user story work can begin until this phase is complete.

### Tests for Foundational Layer (TDD — Write First) ⚠️

- [X] T004 [P] Write unit tests for `HarvesterIntegrationConfig`, single vs multi-instance mutual-exclusion validation, `${ENV_VAR}` expansion in `api_key`/`webhook_secret`, `__repr__` secret redaction, `PathsConfig.cache_dir`, and `HarvesterBatchSummary` serialization in `tests/unit/harvester/test_harvester_models.py`
- [X] T005 [P] Write unit tests for bidirectional longest-prefix `PathTranslator`, `..` traversal rejection, and destination mount safety checks in `tests/unit/harvester/test_harvester_paths.py`
- [X] T006 [P] Write contract tests for stdlib `HarvesterHttpClient` Protocol v1 headers (`X-Api-Key`, `X-Integration-Protocol: 1`), `verify_tls` toggle, exponential backoff retries on `429`/`502`/`503`/`504`, `426 Upgrade Required` fast-fail, and `/handshake` parsing in `tests/contract/test_harvester_protocol_contract.py`

### Implementation for Foundational Layer

- [X] T007 Implement Harvester configuration, protocol (`HandshakeResult`), job context (`DelegatedJobContext`, `DelegatedJobDirectives`, `DelegatedFailureCode`), state (`DeconflictionSnapshot`, `CallbackOutboxEntry`), telemetry (`HarvesterBatchSummary`), and exception models in `media_cron/harvester/models.py`
- [X] T008 [P] Implement bidirectional longest-prefix `PathTranslator`, traversal guard (`PathTraversalError`), and mount safety validator in `media_cron/harvester/paths.py`
- [X] T009 [P] Implement zero-dependency stdlib `HarvesterHttpClient` (`urllib.request`, `ssl`, retry backoff, `426`/`409` handling, and all Protocol v1 endpoints) in `media_cron/harvester/client.py`
- [X] T010 Extend `PathsConfig` with `cache_dir` (`MEDIA_CRON_CACHE_DIR`, default `~/.media-cron/cache`) and add `HarvesterIntegrationConfig` YAML parsing (including `${ENV_VAR}` placeholder expansion for `api_key`/`webhook_secret` with `EXIT_CONFIG_ERROR` on unset vars) and `MEDIA_CRON_HARVESTER_*` environment variable overrides in `media_cron/config.py`
- [X] T011 Attach optional `harvester_summary: HarvesterBatchSummary | None` to `BatchSummary` and `BatchSummary.to_dict()` in `media_cron/models.py`
- [X] T012 Export foundational Harvester models, exceptions, translator, and HTTP client from `media_cron/harvester/__init__.py`

**Checkpoint**: Foundation ready — user story phases can now proceed in priority order or in parallel.

---

## Phase 3: User Story 1 - Execute Delegated Post-Download Jobs from Media-Harvester (Priority: P1) 🎯 MVP

**Goal**: Enable Media-Cron to claim leased delegated jobs from Media-Harvester, renew leases during long transfers, execute integrity checks, clutter cleanup, optional e-book conversion/OPF/UDC tagging, atomic Recycle Bin upgrade swaps, high-speed transfers with SHA-256 resume, and optional torrent seeding relocation without re-running external metadata lookups or duplicate media-server rescans, while remaining 100% standalone when disabled.

**Independent Test**: Run `media-cron harvester sync` in `--dry-run` and live modes against a mock Media-Harvester server with a pending delegated movie/book job; verify lease heartbeats, `409` fencing, Recycle Bin swap, SHA-256 resume, idempotent completion callback, zero external metadata/Jellyfin/Emby/Plex calls, and zero HTTP calls when `harvester.enabled: false`.

### Tests for User Story 1 (TDD — Write First) ⚠️

- [X] T013 [P] [US1] Write unit tests for `LeaseHeartbeatWorker` (`max(60, lease_seconds // 2)` cadence, `409 Conflict` fencing) and `DelegatedJobExecutor` (integrity validation, junk/sample cleanup, EPUB conversion + OPF/UDC injection, two-phase Recycle Bin swap & rollback, `ENOSPC` fast-abort, SHA-256 resume, and torrent profile selection/relocation) in `tests/unit/harvester/test_harvester_executor.py`
- [X] T014 [P] [US1] Add Protocol v1 contract tests for `/workers/heartbeat`, `/jobs/claim` (`dry_run: true` read-only preview vs live lease claim), `/jobs/{id}/heartbeat` (`409` lease loss), `/jobs/{id}/complete`, and `/jobs/{id}/fail` in `tests/contract/test_harvester_protocol_contract.py`
- [X] T015 [P] [US1] Write end-to-end integration tests for standalone regression (`harvester.enabled=false`, zero HTTP calls) and delegated movie/book sync execution (dry-run + live, zero external lookups/rescans) in `tests/integration/test_harvester_integration.py`

### Implementation for User Story 1

- [X] T016 [US1] Implement `LeaseHeartbeatWorker` background thread with `threading.Event` stop control and `409 Conflict` `lease_lost` fencing in `media_cron/harvester/executor.py`
- [X] T017 [US1] Implement `DelegatedJobExecutor` orchestrating path translation/mount checks, `validate_container_integrity`, junk/sample pruning, Calibre/Python EPUB conversion & OPF/UDC injection, rollback-safe two-phase Recycle Bin upgrade swap, `FileTransferExecutor` + `TransferVerifier` resume, and torrent seeding relocation in `media_cron/harvester/executor.py`
- [X] T018 [US1] Implement `HarvesterCoordinator` handshake, capability discovery, worker heartbeat, dry-run preview, and delegated job claim/execute/report cycle in `media_cron/harvester/coordinator.py`
- [X] T019 [US1] Wire `HarvesterCoordinator` delegated sync and media-server notification suppression into `Pipeline.run()` (guaranteeing zero Harvester network activity when disabled) in `media_cron/pipeline.py`
- [X] T020 [US1] Add `harvester` Typer sub-app with `media-cron harvester sync`, add `--harvester-url`, `--harvester-api-key`, `--no-harvester`, and `--harvester-only` flags to `run`/`organize`/`process`, and render `harvester_summary` in text summary output in `media_cron/cli.py`

**Checkpoint**: User Story 1 (MVP) is independently functional and testable.

---

## Phase 4: User Story 2 - Torrent Client Deconfliction & Safe Offline Operation (Priority: P1)

**Goal**: Prevent Media-Cron from hijacking Harvester-owned torrents during standalone ingestion via cached/fail-closed deconfliction snapshots, buffer unsent callbacks in a durable local FIFO outbox under `<paths.cache_dir>/harvester/outbox/` during outages, and exit with `EXIT_PARTIAL_OR_LOCKED (1)` during combined runs when a configured Harvester instance is unreachable.

**Independent Test**: Run Media-Cron against a mixed pool of Harvester-managed and unmanaged torrents (online, offline with valid cache, and offline without cache under `fail_closed: true`); verify 0% Harvester torrents are touched, combined runs exit `1` on unreachable Harvester while completing safe local work, and buffered completion/failure callbacks replay FIFO on recovery with zero duplicate file transfers.

### Tests for User Story 2 (TDD — Write First) ⚠️

- [X] T021 [P] [US2] Write unit tests for `DeconflictionManager` (multi-instance category/hash/path union, atomic cache persistence under `<paths.cache_dir>/harvester/deconfliction/`, TTL expiration, and fail-closed torrent skipping) in `tests/unit/harvester/test_harvester_deconfliction.py`
- [X] T022 [P] [US2] Write unit tests for `DurableOutbox` (atomic enqueue under `<paths.cache_dir>/harvester/outbox/`, FIFO drain order, removal on `2xx`/terminal `400`/`404`/`409`/`422`, retention on `5xx`/network errors, and `max_age_hours` expiry pruning) in `tests/unit/harvester/test_harvester_outbox.py`
- [X] T023 [P] [US2] Add integration tests for mixed torrent deconfliction, offline fail-closed safety, combined-run `EXIT_PARTIAL_OR_LOCKED (1)` reporting, and durable outbox replay upon Harvester recovery in `tests/integration/test_harvester_integration.py`

### Implementation for User Story 2

- [X] T024 [P] [US2] Implement `DeconflictionManager` with atomic snapshot caching, TTL validation, multi-instance union, and fail-closed gating in `media_cron/harvester/deconfliction.py`
- [X] T025 [P] [US2] Implement `DurableOutbox` with atomic `.tmp` + `os.replace` writes, FIFO draining, terminal vs retryable response handling, and `max_age_hours` expiration pruning in `media_cron/harvester/outbox.py`
- [X] T026 [US2] Update `TorrentInputPlugin` to apply Harvester deconfliction filtering and fail-closed skipping (tracking `torrents_skipped_deconfliction`) in `media_cron/plugins/input/torrent.py`
- [X] T027 [US2] Update `MediaRoutingEngine.discover_route_items()` torrent source discovery to enforce the same Harvester deconfliction filter and fail-closed guard in `media_cron/routing/engine.py`
- [X] T028 [US2] Wire FIFO outbox drain-before-claim, transient callback outbox queuing, deconfliction snapshot refresh, and combined-run `EXIT_PARTIAL_OR_LOCKED (1)` exit semantics into `media_cron/harvester/coordinator.py` and `media_cron/pipeline.py`

**Checkpoint**: User Stories 1 and 2 both work independently with full torrent safety and outage resilience.

---

## Phase 5: User Story 3 - Hybrid Low-Latency Execution via Optional Webhook Listener & Continuous Worker Mode (Priority: P2)

**Goal**: Provide optional continuous pull-only worker (`media-cron harvester worker`) and authenticated stdlib webhook listener (`media-cron harvester listen`) modes with `127.0.0.1:8990` secure default, mandatory `webhook_secret`, HMAC-SHA256 + replay-window enforcement, burst coalescing under `StagingLock`, and graceful shutdown.

**Independent Test**: Verify empty-secret refusal (`EXIT_CONFIG_ERROR (2)`), start `harvester listen`, send stale-timestamp (`401`), bad-signature (`403`), `media_cron.test` (`200`), and a rapid burst of valid `media_cron.job_available` (`202`) webhooks; verify job claiming starts within 2 seconds, bursts coalesce into a single follow-up drain without lock conflicts, and `SIGTERM` exits cleanly.

### Tests for User Story 3 (TDD — Write First) ⚠️

- [X] T029 [P] [US3] Write contract tests for `POST /hooks/harvester` (HMAC-SHA256 verification, `±replay_window_seconds` `401` rejection, signature mismatch `403`, `media_cron.test` `200`, `media_cron.job_available` `202`, unknown event `202`, `GET /healthz`, and empty `webhook_secret` `EXIT_CONFIG_ERROR (2)`) in `tests/contract/test_harvester_webhook_contract.py`
- [X] T030 [P] [US3] Add integration tests for webhook burst coalescing under `StagingLock` (<2s claim latency) and continuous `harvester worker` polling with graceful `SIGTERM` shutdown in `tests/integration/test_harvester_integration.py`

### Implementation for User Story 3

- [X] T031 [US3] Implement `SingleFlightDrainCoordinator` and stdlib `ThreadingHTTPServer` webhook listener (`HarvesterWebhookServer`, default `127.0.0.1:8990`, mandatory non-empty `webhook_secret`, `hmac.compare_digest` + timestamp replay window, `/healthz`, safety-net poll fallback, and graceful `SIGTERM`/`SIGINT` handling) in `media_cron/harvester/listener.py`
- [X] T032 [US3] Implement continuous pull-only `run_polling_worker()` loop with graceful shutdown handling in `media_cron/harvester/listener.py`
- [X] T033 [US3] Add `media-cron harvester worker` and `media-cron harvester listen` CLI commands (`--host`, `--port`, `--poll-interval`) with empty-secret `EXIT_CONFIG_ERROR (2)` guard in `media_cron/cli.py`

**Checkpoint**: Pure CronJob, continuous pull worker, and signed push-listener execution modes all operate cleanly.

---

## Phase 6: User Story 4 - Feed Ad-Hoc / Unmanaged Media into Media-Harvester (Priority: P2)

**Goal**: Allow Media-Cron to clean, verify, and optionally convert unmanaged directory/torrent downloads and hand them off to the owning Media-Harvester instance in `staged_for_import` (atomically placed in scanner-excluded `adhoc_handoff.handoff_dir` and buffered in outbox if offline) or `already_organized` mode (suppressing duplicate local rescans when Harvester confirms notification dispatch).

**Independent Test**: Drop unmanaged media in a standalone source directory; verify `staged_for_import` atomically places cleaned files in `<staging_dir>/.harvester-handoff/<item_id>/` (ignored on subsequent runs) and posts `/adhoc-intake` (or queues in outbox when offline without local fallback), verify `already_organized` suppresses local Jellyfin/Emby/Plex rescans when `media_server_notified: true`, and verify unowned domains fall back cleanly to standalone organization.

### Tests for User Story 4 (TDD — Write First) ⚠️

- [X] T034 [P] [US4] Write unit tests for `AdhocHandoffManager` (`disabled`/`staged_for_import`/`already_organized` modes, `per_media_mode` overrides, atomic `.tmp_` → `<handoff_dir>/<item_id>/` staging, offline outbox queuing without local fallback, and multi-instance domain routing + explicit-first tie-breaking) in `tests/unit/harvester/test_harvester_handoff.py`
- [X] T035 [P] [US4] Add integration tests for `staged_for_import` non-rescan isolation, `already_organized` rescan suppression, multi-instance domain routing, and unowned-domain standalone fallback in `tests/integration/test_harvester_integration.py`

### Implementation for User Story 4

- [X] T036 [US4] Update `DirectoryScannerInput.discover()` to exclude configured `adhoc_handoff.handoff_dir` (in addition to dot-prefixed directories) from standalone scanning in `media_cron/plugins/input/directory.py`
- [X] T037 [US4] Implement `AdhocHandoffManager` (instance domain resolver with explicit-first tie-breaking, atomic handoff directory staging, outbound path translation, `POST /adhoc-intake` submission, offline outbox buffering, and rescan suppression accounting) in `media_cron/harvester/handoff.py`
- [X] T038 [US4] Integrate `AdhocHandoffManager` into `Pipeline.run()` for unmanaged items (bypassing local library placement in `staged_for_import` mode, suppressing duplicate media server rescans when confirmed, and falling back cleanly for unowned domains) in `media_cron/pipeline.py`

**Checkpoint**: Ad-hoc downloads flow cleanly into Media-Harvester without re-scan loops or duplicate notifications.

---

## Phase 7: User Story 5 - Unified Quarantine & Review Queue Escalation (Priority: P2)

**Goal**: Report corrupt-container quarantines and unrecognized ad-hoc items staged into `review_dir` to Media-Harvester (`POST /review-events`, outbox-buffered if offline) and synchronize `resolved` / `dismissed` status back (`POST /review-events/{id}/status`) when operators act via `media-cron review`.

**Independent Test**: Trigger both a corrupt-container delegated failure and an unrecognized ad-hoc review item; verify structured escalations arrive at Media-Harvester (or buffer in outbox when offline), then run `media-cron review resolve` and `review discard` and verify status sync payloads reach Media-Harvester.

### Tests for User Story 5 (TDD — Write First) ⚠️

- [X] T039 [P] [US5] Add unit tests for `escalate_review_item()` and `sync_review_status()` (corrupt quarantine reporting, `review_dir` escalation with translated paths & hints, offline outbox queuing, `resolved`/`dismissed` sync, and no terminal sync on `ReviewAction.REINGEST`) in `tests/unit/harvester/test_harvester_handoff.py`
- [X] T040 [P] [US5] Add integration tests for unrecognized staging → review escalation → `media-cron review resolve` / `review discard` status synchronization in `tests/integration/test_harvester_integration.py`

### Implementation for User Story 5

- [X] T041 [US5] Implement `escalate_review_item()` and `sync_review_status()` (with bidirectional path translation and durable outbox fallback) in `media_cron/harvester/handoff.py`
- [X] T042 [US5] Wire corrupt-container and `REVIEW_STAGE` review escalation calls into `Pipeline.run()` when `adhoc_handoff.escalate_review_items` is true in `media_cron/pipeline.py`
- [X] T043 [US5] Wire Harvester status sync (`resolved` on `ReviewAction.ORGANIZE_NOW`, `dismissed` on `ReviewAction.DISCARD`, leaving the external review event open on `ReviewAction.REINGEST`) into `ReviewManager.resolve_item()` in `media_cron/review/manager.py`

**Checkpoint**: Quarantine and manual review triage states remain synchronized across both applications.

---

## Phase 8: User Story 6 - Multi-Instance Fleet Routing, Diagnostics & Observability (Priority: P3)

**Goal**: Provide `media-cron harvester test` and `media-cron harvester status` diagnostic commands (text and clean JSON on `stdout`), validate multi-instance fleet handshake/mount safety with deterministic exit codes (`0`/`2`/`3`), and verify zero unredacted secrets across all streams and rotating log files.

**Independent Test**: Configure a 2-instance fleet (`harvester-movies` and `harvester-books`) with distinct path prefix mappings, run `harvester test` and `harvester status` in text and JSON modes, verify exit codes (`0` healthy, `2` config/protocol `426`, `3` unreachable), and verify `0` leaked API keys or webhook secrets across `stdout`, `stderr`, and log files.

### Tests for User Story 6 (TDD — Write First) ⚠️

- [X] T044 [P] [US6] Write contract tests for config/env/CLI precedence, single vs multi-instance validation, `harvester test` (`0`/`2`/`3` exit codes), `harvester status` text/JSON schema, and secret redaction across `stdout`, `stderr`, and rotating log files (`SC-006`) in `tests/contract/test_harvester_config_cli_contract.py`
- [X] T045 [P] [US6] Add multi-instance fleet integration tests (2+ domain-isolated Harvester instances, distinct bidirectional path mappings, aggregated `harvester_summary` JSON telemetry) in `tests/integration/test_harvester_integration.py`

### Implementation for User Story 6

- [X] T046 [US6] Implement `test_instances()` (handshake, protocol v1, auth, domain discovery, mount safety validation) and `get_status()` (cached deconfliction summary, pending outbox entries, pending delegated job counts) in `media_cron/harvester/coordinator.py`
- [X] T047 [US6] Add `media-cron harvester test` and `media-cron harvester status` commands (`--instance`, `--format text|json`) with deterministic exit codes (`0`, `2`, `3`) in `media_cron/cli.py`

**Checkpoint**: All 6 user stories are independently implemented, tested, and observable.

---

## Phase 9: Polish, Documentation & Cross-Cutting Verification

**Purpose**: Fulfill Constitution Principle VI (*Documentation Required*), validate all quickstart scenarios, and pass repository quality gates.

- [X] T048 [P] Update `docs/configuration.md` with `paths.cache_dir`, `harvester.*` single/multi-instance YAML schema, `adhoc_handoff.handoff_dir`, `listener.*` defaults, and all `MEDIA_CRON_CACHE_DIR` / `MEDIA_CRON_HARVESTER_*` environment variables
- [X] T049 [P] Update `docs/workflows.md` with Media-Harvester Delegated Worker, Ad-Hoc Feeder (`staged_for_import` / `already_organized`), and Multi-Instance Fleet workflow patterns
- [X] T050 [P] Update `docs/operations.md` with `media-cron harvester {test,status,sync,worker,listen}` CLI commands, Kubernetes `Deployment` webhook listener manifest, `/cache` PVC sizing, and deconfliction/outbox troubleshooting runbooks
- [X] T051 [P] Update `README.md` with Media-Harvester integration highlights and links to updated documentation guides
- [X] T052 Run `specs/013-media-harvester-integration/quickstart.md` validation checks and full automated quality gates (`pytest -v`, `ruff check .`, `ruff format --check .`) to confirm `SC-001`–`SC-006` and zero standalone regressions

---

## Dependencies & Execution Order

### Phase Dependencies

- **Phase 1 (Setup)**: No dependencies — start immediately.
- **Phase 2 (Foundational)**: Depends on Phase 1 — **BLOCKS** all user story phases (`US1`–`US6`).
- **Phase 3 (`US1`, P1 MVP)**: Depends on Phase 2. Establishes `HarvesterCoordinator` and `DelegatedJobExecutor`.
- **Phase 4 (`US2`, P1)**: Depends on Phase 2 (and wires into `HarvesterCoordinator`/`Pipeline` from `US1` in T028; T021–T027 can be developed in parallel with `US1`).
- **Phase 5 (`US3`, P2)**: Depends on Phase 2 and `US1` (`HarvesterCoordinator.sync()` called by `SingleFlightDrainCoordinator`).
- **Phase 6 (`US4`, P2)**: Depends on Phase 2 and `US2` (`DurableOutbox` for offline `staged_for_import` buffering).
- **Phase 7 (`US5`, P2)**: Depends on Phase 2, `US2` (`DurableOutbox`), and `US4` (`media_cron/harvester/handoff.py`).
- **Phase 8 (`US6`, P3)**: Depends on Phase 2, `US1` (`HarvesterCoordinator`), and `US2` (`DeconflictionManager`, `DurableOutbox`).
- **Phase 9 (Polish & Documentation)**: Depends on completion of all user story phases.

### Parallel Opportunities

- **Phase 1**: T002 (`Dockerfile`) and T003 (`sanitizer.py`) run in parallel after T001.
- **Phase 2**: All foundational tests (T004, T005, T006) run in parallel; after T007 (`models.py`), T008 (`paths.py`) and T009 (`client.py`) run in parallel.
- **Within Every User Story**: All `[P]` test tasks can be authored concurrently before implementation begins.
- **Cross-Story Parallelism**: After Phase 2 + `US1` + `US2`, `US3` (listener), `US4`/`US5` (handoff & review sync), and `US6` (diagnostics) touch largely distinct production modules and can proceed in parallel (coordinate merges on shared `tests/integration/test_harvester_integration.py` or split into per-story integration files if staffed concurrently).
- **Phase 9**: All four documentation updates (T048–T051) run in parallel prior to final gate verification (T052).

---

## Parallel Execution Examples

### Foundational Phase (Phase 2)

```bash
# Author all foundational TDD test suites in parallel:
Task: "T004 [P] Unit tests for Harvester models in tests/unit/harvester/test_harvester_models.py"
Task: "T005 [P] Unit tests for PathTranslator in tests/unit/harvester/test_harvester_paths.py"
Task: "T006 [P] Contract tests for HarvesterHttpClient in tests/contract/test_harvester_protocol_contract.py"

# After T007 (models.py), implement translator and HTTP client in parallel:
Task: "T008 [P] Implement PathTranslator in media_cron/harvester/paths.py"
Task: "T009 [P] Implement HarvesterHttpClient in media_cron/harvester/client.py"
```

### User Story 2 (Phase 4)

```bash
# Author deconfliction and outbox unit tests in parallel:
Task: "T021 [P] [US2] Unit tests for DeconflictionManager in tests/unit/harvester/test_harvester_deconfliction.py"
Task: "T022 [P] [US2] Unit tests for DurableOutbox in tests/unit/harvester/test_harvester_outbox.py"

# Implement both independent persistence modules in parallel:
Task: "T024 [P] [US2] Implement DeconflictionManager in media_cron/harvester/deconfliction.py"
Task: "T025 [P] [US2] Implement DurableOutbox in media_cron/harvester/outbox.py"
```

---

## Implementation Strategy

### MVP First (User Story 1 + User Story 2)

1. Complete **Phase 1 (Setup)** and **Phase 2 (Foundational)**.
2. Complete **Phase 3 (`US1` — Delegated Job Execution)** → **Checkpoint**: Validate dry-run/live delegated job execution and standalone zero-regression (`SC-001`, `SC-002`).
3. Complete **Phase 4 (`US2` — Torrent Deconfliction & Durable Outbox)** → **Checkpoint**: Validate zero torrent hijacking (`SC-003`) and outage callback replay (`SC-004`). Together `US1` + `US2` form a production-safe CronJob MVP.

### Incremental Delivery

4. Add **Phase 5 (`US3` — Optional Webhook Listener & Continuous Worker)** → Validate `<2s` signed wake-ups (`SC-005`).
5. Add **Phase 6 (`US4` — Ad-Hoc Feeder)** and **Phase 7 (`US5` — Review Escalation & Sync)**.
6. Add **Phase 8 (`US6` — Multi-Instance Diagnostics & Secret Redaction)** → Validate `SC-006`.
7. Complete **Phase 9 (Documentation & Final Verification)** → Pass `pytest -v`, `ruff check .`, `ruff format --check .`.
