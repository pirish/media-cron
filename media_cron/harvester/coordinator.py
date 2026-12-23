"""Fleet coordinator orchestrating handshake, outbox drain, deconfliction, delegated jobs, and diagnostics."""

from __future__ import annotations

import logging
import socket
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from media_cron.config import MediaCronConfig
from media_cron.harvester.client import API_PREFIX, HarvesterHttpClient
from media_cron.harvester.deconfliction import DeconflictionManager
from media_cron.harvester.executor import DelegatedJobExecutor, DelegatedJobOutcome
from media_cron.harvester.models import (
    DelegatedFileMapping,
    DelegatedJobContext,
    DelegatedJobDirectives,
    HandshakeResult,
    HarvesterBatchSummary,
    HarvesterConnectionError,
    HarvesterHttpError,
    HarvesterInstanceConfig,
    HarvesterLeaseLostError,
    HarvesterProtocolMismatchError,
    UpgradeExistingFile,
)
from media_cron.harvester.outbox import DurableOutbox
from media_cron.harvester.paths import PathTranslator
from media_cron.metadata.converter import default_converter_registry
from media_cron.metadata.models import BookFormat
from media_cron.models import TransferMode
from media_cron.recovery.verifier import TransferVerifier
from media_cron.transfer.executor import FileTransferExecutor

logger = logging.getLogger(__name__)


class HarvesterCoordinator:
    """Coordinates Media-Cron <-> Media-Harvester integration across one or more instances."""

    def __init__(
        self,
        config: MediaCronConfig,
        *,
        verifier: TransferVerifier | None = None,
        transfer_executor: FileTransferExecutor | None = None,
        client_factory: Any | None = None,
        app_version: str = "0.4.0",
    ) -> None:
        self.config = config
        self.hcfg = config.harvester
        self.app_version = app_version
        self.verifier = verifier if verifier is not None else TransferVerifier()
        self.transfer_executor = (
            transfer_executor
            if transfer_executor is not None
            else FileTransferExecutor(getattr(config, "transfer", None))
        )
        self.deconfliction = DeconflictionManager(
            cache_dir=config.paths.cache_dir,
            config=self.hcfg.deconfliction,
        )
        self.outbox = DurableOutbox(
            cache_dir=config.paths.cache_dir,
            config=self.hcfg.outbox,
        )
        self.executor = DelegatedJobExecutor(
            config=config,
            verifier=self.verifier,
            transfer_executor=self.transfer_executor,
        )
        self._clients: dict[str, HarvesterHttpClient] = {}
        self._translators: dict[str, PathTranslator] = {}
        self._handshakes: dict[str, HandshakeResult] = {}

        for inst in self.hcfg.instances:
            client = (
                client_factory(inst)
                if client_factory is not None
                else HarvesterHttpClient(inst, app_version=app_version)
            )
            self._clients[inst.id] = client
            self._translators[inst.id] = PathTranslator(inst.path_mappings)

    @property
    def clients(self) -> dict[str, HarvesterHttpClient]:
        return self._clients

    @property
    def translators(self) -> dict[str, PathTranslator]:
        return self._translators

    @property
    def handshakes(self) -> dict[str, HandshakeResult]:
        return self._handshakes

    def _select_instances(self, instance_id: str | None = None) -> list[HarvesterInstanceConfig]:
        if instance_id is None:
            return list(self.hcfg.instances)
        inst = self.hcfg.get_instance(instance_id)
        return [inst] if inst is not None else []

    def _capabilities(self) -> dict[str, Any]:
        has_calibre = False
        try:
            conv = default_converter_registry.get_preferred_converter(
                BookFormat.MOBI, preferred_engine="calibre"
            )
            has_calibre = conv.engine_name == "calibre"
        except Exception:
            has_calibre = False
        return {
            "transfer_strategy": self.config.transfer.strategy.value,
            "sha256_resume": True,
            "container_integrity": True,
            "ebook_convert_calibre": has_calibre,
            "ebook_convert_python": True,
            "ebook_opf_udc": True,
            "torrent_relocation": bool(self.config.torrent_clients),
        }

    def _parse_job(
        self,
        raw: dict[str, Any],
        instance: HarvesterInstanceConfig,
        translator: PathTranslator,
    ) -> DelegatedJobContext:
        source_obj = raw.get("source") or {}
        dest_obj = raw.get("destination") or {}
        dir_obj = raw.get("directives") or {}

        raw_src = source_obj.get("source_path") or raw.get("source_path") or ""
        raw_root = dest_obj.get("root_folder") or raw.get("root_folder") or ""
        local_src = translator.to_local(str(raw_src))
        local_root = translator.to_local(str(raw_root))

        mappings: list[DelegatedFileMapping] = []
        for m in dest_obj.get("file_mappings", raw.get("file_mappings", [])):
            mappings.append(
                DelegatedFileMapping(
                    source_relative_path=str(m["source_relative_path"]),
                    destination_relative_path=str(m["destination_relative_path"]),
                    media_role=str(m.get("media_role", "primary")),
                )
            )

        upgrades: list[UpgradeExistingFile] = []
        for u in dest_obj.get("upgrade_existing_files", []):
            raw_existing = u.get("existing_path") if isinstance(u, dict) else str(u)
            if raw_existing:
                upgrades.append(
                    UpgradeExistingFile(
                        existing_path=translator.to_local(str(raw_existing)),
                        harvester_existing_path=str(raw_existing),
                    )
                )

        raw_recycle = dest_obj.get("recycle_bin_path")
        local_recycle = translator.to_local(str(raw_recycle)) if raw_recycle else None

        raw_mode = str(dir_obj.get("transfer_mode", self.config.general.mode)).lower()
        try:
            tx_mode = TransferMode(raw_mode)
        except ValueError:
            tx_mode = TransferMode.HARDLINK

        raw_seed_loc = dir_obj.get("seeding_target_location")
        local_seed_loc = translator.to_local(str(raw_seed_loc)) if raw_seed_loc else None

        directives = DelegatedJobDirectives(
            verify_integrity=bool(dir_obj.get("verify_integrity", True)),
            clean_junk_and_samples=bool(dir_obj.get("clean_junk_and_samples", True)),
            transfer_mode=tx_mode,
            preserve_seeding=bool(dir_obj.get("preserve_seeding", True)),
            suppress_media_server_notify=bool(dir_obj.get("suppress_media_server_notify", True)),
            ebook_convert_epub=bool(dir_obj.get("ebook_convert_epub", False)),
            ebook_inject_opf_udc=bool(dir_obj.get("ebook_inject_opf_udc", False)),
            seeding_relocate=bool(dir_obj.get("seeding_relocate", False)),
            torrent_client_profile=dir_obj.get("torrent_client_profile")
            or source_obj.get("client_profile"),
            torrent_info_hash=dir_obj.get("torrent_info_hash") or source_obj.get("info_hash"),
            seeding_target_location=local_seed_loc,
            completion_tag=dir_obj.get("completion_tag"),
            completion_category=dir_obj.get("completion_category"),
            pause_after_process=bool(dir_obj.get("pause_after_process", False)),
        )

        raw_exp = raw.get("lease_expires_at")
        if raw_exp:
            expires_at = datetime.fromisoformat(str(raw_exp).replace("Z", "+00:00"))
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
        else:
            expires_at = datetime.now(UTC) + timedelta(seconds=self.hcfg.lease_seconds)

        return DelegatedJobContext(
            job_id=str(raw["job_id"]),
            instance_id=instance.id,
            attempt=int(raw.get("attempt", 1)),
            lease_token=str(raw.get("lease_token", "")),
            lease_expires_at=expires_at,
            media_type=str(raw.get("media_type", "movies")).lower(),
            local_source_path=local_src,
            local_root_folder=local_root,
            file_mappings=mappings,
            metadata=dict(raw.get("metadata") or {}),
            upgrade_existing_files=upgrades,
            local_recycle_bin_path=local_recycle,
            directives=directives,
        )

    def _report_outcome(
        self,
        instance: HarvesterInstanceConfig,
        client: HarvesterHttpClient,
        outcome: DelegatedJobOutcome,
        summary: HarvesterBatchSummary,
    ) -> None:
        if outcome.lease_lost:
            summary.leases_lost += 1
            return

        if outcome.success:
            endpoint = f"{API_PREFIX}/jobs/{outcome.job_id}/complete"
            payload = outcome.to_complete_payload()
        else:
            endpoint = f"{API_PREFIX}/jobs/{outcome.job_id}/fail"
            payload = outcome.to_fail_payload()

        try:
            client.request_json("POST", endpoint, payload)
        except HarvesterLeaseLostError:
            logger.warning(
                "Received 409 Conflict reporting outcome for job '%s'; dropping stale lease",
                outcome.job_id,
            )
            summary.leases_lost += 1
        except (HarvesterConnectionError, HarvesterHttpError) as err:
            if isinstance(err, HarvesterHttpError) and err.status_code in {400, 404, 422}:
                logger.error(
                    "Terminal HTTP %d reporting job '%s' outcome: %s",
                    err.status_code,
                    outcome.job_id,
                    err,
                )
                return
            logger.warning(
                "Harvester '%s' unreachable while reporting job '%s'; buffering in outbox: %s",
                instance.id,
                outcome.job_id,
                err,
            )
            self.outbox.enqueue(
                instance_id=instance.id,
                endpoint=endpoint,
                idempotency_key=str(payload["idempotency_key"]),
                payload=payload,
                last_error=str(err),
            )

    def sync(
        self,
        *,
        instance_id: str | None = None,
        media_type: str | None = None,
        max_jobs: int | None = None,
        dry_run: bool = False,
        mode_label: str = "cron",
    ) -> tuple[HarvesterBatchSummary, list[str], list[dict[str, Any]]]:
        """Runs a full Harvester sync cycle: outbox drain -> handshake -> deconfliction -> claim/execute.

        Returns: (summary, errors, preview_jobs)
        Raises: HarvesterProtocolMismatchError on HTTP 426 / incompatible protocol version.
        """
        summary = HarvesterBatchSummary(enabled=True)
        errors: list[str] = []
        preview_jobs: list[dict[str, Any]] = []

        instances = self._select_instances(instance_id)
        if not instances:
            if instance_id:
                errors.append(f"Harvester instance '{instance_id}' not found in configuration.")
            return summary, errors, preview_jobs

        # 1. Drain durable outbox FIFO before claiming new work (live mode only)
        if not dry_run:
            drain_res = self.outbox.drain(self._clients, instance_filter=instance_id)
            summary.outbox_replayed = drain_res.replayed
            summary.outbox_expired = drain_res.expired

        # 2. Contact each instance: handshake -> refresh deconfliction -> heartbeat -> claim & execute
        for inst in instances:
            client = self._clients[inst.id]
            translator = self._translators[inst.id]

            try:
                hs = client.handshake()
            except HarvesterProtocolMismatchError:
                raise
            except (HarvesterConnectionError, HarvesterHttpError) as err:
                summary.instances_unreachable += 1
                errors.append(f"Harvester instance '{inst.id}' unreachable: {err}")
                # Load cached deconfliction snapshot if available
                self.deconfliction.load_snapshot(inst.id)
                continue

            self._handshakes[inst.id] = hs
            summary.instances_contacted += 1

            # Refresh deconfliction cache
            if self.hcfg.deconfliction.enabled:
                try:
                    dl_data = client.get_managed_downloads()
                    self.deconfliction.update_from_response(inst.id, dl_data, translator=translator)
                except (HarvesterConnectionError, HarvesterHttpError) as err:
                    logger.warning(
                        "Failed to refresh managed-downloads snapshot from '%s': %s",
                        inst.id,
                        err,
                    )
                    self.deconfliction.load_snapshot(inst.id)

            effective_domains = inst.media_types or hs.delegated_media_types
            if media_type:
                requested = media_type.lower()
                if effective_domains and requested not in effective_domains:
                    continue
                claim_domains = [requested]
            else:
                claim_domains = list(effective_domains)

            # Worker heartbeat (live mode only)
            if not dry_run:
                try:
                    client.send_worker_heartbeat(
                        {
                            "worker_id": self.hcfg.worker_id,
                            "hostname": socket.gethostname(),
                            "version": self.app_version,
                            "mode": mode_label,
                            "supported_media_types": claim_domains
                            or ["movies", "tv", "music", "books", "audiobooks"],
                            "capabilities": self._capabilities(),
                            "active_job_ids": [],
                        }
                    )
                except Exception as err:
                    logger.debug("Worker heartbeat warning for '%s': %s", inst.id, err)

            # Claim or preview delegated jobs
            if not claim_domains:
                continue

            claim_limit = max_jobs if max_jobs is not None else self.hcfg.max_jobs_per_run
            lease_sec = self.hcfg.lease_seconds or hs.default_lease_seconds
            try:
                raw_jobs = client.claim_jobs(
                    worker_id=self.hcfg.worker_id,
                    max_jobs=claim_limit,
                    lease_seconds=lease_sec,
                    media_types=claim_domains,
                    dry_run=dry_run,
                )
            except (HarvesterConnectionError, HarvesterHttpError) as err:
                errors.append(f"Failed to claim jobs from '{inst.id}': {err}")
                continue

            if dry_run:
                for rj in raw_jobs:
                    preview_jobs.append({"instance_id": inst.id, **rj})
                continue

            for rj in raw_jobs:
                summary.jobs_claimed += 1
                try:
                    job_ctx = self._parse_job(rj, inst, translator)
                except Exception as parse_err:
                    summary.jobs_failed += 1
                    errors.append(f"Invalid job payload from '{inst.id}': {parse_err}")
                    continue

                if job_ctx.directives.suppress_media_server_notify:
                    summary.media_server_rescans_suppressed += 1

                outcome = self.executor.execute(
                    job_ctx,
                    translator=translator,
                    client=client,
                    lease_seconds=lease_sec,
                )
                if outcome.lease_lost:
                    summary.leases_lost += 1
                    continue
                if outcome.success:
                    summary.jobs_completed += 1
                else:
                    summary.jobs_failed += 1
                    if outcome.error_message:
                        errors.append(f"Job '{job_ctx.job_id}': {outcome.error_message}")

                self._report_outcome(inst, client, outcome, summary)

        summary.outbox_pending = self.outbox.count()
        return summary, errors, preview_jobs

    def test_instances(self, instance_id: str | None = None) -> dict[str, Any]:
        """Validates handshake, protocol v1 compatibility, auth, and mount safety across instances."""
        instances = self._select_instances(instance_id)
        results: list[dict[str, Any]] = []
        all_ok = bool(instances)
        protocol_error = False

        for inst in instances:
            client = self._clients[inst.id]
            translator = self._translators[inst.id]
            mount_issues = translator.validate_mapping_mounts()
            entry: dict[str, Any] = {
                "instance_id": inst.id,
                "url": inst.url,
                "ok": False,
                "protocol_version": None,
                "enabled_media_types": [],
                "delegated_media_types": [],
                "mount_issues": mount_issues,
                "error": None,
            }
            try:
                hs = client.handshake()
                entry["protocol_version"] = hs.protocol_version
                entry["enabled_media_types"] = hs.enabled_media_types
                entry["delegated_media_types"] = hs.delegated_media_types
                entry["harvester_version"] = hs.harvester_version
                entry["ok"] = len(mount_issues) == 0
                if mount_issues:
                    entry["error"] = "; ".join(mount_issues)
                    all_ok = False
            except HarvesterProtocolMismatchError as err:
                entry["error"] = str(err)
                protocol_error = True
                all_ok = False
            except Exception as err:
                entry["error"] = str(err)
                all_ok = False
            results.append(entry)

        return {
            "ok": all_ok,
            "protocol_error": protocol_error,
            "worker_id": self.hcfg.worker_id,
            "instances": results,
        }

    def get_status(self, instance_id: str | None = None) -> dict[str, Any]:
        """Returns diagnostic status: configured instances, deconfliction cache, outbox, pending jobs."""
        instances = self._select_instances(instance_id)
        iids = [i.id for i in instances]
        deconf_status = self.deconfliction.status_summary(iids)
        outbox_entries = self.outbox.list_entries()

        inst_statuses: list[dict[str, Any]] = []
        for inst in instances:
            client = self._clients[inst.id]
            st: dict[str, Any] = {
                "id": inst.id,
                "url": inst.url,
                "media_types": inst.media_types,
                "reachable": False,
                "pending_jobs": 0,
                "error": None,
            }
            try:
                hs = client.handshake()
                st["reachable"] = True
                st["enabled_media_types"] = hs.enabled_media_types
                st["delegated_media_types"] = hs.delegated_media_types
                preview = client.claim_jobs(
                    worker_id=self.hcfg.worker_id,
                    max_jobs=self.hcfg.max_jobs_per_run,
                    media_types=inst.media_types or hs.delegated_media_types or None,
                    dry_run=True,
                )
                st["pending_jobs"] = len(preview)
            except Exception as err:
                st["error"] = str(err)
            inst_statuses.append(st)

        return {
            "enabled": self.hcfg.enabled,
            "worker_id": self.hcfg.worker_id,
            "cache_dir": str(self.config.paths.cache_dir / "harvester"),
            "instances": inst_statuses,
            "deconfliction": deconf_status,
            "outbox": {
                "pending_count": len(outbox_entries),
                "entries": [
                    {
                        "entry_id": e.entry_id,
                        "instance_id": e.instance_id,
                        "endpoint": e.endpoint,
                        "attempts": e.attempts,
                        "created_at": e.created_at.isoformat(),
                    }
                    for e in outbox_entries
                ],
            },
        }
