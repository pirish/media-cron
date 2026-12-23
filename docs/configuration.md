# Configuration Reference

This document is the authoritative reference for every configuration option in **Media-Cron**, covering YAML schema, built-in defaults, precedence rules, dynamic defaults, filename templates, and environment variable overrides.

---

## Configuration Loading & Precedence

### Config File Discovery

Media-Cron locates its YAML configuration file in the following order:

1. Explicit CLI flag: `--config /path/to/config.yaml` (or `-c`)
2. Environment variable: `MEDIA_CRON_CONFIG=/path/to/config.yaml`
3. Default user path: `~/.config/media-cron/config.yaml` (if the file exists)
4. Built-in defaults (if no configuration file is found)

> **Container Note:** The official container image sets `MEDIA_CRON_CONFIG=/config/config.yaml` by default.

### Global Precedence Hierarchy

Settings resolve from highest precedence to lowest precedence:

1. **CLI Flags** — Explicit flags passed to `media-cron organize` / `run` / `process` (e.g., `--mode`, `--transfer-strategy`, `--video-mode`).
2. **Environment Variables** — `MEDIA_CRON_*` variables applied on top of YAML.
3. **Per-Media Route Configuration** — Explicit route blocks (`music.sources` / `music.destination`, `video.movies`, `video.tv`, `books.*`, `audiobook.*`, or top-level `routes.*`).
4. **Domain Legacy / Fallback Fields** — Domain-level settings such as `music.spool_dir`, `video.spool_dir`, `music.library_dir`, `video.library_movies_dir`, `video.library_tv_dir`.
5. **Global YAML Defaults** — Top-level `paths.*`, `general.*`, `transfer.*`, `templates.*`, and `active_torrent_client`.
6. **Built-in Code Defaults** — Dataclass defaults defined in [`media_cron/config.py`](../media_cron/config.py).

### Logging Precedence Hierarchy

Logging uses a dedicated 4-tier resolution order (`LoggingConfig.resolve_effective_config`):

1. **CLI Flags** (`--log-level`, `-v`/`--verbose`, `-q`/`--quiet`, `--log-file`, `--console`/`--no-console`, `--log-format`, `--log-max-size-mb`, `--log-backup-count`)
2. **Environment Variables** (`MEDIA_CRON_LOG_*`)
3. **YAML `logging:` Block**
4. **Built-in Defaults** (`level: info`, `destination: console`, `format: text`, `max_size_mb: 10`, `backup_count: 5`)

### Important Dynamic Defaults & Implicit Behaviors

Understanding these automatic behaviors prevents surprises:

- **`video.enabled` default**: When **no** `video:` section is present in `config.yaml`, `video.enabled` defaults to `false`. Basic video naming still runs through `SceneVideoLookup` and `templates.movie` / `templates.series`, but enhanced video features (video spooling, companion preservation, media server rescan, resolution-tagged naming, video telemetry) are disabled. Adding a `video:` block in YAML defaults `video.enabled` to `true` (unless explicitly set to `false`). Setting any of `MEDIA_CRON_VIDEO_MODE`, `MEDIA_CRON_VIDEO_SPOOL_DIR`, `MEDIA_CRON_VIDEO_POST_COMMAND`, `MEDIA_CRON_MEDIA_SERVER_ENABLED`, or the CLI flags `--video-mode`, `--video-spool-dir`, `--media-server` automatically enables `video.enabled = true`.
- **Automatic `spool` mode**: If `music.spool_dir` or `video.spool_dir` is set (via YAML, env var, or CLI) and `workflow_mode` is not explicitly specified, `workflow_mode` automatically switches from `direct` to `spool`.
- **Automatic `custom` transfer strategy**: If `transfer.copy_command` or `transfer.move_command` is set (via YAML, env var, or CLI `--copy-cmd` / `--move-cmd`) and `strategy` is not explicitly specified, `transfer.strategy` automatically switches to `custom`.
- **Automatic `file` log destination**: If `logging.file_path` is provided via `MEDIA_CRON_LOG_FILE` or `--log-file` and destination is still `console`, the effective log destination automatically switches to `file` (silencing console stderr unless `--console` or `destination: both` is explicitly set).
- **Route `transfer_mode` aliases**: In a route block, both `transfer_mode:` and `mode:` are accepted at the route root or nested inside `destination:`. Route-root takes precedence over `destination.transfer_mode`.
- **Boolean environment variables**: Truthy strings are `"true"`, `"1"`, and `"yes"` (case-insensitive); any other value evaluates to `false`.

---

## YAML Schema Reference

### 1. `paths` — Global Filesystem Paths

Global default directories used when per-media routes do not override them.

| Key | Type | Default | Env Var | CLI Flag | Description |
|---|---|---|---|---|---|
| `paths.source_dir` | `path \| null` | `null` | `MEDIA_CRON_SOURCE_DIR` | `--source`, `--source-dir`, `-s` | Global fallback directory containing raw completed downloads. |
| `paths.staging_dir` | `path` | `~/.media-cron/staging` | `MEDIA_CRON_STAGING_DIR` | `--staging`, `--staging-dir` | Working directory for processing isolation and `.media-cron.lock`. |
| `paths.destination_dir` | `path \| null` | `null` | `MEDIA_CRON_DESTINATION_DIR` | `--destination`, `--destination-dir`, `--dest`, `-d` | Global fallback root directory for organized media libraries. |
| `paths.seed_dir` | `path \| null` | `null` | `MEDIA_CRON_SEED_DIR` | `--seed-dir` | Optional directory where original files are relocated/hardlinked for continuous torrent seeding. |
| `paths.review_dir` | `path \| null` | `null` | `MEDIA_CRON_PATHS_REVIEW_DIR` or `MEDIA_CRON_REVIEW_DIR` | `--review-dir` | Quarantine directory for unrecognized or type-mismatched media awaiting manual triage. |
| `paths.cache_dir` | `path` | `~/.media-cron/cache` (Container: `/cache`) | `MEDIA_CRON_CACHE_DIR` | — | Persistent cache/state root directory. Media-Harvester integration stores deconfliction snapshots and durable outbox entries under `<paths.cache_dir>/harvester/`. Existing per-domain `.media-cron-cache/*.json` paths remain backward-compatible. |

> **Requirement:** At least one source (`paths.source_dir`, `active_torrent_client`, or at least one route `sources` entry) and at least one destination (`paths.destination_dir`, a configured `spool_dir`, or at least one route `destination.path`) must be configured; otherwise execution exits with code `2`.

---

### 2. `general` — Core Pipeline Behavior

| Key | Type | Default | Valid Values | Env Var | CLI Flag | Description |
|---|---|---|---|---|---|---|
| `general.mode` | `string` | `"hardlink"` | `hardlink`, `copy`, `move` | `MEDIA_CRON_MODE` | `--mode`, `-m` | Global default file placement mode into destination libraries. In `hardlink` mode, cross-device (`EXDEV`) errors fall back to copy via the configured transfer executor. |
| `general.dry_run` | `bool` | `false` | `true`, `false` | `MEDIA_CRON_DRY_RUN` | `--dry-run`, `-n` | Simulates all discovery, planning, verification, and notifications with zero disk writes or network mutations. |
| `general.lockfile_timeout_seconds` | `int` | `0` | `>= 0` | — | — | Lockfile wait configuration (`0` = non-blocking immediate exit with code `1` on contention). |
| `general.sample_size_threshold_mb` | `int` | `50` | `>= 0` | — | — | Video files (`.mkv`, `.mp4`, `.avi`) with `"sample"` in the filename smaller than this size in MB are purged as `PURGE_SAMPLE`. |
| `general.junk_extensions` | `list[string]` | `[".nfo", ".txt", ".url", ".sfv", ".exe", ".m3u", ".website"]` | Lowercase extensions with leading dot | — | — | Extensions purged as `PURGE_JUNK`, unless preserved by an active domain plugin (e.g., non-readme `.txt` books, `.m3u` music playlists, `.nfo` video companions when `preserve_companions: true`). |

---

### 3. `logging` — Logging & Observability

| Key | Type | Default | Valid Values | Env Var | CLI Flag | Description |
|---|---|---|---|---|---|---|
| `logging.level` | `string` | `"info"` | `debug`, `info`, `warning`, `error` | `MEDIA_CRON_LOG_LEVEL` | `--log-level`, `-v`/`--verbose`, `-q`/`--quiet` | Minimum severity emitted. |
| `logging.destination` | `string` | `"console"` | `console`, `file`, `both` | `MEDIA_CRON_LOG_DESTINATION` | `--console` / `--no-console` | `console` writes strictly to `stderr`; `file` writes exclusively to `file_path`; `both` writes to both. |
| `logging.file_path` | `path \| null` | `null` | File path (must not be an existing directory) | `MEDIA_CRON_LOG_FILE` | `--log-file` | Required when `destination` is `file` or `both`. Parent directories are created automatically. |
| `logging.format` | `string` | `"text"` | `text`, `json` | `MEDIA_CRON_LOG_FORMAT` | `--log-format` | `text`: `YYYY-MM-DD HH:MM:SS [LEVEL] logger: msg`. `json`: single-line JSON with `timestamp`, `level`, `logger`, `message`, `context`, `exception`. |
| `logging.max_size_mb` | `int` | `10` | `> 0` | `MEDIA_CRON_LOG_MAX_SIZE_MB` | `--log-max-size-mb` | Maximum log file size in MB before rotating (`RotatingFileHandler`). |
| `logging.backup_count` | `int` | `5` | `>= 0` | `MEDIA_CRON_LOG_BACKUP_COUNT` | `--log-backup-count` | Number of rotated archive files to retain. |

All sinks pass through `SensitiveDataFilter`, automatically redacting passwords, tokens, secrets, API keys, URL basic-auth credentials, and `Bearer`/`Basic` headers with `***REDACTED***`.

---

### 4. `transfer` — File Transfer Engine

Controls how copy and move operations execute across ingestion, staging, library placement, spooling, and review resolution. Can also be overridden per destination route via `destination.transfer`.

| Key | Type | Default | Valid Values | Env Var | CLI Flag | Description |
|---|---|---|---|---|---|---|
| `transfer.strategy` | `string` | `"native"` | `native`, `custom`, `builtin` | `MEDIA_CRON_TRANSFER_STRATEGY` | `--transfer-strategy` | `native`: OS `cp -r --reflink=auto` (retries `cp -r` if reflink unsupported) / `mv`. `custom`: user command templates. `builtin`: Python `shutil`. |
| `transfer.copy_command` | `string \| null` | `null` | Command template (tokenized via `shlex.split`) | `MEDIA_CRON_TRANSFER_COPY_COMMAND` | `--copy-cmd` | Custom copy utility (e.g., `"rsync -a {src} {dst}"`). Must include both `{src}` and `{dst}`, or omit both to append `src dst` positionally. Executed with `shell=False`. |
| `transfer.move_command` | `string \| null` | `null` | Command template (tokenized via `shlex.split`) | `MEDIA_CRON_TRANSFER_MOVE_COMMAND` | `--move-cmd` | Custom move utility (e.g., `"rsync -a {src} {dst}"`). After exit `0`, media-cron verifies destination existence & exact byte size before deleting the source. |
| `transfer.fallback_enabled` | `bool` | `true` | `true`, `false` | `MEDIA_CRON_TRANSFER_FALLBACK_ENABLED` | `--no-transfer-fallback` (disables) | When `true`, cleans up partial destination artifacts and falls back to `builtin` on missing binary, non-zero exit, or timeout. **Never** falls back on disk-full (`ENOSPC`). |
| `transfer.timeout_seconds` | `float` | `3600.0` | `> 0` | `MEDIA_CRON_TRANSFER_TIMEOUT_SECONDS` | `--transfer-timeout` | Subprocess timeout in seconds for `native` and `custom` external commands. |

> **Partial custom config:** If `strategy: custom` is selected and only `copy_command` (or only `move_command`) is configured, the unconfigured action automatically uses the `native` command (`cp` or `mv`).

---

### 5. Top-Level Torrent Settings & `torrent_clients`

| Key | Type | Default | Env Var | CLI Flag | Description |
|---|---|---|---|---|---|
| `active_torrent_client` | `string \| null` | `null` | `MEDIA_CRON_ACTIVE_TORRENT_CLIENT` | `--torrent-client` | Key in `torrent_clients` to use for global torrent ingestion (e.g., `"qbittorrent"`). |
| `hybrid_ingest` | `bool` | `false` | `MEDIA_CRON_HYBRID_INGEST` | `--hybrid` / `--no-hybrid` | When `true`, runs both `directory_scanner` (`paths.source_dir`) and the active torrent client in the same batch. |

#### `torrent_clients.<profile_name>`

Each named client profile (e.g., `torrent_clients.qbittorrent`) supports:

| Key | Type | Default | Env Var (for `qbittorrent` profile) | Description |
|---|---|---|---|---|
| `client_type` | `string` | `<profile_name>` (or `"qbittorrent"`) | — | Registered client adapter type (built-in: `"qbittorrent"`). |
| `host` | `string` | `"localhost"` | `MEDIA_CRON_QBITTORRENT_HOST` | Hostname or IP of the torrent client Web UI. |
| `port` | `int` | `8080` | `MEDIA_CRON_QBITTORRENT_PORT` | TCP port of the torrent client Web UI. |
| `username` | `string \| null` | `null` | `MEDIA_CRON_QBITTORRENT_USERNAME` | Authentication username (leave `null` if auth bypass is enabled). |
| `password` | `string \| null` | `null` | `MEDIA_CRON_QBITTORRENT_PASSWORD` | Authentication password (automatically redacted in logs and `repr()`). |
| `use_ssl` | `bool` | `false` | — | Use `https://` instead of `http://`. |
| `timeout` | `float` | `10.0` | — | HTTP request timeout in seconds. |

#### `torrent_clients.<profile_name>.path_mappings`

List of ordered prefix-replacement rules translating container/remote paths reported by the torrent client into local paths visible to `media-cron`. The first matching prefix wins.

| Key | Type | Required | Description |
|---|---|---|---|
| `remote_prefix` | `string` | Yes | Path prefix reported by the torrent client (e.g., `"/downloads/completed"`). |
| `local_prefix` | `string` | Yes | Equivalent path on the host/container running `media-cron` (e.g., `"/data/completed"`). |

#### `torrent_clients.<profile_name>.filters`

| Key | Type | Default | Description |
|---|---|---|---|
| `categories` | `list[string]` | `[]` | Whitelist of torrent categories to ingest. Empty list ingests all categories (except excluded ones). |
| `tags` | `list[string]` | `[]` | Whitelist of tags (matches if torrent has *any* listed tag). Empty list applies no tag inclusion filter. |
| `exclude_tags` | `list[string]` | `["media-cron-processed"]` | Torrents carrying any listed tag are skipped. `seeding.completion_tag` is also implicitly excluded. |
| `exclude_categories` | `list[string]` | `["media-cron-done"]` | Torrents in any listed category are skipped. `seeding.completion_category` is also implicitly excluded. |
| `min_progress` | `float` | `1.0` | Minimum download progress (`0.0` to `1.0`). Only completed, healthy torrents (`SEEDING`, `COMPLETED`, or `PAUSED` at 100%) are eligible. |

#### `torrent_clients.<profile_name>.seeding`

| Key | Type | Default | Valid Values | Env Var | CLI Flag | Description |
|---|---|---|---|---|---|---|
| `mode` | `string` | `"client_relocate"` | `client_relocate`, `direct_filesystem`, `none` | `MEDIA_CRON_SEEDING_MODE` | `--seeding-mode` | `client_relocate` invokes qBittorrent `setLocation` API; `direct_filesystem` relies on filesystem `seed_dir` relocation; `none` leaves torrent location untouched. |
| `target_location` | `string` | `"seed_dir"` | `seed_dir`, `destination_dir` | — | — | Which configured path `client_relocate` passes to `relocate_storage()`. |
| `completion_tag` | `string` | `"media-cron-processed"` | string | `MEDIA_CRON_COMPLETION_TAG` | — | Tag added to torrent after successful processing (idempotency guard). |
| `completion_category` | `string` | `"media-cron-done"` | string | `MEDIA_CRON_COMPLETION_CATEGORY` | — | Category set on torrent after successful processing (idempotency guard). |
| `pause_after_process` | `bool` | `false` | `true`, `false` | — | — | Pauses the torrent in the client after tagging/relocating. |

---

### 6. `review` — Unrecognized Media Quarantine

| Key | Type | Default | Env Var | CLI Flag | Description |
|---|---|---|---|---|---|
| `review.enabled` | `bool` | `true` | `MEDIA_CRON_REVIEW_ENABLED` | — | When `true` and `paths.review_dir` is set, unrecognized or type-mismatched items are atomically quarantined with `manifest.json`. If `paths.review_dir` is `null`, unrecognized items remain in staging with a warning. |
| `review.max_age_days` | `int` | `0` | `MEDIA_CRON_REVIEW_MAX_AGE_DAYS` | `--review-max-age-days` | Retention limit in days (`0` = retain indefinitely). Used as retention metadata alongside `media-cron review purge --older-than <days>`. |

---

### 7. `music` — Music Organization & Spooling

| Key | Type | Default | Valid Values | Env Var | CLI Flag | Description |
|---|---|---|---|---|---|---|
| `music.enabled` | `bool` | `true` | `true`, `false` | `MEDIA_CRON_MUSIC_ENABLED` | `--music` / `--no-music` | Enables or disables the music lookup & organization subsystem. |
| `music.workflow_mode` | `string` | `"direct"` | `direct`, `spool`, `hybrid` | `MEDIA_CRON_MUSIC_MODE` | `--music-mode` | `direct`: organize tracks into library folders. `spool`: atomic bundle drop into `spool_dir`. `hybrid`: enrich with catalog metadata before spooling. Auto-switches to `spool` if `spool_dir` is set and mode is omitted. |
| `music.spool_dir` | `path \| null` | `null` | directory path | `MEDIA_CRON_MUSIC_SPOOL_DIR` | `--music-spool-dir` | Drop folder for external managers (e.g., Beets, Lidarr). |
| `music.post_ingest_command` | `string \| null` | `null` | Shell command template | `MEDIA_CRON_MUSIC_POST_COMMAND` | `--music-post-command` | Shell hook executed after atomic spool promotion. Supports `{release_path}` placeholder (e.g., `beet import -q "{release_path}"`). |
| `music.post_command_timeout_seconds` | `int` | `120` | `> 0` | — | — | Timeout in seconds for `post_ingest_command`. |
| `music.library_dir` | `string` | `"Music"` | Relative subfolder name | — | — | Subdirectory inside destination root used in `direct` mode. |
| `music.path_template` | `string` | `"{artist}/{album} ({year})/{track:02d} - {title}.{ext}"` | Template string | — | — | Direct-mode music naming template. |
| `music.compilation_artist` | `string` | `"Various Artists"` | string | — | — | Grouping folder name for multi-artist compilation releases. |
| `music.enable_external_lookup` | `bool` | `false` | `true`, `false` | `MEDIA_CRON_MUSIC_LOOKUP` | `--music-lookup` / `--no-music-lookup` | Query external music catalogs (MusicBrainz / Discogs) for missing/canonical album metadata. |
| `music.provider` | `string` | `"musicbrainz"` | `musicbrainz`, `discogs` | `MEDIA_CRON_MUSIC_PROVIDER` | `--music-provider` | Primary online music catalog provider. |
| `music.discogs_token` | `string \| null` | `null` | API token | `MEDIA_CRON_DISCOGS_TOKEN` | `--discogs-token` | Personal access token for Discogs API queries. |
| `music.confidence_threshold` | `float` | `0.85` | `0.0` – `1.0` | `MEDIA_CRON_MUSIC_CONFIDENCE_THRESHOLD` | — | Minimum confidence score required to accept external catalog metadata. |
| `music.hardlink_with_copy_fallback` | `bool` | `true` | `true`, `false` | — | — | Prefer hardlinks in spooler/direct mode with automatic copy fallback across devices. |
| `music.preserve_companions` | `bool` | `true` | `true`, `false` | `MEDIA_CRON_MUSIC_PRESERVE_COMPANIONS` | — | Preserves cover art (`.jpg`/`.png`/`.webp`), `.cue` sheets, `.log`/`.accurip` rip logs, and `.m3u`/`.m3u8` playlists. |
| `music.cache` | `object` | `{enabled: true, ttl_seconds: 2592000, cache_file: ".media-cron-cache/music_cache.json"}` | See [Cache Schema](#metadata-cache-schema) | — | — | Persistent response cache for external music lookups. |
| `music.providers` | `map<name, object>` | `musicbrainz` (enabled, priority 10, 10s timeout), `discogs` (disabled, priority 20, 10s timeout) | See [Provider Schema](#external-provider-schema) | — | — | Per-provider endpoint, priority, timeout, API key, and rate-limit settings. |
| `music.sources` / `music.destination` / `music.transfer_mode` (or `music.route`) | `RouteConfig` | Empty (falls back to global paths) | See [Per-Media Routing Schema](#11-per-media-routing-inline-or-top-level-routes) | `MEDIA_CRON_MUSIC_*` | — | Dedicated sources, destination, and transfer mode for music. |

---

### 8. `video` — Video Organization, Spooling & Media Server Rescan

| Key | Type | Default | Valid Values | Env Var | CLI Flag | Description |
|---|---|---|---|---|---|---|
| `video.enabled` | `bool` | `false` (globally); `true` if `video:` block exists in YAML | `true`, `false` | `MEDIA_CRON_VIDEO_ENABLED` | `--video` / `--no-video` | Enables enhanced video organization, spooling, companion preservation, and media server rescan. |
| `video.workflow_mode` | `string` | `"direct"` | `direct`, `spool`, `hybrid` | `MEDIA_CRON_VIDEO_MODE` | `--video-mode` | `direct`: autonomous library placement with quality upgrades. `spool`: atomic bundle handoff to `spool_dir` (Sonarr/Radarr). `hybrid`: sanitize clutter before spooling. |
| `video.spool_dir` | `path \| null` | `null` | directory path | `MEDIA_CRON_VIDEO_SPOOL_DIR` | `--video-spool-dir` | Drop folder for external video managers (Sonarr, Radarr). Auto-switches `workflow_mode` to `spool` if mode omitted. |
| `video.post_ingest_command` | `string \| null` | `null` | Shell command template | `MEDIA_CRON_VIDEO_POST_COMMAND` | `--video-post-command` | Shell hook executed after atomic video spool promotion (`{release_path}` placeholder). |
| `video.post_command_timeout_seconds` | `int` | `120` | `> 0` | — | — | Timeout in seconds for `post_ingest_command`. |
| `video.preserve_companions` | `bool` | `true` | `true`, `false` | `MEDIA_CRON_VIDEO_PRESERVE_COMPANIONS` | — | Preserves sidecar subtitles (`.srt`, `.vtt`, `.ass`, `.ssa`, `.sub`, `.idx`), artwork (`poster`, `fanart`, `banner`, etc.), and `.nfo` metadata companions. |
| `video.library_movies_dir` | `string` | `"Movies"` | Relative folder name | — | — | Movies subfolder under destination root when `video.enabled: true`. |
| `video.library_tv_dir` | `string` | `"TV"` | Relative folder name | — | — | TV subfolder under destination root when `video.enabled: true`. |
| `video.movie_path_template` | `string` | `"{library_movies_dir}/{title} ({year})/{title} ({year}) [{resolution}].{ext}"` | Template string | — | — | Movie path template used in enhanced video mode. |
| `video.tv_path_template` | `string` | `"{library_tv_dir}/{show}/Season {season:02d}/{show} - S{season:02d}E{episode:02d} - {title} [{resolution}].{ext}"` | Template string | — | — | TV episode path template used in enhanced video mode (supports multi-episode spans `S01E01-E02`). |

#### `video.media_server` — Library Rescan Notifications

Triggered once per batch (debounced) when one or more movies or TV episodes are organized in direct mode, or when a video item is resolved via `media-cron review resolve --action organize`. Failures are non-fatal and recorded in `video_summary.rescan_errors`.

| Key | Type | Default | Valid Values | Env Var | CLI Flag | Description |
|---|---|---|---|---|---|---|
| `video.media_server.enabled` | `bool` | `false` | `true`, `false` | `MEDIA_CRON_MEDIA_SERVER_ENABLED` | `--media-server` / `--no-media-server` | Enable library rescan webhook after video ingestion. |
| `video.media_server.provider` | `string` | `"jellyfin"` | `jellyfin`, `emby`, `plex` | `MEDIA_CRON_MEDIA_SERVER_PROVIDER` | `--media-server-provider` | Target media server API protocol. |
| `video.media_server.url` | `string` | `""` | Base URL | `MEDIA_CRON_MEDIA_SERVER_URL` | `--media-server-url` | Server base URL (e.g., `http://localhost:8096` or `http://localhost:32400`). |
| `video.media_server.token` | `string` | `""` | API key / token | `MEDIA_CRON_MEDIA_SERVER_TOKEN` | `--media-server-token` | Jellyfin/Emby API key or `X-Plex-Token` (redacted in logs). |
| `video.media_server.library_id` | `string \| null` | `null` | Section/Item ID | `MEDIA_CRON_MEDIA_SERVER_LIBRARY_ID` | `--media-server-library-id` | Optional specific library/section ID to refresh (for Plex, specifies `/library/sections/{id}/refresh`; for Jellyfin/Emby, refreshes specific item or full library if `null`). |
| `video.media_server.timeout_seconds` | `float` | `5.0` | `> 0` | — | — | HTTP timeout per rescan request. |
| `video.media_server.max_retries` | `int` | `0` | `>= 0` | `MEDIA_CRON_MEDIA_SERVER_MAX_RETRIES` | `--media-server-max-retries` | Number of retry attempts with exponential backoff on transient failures. |

#### `video.movies` & `video.tv` (Aliases: `video.movies_route`, `video.tv_route`)

Independent per-media route blocks for movies and TV shows. See [Per-Media Routing Schema](#11-per-media-routing-inline-or-top-level-routes).

---

### 9. `books` — Digital Literature (E-Books)

Handles `.epub`, `.mobi`, `.azw`, `.azw3`, `.kf8`, `.pdf`, `.fb2`, `.cbz`, `.cbr`, and non-readme `.txt` files.

| Key | Type | Default | Valid Values | Env Var | CLI Flag | Description |
|---|---|---|---|---|---|---|
| `books.enabled` | `bool` | `true` | `true`, `false` | `MEDIA_CRON_BOOKS_ENABLED` | `--books` / `--no-books` | Enable or disable digital book processing. |
| `books.enable_external_lookup` | `bool` | `true` | `true`, `false` | `MEDIA_CRON_BOOKS_EXTERNAL_LOOKUP` | `--book-lookup` / `--no-book-lookup` | Query Open Library catalog for canonical title, author, ISBN, year, and subjects. |
| `books.confidence_threshold` | `float` | `0.85` | `0.0` – `1.0` | `MEDIA_CRON_BOOKS_CONFIDENCE_THRESHOLD` | — | Score `>= threshold` overrides local title/author; `[0.60, threshold)` preserves local title/author while enriching missing fields; `< 0.60` stays local-only. |
| `books.udc_lookup.enabled` | `bool` | `false` | `true`, `false` | `MEDIA_CRON_BOOKS_UDC_ENABLED` | `--udc-lookup` / `--no-udc-lookup` | Enable Universal Decimal Classification (UDC) subject & Dewey crosswalk resolution. |
| `books.udc_lookup.min_confidence` | `float` | `0.70` | `0.0` – `1.0` | — | — | Minimum confidence threshold to attach a UDC notation. |
| `books.udc_lookup.summary_table_path` | `path \| null` | `null` | JSON file path | — | — | Optional custom UDC summary table path (`null` uses bundled `udc_summary.json`). |
| `books.conversion.enabled` | `bool` | `false` | `true`, `false` | `MEDIA_CRON_BOOKS_CONVERT_EPUB` | `--convert-epub` / `--no-convert-epub` | Convert non-EPUB e-books into standard EPUB before library placement. On failure, original file is preserved safely. |
| `books.conversion.preferred_engine` | `string` | `"calibre"` | `calibre`, `python_fallback` | `MEDIA_CRON_BOOKS_CONVERSION_ENGINE` | — | `calibre` invokes `ebook-convert` (MOBI/AZW/AZW3/PDF/FB2/TXT/CBZ); `python_fallback` is zero-dependency pure Python (TXT/FB2). |
| `books.conversion.timeout_seconds` | `int` | `120` | `> 0` | — | — | Maximum conversion subprocess timeout in seconds. |
| `books.conversion.retention_policy` | `string` | `"preserve"` | `preserve`, `archive`, `replace` | `MEDIA_CRON_BOOKS_RETENTION_POLICY` | `--retention` | Action for original file after verified EPUB creation: keep alongside (`preserve`), move to `archive_dir` (`archive`), or delete (`replace`). |
| `books.conversion.archive_dir` | `path \| null` | `null` | directory path | `MEDIA_CRON_BOOKS_ARCHIVE_DIR` | `--archive-dir` | Target archive folder when `retention_policy: "archive"`. |
| `books.conversion.inject_metadata` | `bool` | `true` | `true`, `false` | — | — | Atomically injects canonical title, author, ISBN, series, and UDC into EPUB OPF metadata. |
| `books.cache` | `object` | `{enabled: true, ttl_seconds: 2592000, cache_file: ".media-cron-cache/book_cache.json"}` | See [Cache Schema](#metadata-cache-schema) | `MEDIA_CRON_BOOKS_CACHE_FILE`, `MEDIA_CRON_BOOKS_CACHE_TTL` | — | Persistent response cache for book catalog lookups. |
| `books.providers` | `map<name, object>` | `openlibrary` (enabled, priority 10, 5s timeout, 0.5s rate limit) | See [Provider Schema](#external-provider-schema) | — | — | External book metadata providers. |
| `books.sources` / `books.destination` / `books.transfer_mode` (or `books.route`) | `RouteConfig` | Empty | See [Per-Media Routing Schema](#11-per-media-routing-inline-or-top-level-routes) | `MEDIA_CRON_BOOKS_*` | — | Dedicated sources, destination, and transfer mode for e-books. |

---

### 10. `audiobook` — Audiobook Identification & Bundling

Triggered for `.m4b` files, paths containing `audiobook`/`audio book`/`audiobooks`, or audio files whose embedded `genre` tag matches audiobook/spoken-word keywords. Multi-file chapter folders are clustered into a single `AudiobookBundle` so metadata lookup runs once per book.

| Key | Type | Default | Valid Values | Env Var | CLI Flag | Description |
|---|---|---|---|---|---|---|
| `audiobook.enable_external_lookup` | `bool` | `true` | `true`, `false` | `MEDIA_CRON_AUDIOBOOK_ENABLE_LOOKUP` | `--audiobook-lookup` / `--no-audiobook-lookup` | Query external providers for author disambiguation, narrator, and series metadata. |
| `audiobook.confidence_threshold` | `float` | `0.85` | `0.0` – `1.0` | `MEDIA_CRON_AUDIOBOOK_CONFIDENCE_THRESHOLD` | `--audiobook-confidence-threshold` | Minimum confidence required to override local embedded author/title tags. |
| `audiobook.cache` | `object` | `{enabled: true, ttl_seconds: 2592000, cache_file: ".media-cron-cache/audiobook_cache.json"}` | See [Cache Schema](#metadata-cache-schema) | `MEDIA_CRON_AUDIOBOOK_CACHE_ENABLED`, `MEDIA_CRON_AUDIOBOOK_CACHE_TTL`, `MEDIA_CRON_AUDIOBOOK_CACHE_FILE` | `--audiobook-cache` / `--no-audiobook-cache` | Persistent JSON lookup cache with atomic writes and TTL expiration. |
| `audiobook.providers` | `map<name, object>` | `openlibrary` (enabled, priority 10, 5s timeout, 1.0s delay), `audnexus` (disabled, priority 20, 5s timeout, 0.5s delay) | See [Provider Schema](#external-provider-schema) | `MEDIA_CRON_OPENLIBRARY_ENABLED`, `MEDIA_CRON_OPENLIBRARY_TIMEOUT`, `MEDIA_CRON_AUDNEXUS_ENABLED`, `MEDIA_CRON_AUDNEXUS_TIMEOUT` | `--audiobook-provider` | Ordered metadata providers (`priority` lower runs first). Passing `--audiobook-provider` forces only that provider at priority `1`. |
| `audiobook.sources` / `audiobook.destination` / `audiobook.transfer_mode` (or `audiobook.route`) | `RouteConfig` | Empty | See [Per-Media Routing Schema](#11-per-media-routing-inline-or-top-level-routes) | `MEDIA_CRON_AUDIOBOOK_*` | — | Dedicated sources, destination, and transfer mode for audiobooks. |

---

### Shared Sub-Schemas

#### Metadata Cache Schema (`*.cache`)

| Key | Type | Default | Description |
|---|---|---|---|
| `enabled` | `bool` | `true` | Enable persistent disk caching of external API responses. |
| `ttl_seconds` | `int` | `2592000` (30 days) | Time-to-live in seconds before cached entries expire. |
| `cache_file` | `path` | `.media-cron-cache/<domain>_cache.json` | JSON file path for cache storage (parent directories created on write). |

#### External Provider Schema (`*.providers.<name>`)

| Key | Type | Default | Description |
|---|---|---|---|
| `enabled` | `bool` | Varies by provider | Toggle provider on or off. |
| `priority` | `int` | `10` | Lower integer runs earlier in the provider cascade. |
| `base_url` | `string` | Provider API root | Override API base URL (useful for mirrors or self-hosted proxies). |
| `api_key` | `string \| null` | `null` | Optional provider API key / bearer token. |
| `timeout_seconds` | `float` | `5.0` (books/audiobooks), `10.0` (music) | HTTP request timeout in seconds. |
| `rate_limit_delay` | `float` | `0.5` – `1.0` | Minimum delay in seconds between consecutive API calls to respect upstream rate limits. |

---

### 11. Per-Media Routing (Inline or Top-Level `routes`)

Media-Cron supports 5 media route domains: `music`, `audiobooks`, `books`, `movies`, and `tv`.

Routes can be defined in **either** of two equivalent YAML styles:
1. **Inline under each media section**: `music.{sources,destination,transfer_mode}` (or `music.route`), `books.*`, `audiobook.*`, `video.movies.*` (`video.movies_route`), `video.tv.*` (`video.tv_route`).
2. **Centralized top-level `routes:` map**: keys `movie` / `movies`, `tv` / `series`, `music`, `book` / `books`, `audiobook` / `audiobooks`. (If both are present, top-level `routes:` overwrites the inline route for that domain.)

#### Route Object Schema

| Key | Type | Default | Description |
|---|---|---|---|
| `transfer_mode` (alias: `mode`) | `string \| null` | Falls back to `general.mode` | Per-media placement mode: `hardlink`, `copy`, or `move`. |
| `sources` | `list[SourceEndpoint \| string]` | Falls back to `paths.source_dir` | One or more ingestion sources for this media type. Plain strings are shorthand for `{type: "directory", path: "<str>"}`. Items discovered from a route source undergo **strict media-type filtering** (mismatched items are quarantined to `review_dir`). |
| `destination` | `DestinationEndpoint \| null` | Falls back to domain `spool_dir` or `paths.destination_dir` | Target library or drop-folder spool endpoint. |

#### `sources[]` Entry Schema (`SourceEndpointConfig`)

| Key | Type | Default | Description |
|---|---|---|---|
| `type` | `string` | `"directory"` | `"directory"` or `"torrent"`. |
| `path` | `path \| null` | `null` | Filesystem directory to scan (when `type: "directory"`). |
| `client_profile` | `string \| null` | `active_torrent_client` | Named key from `torrent_clients` (when `type: "torrent"`). |
| `category` | `string \| null` | `null` | Only ingest torrents matching this exact category (e.g., `"radarr"`, `"sonarr"`, `"music"`). |
| `tag` | `string \| null` | `null` | Only ingest torrents carrying this tag. |
| `exclude_categories` | `list[string]` | `["media-cron-done"]` | Categories to ignore. |
| `exclude_tags` | `list[string]` | `["media-cron-processed"]` | Tags to ignore. |
| `min_progress` | `float` | `1.0` | Minimum completion progress (`1.0` = 100%). |

#### `destination` Object Schema (`DestinationEndpointConfig`)

| Key | Type | Default | Description |
|---|---|---|---|
| `type` | `string` | `"library"` | `"library"` (formatted folder hierarchy) or `"spool"` (raw release bundle handoff). |
| `path` | `path \| null` | `null` | Root directory for this media type. **Mount Safety Rule:** must exist on disk at runtime; if missing/unmounted, the route is marked unhealthy and skipped rather than writing into an empty local mount stub. |
| `template` | `string \| null` | `null` | Optional per-route relative path template overriding `templates.*`. |
| `transfer_mode` (alias: `mode`) | `string \| null` | `null` | Optional placement mode if not specified at route root. |
| `transfer` | `TransferConfig \| null` | Inherits global `transfer` | Optional per-destination transfer engine override (e.g., `strategy: custom`, `copy_command: "rsync -a {src} {dst}"` for an NFS/SMB destination while keeping local destinations on `native`). Unspecified fields inherit from top-level `transfer`. |

---

### 12. `templates` — Default Destination Path Templates

Used in `library` mode when no route-specific `destination.template` is set.

| Key | Default Value | Available Placeholders |
|---|---|---|
| `templates.movie` | `"Movies/{title} ({year})/{title} ({year}).{ext}"` | `{title}`, `{year}`, `{resolution}`, `{ext}` |
| `templates.series` | `"TV Shows/{show}/Season {season:02d}/{show} - S{season:02d}E{episode:02d}.{ext}"` | `{show}`, `{title}`, `{season}`, `{episode}`, `{resolution}`, `{ext}` |
| `templates.music` | `"Music/{artist}/{album}/{track:02d} - {title}.{ext}"` | `{artist}`, `{album}`, `{track}`, `{title}`, `{year}`, `{ext}` |
| `templates.audiobook` | `"Audiobooks/{author}/{title}/{track:02d} - {title}.{ext}"` | `{author}`, `{title}`, `{track}`, `{year}`, `{ext}` |
| `templates.book` | `"Books/{author}/{title}.{ext}"` | `{author}`, `{title}`, `{year}`, `{ext}` |

> **Note:** When `video.enabled: true` and `templates.movie` / `templates.series` remain at their default values, the enhanced video formatter uses `video.library_movies_dir` / `video.library_tv_dir`, appends ` [{resolution}]` when detected, and formats multi-episode ranges as `S01E01-E02`. Setting a custom `templates.movie` / `templates.series` or `destination.template` overrides this.

---

### 13. `plugins` — Pipeline Plugin Selection & Order

| Key | Type | Default | Built-in Registered Names | Description |
|---|---|---|---|---|
| `plugins.input` | `string` | `"directory_scanner"` | `directory_scanner`, `torrent` | Default input plugin when torrent client is inactive. |
| `plugins.lookups` | `list[string]` | `["scene_video", "music", "audio_tag", "book_meta"]` | `scene_video`, `music`, `audio_tag`, `book_meta` | Evaluated **in order**; the first plugin whose `can_handle()` returns `True` owns the item. Keep `music` ahead of `audio_tag` so music tracks & companions use `MusicLookupPlugin` while `.m4b` / audiobook-tagged audio falls through to `AudioTagLookup`. |
| `plugins.outputs` | `list[string]` | `["library_organizer", "seed_relocator", "junk_cleaner"]` | `library_organizer`, `seed_relocator`, `junk_cleaner`, `torrent_seed` | Output plugins dispatched for each `OperationPlan`. (`torrent_seed` is wired automatically when torrent ingestion runs.) |

---

### 14. `harvester` — Media-Harvester Integration & Delegated Worker Mode

When `harvester.enabled: false` (default), Media-Cron runs 100% standalone with zero HTTP requests to Media-Harvester. Supports either single-instance shorthand (`url`/`api_key`) **or** multi-instance `instances: [...]` (specifying both raises `EXIT_CONFIG_ERROR (2)`). Secret fields (`api_key`, `listener.webhook_secret`) support `${ENV_VAR}` placeholder expansion from `os.environ` (failing with `EXIT_CONFIG_ERROR (2)` if unset when enabled).

| Key | Type | Default | Valid Values | Env Var | CLI Flag | Description |
|---|---|---|---|---|---|---|
| `harvester.enabled` | `bool` | `false` | `true`, `false` | `MEDIA_CRON_HARVESTER_ENABLED` | `--no-harvester` (disables) | Enables Media-Harvester delegated job claiming, deconfliction, ad-hoc handoff, and review sync. |
| `harvester.worker_id` | `string` | `media-cron-<hostname>` | string | `MEDIA_CRON_HARVESTER_WORKER_ID` | — | Deterministic worker identity sent in heartbeats and `/jobs/claim`. |
| `harvester.url` | `string` | `""` | `http(s)://...` | `MEDIA_CRON_HARVESTER_URL` | `--harvester-url` | Single-instance shorthand base URL (mutually exclusive with `harvester.instances`). |
| `harvester.api_key` | `string` | `""` | secret / `${ENV_VAR}` | `MEDIA_CRON_HARVESTER_API_KEY` | `--harvester-api-key` | Single-instance API key (always redacted to `***REDACTED***` in logs and `repr`). |
| `harvester.timeout_seconds` | `float` | `30.0` | `> 0` | `MEDIA_CRON_HARVESTER_TIMEOUT_SECONDS` | — | HTTP timeout per Protocol v1 API request. |
| `harvester.max_retries` | `int` | `3` | `>= 0` | — | — | Exponential backoff retries on HTTP `429`/`502`/`503`/`504` and connection errors. |
| `harvester.max_jobs_per_run` | `int` | `10` | `>= 1` | `MEDIA_CRON_HARVESTER_MAX_JOBS` | `--max-jobs` (`harvester sync`) | Maximum delegated jobs claimed per instance per sync cycle. |
| `harvester.lease_seconds` | `int` | `900` | `>= 10` | — | — | Requested lease duration; background heartbeat renews every `max(60, lease_seconds // 2)` seconds. |
| `harvester.verify_tls` | `bool` | `true` | `true`, `false` | — | — | Verify TLS certificates for `https://` Media-Harvester endpoints. |
| `harvester.path_mappings` | `list[object]` | `[]` | `{harvester_prefix, local_prefix}` | — | — | Bidirectional longest-prefix path translation rules (`harvester <-> local`). |
| `harvester.instances[]` | `list[object]` | `[]` | `{id, url, api_key, media_types, timeout_seconds, max_retries, verify_tls, path_mappings}` | — | — | Multi-instance fleet configuration (e.g., 5 domain-isolated Media-Harvester instances). |
| `harvester.deconfliction.enabled` | `bool` | `true` | `true`, `false` | — | — | Skip Harvester-owned torrent categories and active hashes during standalone discovery. |
| `harvester.deconfliction.cache_ttl_seconds` | `int` | `3600` | `> 0` | — | — | TTL for cached snapshots under `<paths.cache_dir>/harvester/deconfliction/`. |
| `harvester.deconfliction.fail_closed` | `bool` | `true` | `true`, `false` | `MEDIA_CRON_HARVESTER_FAIL_CLOSED` | — | When `true`, skip standalone torrent ingestion if any instance is unreachable and lacks a valid cache. |
| `harvester.adhoc_handoff.mode` | `string` | `"disabled"` | `disabled`, `staged_for_import`, `already_organized` | `MEDIA_CRON_HARVESTER_ADHOC_MODE` | — | Default handoff disposition for unmanaged media. |
| `harvester.adhoc_handoff.handoff_dir` | `path \| null` | `null` (`<staging_dir>/.harvester-handoff`) | dir path | `MEDIA_CRON_HARVESTER_HANDOFF_DIR` | — | Scanner-excluded directory for `staged_for_import` prepared bundles. |
| `harvester.adhoc_handoff.per_media_mode` | `map<domain, mode>` | `{}` | `movies`, `tv`, `music`, `books`, `audiobooks` | — | — | Per-domain handoff mode override. |
| `harvester.adhoc_handoff.escalate_review_items` | `bool` | `true` | `true`, `false` | — | — | Escalate `review_dir` and corrupt-container items to `POST /review-events` and sync local `review` resolve/discard status. |
| `harvester.outbox.max_age_hours` | `int` | `168` | `> 0` | — | — | Retention limit (hours) for buffered callbacks under `<paths.cache_dir>/harvester/outbox/`. |
| `harvester.listener.host` | `string` | `"127.0.0.1"` | IP / hostname | `MEDIA_CRON_HARVESTER_LISTEN_HOST` | `--host` (`harvester listen`) | Webhook bind address (override to `0.0.0.0` inside containers). |
| `harvester.listener.port` | `int` | `8990` | `0`–`65535` | `MEDIA_CRON_HARVESTER_LISTEN_PORT` | `--port` (`harvester listen`) | Webhook bind TCP port. |
| `harvester.listener.webhook_secret` | `string` | `""` | secret / `${ENV_VAR}` | `MEDIA_CRON_HARVESTER_WEBHOOK_SECRET` | — | Shared HMAC-SHA256 signing secret (**mandatory non-empty** for `harvester listen`; exits `2` if blank). |
| `harvester.listener.replay_window_seconds` | `int` | `300` | `> 0` | — | — | Maximum allowed clock skew (`±seconds`) on `X-Harvester-Timestamp`. |
| `harvester.listener.poll_interval_seconds` | `int` | `300` | `>= 1` | `MEDIA_CRON_HARVESTER_POLL_INTERVAL` | `--poll-interval` | Safety-net poll cadence in `harvester worker` and `harvester listen` modes. |

---

## Complete Environment Variable Reference

Every `MEDIA_CRON_*` environment variable recognized by [`MediaCronConfig.load()`](../media_cron/config.py):

### Core Paths, General & Transfer

| Environment Variable | Maps To | Type / Values |
|---|---|---|
| `MEDIA_CRON_CONFIG` | Config YAML path | file path |
| `MEDIA_CRON_SOURCE_DIR` | `paths.source_dir` | dir path |
| `MEDIA_CRON_STAGING_DIR` | `paths.staging_dir` | dir path |
| `MEDIA_CRON_DESTINATION_DIR` | `paths.destination_dir` | dir path |
| `MEDIA_CRON_SEED_DIR` | `paths.seed_dir` | dir path |
| `MEDIA_CRON_PATHS_REVIEW_DIR` | `paths.review_dir` | dir path |
| `MEDIA_CRON_REVIEW_DIR` | `paths.review_dir` (fallback alias) | dir path |
| `MEDIA_CRON_CACHE_DIR` | `paths.cache_dir` | dir path |
| `MEDIA_CRON_MODE` | `general.mode` | `hardlink` \| `copy` \| `move` |
| `MEDIA_CRON_DRY_RUN` | `general.dry_run` | bool |
| `MEDIA_CRON_REVIEW_ENABLED` | `review.enabled` | bool |
| `MEDIA_CRON_REVIEW_MAX_AGE_DAYS` | `review.max_age_days` | int |
| `MEDIA_CRON_TRANSFER_STRATEGY` | `transfer.strategy` | `native` \| `custom` \| `builtin` |
| `MEDIA_CRON_TRANSFER_COPY_COMMAND` | `transfer.copy_command` | command template |
| `MEDIA_CRON_TRANSFER_MOVE_COMMAND` | `transfer.move_command` | command template |
| `MEDIA_CRON_TRANSFER_FALLBACK_ENABLED` | `transfer.fallback_enabled` | bool |
| `MEDIA_CRON_TRANSFER_TIMEOUT_SECONDS` | `transfer.timeout_seconds` | float |

### Logging

| Environment Variable | Maps To | Type / Values |
|---|---|---|
| `MEDIA_CRON_LOG_LEVEL` | `logging.level` | `debug` \| `info` \| `warning` \| `error` |
| `MEDIA_CRON_LOG_DESTINATION` | `logging.destination` | `console` \| `file` \| `both` |
| `MEDIA_CRON_LOG_FILE` | `logging.file_path` | file path |
| `MEDIA_CRON_LOG_FORMAT` | `logging.format` | `text` \| `json` |
| `MEDIA_CRON_LOG_MAX_SIZE_MB` | `logging.max_size_mb` | int |
| `MEDIA_CRON_LOG_BACKUP_COUNT` | `logging.backup_count` | int |

### Torrent Client

| Environment Variable | Maps To | Type / Values |
|---|---|---|
| `MEDIA_CRON_ACTIVE_TORRENT_CLIENT` | `active_torrent_client` | profile name (e.g. `qbittorrent`) |
| `MEDIA_CRON_HYBRID_INGEST` | `hybrid_ingest` | bool |
| `MEDIA_CRON_QBITTORRENT_HOST` | `torrent_clients.qbittorrent.host` | hostname/IP |
| `MEDIA_CRON_QBITTORRENT_PORT` | `torrent_clients.qbittorrent.port` | int |
| `MEDIA_CRON_QBITTORRENT_USERNAME` | `torrent_clients.qbittorrent.username` | string |
| `MEDIA_CRON_QBITTORRENT_PASSWORD` | `torrent_clients.qbittorrent.password` | secret string |
| `MEDIA_CRON_SEEDING_MODE` | `torrent_clients.qbittorrent.seeding.mode` | `client_relocate` \| `direct_filesystem` \| `none` |
| `MEDIA_CRON_COMPLETION_TAG` | `torrent_clients.qbittorrent.seeding.completion_tag` | string |
| `MEDIA_CRON_COMPLETION_CATEGORY` | `torrent_clients.qbittorrent.seeding.completion_category` | string |

### Per-Media Routing (Replace `<DOMAIN>` with `MUSIC`, `BOOKS`, `AUDIOBOOK`, `MOVIES`, or `TV`)

| Environment Variable | Maps To | Type / Values |
|---|---|---|
| `MEDIA_CRON_<DOMAIN>_TRANSFER_MODE` | `<route>.transfer_mode` | `hardlink` \| `copy` \| `move` |
| `MEDIA_CRON_<DOMAIN>_SOURCE_DIRS` | `<route>.sources` (appends directory sources) | comma-separated paths |
| `MEDIA_CRON_<DOMAIN>_TORRENT_CATEGORY` | `<route>.sources` (appends torrent source) | category name |
| `MEDIA_CRON_<DOMAIN>_DESTINATION_PATH` | `<route>.destination.path` | dir path |
| `MEDIA_CRON_<DOMAIN>_DESTINATION_TYPE` | `<route>.destination.type` | `library` \| `spool` |

### Media Domain Subsystems & Providers

| Environment Variable | Maps To | Type / Values |
|---|---|---|
| `MEDIA_CRON_MUSIC_ENABLED` | `music.enabled` | bool |
| `MEDIA_CRON_MUSIC_MODE` | `music.workflow_mode` | `direct` \| `spool` \| `hybrid` |
| `MEDIA_CRON_MUSIC_SPOOL_DIR` | `music.spool_dir` | dir path |
| `MEDIA_CRON_MUSIC_POST_COMMAND` | `music.post_ingest_command` | command template |
| `MEDIA_CRON_MUSIC_LOOKUP` | `music.enable_external_lookup` | bool |
| `MEDIA_CRON_MUSIC_PROVIDER` | `music.provider` | `musicbrainz` \| `discogs` |
| `MEDIA_CRON_DISCOGS_TOKEN` | `music.discogs_token` | secret string |
| `MEDIA_CRON_MUSIC_CONFIDENCE_THRESHOLD` | `music.confidence_threshold` | float |
| `MEDIA_CRON_MUSIC_PRESERVE_COMPANIONS` | `music.preserve_companions` | bool |
| `MEDIA_CRON_VIDEO_ENABLED` | `video.enabled` | bool |
| `MEDIA_CRON_VIDEO_MODE` | `video.workflow_mode` | `direct` \| `spool` \| `hybrid` |
| `MEDIA_CRON_VIDEO_SPOOL_DIR` | `video.spool_dir` | dir path |
| `MEDIA_CRON_VIDEO_POST_COMMAND` | `video.post_ingest_command` | command template |
| `MEDIA_CRON_VIDEO_PRESERVE_COMPANIONS` | `video.preserve_companions` | bool |
| `MEDIA_CRON_MEDIA_SERVER_ENABLED` | `video.media_server.enabled` | bool |
| `MEDIA_CRON_MEDIA_SERVER_PROVIDER` | `video.media_server.provider` | `jellyfin` \| `emby` \| `plex` |
| `MEDIA_CRON_MEDIA_SERVER_URL` | `video.media_server.url` | URL |
| `MEDIA_CRON_MEDIA_SERVER_TOKEN` | `video.media_server.token` | secret string |
| `MEDIA_CRON_MEDIA_SERVER_LIBRARY_ID` | `video.media_server.library_id` | string |
| `MEDIA_CRON_MEDIA_SERVER_MAX_RETRIES` | `video.media_server.max_retries` | int |
| `MEDIA_CRON_BOOKS_ENABLED` | `books.enabled` | bool |
| `MEDIA_CRON_BOOKS_EXTERNAL_LOOKUP` | `books.enable_external_lookup` | bool |
| `MEDIA_CRON_BOOKS_CONFIDENCE_THRESHOLD` | `books.confidence_threshold` | float |
| `MEDIA_CRON_BOOKS_UDC_ENABLED` | `books.udc_lookup.enabled` | bool |
| `MEDIA_CRON_BOOKS_CONVERT_EPUB` | `books.conversion.enabled` | bool |
| `MEDIA_CRON_BOOKS_CONVERSION_ENGINE` | `books.conversion.preferred_engine` | `calibre` \| `python_fallback` |
| `MEDIA_CRON_BOOKS_RETENTION_POLICY` | `books.conversion.retention_policy` | `preserve` \| `archive` \| `replace` |
| `MEDIA_CRON_BOOKS_ARCHIVE_DIR` | `books.conversion.archive_dir` | dir path |
| `MEDIA_CRON_BOOKS_CACHE_FILE` | `books.cache.cache_file` | file path |
| `MEDIA_CRON_BOOKS_CACHE_TTL` | `books.cache.ttl_seconds` | int |
| `MEDIA_CRON_AUDIOBOOK_ENABLE_LOOKUP` | `audiobook.enable_external_lookup` | bool |
| `MEDIA_CRON_AUDIOBOOK_CONFIDENCE_THRESHOLD` | `audiobook.confidence_threshold` | float |
| `MEDIA_CRON_AUDIOBOOK_CACHE_ENABLED` | `audiobook.cache.enabled` | bool |
| `MEDIA_CRON_AUDIOBOOK_CACHE_TTL` | `audiobook.cache.ttl_seconds` | int |
| `MEDIA_CRON_AUDIOBOOK_CACHE_FILE` | `audiobook.cache.cache_file` | file path |
| `MEDIA_CRON_OPENLIBRARY_ENABLED` | `audiobook.providers.openlibrary.enabled` | bool |
| `MEDIA_CRON_OPENLIBRARY_TIMEOUT` | `audiobook.providers.openlibrary.timeout_seconds` | float |
| `MEDIA_CRON_AUDNEXUS_ENABLED` | `audiobook.providers.audnexus.enabled` | bool |
| `MEDIA_CRON_AUDNEXUS_TIMEOUT` | `audiobook.providers.audnexus.timeout_seconds` | float |

### Media-Harvester Integration

| Environment Variable | Maps To | Type / Values |
|---|---|---|
| `MEDIA_CRON_HARVESTER_ENABLED` | `harvester.enabled` | bool |
| `MEDIA_CRON_HARVESTER_URL` | `harvester.url` | URL |
| `MEDIA_CRON_HARVESTER_API_KEY` | `harvester.api_key` | secret string |
| `MEDIA_CRON_HARVESTER_WORKER_ID` | `harvester.worker_id` | string |
| `MEDIA_CRON_HARVESTER_TIMEOUT_SECONDS` | `harvester.timeout_seconds` | float |
| `MEDIA_CRON_HARVESTER_MAX_JOBS` | `harvester.max_jobs_per_run` | int |
| `MEDIA_CRON_HARVESTER_ADHOC_MODE` | `harvester.adhoc_handoff.mode` | `disabled` \| `staged_for_import` \| `already_organized` |
| `MEDIA_CRON_HARVESTER_HANDOFF_DIR` | `harvester.adhoc_handoff.handoff_dir` | dir path |
| `MEDIA_CRON_HARVESTER_FAIL_CLOSED` | `harvester.deconfliction.fail_closed` | bool |
| `MEDIA_CRON_HARVESTER_LISTEN_HOST` | `harvester.listener.host` | host/IP |
| `MEDIA_CRON_HARVESTER_LISTEN_PORT` | `harvester.listener.port` | int |
| `MEDIA_CRON_HARVESTER_WEBHOOK_SECRET` | `harvester.listener.webhook_secret` | secret string |
| `MEDIA_CRON_HARVESTER_POLL_INTERVAL` | `harvester.listener.poll_interval_seconds` | int |

---

## Complete Annotated `config.yaml`

```yaml
# ==============================================================================
# Media-Cron Complete Configuration Reference
# Default path: ~/.config/media-cron/config.yaml (Container: /config/config.yaml)
# ==============================================================================

paths:
  source_dir: "/data/downloads/completed"     # Global fallback source directory
  staging_dir: "/data/staging"                # Processing isolation + .media-cron.lock
  destination_dir: "/data/media"              # Global fallback library root
  seed_dir: "/data/downloads/seeding"         # Optional seeding relocation target
  review_dir: "/data/review"                  # Quarantine dir for unrecognized media
  cache_dir: "/cache"                         # Persistent state root (<cache_dir>/harvester/)

general:
  mode: "hardlink"                            # hardlink | copy | move
  dry_run: false
  lockfile_timeout_seconds: 0                 # 0 = non-blocking immediate exit on contention
  sample_size_threshold_mb: 50                # Purge *sample* videos smaller than 50 MB
  junk_extensions:
    - ".nfo"
    - ".txt"
    - ".url"
    - ".sfv"
    - ".exe"
    - ".m3u"
    - ".website"

logging:
  level: "info"                               # debug | info | warning | error
  destination: "console"                      # console (stderr) | file | both
  file_path: null                             # e.g. "/var/log/media-cron/media-cron.log"
  format: "text"                              # text | json
  max_size_mb: 10
  backup_count: 5

transfer:
  strategy: "native"                          # native | custom | builtin
  copy_command: null                          # e.g. "rsync -a --info=progress2 {src} {dst}"
  move_command: null                          # e.g. "rsync -a {src} {dst}"
  fallback_enabled: true                      # Fallback to builtin on non-ENOSPC errors
  timeout_seconds: 3600.0

active_torrent_client: "qbittorrent"          # Profile name from torrent_clients (or null)
hybrid_ingest: false                          # true = scan both paths.source_dir & torrent client

torrent_clients:
  qbittorrent:
    client_type: "qbittorrent"
    host: "qbittorrent.local"
    port: 8080
    username: "admin"
    password: ""                              # Prefer MEDIA_CRON_QBITTORRENT_PASSWORD env var
    use_ssl: false
    timeout: 10.0
    path_mappings:
      - remote_prefix: "/downloads/completed"
        local_prefix: "/data/downloads/completed"
    filters:
      categories: []                          # Empty = all (minus exclude_categories)
      tags: []                                # Empty = any
      exclude_tags:
        - "media-cron-processed"
      exclude_categories:
        - "media-cron-done"
      min_progress: 1.0
    seeding:
      mode: "client_relocate"                 # client_relocate | direct_filesystem | none
      target_location: "seed_dir"             # seed_dir | destination_dir
      completion_tag: "media-cron-processed"
      completion_category: "media-cron-done"
      pause_after_process: false

review:
  enabled: true
  max_age_days: 30                            # 0 = retain indefinitely

music:
  enabled: true
  workflow_mode: "direct"                     # direct | spool | hybrid
  spool_dir: null                             # e.g. "/data/spool/beets"
  post_ingest_command: null                   # e.g. 'beet import -q "{release_path}"'
  post_command_timeout_seconds: 120
  library_dir: "Music"
  path_template: "{artist}/{album} ({year})/{track:02d} - {title}.{ext}"
  compilation_artist: "Various Artists"
  enable_external_lookup: false
  provider: "musicbrainz"                     # musicbrainz | discogs
  discogs_token: null                         # Prefer MEDIA_CRON_DISCOGS_TOKEN env var
  confidence_threshold: 0.85
  hardlink_with_copy_fallback: true
  preserve_companions: true
  cache:
    enabled: true
    ttl_seconds: 2592000
    cache_file: "/cache/music_cache.json"
  providers:
    musicbrainz:
      enabled: true
      priority: 10
      base_url: "https://musicbrainz.org/ws/2"
      timeout_seconds: 10.0
      rate_limit_delay: 1.0
    discogs:
      enabled: false
      priority: 20
      base_url: "https://api.discogs.com"
      timeout_seconds: 10.0
      rate_limit_delay: 1.0
  transfer_mode: "hardlink"
  sources:
    - type: "directory"
      path: "/data/downloads/music"
    - type: "torrent"
      client_profile: "qbittorrent"
      category: "music"
  destination:
    type: "library"                           # library | spool
    path: "/data/media/Music"

video:
  enabled: true
  workflow_mode: "direct"                     # direct | spool | hybrid
  spool_dir: null                             # Legacy fallback if per-media spool routes not set
  post_ingest_command: null
  post_command_timeout_seconds: 120
  preserve_companions: true
  library_movies_dir: "Movies"
  library_tv_dir: "TV"
  movie_path_template: "{library_movies_dir}/{title} ({year})/{title} ({year}) [{resolution}].{ext}"
  tv_path_template: "{library_tv_dir}/{show}/Season {season:02d}/{show} - S{season:02d}E{episode:02d} - {title} [{resolution}].{ext}"
  media_server:
    enabled: false
    provider: "jellyfin"                      # jellyfin | emby | plex
    url: "http://jellyfin.local:8096"
    token: ""                                 # Prefer MEDIA_CRON_MEDIA_SERVER_TOKEN env var
    library_id: null
    timeout_seconds: 5.0
    max_retries: 2
  movies:
    transfer_mode: "hardlink"
    sources:
      - type: "directory"
        path: "/data/downloads/movies"
      - type: "torrent"
        category: "movies"
    destination:
      type: "library"
      path: "/data/media/Movies"
  tv:
    transfer_mode: "hardlink"
    sources:
      - type: "torrent"
        category: "tv"
    destination:
      type: "library"
      path: "/data/media/TV"
      # Optional per-destination transfer engine override (e.g. remote NAS)
      # transfer:
      #   strategy: "custom"
      #   copy_command: "rsync -a {src} {dst}"

books:
  enabled: true
  enable_external_lookup: true
  confidence_threshold: 0.85
  udc_lookup:
    enabled: true
    min_confidence: 0.70
    summary_table_path: null
  conversion:
    enabled: false
    preferred_engine: "calibre"               # calibre | python_fallback
    timeout_seconds: 120
    retention_policy: "preserve"              # preserve | archive | replace
    archive_dir: null
    inject_metadata: true
  cache:
    enabled: true
    ttl_seconds: 2592000
    cache_file: "/cache/book_cache.json"
  providers:
    openlibrary:
      enabled: true
      priority: 10
      base_url: "https://openlibrary.org"
      timeout_seconds: 5.0
      rate_limit_delay: 0.5
  sources:
    - type: "directory"
      path: "/data/downloads/ebooks"
  destination:
    type: "library"
    path: "/data/media/Books"

audiobook:
  enable_external_lookup: true
  confidence_threshold: 0.85
  cache:
    enabled: true
    ttl_seconds: 2592000
    cache_file: "/cache/audiobook_cache.json"
  providers:
    openlibrary:
      enabled: true
      priority: 10
      base_url: "https://openlibrary.org"
      timeout_seconds: 5.0
      rate_limit_delay: 1.0
    audnexus:
      enabled: false
      priority: 20
      base_url: "https://api.audnexus.com"
      timeout_seconds: 5.0
      rate_limit_delay: 0.5
  sources:
    - type: "directory"
      path: "/data/downloads/audiobooks"
  destination:
    type: "library"
    path: "/data/media/Audiobooks"

templates:
  movie: "Movies/{title} ({year})/{title} ({year}).{ext}"
  series: "TV Shows/{show}/Season {season:02d}/{show} - S{season:02d}E{episode:02d}.{ext}"
  music: "Music/{artist}/{album}/{track:02d} - {title}.{ext}"
  audiobook: "Audiobooks/{author}/{title}/{track:02d} - {title}.{ext}"
  book: "Books/{author}/{title}.{ext}"

plugins:
  input: "directory_scanner"
  lookups:
    - "scene_video"
    - "music"
    - "audio_tag"
    - "book_meta"
  outputs:
    - "library_organizer"
    - "seed_relocator"
    - "junk_cleaner"

# Optional Media-Harvester integration (disabled by default for 100% standalone operation)
harvester:
  enabled: false
  worker_id: "media-cron-nas-01"
  url: "http://media-harvester:8989"
  api_key: ""                                 # Prefer MEDIA_CRON_HARVESTER_API_KEY env var
  timeout_seconds: 30.0
  max_jobs_per_run: 10
  lease_seconds: 900
  verify_tls: true
  path_mappings:
    - harvester_prefix: "/downloads"
      local_prefix: "/data/downloads"
    - harvester_prefix: "/media"
      local_prefix: "/data/media"
  deconfliction:
    enabled: true
    cache_ttl_seconds: 3600
    fail_closed: true
  adhoc_handoff:
    mode: "disabled"                          # disabled | staged_for_import | already_organized
    handoff_dir: null                         # Default: <staging_dir>/.harvester-handoff
    per_media_mode: {}
    escalate_review_items: true
  outbox:
    max_age_hours: 168
  listener:
    host: "127.0.0.1"
    port: 8990
    webhook_secret: ""                        # Prefer MEDIA_CRON_HARVESTER_WEBHOOK_SECRET
    replay_window_seconds: 300
    poll_interval_seconds: 300
```
