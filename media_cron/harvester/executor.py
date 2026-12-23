"""Delegated Media-Harvester job execution engine with lease heartbeats and Recycle Bin swaps."""

from __future__ import annotations

import logging
import os
import shutil
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from media_cron.config import MediaCronConfig
from media_cron.harvester.models import (
    DelegatedFailureCode,
    DelegatedJobContext,
    HarvesterLeaseLostError,
    PathTraversalError,
)
from media_cron.harvester.paths import PathTranslator
from media_cron.integrity.validator import validate_container_integrity
from media_cron.metadata.converter import default_converter_registry
from media_cron.metadata.epub_writer import EPUBMetadataInjector
from media_cron.metadata.models import BookFormat, BookMetadata
from media_cron.models import TransferMode
from media_cron.recovery.verifier import TransferVerifier
from media_cron.torrent.base import TorrentClientRegistry
from media_cron.transfer.executor import FileTransferExecutor
from media_cron.transfer.models import (
    TransferDiskFullError,
    TransferTimeoutError,
)

logger = logging.getLogger(__name__)


class LeaseHeartbeatWorker:
    """Background thread sending periodic lease heartbeats and fencing on 409 Conflict."""

    def __init__(
        self,
        *,
        client: Any,
        job_id: str,
        lease_token: str,
        interval_seconds: float,
    ) -> None:
        self.client = client
        self.job_id = job_id
        self.lease_token = lease_token
        self.interval_seconds = max(0.01, float(interval_seconds))
        self.lease_lost = threading.Event()
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._progress_bytes = 0
        self._total_bytes = 0
        self._stage = "initializing"
        self._thread: threading.Thread | None = None

    def update_progress(
        self,
        *,
        progress_bytes: int | None = None,
        total_bytes: int | None = None,
        stage: str | None = None,
    ) -> None:
        with self._lock:
            if progress_bytes is not None:
                self._progress_bytes = progress_bytes
            if total_bytes is not None:
                self._total_bytes = total_bytes
            if stage is not None:
                self._stage = stage

    def _run(self) -> None:
        while not self._stop_event.wait(self.interval_seconds):
            with self._lock:
                prog = self._progress_bytes
                total = self._total_bytes
                stage = self._stage
            try:
                self.client.heartbeat_job(
                    self.job_id,
                    self.lease_token,
                    progress_bytes=prog,
                    total_bytes=total,
                    stage=stage,
                )
            except HarvesterLeaseLostError:
                logger.warning(
                    "Lease lost (HTTP 409) during heartbeat for job '%s'; fencing execution",
                    self.job_id,
                )
                self.lease_lost.set()
                return
            except Exception as err:
                logger.warning(
                    "Transient lease heartbeat failure for job '%s': %s", self.job_id, err
                )

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run,
            name=f"harvester-heartbeat-{self.job_id}",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)


@dataclass
class DelegatedJobOutcome:
    job_id: str
    attempt: int
    lease_token: str
    success: bool
    lease_lost: bool = False
    imported_files: list[dict[str, Any]] = field(default_factory=list)
    recycled_files: list[dict[str, str]] = field(default_factory=list)
    purged_files: list[dict[str, str]] = field(default_factory=list)
    torrent_relocated: bool = False
    torrent_relocation_note: str | None = None
    failure_code: DelegatedFailureCode | None = None
    error_message: str | None = None
    quarantine_path: str | None = None
    retryable: bool = False
    bytes_transferred: int = 0
    bytes_saved_resume: int = 0

    def to_complete_payload(self) -> dict[str, Any]:
        return {
            "idempotency_key": f"complete:{self.job_id}:{self.attempt}",
            "lease_token": self.lease_token,
            "imported_files": self.imported_files,
            "recycled_files": self.recycled_files,
            "purged_files": self.purged_files,
            "torrent_relocated": self.torrent_relocated,
            "torrent_relocation_note": self.torrent_relocation_note,
            "bytes_transferred": self.bytes_transferred,
            "bytes_saved_resume": self.bytes_saved_resume,
        }

    def to_fail_payload(self) -> dict[str, Any]:
        return {
            "idempotency_key": f"fail:{self.job_id}:{self.attempt}",
            "lease_token": self.lease_token,
            "failure_code": (
                self.failure_code.value
                if self.failure_code is not None
                else DelegatedFailureCode.TRANSFER_FAILED.value
            ),
            "error_message": self.error_message or "Delegated job execution failed",
            "quarantine_path": self.quarantine_path,
            "retryable": self.retryable,
        }


class DelegatedJobExecutor:
    """Executes delegated Media-Harvester jobs using Media-Cron's integrity, conversion, transfer, and resume engines."""

    def __init__(
        self,
        config: MediaCronConfig,
        *,
        verifier: TransferVerifier | None = None,
        transfer_executor: FileTransferExecutor | None = None,
    ) -> None:
        self.config = config
        self.verifier = verifier if verifier is not None else TransferVerifier()
        self.transfer_executor = (
            transfer_executor
            if transfer_executor is not None
            else FileTransferExecutor(getattr(config, "transfer", None))
        )

    def _clean_clutter(
        self,
        source_root: Path,
        protected_files: set[Path],
        translator: PathTranslator,
    ) -> list[dict[str, str]]:
        """Removes junk extensions and sub-threshold sample videos from a source directory."""
        purged: list[dict[str, str]] = []
        if not source_root.is_dir():
            return purged

        junk_exts = {e.lower() for e in self.config.general.junk_extensions}
        sample_limit = self.config.general.sample_size_threshold_mb * 1024 * 1024

        for entry in list(source_root.rglob("*")):
            if not entry.is_file():
                continue
            if entry.resolve() in protected_files:
                continue
            ext = entry.suffix.lower()
            reason: str | None = None
            if ext in junk_exts:
                reason = f"junk_extension:{ext}"
            elif "sample" in entry.name.lower() and ext in (".mkv", ".mp4", ".avi"):
                try:
                    if entry.stat().st_size < sample_limit:
                        reason = "sample_video"
                except OSError:
                    continue
            if reason is not None:
                try:
                    entry.unlink()
                    purged.append({"path": translator.to_harvester(entry), "reason": reason})
                except OSError as err:
                    logger.warning("Could not purge clutter '%s': %s", entry, err)
        return purged

    def _convert_and_inject_book(
        self,
        src_file: Path,
        dest_file: Path,
        job: DelegatedJobContext,
    ) -> tuple[Path, Path, str | None, str | None, Path | None]:
        """Handles optional EPUB conversion and OPF/UDC injection for delegated book jobs.

        Returns: (effective_src, effective_dest, original_format, converted_format, temp_artifact_to_cleanup)
        """
        fmt = BookFormat.from_path(src_file)
        orig_fmt = fmt.value if fmt != BookFormat.UNKNOWN else src_file.suffix.lstrip(".").lower()
        converted_fmt: str | None = None
        temp_artifact: Path | None = None

        meta = job.metadata or {}
        canonical = BookMetadata(
            title=str(meta.get("title") or src_file.stem),
            author=str(meta.get("author") or "Unknown Author"),
            series_name=meta.get("series") or meta.get("series_name"),
            volume_number=str(meta["volume"]) if meta.get("volume") is not None else None,
            publication_year=int(meta["year"]) if meta.get("year") else None,
            isbn=meta.get("isbn"),
            udc_code=meta.get("udc_code"),
        )

        effective_src = src_file
        effective_dest = dest_file

        if job.directives.ebook_convert_epub and fmt != BookFormat.EPUB:
            pref_engine = getattr(self.config.books.conversion, "preferred_engine", "calibre")
            timeout_sec = int(getattr(self.config.books.conversion, "timeout_seconds", 120))
            converter = default_converter_registry.get_preferred_converter(
                fmt, preferred_engine=pref_engine
            )
            staging_root = self.config.paths.staging_dir
            staging_root.mkdir(parents=True, exist_ok=True)
            temp_epub = (
                staging_root / f".harvester-conv-{uuid.uuid4().hex[:8]}-{src_file.stem}.epub"
            )
            converter.convert(
                source_path=src_file,
                target_path=temp_epub,
                metadata=canonical,
                timeout_seconds=timeout_sec,
            )
            is_valid, err = validate_container_integrity(temp_epub)
            if not is_valid:
                temp_epub.unlink(missing_ok=True)
                raise RuntimeError(f"Converted EPUB failed integrity check: {err}")

            effective_src = temp_epub
            effective_dest = dest_file.with_suffix(".epub")
            converted_fmt = "epub"
            temp_artifact = temp_epub

        if job.directives.ebook_inject_opf_udc and effective_src.suffix.lower() == ".epub":
            if temp_artifact is None:
                staging_root = self.config.paths.staging_dir
                staging_root.mkdir(parents=True, exist_ok=True)
                temp_copy = (
                    staging_root / f".harvester-opf-{uuid.uuid4().hex[:8]}-{effective_src.name}"
                )
                shutil.copy2(effective_src, temp_copy)
                effective_src = temp_copy
                temp_artifact = temp_copy
            EPUBMetadataInjector().inject(effective_src, canonical)

        return effective_src, effective_dest, orig_fmt, converted_fmt, temp_artifact

    def _transfer_to_target(
        self,
        src: Path,
        target: Path,
        mode: TransferMode,
    ) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        if mode == TransferMode.HARDLINK:
            try:
                os.link(src, target)
                return
            except OSError as err:
                if err.errno == 18:  # EXDEV
                    self.transfer_executor.copy(src, target)
                    return
                raise
        elif mode == TransferMode.MOVE:
            self.transfer_executor.move(src, target)
        else:
            self.transfer_executor.copy(src, target)

    def _relocate_torrent(self, job: DelegatedJobContext) -> tuple[bool, str | None]:
        """Executes torrent seeding relocation and completion state tagging if requested."""
        d = job.directives
        if not d.seeding_relocate:
            return False, None
        if not d.torrent_info_hash:
            return False, "Missing torrent_info_hash in delegated job directives"

        profile_cfg = None
        if d.torrent_client_profile and d.torrent_client_profile in self.config.torrent_clients:
            profile_cfg = self.config.torrent_clients[d.torrent_client_profile]
        elif (
            self.config.active_torrent_client
            and self.config.active_torrent_client in self.config.torrent_clients
        ):
            profile_cfg = self.config.torrent_clients[self.config.active_torrent_client]
        elif len(self.config.torrent_clients) == 1:
            profile_cfg = next(iter(self.config.torrent_clients.values()))

        if profile_cfg is None:
            msg = f"No matching torrent client profile configured (requested={d.torrent_client_profile})"
            logger.warning("Delegated job '%s': %s", job.job_id, msg)
            return False, msg

        try:
            client = TorrentClientRegistry.create_client(profile_cfg)
            target_loc = d.seeding_target_location or self.config.paths.seed_dir
            relocated = True
            if target_loc is not None:
                relocated = bool(client.relocate_storage(d.torrent_info_hash, target_loc))
            tag = (
                d.completion_tag
                if d.completion_tag is not None
                else profile_cfg.seeding.completion_tag
            )
            cat = (
                d.completion_category
                if d.completion_category is not None
                else profile_cfg.seeding.completion_category
            )
            client.apply_completion_state(
                info_hash=d.torrent_info_hash,
                tag=tag,
                category=cat,
                pause=d.pause_after_process,
            )
            return (
                relocated,
                None if relocated else "Torrent client relocate_storage returned False",
            )
        except Exception as err:
            logger.warning("Torrent relocation failed for job '%s': %s", job.job_id, err)
            return False, str(err)

    def execute(
        self,
        job: DelegatedJobContext,
        *,
        translator: PathTranslator,
        client: Any | None = None,
        lease_seconds: int = 900,
    ) -> DelegatedJobOutcome:
        """Executes all directives for a claimed Media-Harvester job with heartbeat fencing."""
        outcome = DelegatedJobOutcome(
            job_id=job.job_id,
            attempt=job.attempt,
            lease_token=job.lease_token,
            success=False,
        )

        # Validate mount safety on destination root before doing any work
        if not translator.is_root_mounted(job.local_root_folder):
            outcome.failure_code = DelegatedFailureCode.TRANSFER_FAILED
            outcome.error_message = (
                f"Destination root folder is missing or unmounted: {job.local_root_folder}"
            )
            outcome.retryable = True
            return outcome

        if not job.local_source_path.exists():
            outcome.failure_code = DelegatedFailureCode.SOURCE_MISSING
            outcome.error_message = f"Source path does not exist: {job.local_source_path}"
            outcome.retryable = False
            return outcome

        hb_worker: LeaseHeartbeatWorker | None = None
        if client is not None and job.lease_token:
            hb_interval = max(60, lease_seconds // 2)
            hb_worker = LeaseHeartbeatWorker(
                client=client,
                job_id=job.job_id,
                lease_token=job.lease_token,
                interval_seconds=hb_interval,
            )
            hb_worker.start()

        temp_artifacts: list[Path] = []
        staged_upgrades: list[tuple[Path, Path]] = []  # (tmp_path, final_dest)
        recycled_rollback: list[tuple[Path, Path]] = []  # (original_path, recycled_path)

        try:
            # 1. Resolve all source/destination pairs with traversal guards
            resolved_pairs: list[tuple[Path, Path, str]] = []
            for mapping in job.file_mappings:
                if job.local_source_path.is_file():
                    src_file = job.local_source_path
                else:
                    src_file = translator.resolve_relative(
                        job.local_source_path, mapping.source_relative_path
                    )
                dest_file = translator.resolve_relative(
                    job.local_root_folder, mapping.destination_relative_path
                )
                if not src_file.exists():
                    outcome.failure_code = DelegatedFailureCode.SOURCE_MISSING
                    outcome.error_message = f"Mapped source file missing: {src_file}"
                    return outcome
                resolved_pairs.append((src_file, dest_file, mapping.media_role))

            if hb_worker and hb_worker.lease_lost.is_set():
                outcome.lease_lost = True
                return outcome

            # 2. Container integrity verification
            if job.directives.verify_integrity:
                for src_file, _dest, role in resolved_pairs:
                    if role == "primary":
                        is_valid, err = validate_container_integrity(src_file)
                        if not is_valid:
                            outcome.failure_code = DelegatedFailureCode.CORRUPT_CONTAINER
                            outcome.error_message = f"Container integrity failed: {err}"
                            outcome.quarantine_path = translator.to_harvester(src_file)
                            outcome.retryable = False
                            return outcome

            # 3. Clean junk and samples (only if preserve_seeding is False)
            if job.directives.clean_junk_and_samples and not job.directives.preserve_seeding:
                protected = {p[0].resolve() for p in resolved_pairs}
                outcome.purged_files = self._clean_clutter(
                    job.local_source_path, protected, translator
                )

            if hb_worker and hb_worker.lease_lost.is_set():
                outcome.lease_lost = True
                return outcome

            # 4. Prepare transfers (optional book conversion/OPF + Recycle Bin two-phase swap)
            has_upgrade_recycle = bool(job.upgrade_existing_files and job.local_recycle_bin_path)
            effective_mode = job.directives.transfer_mode
            if job.directives.preserve_seeding and effective_mode == TransferMode.MOVE:
                effective_mode = TransferMode.HARDLINK

            total_bytes = sum(p[0].stat().st_size for p in resolved_pairs if p[0].exists())
            transferred_so_far = 0
            if hb_worker:
                hb_worker.update_progress(
                    progress_bytes=0, total_bytes=total_bytes, stage="transferring"
                )

            pending_records: list[dict[str, Any]] = []

            for src_file, dest_file, role in resolved_pairs:
                if hb_worker and hb_worker.lease_lost.is_set():
                    outcome.lease_lost = True
                    return outcome

                orig_fmt: str | None = None
                converted_fmt: str | None = None
                effective_src = src_file
                effective_dest = dest_file

                if (
                    job.media_type == "books"
                    and role == "primary"
                    and (job.directives.ebook_convert_epub or job.directives.ebook_inject_opf_udc)
                ):
                    try:
                        (
                            effective_src,
                            effective_dest,
                            orig_fmt,
                            converted_fmt,
                            temp_art,
                        ) = self._convert_and_inject_book(src_file, dest_file, job)
                        if temp_art is not None:
                            temp_artifacts.append(temp_art)
                    except Exception as conv_err:
                        outcome.failure_code = DelegatedFailureCode.CONVERSION_FAILED
                        outcome.error_message = f"E-book conversion failed: {conv_err}"
                        outcome.retryable = False
                        return outcome

                # Fast failure recovery check if destination already exists
                bypassed = False
                if effective_dest.exists():
                    verify_res = self.verifier.verify_item(effective_src, effective_dest)
                    if verify_res.can_resume:
                        self.verifier.summary.transfers_bypassed += 1
                        self.verifier.summary.bytes_saved += verify_res.bytes_saved
                        outcome.bytes_saved_resume += verify_res.bytes_saved
                        bypassed = True
                    else:
                        self.verifier.purge_item(
                            effective_dest,
                            allowed_parent_roots=[effective_dest.parent],
                            dry_run=False,
                        )
                        self.verifier.summary.items_purged += 1

                file_size = effective_src.stat().st_size
                if not bypassed:
                    if has_upgrade_recycle:
                        tmp_dest = (
                            effective_dest.parent
                            / f".media-cron-upgrade-{uuid.uuid4().hex[:8]}-{effective_dest.name}"
                        )
                        self._transfer_to_target(
                            effective_src,
                            tmp_dest,
                            TransferMode.COPY
                            if effective_mode == TransferMode.MOVE
                            else effective_mode,
                        )
                        staged_upgrades.append((tmp_dest, effective_dest))
                    else:
                        self._transfer_to_target(effective_src, effective_dest, effective_mode)
                    outcome.bytes_transferred += file_size
                    transferred_so_far += file_size
                    if hb_worker:
                        hb_worker.update_progress(progress_bytes=transferred_so_far)

                file_hash = self.verifier.compute_sha256(
                    staged_upgrades[-1][0]
                    if (has_upgrade_recycle and not bypassed)
                    else effective_dest
                )
                rec: dict[str, Any] = {
                    "source_path": translator.to_harvester(src_file),
                    "destination_path": translator.to_harvester(effective_dest),
                    "media_role": role,
                    "size_bytes": file_size,
                    "sha256": file_hash,
                }
                if orig_fmt:
                    rec["original_format"] = orig_fmt
                if converted_fmt:
                    rec["converted_format"] = converted_fmt
                pending_records.append(rec)

            if hb_worker and hb_worker.lease_lost.is_set():
                for tmp_p, _ in staged_upgrades:
                    tmp_p.unlink(missing_ok=True)
                outcome.lease_lost = True
                return outcome

            # 5. Atomic Recycle Bin swap if upgrades were staged
            if has_upgrade_recycle and job.local_recycle_bin_path is not None:
                try:
                    for upg in job.upgrade_existing_files:
                        old_path = upg.existing_path
                        if not old_path.exists():
                            continue
                        try:
                            rel_under_root = old_path.resolve().relative_to(
                                job.local_root_folder.resolve()
                            )
                        except ValueError:
                            rel_under_root = Path(old_path.name)
                        recycle_dest = job.local_recycle_bin_path / rel_under_root
                        recycle_dest.parent.mkdir(parents=True, exist_ok=True)
                        self.transfer_executor.move(old_path, recycle_dest)
                        recycled_rollback.append((old_path, recycle_dest))
                        outcome.recycled_files.append(
                            {
                                "original_path": translator.to_harvester(old_path),
                                "recycled_path": translator.to_harvester(recycle_dest),
                            }
                        )

                    for tmp_p, final_dest in staged_upgrades:
                        os.replace(tmp_p, final_dest)
                    staged_upgrades.clear()

                    # If move mode was requested (and seeding not preserved), remove original source now
                    if (
                        job.directives.transfer_mode == TransferMode.MOVE
                        and not job.directives.preserve_seeding
                    ):
                        for src_file, _dest, _role in resolved_pairs:
                            if src_file.exists():
                                src_file.unlink(missing_ok=True)
                except Exception:
                    # Rollback recycled files so existing library files are never destroyed
                    for orig_p, rec_p in reversed(recycled_rollback):
                        if rec_p.exists() and not orig_p.exists():
                            try:
                                orig_p.parent.mkdir(parents=True, exist_ok=True)
                                shutil.move(str(rec_p), str(orig_p))
                            except Exception as rb_err:
                                logger.error(
                                    "Recycle Bin rollback failed for '%s': %s", orig_p, rb_err
                                )
                    for tmp_p, _ in staged_upgrades:
                        tmp_p.unlink(missing_ok=True)
                    raise

            outcome.imported_files = pending_records

            # 6. Optional torrent seeding relocation
            if job.directives.seeding_relocate:
                reloc_ok, reloc_note = self._relocate_torrent(job)
                outcome.torrent_relocated = reloc_ok
                outcome.torrent_relocation_note = reloc_note

            outcome.success = True
            return outcome

        except PathTraversalError as err:
            outcome.failure_code = DelegatedFailureCode.TRANSFER_FAILED
            outcome.error_message = str(err)
            outcome.retryable = False
            return outcome
        except TransferDiskFullError as err:
            outcome.failure_code = DelegatedFailureCode.DISK_FULL
            outcome.error_message = str(err)
            outcome.retryable = True
            return outcome
        except TransferTimeoutError as err:
            outcome.failure_code = DelegatedFailureCode.TIMEOUT
            outcome.error_message = str(err)
            outcome.retryable = True
            return outcome
        except PermissionError as err:
            outcome.failure_code = DelegatedFailureCode.PERMISSION_DENIED
            outcome.error_message = str(err)
            outcome.retryable = False
            return outcome
        except Exception as err:
            outcome.failure_code = DelegatedFailureCode.TRANSFER_FAILED
            outcome.error_message = str(err)
            outcome.retryable = True
            return outcome
        finally:
            if hb_worker is not None:
                hb_worker.stop()
            for tmp_p, _ in staged_upgrades:
                tmp_p.unlink(missing_ok=True)
            for art in temp_artifacts:
                art.unlink(missing_ok=True)
