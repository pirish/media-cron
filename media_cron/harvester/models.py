"""Domain, configuration, protocol, persistence, and telemetry models for Media-Harvester integration."""

from __future__ import annotations

import os
import re
import socket
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from media_cron.models import TransferMode

PROTOCOL_VERSION = 1

_ENV_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class HarvesterError(RuntimeError):
    """Base exception for Media-Harvester integration errors."""


class HarvesterConfigError(ValueError):
    """Raised on invalid Media-Harvester integration configuration."""


class HarvesterProtocolMismatchError(HarvesterError):
    """Raised when Media-Harvester responds with an incompatible protocol version (HTTP 426)."""


class HarvesterConnectionError(HarvesterError):
    """Raised when Media-Harvester is unreachable or times out."""


class HarvesterHttpError(HarvesterError):
    """Raised on non-2xx HTTP responses from Media-Harvester."""

    def __init__(
        self,
        status_code: int,
        message: str,
        endpoint: str = "",
        body: str | None = None,
    ) -> None:
        self.status_code = status_code
        self.endpoint = endpoint
        self.body = body
        super().__init__(f"HTTP {status_code} from {endpoint}: {message}")


class HarvesterLeaseLostError(HarvesterError):
    """Raised when Media-Harvester responds with 409 Conflict indicating stale/superseded lease."""


class PathTraversalError(ValueError):
    """Raised when an incoming path contains '..' traversal or escapes its allowed root."""


class AdhocHandoffMode(StrEnum):
    DISABLED = "disabled"
    STAGED_FOR_IMPORT = "staged_for_import"
    ALREADY_ORGANIZED = "already_organized"

    @classmethod
    def from_str(cls, val: str | AdhocHandoffMode) -> AdhocHandoffMode:
        if isinstance(val, AdhocHandoffMode):
            return val
        norm = str(val).strip().lower()
        for member in cls:
            if member.value == norm:
                return member
        raise HarvesterConfigError(
            f"Unsupported adhoc_handoff mode '{val}'. "
            "Expected one of: disabled, staged_for_import, already_organized."
        )


class DelegatedFailureCode(StrEnum):
    CORRUPT_CONTAINER = "corrupt_container"
    DISK_FULL = "disk_full"
    PERMISSION_DENIED = "permission_denied"
    TRANSFER_FAILED = "transfer_failed"
    CONVERSION_FAILED = "conversion_failed"
    SOURCE_MISSING = "source_missing"
    TIMEOUT = "timeout"
    UNRECOGNIZED = "unrecognized"


def expand_env_placeholders(
    value: str | None,
    field_name: str,
    *,
    strict: bool = True,
) -> str:
    """Expands ${ENV_VAR} placeholders from os.environ; raises HarvesterConfigError if unset when strict."""
    if not value:
        return ""

    def _replace(match: re.Match[str]) -> str:
        var_name = match.group(1)
        resolved = os.getenv(var_name)
        if resolved is None or resolved == "":
            if strict:
                raise HarvesterConfigError(
                    f"Environment variable '{var_name}' referenced by '{field_name}' is not set."
                )
            return ""
        return resolved

    return _ENV_VAR_PATTERN.sub(_replace, value)


@dataclass
class PathPrefixMapping:
    harvester_prefix: str
    local_prefix: str

    def __post_init__(self) -> None:
        self.harvester_prefix = str(self.harvester_prefix).strip()
        self.local_prefix = str(self.local_prefix).strip()
        if not self.harvester_prefix or not self.local_prefix:
            raise HarvesterConfigError(
                "PathPrefixMapping requires non-empty harvester_prefix and local_prefix."
            )
        if self.harvester_prefix != "/":
            self.harvester_prefix = self.harvester_prefix.rstrip("/")
        if self.local_prefix != "/":
            self.local_prefix = self.local_prefix.rstrip("/")


@dataclass
class HarvesterInstanceConfig:
    id: str = "default"
    url: str = ""
    api_key: str = ""
    media_types: list[str] = field(default_factory=list)
    timeout_seconds: float = 30.0
    max_retries: int = 3
    verify_tls: bool = True
    path_mappings: list[PathPrefixMapping] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.id = str(self.id).strip()
        if not self.id:
            raise HarvesterConfigError("Harvester instance 'id' must be non-empty.")
        self.url = str(self.url).strip().rstrip("/")
        if self.url and not (self.url.startswith("http://") or self.url.startswith("https://")):
            raise HarvesterConfigError(
                f"Harvester instance '{self.id}' url must start with http:// or https://: {self.url}"
            )
        self.timeout_seconds = float(self.timeout_seconds)
        if self.timeout_seconds <= 0:
            raise HarvesterConfigError("Harvester timeout_seconds must be greater than 0.")
        self.max_retries = int(self.max_retries)
        if self.max_retries < 0:
            raise HarvesterConfigError("Harvester max_retries cannot be negative.")
        self.verify_tls = bool(self.verify_tls)
        self.media_types = [str(m).strip().lower() for m in self.media_types if str(m).strip()]

    def __repr__(self) -> str:
        key_repr = "***REDACTED***" if self.api_key else "''"
        return (
            f"HarvesterInstanceConfig(id={self.id!r}, url={self.url!r}, "
            f"api_key={key_repr}, media_types={self.media_types!r}, "
            f"timeout_seconds={self.timeout_seconds}, max_retries={self.max_retries}, "
            f"verify_tls={self.verify_tls})"
        )


@dataclass
class HarvesterDeconflictionConfig:
    enabled: bool = True
    cache_ttl_seconds: int = 3600
    fail_closed: bool = True

    def __post_init__(self) -> None:
        self.enabled = bool(self.enabled)
        self.cache_ttl_seconds = int(self.cache_ttl_seconds)
        if self.cache_ttl_seconds <= 0:
            raise HarvesterConfigError("deconfliction.cache_ttl_seconds must be greater than 0.")
        self.fail_closed = bool(self.fail_closed)


@dataclass
class HarvesterAdhocConfig:
    mode: AdhocHandoffMode = AdhocHandoffMode.DISABLED
    per_media_mode: dict[str, AdhocHandoffMode] = field(default_factory=dict)
    handoff_dir: Path | None = None
    escalate_review_items: bool = True

    def __post_init__(self) -> None:
        self.mode = AdhocHandoffMode.from_str(self.mode)
        normalized: dict[str, AdhocHandoffMode] = {}
        for k, v in self.per_media_mode.items():
            normalized[str(k).strip().lower()] = AdhocHandoffMode.from_str(v)
        self.per_media_mode = normalized
        if self.handoff_dir is not None and not isinstance(self.handoff_dir, Path):
            self.handoff_dir = Path(self.handoff_dir)
        self.escalate_review_items = bool(self.escalate_review_items)

    def effective_mode_for(self, media_type: str) -> AdhocHandoffMode:
        return self.per_media_mode.get(media_type.lower(), self.mode)

    def resolve_handoff_dir(self, staging_dir: Path) -> Path:
        if self.handoff_dir is not None:
            return self.handoff_dir
        return Path(staging_dir) / ".harvester-handoff"


@dataclass
class HarvesterOutboxConfig:
    max_age_hours: int = 168

    def __post_init__(self) -> None:
        self.max_age_hours = int(self.max_age_hours)
        if self.max_age_hours <= 0:
            raise HarvesterConfigError("outbox.max_age_hours must be greater than 0.")


@dataclass
class HarvesterListenerConfig:
    host: str = "127.0.0.1"
    port: int = 8990
    webhook_secret: str = ""
    replay_window_seconds: int = 300
    poll_interval_seconds: int = 300

    def __post_init__(self) -> None:
        self.host = str(self.host).strip() or "127.0.0.1"
        self.port = int(self.port)
        if not (0 <= self.port <= 65535):
            raise HarvesterConfigError(f"listener.port must be in 0..65535, got {self.port}.")
        self.replay_window_seconds = int(self.replay_window_seconds)
        if self.replay_window_seconds <= 0:
            raise HarvesterConfigError("listener.replay_window_seconds must be greater than 0.")
        self.poll_interval_seconds = int(self.poll_interval_seconds)
        if self.poll_interval_seconds < 1:
            raise HarvesterConfigError("listener.poll_interval_seconds must be >= 1.")

    def __repr__(self) -> str:
        secret_repr = "***REDACTED***" if self.webhook_secret else "''"
        return (
            f"HarvesterListenerConfig(host={self.host!r}, port={self.port}, "
            f"webhook_secret={secret_repr}, replay_window_seconds={self.replay_window_seconds}, "
            f"poll_interval_seconds={self.poll_interval_seconds})"
        )


def _default_worker_id() -> str:
    return f"media-cron-{socket.gethostname()}"


@dataclass
class HarvesterIntegrationConfig:
    enabled: bool = False
    worker_id: str = field(default_factory=_default_worker_id)
    max_jobs_per_run: int = 10
    lease_seconds: int = 900
    instances: list[HarvesterInstanceConfig] = field(default_factory=list)
    deconfliction: HarvesterDeconflictionConfig = field(
        default_factory=HarvesterDeconflictionConfig
    )
    adhoc_handoff: HarvesterAdhocConfig = field(default_factory=HarvesterAdhocConfig)
    outbox: HarvesterOutboxConfig = field(default_factory=HarvesterOutboxConfig)
    listener: HarvesterListenerConfig = field(default_factory=HarvesterListenerConfig)

    def __post_init__(self) -> None:
        self.enabled = bool(self.enabled)
        self.worker_id = str(self.worker_id).strip() or _default_worker_id()
        self.max_jobs_per_run = int(self.max_jobs_per_run)
        if self.max_jobs_per_run < 1:
            raise HarvesterConfigError("harvester.max_jobs_per_run must be >= 1.")
        self.lease_seconds = int(self.lease_seconds)
        if self.lease_seconds < 10:
            raise HarvesterConfigError("harvester.lease_seconds must be >= 10.")
        if self.enabled:
            self.validate_enabled()

    def validate_enabled(self) -> None:
        if not self.instances:
            raise HarvesterConfigError(
                "harvester.enabled is true but no Media-Harvester instances are configured."
            )
        seen_ids: set[str] = set()
        for inst in self.instances:
            if not inst.url:
                raise HarvesterConfigError(
                    f"Harvester instance '{inst.id}' is missing required 'url'."
                )
            if not inst.api_key:
                raise HarvesterConfigError(
                    f"Harvester instance '{inst.id}' is missing required 'api_key'."
                )
            if inst.id in seen_ids:
                raise HarvesterConfigError(f"Duplicate Harvester instance id: '{inst.id}'.")
            seen_ids.add(inst.id)

    def get_instance(self, instance_id: str) -> HarvesterInstanceConfig | None:
        for inst in self.instances:
            if inst.id == instance_id:
                return inst
        return None


@dataclass
class HandshakeResult:
    instance_id: str
    protocol_version: int
    harvester_version: str = ""
    enabled_media_types: list[str] = field(default_factory=list)
    delegated_media_types: list[str] = field(default_factory=list)
    default_lease_seconds: int = 900

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HandshakeResult:
        return cls(
            instance_id=str(data.get("instance_id", "default")),
            protocol_version=int(data.get("protocol_version", 0)),
            harvester_version=str(data.get("harvester_version", "")),
            enabled_media_types=[str(x).lower() for x in data.get("enabled_media_types", [])],
            delegated_media_types=[str(x).lower() for x in data.get("delegated_media_types", [])],
            default_lease_seconds=int(data.get("default_lease_seconds", 900)),
        )


@dataclass
class DelegatedFileMapping:
    source_relative_path: str
    destination_relative_path: str
    media_role: str = "primary"


@dataclass
class UpgradeExistingFile:
    existing_path: Path
    harvester_existing_path: str


@dataclass
class DelegatedJobDirectives:
    verify_integrity: bool = True
    clean_junk_and_samples: bool = True
    transfer_mode: TransferMode = TransferMode.HARDLINK
    preserve_seeding: bool = True
    suppress_media_server_notify: bool = True
    ebook_convert_epub: bool = False
    ebook_inject_opf_udc: bool = False
    seeding_relocate: bool = False
    torrent_client_profile: str | None = None
    torrent_info_hash: str | None = None
    seeding_target_location: Path | None = None
    completion_tag: str | None = None
    completion_category: str | None = None
    pause_after_process: bool = False


@dataclass
class DelegatedJobContext:
    job_id: str
    instance_id: str
    attempt: int
    lease_token: str
    lease_expires_at: datetime
    media_type: str
    local_source_path: Path
    local_root_folder: Path
    file_mappings: list[DelegatedFileMapping] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    upgrade_existing_files: list[UpgradeExistingFile] = field(default_factory=list)
    local_recycle_bin_path: Path | None = None
    directives: DelegatedJobDirectives = field(default_factory=DelegatedJobDirectives)


@dataclass
class DeconflictionSnapshot:
    instance_id: str
    fetched_at: datetime
    ttl_seconds: int
    managed_categories: list[str] = field(default_factory=list)
    active_hashes: list[str] = field(default_factory=list)
    managed_source_paths: list[str] = field(default_factory=list)

    def is_valid(self, now: datetime | None = None) -> bool:
        ref = now or datetime.now(UTC)
        return (ref - self.fetched_at).total_seconds() <= self.ttl_seconds

    def to_dict(self) -> dict[str, Any]:
        return {
            "instance_id": self.instance_id,
            "fetched_at": self.fetched_at.isoformat(),
            "ttl_seconds": self.ttl_seconds,
            "managed_categories": list(self.managed_categories),
            "active_hashes": list(self.active_hashes),
            "managed_source_paths": list(self.managed_source_paths),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DeconflictionSnapshot:
        fetched = datetime.fromisoformat(str(data["fetched_at"]))
        if fetched.tzinfo is None:
            fetched = fetched.replace(tzinfo=UTC)
        return cls(
            instance_id=str(data.get("instance_id", "default")),
            fetched_at=fetched,
            ttl_seconds=int(data.get("ttl_seconds", 3600)),
            managed_categories=[
                str(c).strip().lower() for c in data.get("managed_categories", []) if str(c).strip()
            ],
            active_hashes=[
                str(h).strip().lower() for h in data.get("active_hashes", []) if str(h).strip()
            ],
            managed_source_paths=[str(p) for p in data.get("managed_source_paths", []) if str(p)],
        )


@dataclass
class CallbackOutboxEntry:
    entry_id: str
    instance_id: str
    method: str
    endpoint: str
    idempotency_key: str
    payload: dict[str, Any]
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    attempts: int = 1
    last_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "instance_id": self.instance_id,
            "method": self.method,
            "endpoint": self.endpoint,
            "idempotency_key": self.idempotency_key,
            "payload": self.payload,
            "created_at": self.created_at.isoformat(),
            "attempts": self.attempts,
            "last_error": self.last_error,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CallbackOutboxEntry:
        created = datetime.fromisoformat(str(data["created_at"]))
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        return cls(
            entry_id=str(data["entry_id"]),
            instance_id=str(data["instance_id"]),
            method=str(data.get("method", "POST")),
            endpoint=str(data["endpoint"]),
            idempotency_key=str(data.get("idempotency_key", "")),
            payload=dict(data.get("payload", {})),
            created_at=created,
            attempts=int(data.get("attempts", 1)),
            last_error=data.get("last_error"),
        )


@dataclass
class HarvesterBatchSummary:
    enabled: bool = True
    instances_contacted: int = 0
    instances_unreachable: int = 0
    jobs_claimed: int = 0
    jobs_completed: int = 0
    jobs_failed: int = 0
    leases_lost: int = 0
    torrents_skipped_deconfliction: int = 0
    adhoc_items_submitted: int = 0
    review_events_escalated: int = 0
    outbox_replayed: int = 0
    outbox_pending: int = 0
    outbox_expired: int = 0
    media_server_rescans_suppressed: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "instances_contacted": self.instances_contacted,
            "instances_unreachable": self.instances_unreachable,
            "jobs_claimed": self.jobs_claimed,
            "jobs_completed": self.jobs_completed,
            "jobs_failed": self.jobs_failed,
            "leases_lost": self.leases_lost,
            "torrents_skipped_deconfliction": self.torrents_skipped_deconfliction,
            "adhoc_items_submitted": self.adhoc_items_submitted,
            "review_events_escalated": self.review_events_escalated,
            "outbox_replayed": self.outbox_replayed,
            "outbox_pending": self.outbox_pending,
            "outbox_expired": self.outbox_expired,
            "media_server_rescans_suppressed": self.media_server_rescans_suppressed,
        }
