# Media-Cron Documentation

Welcome to the comprehensive documentation for **Media-Cron** — a modular, library-first Python CLI tool for automated post-download cleanup, container integrity verification, metadata enrichment, per-media routing, and library organization across video, music, e-books, and audiobooks.

---

## Documentation Map

| Guide | Audience | What It Covers |
|---|---|---|
| **[Configuration Reference](configuration.md)** | All users & administrators | Every YAML configuration option, defaults, types, precedence rules, dynamic defaults, template placeholders, every `MEDIA_CRON_*` environment variable, and a complete annotated `config.yaml`. |
| **[Workflows & Architecture Patterns](workflows.md)** | Architects & power users | End-to-end pipeline lifecycle, standalone direct organization, qBittorrent zero-duplication seeding, hybrid ingestion, per-media multi-domain routing, Sonarr/Radarr/Beets spooling, e-book/audiobook curation, manual review triage, and high-speed file transfer patterns. |
| **[Operations, Deployment & Runbooks](operations.md)** | SREs & homelab operators | Complete CLI and exit-code reference, Cron/systemd/Docker/Kubernetes Helm deployments, hardlink & CoW storage topology, fast failure recovery & resumption, logging & secret redaction, troubleshooting runbooks, and plugin extensibility. |

### Subsystem Deep Dives

The repository also includes focused technical notes alongside individual packages:

- [Digital Book & Audiobook Metadata Subsystem](../media_cron/metadata/README.md)
- [Music Organization & Drop-Folder Subsystem](../media_cron/metadata/MUSIC.md)
- [Video Organization, Spooling & Media Server Rescan](../media_cron/metadata/VIDEO.md)
- [Unrecognized Media Staging & Review Guide](../media_cron/review/REVIEW.md)
- [Pluggable Torrent Client Architecture](../media_cron/torrent/README.md)

---

## High-Level System Architecture

Media-Cron executes a deterministic, lock-protected, plugin-driven pipeline with strict separation between ingestion, staging isolation, verification, routing, and final placement.

```mermaid
flowchart TD
    subgraph Sources["1. Ingestion Sources"]
        D["Directory Scanner<br/>(paths.source_dir / route sources)"]
        T["Torrent Client<br/>(qBittorrent Web API v2)"]
    end

    subgraph Staging["2. Isolation & Fast Recovery"]
        L["Staging Lock (.media-cron.lock)"]
        R["TransferVerifier<br/>(inode / size-first / SHA-256)"]
        S["Staging Directory<br/>(paths.staging_dir)"]
    end

    subgraph Sanitize["3. Filtering & Identification"]
        J["Clutter & Sample Filter<br/>(junk_extensions, <50 MB samples)"]
        I["Container Integrity Check<br/>(EBML, MP4 atoms, FLAC, ZIP, PDF)"]
        K["Lookup Plugins<br/>(scene_video, music, audio_tag, book_meta)"]
        V["Strict Source Type Check<br/>& Mount Safety Validation"]
    end

    subgraph Destinations["4. Placement & Post-Processing"]
        O["Library Organizer<br/>(hardlink / copy / move + quality upgrades)"]
        SP["Atomic Spoolers<br/>(.incoming_* -> os.replace + post hooks)"]
        RV["Review Quarantine<br/>(paths.review_dir + manifest.json)"]
        SD["Seeding Relocation & Tagging<br/>(seed_dir + client setLocation / tags)"]
        MS["Media Server Rescan<br/>(Jellyfin / Emby / Plex)"]
    end

    D --> L
    T --> L
    L --> R --> S
    S --> J
    J -->|Junk/Sample| X["Purge & Prune Empty Dirs"]
    J -->|Candidate| I
    I -->|Corrupt| Q["Quarantine / Report Failure"]
    I -->|Valid| K --> V
    V -->|Unrecognized / Mismatch| RV
    V -->|Library Route| O
    V -->|Spool Route| SP
    O --> SD
    O --> MS
    SP --> SD
```

---

## Quick Start Paths

Choose the guide section that matches what you are doing right now:

1. **Setting up your first `config.yaml`**: Start with the [Complete Annotated `config.yaml`](configuration.md#complete-annotated-configyaml) and [Precedence & Dynamic Defaults](configuration.md#configuration-loading--precedence).
2. **Connecting qBittorrent without breaking seeding**: Follow the [Torrent-Centric Zero-Duplication Seeding Workflow](workflows.md#pattern-2-torrent-centric-zero-duplication-seeding) and [Storage & Hardlink Topology](operations.md#storage--filesystem-layout-best-practices).
3. **Feeding Sonarr, Radarr, or Beets**: Follow the [Spool / Drop-Folder Handoff Workflows](workflows.md#pattern-5-spool--drop-folder-handoff-sonarr-radarr-beets).
4. **Deploying in Docker or Kubernetes**: Follow [Container & Kubernetes Deployment](operations.md#deployment-patterns).
5. **Diagnosing an issue or recovering from a crash**: Check [Fast Failure Recovery](operations.md#fast-failure-recovery--transfer-resumption) and [Troubleshooting Runbooks](operations.md#troubleshooting-runbooks).
