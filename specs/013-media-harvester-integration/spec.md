# Feature Specification: Media-Harvester Integration & Delegated Worker Mode

**Feature Branch**: `013-media-harvester-integration`
**Created**: 2026-12-18
**Status**: Draft
**Input**: User description: "Media-cron and media-harvester have some overlap with functionality. Create specs for each application to integrate them together — with media-harvester as brain & catalog, media-cron as optional delegated execution engine & ad-hoc feeder, hybrid durable job queue + optional push trigger, unified notifications/deconfliction/metadata/triage, and full standalone independence."

---

## Clarifications

### Session 2026-12-22
- Q: When ad-hoc handoff runs in `staged_for_import` mode, where should Media-Cron place prepared files so future runs do not re-scan or re-submit them while waiting for Media-Harvester to import them? (FR-011) → A: Move/stage prepared items into a dedicated handoff directory (configurable `adhoc_handoff.handoff_dir`, defaulting to `<staging_dir>/.harvester-handoff/<item_id>/`) that Media-Cron's normal directory scanner excludes.
- Q: During a combined `media-cron organize` run (with both Media-Harvester integration and standalone local sources active), what exit code should Media-Cron return if a configured Media-Harvester instance is unreachable while all local standalone work succeeds? (FR-009, FR-014) → A: Return `EXIT_PARTIAL_OR_LOCKED (1)` whenever any configured Media-Harvester instance is unreachable during the run, while still completing safe standalone work and buffering callbacks in the outbox.
- Q: What default bind address and missing-secret startup policy should `media-cron harvester listen` enforce? (FR-013) → A: Default bind address to `127.0.0.1` (overridable via config, environment variable, or `--host`) and refuse to start with `EXIT_CONFIG_ERROR (2)` if `webhook_secret` is empty.
- Q: When ad-hoc handoff is configured in `staged_for_import` mode and the target Media-Harvester instance is temporarily unreachable, how should Media-Cron handle the prepared ad-hoc item? (FR-010, FR-011) → A: Keep the prepared item in the dedicated handoff directory and queue the `POST /adhoc-intake` request in the durable local outbox for FIFO replay once Media-Harvester recovers (do not organize locally).
- Q: How should Media-Cron configure the persistent directory that stores Media-Harvester integration state (the deconfliction cache and durable callback outbox)? (FR-009, FR-010) → A: Add a top-level `paths.cache_dir` (env `MEDIA_CRON_CACHE_DIR`, default `~/.media-cron/cache`, container default `/cache`) and store Harvester state under `<paths.cache_dir>/harvester/`, keeping existing per-domain cache file defaults backward-compatible.

---

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Execute Delegated Post-Download Jobs from Media-Harvester (Priority: P1) 🎯 MVP

An operator running Media-Cron alongside Media-Harvester enables Media-Harvester integration so Media-Cron acts as the high-speed post-download processing and transfer engine for Harvester-managed downloads. During each scheduled run (or dedicated sync invocation), Media-Cron connects to one or more configured Media-Harvester instances, claims leased delegated jobs, executes requested integrity validation, junk/sample cleanup, optional e-book conversion and OPF/UDC tagging, Recycle Bin upgrade handling, high-speed OS-native or custom file transfers with SHA-256 failure resumption, and optional torrent seeding relocation—using Media-Harvester's authoritative metadata and target paths directly without re-running metadata provider lookups or sending duplicate media server rescans—and reports structured results back to Media-Harvester.

**Why this priority**: Directly delivers the core value of integrating both applications: pairing Media-Cron's specialized file processing, container integrity, e-book conversion, transfer acceleration, and resume engine with Media-Harvester's authoritative library catalog while eliminating duplicated lookups and rescans.

**Independent Test**: Configure Media-Cron with a mock or live Media-Harvester endpoint, provide a pending delegated job containing authoritative metadata and target paths, run a Media-Cron sync in both dry-run and live modes, and verify that files are validated, cleaned, transferred via the configured transfer strategy, verified with resume support, reported back idempotently with zero external metadata lookups and zero direct Jellyfin/Emby/Plex notifications, and that standalone mode still works identically when integration is disabled.

**Acceptance Scenarios**:

1. **Given** Media-Cron has Media-Harvester integration enabled and a pending delegated job exists on Media-Harvester, **When** Media-Cron runs a scheduled batch or explicit sync command, **Then** it claims the job with a lease token, translates any configured path prefixes, executes all requested processing directives (integrity check, junk/sample cleanup, optional e-book conversion/tagging, Recycle Bin preservation for upgraded files, configured transfer strategy, and optional torrent seeding relocation), and submits an idempotent completion report to Media-Harvester.
2. **Given** a delegated job carrying authoritative metadata, external identifiers, exact destination paths, and a media-server notification suppression directive, **When** Media-Cron processes the job, **Then** it bypasses filename re-parsing and external metadata provider lookups (OpenLibrary, Audnexus, MusicBrainz, Discogs) and suppresses direct Jellyfin, Emby, and Plex rescan notifications so Media-Harvester handles notifications centrally.
3. **Given** a multi-gigabyte delegated transfer running over slow network storage, **When** transfer execution spans longer than half the lease duration, **Then** Media-Cron automatically sends periodic lease heartbeats with transfer progress so the lease does not expire prematurely; if interrupted and restarted, Media-Cron's fast failure recovery verifies already-copied data via checksum and resumes without re-copying intact files.
4. **Given** a `--dry-run` execution with Media-Harvester integration enabled, **When** Media-Cron queries pending jobs, **Then** it previews pending work read-only without acquiring leases, modifying files on disk, mutating torrent state, or submitting completion callbacks.
5. **Given** Media-Harvester integration is disabled (the default) or omitted from configuration, **When** Media-Cron runs, **Then** it executes its full standalone pipeline (local torrent polling, metadata lookups, library organization/spooling, local media server rescans, and local review queue) with zero dependency on Media-Harvester.

---

### User Story 2 - Torrent Client Deconfliction & Safe Offline Operation (Priority: P1)

An operator running Media-Cron for ad-hoc/unmanaged downloads alongside Media-Harvester against the same torrent client wants Media-Cron to automatically ignore every torrent category and download hash owned by Media-Harvester during standalone ingestion, while still executing torrent seeding relocation (`setLocation` / tagging / pausing) when explicitly instructed by a Media-Harvester delegated job—and failing safely if Media-Harvester is temporarily unreachable.

**Why this priority**: Preventing two applications from simultaneously moving, copying, tagging, or relocating the same active torrents is essential for data safety and uninterrupted seeding in any shared deployment.

**Independent Test**: Populate a torrent client with both Harvester-managed torrents (matching Harvester categories or tracked hashes) and unmanaged torrents, fetch a deconfliction snapshot from Media-Harvester, run Media-Cron, verify Harvester-managed torrents are skipped during standalone ingestion while unmanaged torrents are processed normally, and verify cached/fail-closed behavior when Media-Harvester is offline.

**Acceptance Scenarios**:

1. **Given** Media-Cron is configured with both torrent ingestion and Media-Harvester integration, **When** Media-Cron begins a run, **Then** it retrieves and caches Media-Harvester's managed-downloads deconfliction snapshot (categories, client profiles, tracked hashes, and managed paths) and skips all Harvester-owned torrents during standalone discovery.
2. **Given** a delegated job explicitly targets a Harvester-managed torrent and enables seeding relocation, **When** Media-Cron completes the file transfer, **Then** it executes torrent relocation and completion tagging/category/pause actions strictly according to the job's directives and reports relocation outcomes back to Media-Harvester.
3. **Given** Media-Harvester is temporarily unreachable during a scheduled Media-Cron run, **When** Media-Cron evaluates standalone torrent sources, **Then** it applies its locally cached deconfliction snapshot (or fails closed by skipping conflicting torrent sources if no valid cache exists and strict deconfliction is enabled) rather than hijacking Harvester-managed torrents, completes safe standalone work, records `instances_unreachable` in `harvester_summary`, and exits with `EXIT_PARTIAL_OR_LOCKED (1)`.
4. **Given** Media-Cron completes a delegated transfer while Media-Harvester is briefly restarting or unreachable at callback time, **When** the completion callback fails with a network/server error, **Then** Media-Cron persists the callback payload in a durable local outbox journal and replays it idempotently on the next run or retry cycle without re-transferring the media files.

---

### User Story 3 - Hybrid Low-Latency Execution via Optional Webhook Listener & Continuous Worker Mode (Priority: P2)

As an operator who wants near-instant post-download processing while still preserving Media-Cron's lightweight batch architecture, I want to optionally run Media-Cron either as a scheduled batch job (pull-only), as a continuous polling worker, or with a lightweight authenticated webhook listener that receives signed wake-up triggers from Media-Harvester and immediately drains pending delegated jobs under single-instance lock safety.

**Why this priority**: Keeps pure CronJob deployments simple with zero server footprint while allowing operators running a persistent container to achieve sub-second reaction to Media-Harvester push triggers.

**Independent Test**: Start the optional webhook listener with a shared signing secret, send both a validly signed wake-up request and an invalidly signed / stale-timestamp request, verify unauthorized requests are rejected immediately, valid wake-up signals trigger an immediate coalesced job claim-and-execute cycle, and verify concurrent wake-up bursts do not launch overlapping pipeline runs.

**Acceptance Scenarios**:

1. **Given** Media-Cron is running in optional listener mode with a configured webhook secret, **When** Media-Harvester sends a validly signed wake-up notification within the timestamp replay window, **Then** Media-Cron acknowledges the trigger promptly, validates single-instance locking, and initiates an immediate job-claiming cycle against the originating Media-Harvester instance.
2. **Given** an inbound webhook request with a missing/invalid cryptographic signature or an expired timestamp outside the replay window, **When** the listener evaluates the request, **Then** it rejects the request immediately without triggering any job claim or leaking configuration details.
3. **Given** multiple push wake-up signals arrive in rapid succession while a sync cycle is already in progress, **When** the listener handles the burst, **Then** it coalesces pending wake-ups cleanly and runs one follow-up drain cycle after the active run completes rather than launching concurrent conflicting runs.
4. **Given** Media-Cron is deployed strictly as a scheduled CronJob without listener mode enabled, **When** the cron schedule triggers `media-cron run` or `media-cron harvester sync`, **Then** Media-Cron runs to completion and exits cleanly with deterministic exit codes (`0`, `1`, `2`, `3`) without opening any network listening socket.

---

### User Story 4 - Feed Ad-Hoc / Unmanaged Media into Media-Harvester (Priority: P2)

An operator drops manually obtained media files into an ad-hoc folder or downloads a non-Harvester torrent. When Media-Harvester integration is enabled with ad-hoc handoff, Media-Cron cleans junk/samples, verifies container integrity, performs optional e-book conversion and UDC/OPF enrichment, identifies basic metadata hints, and hands the item off to the appropriate Media-Harvester instance so Media-Harvester registers/imports it into the unified library and sends centralized media server notifications.

**Why this priority**: Bridges the gap between automated Media-Harvester downloads and manual/ad-hoc downloads so every piece of media ends up consistently tracked in Media-Harvester's catalog.

**Independent Test**: Place an unmanaged media file in a Media-Cron ad-hoc source directory with ad-hoc handoff enabled, run Media-Cron, verify junk removal, integrity verification, and optional e-book conversion occur before submitting an idempotent ad-hoc intake payload to Media-Harvester, and verify duplicate local media server rescans are suppressed when Media-Harvester confirms handling notifications.

**Acceptance Scenarios**:

1. **Given** an unmanaged media file discovered in a Media-Cron directory or non-Harvester torrent source and ad-hoc handoff mode set to `staged_for_import`, **When** Media-Cron cleans, verifies integrity, and optionally converts the item, **Then** it places the prepared item into a dedicated scanner-excluded handoff directory (configurable `adhoc_handoff.handoff_dir`, defaulting to `<staging_dir>/.harvester-handoff/<item_id>/`), submits those translated file path(s) and detected metadata hints to the matching Media-Harvester instance, and leaves final library placement and notifications to Media-Harvester.
2. **Given** ad-hoc handoff mode set to `already_organized`, **When** Media-Cron organizes an unmanaged item directly into the library directory, **Then** it submits the final destination path(s) to Media-Harvester for catalog registration and centralized notification, suppressing Media-Cron's direct media server rescan when Media-Harvester confirms notification dispatch.
3. **Given** a multi-instance Media-Harvester fleet where Movies and Books live on separate instances, **When** Media-Cron submits ad-hoc items across multiple media types, **Then** it routes each submission automatically to the instance advertising that media domain (discovered via handshake or configured per instance).
4. **Given** an ad-hoc item's media type is not enabled on any configured Media-Harvester instance (or handoff is disabled for that domain), **When** Media-Cron processes the item, **Then** it falls back cleanly to Media-Cron's standalone local organization and media-server notification flow.

---

### User Story 5 - Unified Quarantine & Review Queue Escalation (Priority: P2)

When Media-Cron quarantines a corrupt media container or stages an unrecognized ad-hoc file into its review queue while integrated with Media-Harvester, the operator wants those incidents automatically reported to Media-Harvester so they receive unified alerts and can triage issues centrally—while preserving full `media-cron review` CLI functionality and syncing resolution status back to Media-Harvester when resolved locally.

**Why this priority**: Prevents silent failures hidden inside a batch worker's local review folder and keeps both applications' triage states synchronized.

**Independent Test**: Trigger both a corrupt-container quarantine on a delegated job and an unrecognized ad-hoc item staged into `review_dir`, verify structured failure/review escalations are posted to Media-Harvester, resolve the item using `media-cron review resolve` or `discard`, and verify resolution status is synchronized back to Media-Harvester.

**Acceptance Scenarios**:

1. **Given** a delegated job whose media payload fails Media-Cron's container integrity validation, **When** Media-Cron quarantines the corrupt artifact, **Then** it submits a terminal `corrupt_container` failure callback to Media-Harvester including the translated quarantine path and diagnostic details.
2. **Given** an unmanaged ad-hoc item that cannot be identified with sufficient confidence and is staged into Media-Cron's `review_dir`, **When** staging succeeds, **Then** Media-Cron submits a review escalation event to Media-Harvester (buffering in the local outbox if Harvester is temporarily offline) containing the review item ID, translated path, and detected hints.
3. **Given** an operator resolves or discards a staged review item via `media-cron review`, **When** the action succeeds, **Then** Media-Cron notifies Media-Harvester of the updated status (`resolved` or `dismissed`) so Media-Harvester clears the open external review alert.

---

### User Story 6 - Multi-Instance Fleet Routing, Diagnostics & Observability (Priority: P3)

An operator running Media-Cron against either a single combined Media-Harvester instance or a 5-instance domain-isolated Media-Harvester fleet wants simple declarative configuration (YAML and environment variables), diagnostic CLI commands (`test`, `status`), bidirectional path prefix mapping, strict credential redaction, and structured batch telemetry summarizing all Harvester integration activity.

**Why this priority**: Makes setup, container mount mapping, multi-instance scaling, and unattended troubleshooting straightforward and verifiable.

**Independent Test**: Configure two named Media-Harvester instances with distinct enabled domains and path prefix mappings, run the connectivity test and status commands in text and JSON output modes, inspect logs for secret redaction, and inspect `BatchSummary` JSON output after a run.

**Acceptance Scenarios**:

1. **Given** one or more configured Media-Harvester instances, **When** an operator runs the integration test command, **Then** Media-Cron validates handshake connectivity, protocol version compatibility, authentication, enabled/delegated domains, and path mapping mount safety, exiting with code `0` on success or deterministic error exit codes on failure.
2. **Given** Media-Harvester and Media-Cron mount shared storage under different root paths, **When** path prefix mappings are configured per instance, **Then** Media-Cron deterministically translates incoming Harvester paths to local paths before filesystem operations and translates outgoing local paths back to Harvester's path namespace before callbacks.
3. **Given** any integration run in text or JSON output mode, **When** Media-Cron emits logs and the final batch summary, **Then** all API keys and webhook secrets are redacted to `***REDACTED***`, logs stream cleanly to `stderr`, machine-readable JSON streams cleanly to `stdout`, and the batch summary includes Harvester job counts, deconfliction skips, ad-hoc handoffs, review escalations, and pending outbox count.

---

### Edge Cases

- **Standalone independence**: When `harvester.enabled` is `false` (default) or no Harvester instance is configured, Media-Cron MUST make zero HTTP calls to Media-Harvester and MUST behave identically to prior standalone releases.
- **Protocol version mismatch**: If Media-Harvester responds with an incompatible integration protocol major version (`426 Upgrade Required`), Media-Cron MUST fail fast with a clear actionable error message and deterministic configuration/fatal exit code rather than attempting malformed job claims.
- **Stale lease conflict during callback**: If Media-Cron receives a `409 Conflict` on a job heartbeat or completion callback because its lease was superseded or the job was canceled/fallen back by an administrator, Media-Cron MUST stop processing that job immediately, avoid deleting or modifying already-committed library files, log a clear warning, and NOT retry the rejected stale lease in the outbox.
- **E-book conversion changing destination filename**: When a delegated `books` job instructs `ebook_convert_epub: true` and converts a non-EPUB source (such as `.mobi` or `.azw3`) into `.epub`, Media-Cron MUST update the target file extension to `.epub`, optionally inject OPF/UDC metadata if `ebook_inject_opf_udc: true`, verify the output container integrity, and report both `original_format` and `converted_format` in the completion callback.
- **Upgrade Recycle Bin preservation**: When a delegated job specifies `upgrade_existing_files` and a `recycle_bin_path`, Media-Cron MUST move each replaced file into the specified Recycle Bin (preserving relative structure beneath the library root) before or atomically alongside placing the upgraded file, and report every recycled file path in the completion callback—falling back safely without destroying the old file if the transfer of the new file fails.
- **Disk full (`ENOSPC`) during delegated transfer**: If destination disk space is exhausted during a delegated transfer, Media-Cron MUST purge partial destination artifacts, skip built-in transfer fallback (consistent with native transfer rules), and submit a `disk_full` failure callback (`retryable: true`) to Media-Harvester.
- **Outbox replay ordering and size bounds**: When Media-Harvester recovers after an outage, Media-Cron MUST drain its local durable outbox journal (completion callbacks, failure callbacks, ad-hoc intake, review escalations) in FIFO order before claiming new jobs, dropping entries only after receiving a `2xx` or terminal non-retryable conflict/client rejection.
- **Path traversal & mount safety**: Incoming delegated paths containing `..` traversal or targeting an unmounted destination root folder MUST fail safely with a `source_missing` or `transfer_failed` callback without creating directories on an unmounted mountpoint.
- **Lock contention during listener/cron overlap**: If an ad-hoc CLI run and a scheduled CronJob or listener overlap on the same staging directory, Media-Cron's existing exclusive staging lock MUST prevent concurrent mutation, returning `EXIT_PARTIAL_OR_LOCKED (1)` cleanly for CLI runs or queuing a single follow-up drain in listener mode.

---

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: The system MUST remain 100% functional as a standalone application when Media-Harvester integration is disabled (the default) or no Media-Harvester instance is configured, without introducing third-party networking library dependencies.
- **FR-002**: The system MUST support declarative configuration of Media-Harvester integration via configuration file, environment variables, and CLI flags—supporting both a single-instance shorthand and a multi-instance list (for domain-isolated Media-Harvester fleets) with per-instance URL, API key (including `${ENV_VAR}` environment variable placeholder expansion in YAML secret fields, failing with `EXIT_CONFIG_ERROR (2)` if a referenced variable is unset when enabled), optional domain scope filter, timeouts, retries, and bidirectional path prefix mappings.
- **FR-003**: The system MUST implement protocol version handshake and capability discovery against each configured Media-Harvester instance, verifying protocol version compatibility, discovering enabled and delegated media domains, and registering periodic worker heartbeats reporting worker ID, version, operating mode, supported domains, and host capabilities (such as native/custom transfer, SHA-256 resume, container integrity, e-book conversion availability, OPF/UDC tagging, and torrent relocation).
- **FR-004**: The system MUST claim and execute delegated jobs from Media-Harvester using atomic lease tokens, automatically renewing leases via periodic heartbeats during long-running transfers, and respecting `--dry-run` by previewing pending jobs read-only without acquiring leases or modifying disk/torrent state.
- **FR-005**: When executing a delegated job, the system MUST consume Media-Harvester's authoritative metadata, external identifiers, resolved destination file mappings, transfer mode, seeding preservation flag, upgrade Recycle Bin instructions, and processing directives directly—bypassing redundant external metadata provider lookups and filename re-parsing, and suppressing direct Jellyfin/Emby/Plex media server notifications whenever `suppress_media_server_notify` is true.
- **FR-006**: When executing delegated job directives, the system MUST apply its existing container integrity validation, junk/sample cleanup, optional e-book EPUB conversion and OPF/UDC metadata injection (when directed for book jobs), Recycle Bin preservation for upgraded files, configured file transfer strategy (`native`, `custom`, `builtin` with disk-space-aware fallback), fast failure recovery with checksum transfer resumption, and optional torrent storage relocation (target location, completion tag/category, pause).
- **FR-007**: The system MUST report delegated job outcomes back to Media-Harvester using deterministic idempotency keys and active lease tokens—submitting imported file paths, sizes, hashes, format conversions, transfer telemetry, recycled files, purged files, and torrent relocation results on success, or structured failure codes, diagnostics, and quarantine paths on failure.
- **FR-008**: The system MUST treat `409 Conflict` lease-fencing responses on heartbeats or callbacks as authoritative lease loss, halting work on that job cleanly without corrupting destination files or retrying the superseded lease.
- **FR-009**: The system MUST retrieve and locally cache Media-Harvester's managed-downloads deconfliction snapshot (categories, client profiles, tracked hashes, managed paths) and deterministically skip all Harvester-managed torrents during standalone torrent ingestion; if Media-Harvester is temporarily unreachable, the system MUST honor its last cached snapshot and support a configurable fail-closed mode (enabled by default) that skips conflicting torrent sources rather than hijacking Harvester-owned torrents when no valid cache exists.
- **FR-010**: The system MUST add a top-level `paths.cache_dir` setting (env `MEDIA_CRON_CACHE_DIR`, default `~/.media-cron/cache`, container default `/cache`, while preserving backward compatibility for existing per-domain cache file defaults) and persist all Harvester state (deconfliction snapshots and unsent completion, failure, ad-hoc intake, and review escalation callbacks in a durable local outbox journal) under `<paths.cache_dir>/harvester/` whenever Media-Harvester is temporarily unreachable, replaying outbox entries idempotently in FIFO order on subsequent runs before claiming new work.
- **FR-011**: The system MUST support optional ad-hoc/unmanaged media handoff to Media-Harvester in configurable modes (`disabled`, `staged_for_import`, or `already_organized`) per domain or globally—cleaning, verifying, and optionally converting unmanaged media before submitting idempotent intake payloads routed to the Harvester instance owning that media domain, and suppressing duplicate local media server rescans when Media-Harvester confirms notification handling. In `staged_for_import` mode, Media-Cron MUST place prepared items into a dedicated scanner-excluded handoff directory (configurable `adhoc_handoff.handoff_dir`, defaulting to `<staging_dir>/.harvester-handoff/<item_id>/`) so subsequent runs do not re-scan or re-submit awaiting files; if the target Media-Harvester instance is temporarily unreachable during submission, Media-Cron MUST leave the prepared item in the handoff directory and buffer the `POST /adhoc-intake` request in the durable local outbox for FIFO replay upon recovery rather than falling back to local organization.
- **FR-012**: The system MUST report unrecognized ad-hoc items staged into `review_dir` and corrupt-container quarantines to Media-Harvester as structured review escalation events, and synchronize terminal status back to Media-Harvester when operators resolve (`ORGANIZE_NOW` → `resolved`) or discard (`DISCARD` → `dismissed`) items via `media-cron review` (while `REINGEST` leaves the external review event open until re-ingestion finishes).
- **FR-013**: The system MUST support hybrid execution modes: (1) one-shot batch execution via existing pipeline commands (`run`/`organize`/`process`) and a dedicated sync command (`harvester sync`) for scheduled CronJobs, (2) an optional continuous polling worker command (`harvester worker`), and (3) an optional lightweight webhook listener command (`harvester listen`) that defaults to binding `127.0.0.1` (overridable via config/env/`--host`), refuses to start with `EXIT_CONFIG_ERROR (2)` when `webhook_secret` is empty, validates HMAC-SHA256 signatures and timestamp replay windows on inbound Media-Harvester wake-up signals, coalesces bursts, and triggers immediate pull-based job draining under exclusive staging lock protection.
- **FR-014**: The system MUST provide dedicated CLI diagnostic commands (`harvester test`, `harvester status`) supporting both human-readable text and clean machine-readable JSON on `stdout`, enforce secret redaction for all Harvester API keys and webhook secrets across all log destinations, validate bidirectional path prefix translations and mount safety, include a structured `harvester_summary` section in `BatchSummary`, and return `EXIT_PARTIAL_OR_LOCKED (1)` during combined `run`/`organize`/`process` invocations whenever any configured Media-Harvester instance is unreachable (even when safe standalone local work succeeds).

### Key Entities *(include if feature involves data)*

- **HarvesterIntegrationConfig**: Root integration configuration defining enabled state, worker ID, instance list (URL, API key, domain filter, timeouts, path mappings), deconfliction policy (`fail_closed`, cache TTL), ad-hoc handoff disposition (`disabled`, `staged_for_import`, `already_organized`), outbox retention settings, and optional webhook listener settings (bind host/port, signing secret, replay window, poll fallback interval).
- **PathPrefixMapping**: Bidirectional prefix translation pair (`harvester_prefix`, `local_prefix`) normalizing file paths between Media-Harvester's and Media-Cron's storage mount namespaces.
- **DelegatedJobContext**: In-memory execution envelope hydrated from a claimed Media-Harvester job carrying lease metadata, translated source/destination paths, authoritative catalog metadata, upgrade Recycle Bin targets, and processing directives.
- **DeconflictionCache**: Locally persisted snapshot (under `<paths.cache_dir>/harvester/deconfliction/`) of Harvester-managed download categories, client profiles, active torrent hashes, and managed paths with timestamp and TTL metadata.
- **CallbackOutboxEntry**: Durable locally queued callback record (under `<paths.cache_dir>/harvester/outbox/`) for completion, failure, ad-hoc intake, or review status sync with target instance ID, endpoint path, idempotency key, payload, attempt count, and creation timestamp.
- **HarvesterBatchSummary**: Structured telemetry extension to `BatchSummary` recording jobs claimed, jobs completed, jobs failed, leases lost, torrents skipped for deconfliction, ad-hoc items handed off, review events escalated, and outbox entries replayed/pending/expired.

---

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: When Media-Harvester integration is disabled (default), 100% of existing Media-Cron standalone pipeline, torrent, book conversion, music/video spooling, recovery, native transfer, and review tests pass with zero regressions and zero network calls to Media-Harvester.
- **SC-002**: During delegated job execution, 0 external metadata provider lookups and 0 direct Jellyfin/Emby/Plex rescan requests are issued by Media-Cron, while 100% of requested integrity checks, junk/sample cleanups, transfers, e-book conversions, and torrent seeding relocations complete accurately and report back to Media-Harvester.
- **SC-003**: Across simulated torrent pools containing mixed Harvester-managed and unmanaged torrents (including simulated Harvester downtime with cached/fail-closed deconfliction), 0% of Harvester-managed torrents are hijacked or duplicated by standalone Media-Cron ingestion.
- **SC-004**: When Media-Harvester is unavailable during callback submission and later recovers, 100% of completed job callbacks buffered in the local outbox are delivered idempotently on the next run with 0 duplicate file transfers and 0 lost completion records.
- **SC-005**: In optional webhook listener mode, validly signed wake-up triggers initiate job claiming within 2 seconds while 100% of unsigned, tampered, or replay-expired webhook requests are rejected with zero side effects.
- **SC-006**: Across all CLI commands, logs, and JSON summaries, 0 API keys or webhook secrets appear unredacted in `stdout`, `stderr`, or rotating log files.

---

## Out of Scope

- Replacing Media-Harvester's indexer search, release decision engine, quality profile evaluation, or web UI inside Media-Cron.
- Adding third-party HTTP client or web server framework dependencies to Media-Cron's runtime footprint; all integration networking uses built-in runtime capabilities.
- Direct access from Media-Cron to Media-Harvester's internal database (all cross-app communication occurs exclusively over the versioned integration API contract).
- Running multiple concurrent Media-Cron writers against the same staging directory lock simultaneously.

---

## Assumptions

- Both Media-Cron and Media-Harvester have filesystem access to shared download, staging, recycle-bin, and media library storage (directly or via configured bidirectional path prefix mappings).
- Media-Cron continues to manage its own local transfer strategy (`native`, `custom`, `builtin`), custom transfer commands, Calibre installation (when e-book conversion is enabled), and torrent client credentials for optional seeding relocation.
- Media-Harvester's integration API (`protocol version 1`) as defined in `media-harvester/specs/014-media-cron-integration` is the authoritative server contract.
- Operators running Media-Cron in Kubernetes may continue using the existing `CronJob` workload for pull-based execution or enable the existing `Deployment` workload mode when running `media-cron harvester listen` or `media-cron harvester worker`.
