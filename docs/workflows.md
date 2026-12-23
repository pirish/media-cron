# Intended Workflows & Architecture Patterns

This guide explains how **Media-Cron** processes files from ingestion to library placement, and documents the primary architectural patterns the tool is designed to support.

---

## Pipeline Lifecycle Deep Dive

Every `media-cron organize` (aliases: `run`, `process`) invocation executes the following deterministic stages:

1. **Configuration & Route Resolution**
   - Loads YAML, applies `MEDIA_CRON_*` env vars, and overlays CLI flags.
   - Resolves per-media routes (`music`, `audiobooks`, `books`, `movies`, `tv`) through `RouteResolver`.
2. **Dry-Run Short-Circuit vs. Live Lock Acquisition**
   - In `--dry-run` mode, no lock is created and no files or remote states are mutated; discovery and planning run read-only against source paths.
   - In live mode, `StagingLock` acquires an exclusive non-blocking POSIX `flock` on `<staging_dir>/.media-cron.lock`. If another run holds the lock, execution exits immediately with exit code `1`.
3. **Ingestion into Staging (with Fast Failure Recovery)**
   - **Directory sources** (`DirectoryScannerInput`): Moves files into `paths.staging_dir` preserving relative structure, then prunes empty source directories. If a matching file already exists in `staging_dir` from an interrupted prior run, `TransferVerifier` verifies it (inode -> size-first -> SHA-256) and either **resumes** without re-copying or **purges** a corrupt partial file before restarting.
   - **Torrent sources** (`TorrentInputPlugin`): Connects to qBittorrent Web API v2, filters completed & healthy torrents not carrying `completion_tag`/`completion_category`, translates container paths via `path_mappings`, and **copies** payloads into `staging_dir` (never moving active seeding payloads out from under the torrent client). Existing matching staged payloads are resumed via `TransferVerifier`.
4. **Clutter & Sample Filtering**
   - Files matching `general.junk_extensions` are planned as `PURGE_JUNK` unless explicitly claimed as a legitimate domain asset (e.g., non-readme `.txt` books, `.m3u` music playlists, `.nfo` video companions when `preserve_companions: true`).
   - Video files containing `"sample"` smaller than `general.sample_size_threshold_mb` (default `50 MB`) are planned as `PURGE_SAMPLE`.
5. **Container Integrity Verification**
   - Before any file enters a library, `validate_container_integrity()` checks file size (`>= 16` bytes) and container headers:
     - `.mkv` / `.webm`: EBML magic (`\x1a\x45\xdf\xa3`)
     - `.mp4` / `.m4v` / `.mov` / `.m4b`: ISO BMFF atoms (`ftyp`, `moov`, or `mdat` in first 32 bytes)
     - `.flac`: `fLaC` magic
     - `.epub`: ZIP archive header (`PK\x03\x04`)
     - `.pdf`: `%PDF-` header
   - Invalid files are marked `QUARANTINE_CORRUPT` (never placed in libraries) and recorded as errors.
6. **Lookup Plugin Cascade & Enrichment**
   - Evaluated in `plugins.lookups` order (`scene_video` -> `music` -> `audio_tag` -> `book_meta`):
     - `scene_video`: Parses movie title/year, TV show/season/episode (including multi-episode spans like `S01E01-E02` and `1x02`), resolution (`2160p`/`4k`/`uhd` -> `2160p`, `1080p`, `720p`, `480p`), and pairs sibling or `Subs/`/`Subtitles/` subtitle files while preserving ISO language and modifier tags (`.en.forced.srt`, `.es.sdh.srt`).
     - `music`: Bundles albums, multi-disc folders (`CD1/`/`CD2/`), compilations (`Various Artists`), and companion art/cue/log/playlist files; optionally queries MusicBrainz -> Discogs; supports `direct`, `spool`, and `hybrid` modes.
     - `audio_tag`: Handles `.m4b` and audiobook-tagged audio (clustering multi-file chapter folders into a single `AudiobookBundle` and querying Open Library / Audnexus), plus generic audio fallback when `music` is disabled.
     - `book_meta`: Reads embedded EPUB/MOBI/AZW/FB2/CBZ/PDF/TXT metadata, queries Open Library, optionally assigns UDC notation, optionally converts non-EPUB files to EPUB (Calibre or pure-Python fallback) with retention policy, and injects canonical metadata into EPUB OPF.
7. **Strict Source Type & Mount Safety Checks**
   - If an item came from a **typed route source** (e.g., `video.movies.sources`), its identified `MediaCategory` must match the route's `SupportedMediaType`. Mismatches are diverted to `REVIEW_STAGE` (`paths.review_dir`) rather than misfiled.
   - Before placing an item into a routed destination, `RouteResolver.validate_mount_safety()` verifies the destination root directory exists on disk. Missing/unmounted roots are skipped safely instead of creating fake directories on the host root filesystem.
8. **Execution: Placement, Quality Upgrades, Spooling & Quarantine**
   - **Library placement** (`LibraryOrganizerOutput`):
     - Detects existing files at target path (and sibling video quality variants).
     - Identical inode or matching SHA-256 content hash: **bypasses redundant transfer** (and cleans up staging source in `move` mode).
     - Same size but mismatched SHA-256 hash: **purges corrupted destination file** safely within parent bounds before writing fresh copy.
     - Quality-aware video upgrades: compares resolution rank (`2160p` > `1080p` > `720p` > `480p`) and file size as tie-breaker; upgrades replace existing file (`UPGRADE_REPLACE`), lower/equal quality skips (`SKIP_COLLISION`).
   - **Drop-folder spooling** (`VideoSpoolEngine` / `MusicSpoolEngine`): Transfers entire release bundles into hidden `<spool_dir>/.incoming_<name>_<uuid>/` and atomically promotes via `os.replace`, then executes optional `post_ingest_command`.
   - **Unrecognized staging** (`ReviewManager`): Groups unrecognized files by release folder, writes `manifest.json` inside `.staging_<id>`, and promotes atomically to `<review_dir>/<item_id>/`. Active seeding files are never destructively moved.
9. **Post-Transfer Lifecycle**
   - **Seeding relocation & torrent tagging**: Relocates original payloads (`seed_dir` / qBittorrent `setLocation`) and applies `completion_tag` + `completion_category` (and optional pause).
   - **Debounced media server rescan**: Sends a single library refresh request per batch to Jellyfin, Emby, or Plex if any movies or TV episodes were organized in direct mode.

---

## Reference Workflow Patterns

### Pattern 1: Standalone Direct Library Organization

**Best for:** Users who want Media-Cron to act as an all-in-one, self-contained organizer without Sonarr, Radarr, or Beets.

```
/data/downloads/completed  --->  /data/staging  --->  /data/media/
                                                       ├── Movies/Dune (2021)/Dune (2021) [2160p].mkv
                                                       ├── TV/Severance/Season 01/Severance - S01E01 - Good News About Hell [1080p].mkv
                                                       ├── Music/Daft Punk/Discovery (2001)/01 - One More Time.flac
                                                       ├── Books/Frank Herbert/Dune.epub
                                                       └── Audiobooks/Andy Weir/Project Hail Mary/01 - Chapter 1.m4b
```

**Recommended `config.yaml`:**

```yaml
paths:
  source_dir: "/data/downloads/completed"
  staging_dir: "/data/staging"
  destination_dir: "/data/media"
  review_dir: "/data/review"

general:
  mode: "move"              # Move out of staging into final libraries (no seeding needed)

video:
  enabled: true
  workflow_mode: "direct"
  preserve_companions: true
  media_server:
    enabled: true
    provider: "jellyfin"
    url: "http://jellyfin:8096"
    max_retries: 2          # Inject token via MEDIA_CRON_MEDIA_SERVER_TOKEN

music:
  enabled: true
  workflow_mode: "direct"
  preserve_companions: true
  enable_external_lookup: true

books:
  enabled: true
  enable_external_lookup: true
  udc_lookup:
    enabled: true

audiobook:
  enable_external_lookup: true
```

**Run:**

```bash
# Always preview first
media-cron organize --config /config/config.yaml --dry-run

# Live run
media-cron organize --config /config/config.yaml
```

---

### Pattern 2: Torrent-Centric Zero-Duplication Seeding

**Best for:** Private/public tracker users running qBittorrent who must preserve original filenames and folder layouts for long-term seeding while presenting clean, renamed libraries to Jellyfin/Plex/Navidrome.

```mermaid
flowchart LR
    QB["qBittorrent<br/>(/downloads/completed)"] -->|API v2 Query| MC["media-cron"]
    QB -->|Copy/Hardlink| ST["/data/staging"]
    ST -->|Hardlink| LIB["/data/media/Movies/...<br/>(Clean Names)"]
    ST -->|Hardlink| SEED["/data/downloads/seeding/<br/>(Original Names)"]
    MC -->|setLocation + Tag + Category| QB
```

**Why this works:**
- All paths (`/data/downloads`, `/data/staging`, `/data/media`) sit on the **same filesystem/volume**, so hardlinks consume **zero extra disk space**.
- `TorrentInputPlugin` copies completed torrents into `staging_dir` without disturbing the live seeding path.
- `LibraryOrganizerOutput` places renamed files into `/data/media` via `hardlink`.
- `TorrentClientSeedOutput` calls qBittorrent `setLocation` (`mode: client_relocate`) to move the torrent to `seed_dir` and applies **both** `completion_tag` (`media-cron-processed`) and `completion_category` (`media-cron-done`) so the torrent is never re-ingested on subsequent cron runs.
- If a torrent contains unrecognized files, `ReviewManager` detects active torrent seeding paths and enforces non-destructive `hardlink`/`copy` even if `general.mode: move`.

**Recommended `config.yaml`:**

```yaml
paths:
  staging_dir: "/data/staging"
  destination_dir: "/data/media"
  seed_dir: "/data/downloads/seeding"
  review_dir: "/data/review"

general:
  mode: "hardlink"

active_torrent_client: "qbittorrent"
hybrid_ingest: false

torrent_clients:
  qbittorrent:
    client_type: "qbittorrent"
    host: "qbittorrent"
    port: 8080
    username: "admin"
    # Provide password via MEDIA_CRON_QBITTORRENT_PASSWORD
    path_mappings:
      - remote_prefix: "/downloads/completed"
        local_prefix: "/data/downloads/completed"
    filters:
      categories: ["movies", "tv", "music", "books"]
      exclude_tags: ["media-cron-processed"]
      exclude_categories: ["media-cron-done"]
      min_progress: 1.0
    seeding:
      mode: "client_relocate"
      target_location: "seed_dir"
      completion_tag: "media-cron-processed"
      completion_category: "media-cron-done"
      pause_after_process: false
```

**Validate before enabling cron:**

```bash
media-cron test-client --config /config/config.yaml
media-cron organize --config /config/config.yaml --dry-run
```

**Target a single torrent on demand (e.g., from a qBittorrent "Run external program on torrent finished" hook):**

```bash
media-cron organize --config /config/config.yaml --torrent-hash "%I"
```

---

### Pattern 3: Hybrid Ingestion (Directory + Torrent Client)

**Best for:** Setups that combine qBittorrent with Usenet (SABnzbd/NZBGet), direct HTTP downloads, or manual drops into a watched directory.

Enable `hybrid_ingest: true` (or pass `--hybrid`). Media-Cron executes `directory_scanner` on `paths.source_dir` **and** `TorrentInputPlugin` on `active_torrent_client` within a single locked batch, deduplicating resolved paths so nothing is processed twice.

```yaml
paths:
  source_dir: "/data/usenet/completed"
  staging_dir: "/data/staging"
  destination_dir: "/data/media"
  seed_dir: "/data/downloads/seeding"

active_torrent_client: "qbittorrent"
hybrid_ingest: true
```

---

### Pattern 4: Multi-Domain Routing & Strict Source Filtering

**Best for:** Larger libraries spanning multiple NAS shares, mixed transfer policies (e.g., `hardlink` for local SSDs, `copy` for cross-mount NFS/SMB), or separate per-category download folders.

**Key guarantees:**
1. **Per-Media Sources & Destinations:** Each of the 5 domains (`movies`, `tv`, `music`, `books`, `audiobooks`) can aggregate multiple directory and torrent category/tag sources and write to its own root path and template.
2. **Per-Media Transfer Mode & Engine:** Movies can `hardlink` locally while Books `copy` to a Calibre-Web NFS mount using custom `rsync`.
3. **Strict Source Type Filtering:** If a TV episode or e-book accidentally lands in `video.movies.sources`, Media-Cron refuses to misfile it into Movies and diverts it to `review_dir` with reason `Mismatched media type`.
4. **Mount Safety Protection:** If `/mnt/nas-books` is temporarily unmounted and does not exist, the `books` route fails mount safety and is skipped without creating bogus local directories, while local routes proceed normally.

**Recommended `config.yaml`:**

```yaml
paths:
  staging_dir: "/data/staging"
  review_dir: "/data/review"

general:
  mode: "hardlink"

transfer:
  strategy: "native"

video:
  enabled: true
  movies:
    transfer_mode: "hardlink"
    sources:
      - type: "directory"
        path: "/data/incoming/movies"
      - type: "torrent"
        client_profile: "qbittorrent"
        category: "movies"
    destination:
      type: "library"
      path: "/data/media/Movies"
  tv:
    transfer_mode: "hardlink"
    sources:
      - type: "torrent"
        client_profile: "qbittorrent"
        category: "tv"
    destination:
      type: "library"
      path: "/data/media/TV"

books:
  enabled: true
  transfer_mode: "copy"
  sources:
    - type: "directory"
      path: "/data/incoming/ebooks"
  destination:
    type: "library"
    path: "/mnt/nas/Books"
    transfer:
      strategy: "custom"
      copy_command: "rsync -a --partial {src} {dst}"

music:
  enabled: true
  transfer_mode: "copy"
  sources:
    - type: "directory"
      path: "/data/incoming/music"
    - type: "torrent"
      category: "music"
  destination:
    type: "spool"
    path: "/data/spool/beets"
```

**Inspect and verify routes before running:**

```bash
media-cron routes list --config /config/config.yaml
media-cron routes validate --config /config/config.yaml
```

---

### Pattern 5: Spool / Drop-Folder Handoff (Sonarr, Radarr, Beets)

**Best for:** Users who already rely on specialized downstream library managers (`Sonarr`, `Radarr`, `Beets`, `Lidarr`) and want Media-Cron to handle pre-processing: torrent ingestion, staging isolation, sample/clutter removal, container integrity checks, and atomic handoff.

#### How Atomic Spooling Prevents Race Conditions

Downstream watchers (`inotifywait`, Beets import scripts, *arr drone/import folders) often corrupt imports if they read a directory while files are still copying. Media-Cron eliminates this:

1. Transfers all primary media files and preserved companions (subtitles, `Subs/`, `CD1/`/`CD2/`, cover art, `.cue`, `.log`, `.nfo`) into a hidden temporary directory on the destination filesystem:
   ```
   <spool_dir>/.incoming_<release_name>_<8-char-uuid>/
   ```
2. Uses `hardlink` when on the same filesystem, falling back to `FileTransferExecutor.copy()` across filesystems.
3. Atomically promotes the directory to `<spool_dir>/<release_name>` via `os.replace()`.
4. Only *after* atomic promotion executes `post_ingest_command` with `{release_path}` substituted.
5. In `VideoSpoolEngine`, if `<spool_dir>/<release_name>` already exists:
   - Matches source SHA-256: bypasses transfer (`transfers_bypassed += 1`) and still triggers `post_ingest_command`.
   - Differs from source: safely skips (`SKIP_COLLISION`) to avoid clobbering an existing release.

#### Music -> Beets Spool Example

```yaml
music:
  enabled: true
  workflow_mode: "spool"              # Use "hybrid" to run MusicBrainz/Discogs enrichment before spooling
  spool_dir: "/data/spool/beets"
  preserve_companions: true
  post_ingest_command: 'beet import -q "{release_path}"'
  post_command_timeout_seconds: 180
```

Test safely before going live:

```bash
media-cron test-music-spool /data/downloads/Artist-Album-2024 --spool-dir /data/spool/beets --dry-run
```

#### Video -> Sonarr / Radarr Spool Example

```yaml
video:
  enabled: true
  workflow_mode: "hybrid"             # Purges samples/junk before atomic spool handoff
  spool_dir: "/data/spool/video"
  preserve_companions: true
  post_ingest_command: '/usr/local/bin/notify-arr.sh "{release_path}"'
```

Or route Movies to direct library while spooling TV to Sonarr via per-media routes:

```yaml
video:
  enabled: true
  movies:
    destination:
      type: "library"
      path: "/data/media/Movies"
  tv:
    destination:
      type: "spool"
      path: "/data/spool/sonarr"
```

---

### Pattern 6: Digital Literature & Audiobook Curation

**Best for:** Maintaining clean Calibre/Kavita/Audiobookshelf libraries with authoritative metadata, standardized EPUBs, and subject classification.

#### How Identification Confidence Tiers Work

Both `BookIdentifier` and `AudiobookIdentifier` protect good local tags from noisy external matches:

| Match Confidence | Behavior |
|---|---|
| `>= confidence_threshold` (default `0.85`) | Canonical external title and author override local tags; all fields enriched. |
| `[0.60, confidence_threshold)` | Local embedded title and author are **preserved**; missing fields (ISBN, year, subjects, narrator, series) are enriched. |
| `< 0.60` or offline / API error | Graceful local-only fallback using embedded tags or sanitized filenames. |

#### E-Book Conversion & UDC Tagging Flow

1. `BookMetadataReader` extracts embedded metadata from `.epub`, `.mobi`, `.azw`, `.azw3`, `.kf8`, `.fb2`, `.cbz`, `.pdf`, or `.txt`.
2. `BookIdentifier` checks `books.cache` (`.media-cron-cache/book_cache.json`) -> queries Open Library -> scores confidence.
3. If `books.udc_lookup.enabled: true`, `UDCResolver` maps subjects or Dewey Decimal prefixes to Universal Decimal Classification notations (preferring specific subclasses like `82-311.9` Science Fiction over parent `82-31`).
4. If `books.conversion.enabled: true` and the book is not already EPUB:
   - Uses `calibre` (`ebook-convert`) or `python_fallback` (for TXT/FB2) to generate an EPUB.
   - Verifies EPUB integrity and applies `retention_policy`:
     - `preserve` (safest): keeps original file alongside EPUB.
     - `archive`: atomically moves original to `books.conversion.archive_dir`.
     - `replace`: deletes original **only** after verifying the generated EPUB.
   - If conversion fails, the original file is preserved untouched.
5. If `books.conversion.inject_metadata: true`, `EPUBMetadataInjector` writes canonical title, author, ISBN, series, and UDC into the EPUB's OPF manifest atomically.

**Recommended `config.yaml`:**

```yaml
books:
  enabled: true
  enable_external_lookup: true
  confidence_threshold: 0.85
  udc_lookup:
    enabled: true
    min_confidence: 0.70
  conversion:
    enabled: true
    preferred_engine: "calibre"
    timeout_seconds: 120
    retention_policy: "archive"
    archive_dir: "/data/archive/original_ebooks"
    inject_metadata: true
  cache:
    enabled: true
    ttl_seconds: 2592000
    cache_file: "/cache/book_cache.json"

audiobook:
  enable_external_lookup: true
  confidence_threshold: 0.85
  providers:
    openlibrary:
      enabled: true
      priority: 10
    audnexus:
      enabled: true
      priority: 20
  cache:
    enabled: true
    ttl_seconds: 2592000
    cache_file: "/cache/audiobook_cache.json"
```

**Test diagnostics:**

```bash
media-cron test-book-identify /data/downloads/Dune.mobi --udc --format json
media-cron test-book-convert /data/downloads/Foundation.txt --engine python --dry-run
media-cron test-book-lookup "Project Hail Mary" --author "Andy Weir" --provider openlibrary
```

---

### Pattern 7: Unrecognized Media Quarantine & Manual Triage

**Best for:** Keeping automated cron runs clean and unblocked when obscure filenames, unmapped formats, or misrouted downloads arrive.

```mermaid
flowchart LR
    U["Unrecognized /<br/>Mismatched Files"] -->|Atomic .staging_id| R["review_dir/<item_id>/<br/>+ manifest.json"]
    R -->|media-cron review| T["Interactive TTY<br/>or Scripted CLI"]
    T -->|--action organize| L["Destination Library<br/>(+ Media Server Rescan)"]
    T -->|--action reingest| S["staging_dir/<br/>+ .media-cron-hint.json"]
    T -->|review discard| X["Deleted"]
    R -->|Age > N days| P["review purge --older-than N"]
```

#### Operational Flow

1. **Automated Quarantine**: During `media-cron organize`, any file/folder not matched by a lookup plugin (or failing strict route source-type matching) is atomically moved/hardlinked into `<review_dir>/<sanitized_name>_<8-hex>/` with a `manifest.json` containing original path, file sizes, failure reasons, and a heuristic `detected_category_hint`.
2. **Interactive Triage (Human Operator)**:
   ```bash
   media-cron review --config /config/config.yaml
   ```
   Walks through each `pending` item, prompts for Category, Title, Year, and Creator, and lets you choose:
   - `[O]rganize Now`: Moves directly into the destination library and triggers Jellyfin/Emby/Plex rescan for video categories.
   - `[R]eturn to Staging`: Moves files back to `staging_dir` with a `<name>.media-cron-hint.json` sidecar for re-processing on the next pipeline run.
   - `[D]iscard`: Confirms and deletes the staged review directory.
   - `[S]kip` / `[Q]uit`.
3. **Scripted / Headless Triage (CI, Webhooks, Cron)**:
   ```bash
   # List pending items as JSON
   media-cron review list --status pending --format json

   # Inspect a specific item
   media-cron review show mystery_release_a1b2c3d4

   # Resolve directly into library
   media-cron review resolve mystery_release_a1b2c3d4 \
     --category movie --title "Solaris" --year 1972 --action organize

   # Or return to staging with metadata hints
   media-cron review resolve mystery_release_a1b2c3d4 \
     --category book --title "Design Patterns" --creator "Gang of Four" --year 1994 --action reingest

   # Discard unwanted item (non-interactive requires --force)
   media-cron review discard unwanted_a1b2c3d4 --force

   # Scheduled weekly retention purge (non-interactive requires --force)
   media-cron review purge --older-than 30 --force
   ```

---

### Pattern 8: High-Throughput & Cross-Filesystem Transfer Tuning

**Best for:** Large 4K remux libraries (50–100 GB files), Copy-on-Write filesystems (Btrfs, XFS, ZFS), and remote NAS/NFS/SMB mounts.

| Scenario | Recommended `transfer` Config | Why |
|---|---|---|
| **Local Btrfs / XFS / modern Linux** | `strategy: "native"` (default) | Uses `cp -r --reflink=auto` for instant zero-copy CoW clones where supported, automatically retrying plain `cp -r` if host `cp` lacks `--reflink`. |
| **Remote NFS / SMB / Bandwidth-Limited NAS** | `strategy: "custom"`, `copy_command: "rsync -a --bwlimit=50000 {src} {dst}"` | Leverages `rsync` buffering, bandwidth throttling, or custom network tools without shell injection (`shell=False`). |
| **Mixed Local SSD + Remote NAS** | Global `strategy: "native"`, plus per-route `destination.transfer` override on the NAS route | Keeps local transfers instant while using `rsync` only for the remote destination. |
| **Minimal / Distroless Container (no coreutils)** | `strategy: "builtin"` or `strategy: "native"` with `fallback_enabled: true` | Uses Python `shutil` directly (or falls back automatically when `cp`/`mv` is absent). |
| **Strict Production Auditing (fail if custom tool breaks)** | `strategy: "custom"`, `fallback_enabled: false` | Surfaces custom utility failures or timeouts explicitly instead of silently falling back to Python `shutil`. |

**Safety Guarantees of `FileTransferExecutor`:**
- Runs a pre-flight `shutil.disk_usage()` space check before starting external copies/moves.
- Never invokes a shell (`shell=False`) — templates are tokenized with `shlex.split()`.
- For custom `move_command`, verifies that the destination exists and matches exact source byte size before removing the source.
- On `ENOSPC` (disk full), immediately removes partial destination artifacts and raises `TransferDiskFullError` **without** wasting time retrying via `builtin` fallback.

---

### Pattern 9: Media-Harvester Delegated Worker, Ad-Hoc Feeder & Multi-Instance Fleet

**Best for:** Deployments pairing **Media-Harvester** (authoritative library catalog, indexers, quality profiles, centralized notifications) with **Media-Cron** as the optional high-speed post-download execution engine, e-book converter, torrent deconfliction-safe feeder, and review bridge.

```mermaid
flowchart LR
    MH["Media-Harvester<br/>(Single or 5-Instance Fleet)"] <-->|"Protocol v1 (urllib)<br/>Handshake / Claim / Heartbeat / Complete"| MC["media-cron<br/>(CronJob, Worker, or Webhook Listener)"]
    MC -->|"Deconfliction Cache & FIFO Outbox"| CACHE["/cache/harvester/"]
    MC -->|"Atomic Recycle Swap + Native/Custom Transfer + SHA-256 Resume"| LIB["/data/media/"]
    MC -->|"staged_for_import"| HF["/data/staging/.harvester-handoff/"]
    MC -->|"Review Escalation & Status Sync"| RV["/data/review/"]
```

#### Key Behavioral Guarantees
- **100% Standalone When Disabled**: With `harvester.enabled: false` (default) or `--no-harvester`, Media-Cron makes zero HTTP calls to Media-Harvester.
- **Zero Duplicate Lookups or Rescans**: Delegated jobs use Media-Harvester's authoritative metadata and destination paths directly—zero OpenLibrary/Audnexus/MusicBrainz/Discogs queries and zero direct Jellyfin/Emby/Plex rescan calls when `suppress_media_server_notify: true`.
- **Lease Heartbeats & `409` Fencing**: Long transfers automatically send lease heartbeats every `max(60, lease_seconds // 2)` seconds; a `409 Conflict` stops work immediately without corrupting destination files or queueing retries.
- **Fail-Closed Torrent Deconfliction**: Media-Cron caches Harvester-managed torrent categories and active hashes under `<paths.cache_dir>/harvester/deconfliction/`. When Harvester is unreachable and no valid cache exists (`fail_closed: true`), standalone torrent ingestion skips safely while non-torrent local work completes and exits `1` (`EXIT_PARTIAL_OR_LOCKED`).
- **Durable FIFO Outbox**: Any completion, failure, ad-hoc intake, or review status callback that fails during a Harvester outage persists atomically under `<paths.cache_dir>/harvester/outbox/` and drains FIFO before claiming new jobs on recovery.
- **Scanner-Excluded Ad-Hoc Handoff**: In `staged_for_import` mode, cleaned/verified unmanaged items move atomically into `<staging_dir>/.harvester-handoff/<item_id>/` (ignored by subsequent scans) and submit to `POST /adhoc-intake` (buffering in the outbox if offline, never splitting ownership via local fallback).

#### Multi-Instance Fleet `config.yaml` Example

```yaml
paths:
  source_dir: "/data/adhoc-incoming"
  staging_dir: "/data/staging"
  destination_dir: "/data/media"
  review_dir: "/data/review"
  cache_dir: "/cache"

harvester:
  enabled: true
  worker_id: "media-cron-fleet-01"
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
      media_types: ["movies"]
      path_mappings:
        - harvester_prefix: "/downloads"
          local_prefix: "/data/downloads"
        - harvester_prefix: "/media/movies"
          local_prefix: "/data/media/Movies"
    - id: "harvester-books"
      url: "http://harvester-books:8989"
      api_key: "${HARVESTER_BOOKS_API_KEY}"
      media_types: ["books"]
      path_mappings:
        - harvester_prefix: "/media/books"
          local_prefix: "/data/media/Books"
  listener:
    host: "127.0.0.1"
    port: 8990
    webhook_secret: "${MEDIA_CRON_HARVESTER_WEBHOOK_SECRET}"
```

**Verify & Run:**

```bash
# 1. Validate handshake, protocol v1, auth, and mount safety
media-cron harvester test --config /config/config.yaml --format json

# 2. Preview pending delegated jobs read-only
media-cron harvester sync --config /config/config.yaml --dry-run --format json

# 3. One-shot CronJob sync (delegated jobs only)
media-cron harvester sync --config /config/config.yaml --format json

# 4. Combined run (Harvester delegated sync + deconflicted standalone/ad-hoc processing)
media-cron organize --config /config/config.yaml --format json
```
