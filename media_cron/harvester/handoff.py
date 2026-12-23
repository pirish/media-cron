"""Ad-hoc media handoff and unified review escalation/status synchronization for Media-Harvester."""

from __future__ import annotations

import logging
import os
import re
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from media_cron.config import MediaCronConfig
    from media_cron.review.models import ReviewAction, ReviewManifest
from media_cron.harvester.client import API_PREFIX, HarvesterHttpClient
from media_cron.harvester.models import (
    AdhocHandoffMode,
    HandshakeResult,
    HarvesterConnectionError,
    HarvesterHttpError,
    HarvesterInstanceConfig,
)
from media_cron.harvester.outbox import DurableOutbox
from media_cron.harvester.paths import PathTranslator
from media_cron.models import MediaAsset, MediaCategory
from media_cron.routing.models import CATEGORY_TO_MEDIA_TYPE
from media_cron.transfer.executor import FileTransferExecutor

logger = logging.getLogger(__name__)

_HINT_TO_MEDIA_TYPE = {
    "movie": "movies",
    "movies": "movies",
    "video_movie": "movies",
    "tv": "tv",
    "series": "tv",
    "video_series": "tv",
    "music": "music",
    "audio_music": "music",
    "book": "books",
    "books": "books",
    "ebook": "books",
    "book_ebook": "books",
    "audiobook": "audiobooks",
    "audiobooks": "audiobooks",
    "audio_book": "audiobooks",
}


@dataclass
class AdhocHandoffResult:
    handled: bool
    mode: AdhocHandoffMode
    instance_id: str | None = None
    media_server_notified: bool = False
    queued_in_outbox: bool = False
    handoff_path: Path | None = None
    error: str | None = None


class AdhocHandoffManager:
    """Routes ad-hoc unmanaged items and review events to the owning Media-Harvester instance."""

    def __init__(
        self,
        *,
        config: MediaCronConfig,
        clients: dict[str, HarvesterHttpClient],
        translators: dict[str, PathTranslator],
        handshakes: dict[str, HandshakeResult],
        outbox: DurableOutbox,
        transfer_executor: FileTransferExecutor | None = None,
    ) -> None:
        self.config = config
        self.hcfg = config.harvester
        self.clients = clients
        self.translators = translators
        self.handshakes = handshakes
        self.outbox = outbox
        self.transfer_executor = (
            transfer_executor
            if transfer_executor is not None
            else FileTransferExecutor(getattr(config, "transfer", None))
        )

    @staticmethod
    def media_type_for_category(category: MediaCategory) -> str | None:
        mt = CATEGORY_TO_MEDIA_TYPE.get(category)
        return mt.value if mt is not None else None

    def resolve_instance_for_domain(self, media_type: str | None) -> HarvesterInstanceConfig | None:
        """Selects owning Harvester instance: explicit media_types match first, then handshake discovery."""
        instances = self.hcfg.instances
        if not instances:
            return None
        if not media_type:
            return instances[0]

        norm = media_type.lower()
        explicit_matches = [inst for inst in instances if norm in inst.media_types]
        if explicit_matches:
            if len(explicit_matches) > 1:
                logger.warning(
                    "Multiple Harvester instances explicitly claim media_type '%s'; selecting '%s'",
                    norm,
                    explicit_matches[0].id,
                )
            return explicit_matches[0]

        discovered_matches: list[HarvesterInstanceConfig] = []
        for inst in instances:
            if inst.media_types:
                # Instance explicitly restricted to other domains
                continue
            hs = self.handshakes.get(inst.id)
            if hs and norm in hs.enabled_media_types:
                discovered_matches.append(inst)
            elif hs is None and len(instances) == 1:
                discovered_matches.append(inst)

        if discovered_matches:
            if len(discovered_matches) > 1:
                logger.warning(
                    "Multiple Harvester instances advertise media_type '%s'; selecting '%s'",
                    norm,
                    discovered_matches[0].id,
                )
            return discovered_matches[0]
        return None

    def resolve_mode_and_instance(
        self, media_type: str | None
    ) -> tuple[AdhocHandoffMode, HarvesterInstanceConfig | None]:
        if not self.hcfg.enabled or not media_type:
            return AdhocHandoffMode.DISABLED, None
        mode = self.hcfg.adhoc_handoff.effective_mode_for(media_type)
        if mode == AdhocHandoffMode.DISABLED:
            return AdhocHandoffMode.DISABLED, None
        inst = self.resolve_instance_for_domain(media_type)
        return mode, inst

    def _build_intake_payload(
        self,
        *,
        asset: MediaAsset,
        media_type: str,
        disposition: AdhocHandoffMode,
        files: list[Path],
        translator: PathTranslator,
        idempotency_key: str,
    ) -> dict[str, Any]:
        return {
            "idempotency_key": idempotency_key,
            "worker_id": self.hcfg.worker_id,
            "media_type": media_type,
            "disposition": disposition.value,
            "files": [
                {
                    "path": translator.to_harvester(f),
                    "size_bytes": f.stat().st_size if f.exists() else 0,
                }
                for f in files
            ],
            "metadata_hints": {
                "title": asset.clean_title,
                "raw_title": asset.raw_title,
                "year": asset.year,
                "series_title": asset.series_title,
                "season_number": asset.season_number,
                "episode_number": asset.episode_number,
                "artist": asset.artist,
                "album": asset.album,
                "author": asset.author,
                "isbn": asset.isbn,
                "udc_code": asset.udc_code,
                "resolution": asset.resolution,
            },
        }

    def handoff_staged_item(
        self,
        asset: MediaAsset,
        *,
        companion_files: list[Path] | None = None,
        preserve_source: bool = False,
        dry_run: bool = False,
    ) -> AdhocHandoffResult:
        """Atomically stages an ad-hoc item into handoff_dir and submits POST /adhoc-intake."""
        media_type = self.media_type_for_category(asset.category)
        mode, inst = self.resolve_mode_and_instance(media_type)
        if mode != AdhocHandoffMode.STAGED_FOR_IMPORT or inst is None or media_type is None:
            return AdhocHandoffResult(handled=False, mode=mode)

        handoff_root = self.hcfg.adhoc_handoff.resolve_handoff_dir(self.config.paths.staging_dir)
        sanitized = re.sub(r"[^A-Za-z0-9_.-]+", "_", asset.clean_title or asset.path.stem).strip(
            "_"
        )
        item_id = f"{sanitized or 'adhoc'}_{uuid.uuid4().hex[:8]}"
        final_dir = handoff_root / item_id

        if dry_run:
            return AdhocHandoffResult(
                handled=True,
                mode=mode,
                instance_id=inst.id,
                handoff_path=final_dir,
            )

        handoff_root.mkdir(parents=True, exist_ok=True)
        tmp_dir = handoff_root / f".tmp_{item_id}"
        tmp_dir.mkdir(parents=True, exist_ok=True)

        src_files = [asset.path, *(companion_files or [])]
        moved_files: list[Path] = []
        try:
            for sf in src_files:
                if not sf.exists():
                    continue
                dest = tmp_dir / sf.name
                if preserve_source:
                    try:
                        os.link(sf, dest)
                    except OSError:
                        self.transfer_executor.copy(sf, dest)
                else:
                    self.transfer_executor.move(sf, dest)
                moved_files.append(final_dir / sf.name)

            os.replace(tmp_dir, final_dir)
        except Exception as err:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return AdhocHandoffResult(
                handled=False,
                mode=mode,
                instance_id=inst.id,
                error=str(err),
            )

        translator = self.translators.get(inst.id, PathTranslator())
        client = self.clients[inst.id]
        idem_key = f"adhoc:{item_id}"
        payload = self._build_intake_payload(
            asset=asset,
            media_type=media_type,
            disposition=AdhocHandoffMode.STAGED_FOR_IMPORT,
            files=moved_files,
            translator=translator,
            idempotency_key=idem_key,
        )

        try:
            resp = client.submit_adhoc_intake(payload)
            return AdhocHandoffResult(
                handled=True,
                mode=mode,
                instance_id=inst.id,
                media_server_notified=bool(resp.get("media_server_notified", False)),
                handoff_path=final_dir,
            )
        except (HarvesterConnectionError, HarvesterHttpError) as err:
            logger.warning(
                "Harvester '%s' unreachable during ad-hoc intake; keeping item in '%s' and buffering in outbox: %s",
                inst.id,
                final_dir,
                err,
            )
            self.outbox.enqueue(
                instance_id=inst.id,
                endpoint=f"{API_PREFIX}/adhoc-intake",
                idempotency_key=idem_key,
                payload=payload,
                last_error=str(err),
            )
            return AdhocHandoffResult(
                handled=True,
                mode=mode,
                instance_id=inst.id,
                queued_in_outbox=True,
                handoff_path=final_dir,
            )

    def notify_already_organized(
        self,
        asset: MediaAsset,
        destination_files: list[Path],
        *,
        dry_run: bool = False,
    ) -> AdhocHandoffResult:
        """Notifies Media-Harvester of an already-organized ad-hoc item for catalog & notification handling."""
        media_type = self.media_type_for_category(asset.category)
        mode, inst = self.resolve_mode_and_instance(media_type)
        if mode != AdhocHandoffMode.ALREADY_ORGANIZED or inst is None or media_type is None:
            return AdhocHandoffResult(handled=False, mode=mode)

        if dry_run:
            return AdhocHandoffResult(handled=True, mode=mode, instance_id=inst.id)

        translator = self.translators.get(inst.id, PathTranslator())
        client = self.clients[inst.id]
        idem_key = f"adhoc-org:{uuid.uuid4().hex[:12]}"
        payload = self._build_intake_payload(
            asset=asset,
            media_type=media_type,
            disposition=AdhocHandoffMode.ALREADY_ORGANIZED,
            files=destination_files,
            translator=translator,
            idempotency_key=idem_key,
        )

        try:
            resp = client.submit_adhoc_intake(payload)
            return AdhocHandoffResult(
                handled=True,
                mode=mode,
                instance_id=inst.id,
                media_server_notified=bool(resp.get("media_server_notified", False)),
            )
        except (HarvesterConnectionError, HarvesterHttpError) as err:
            logger.warning(
                "Harvester '%s' unreachable during already_organized intake; buffering in outbox: %s",
                inst.id,
                err,
            )
            self.outbox.enqueue(
                instance_id=inst.id,
                endpoint=f"{API_PREFIX}/adhoc-intake",
                idempotency_key=idem_key,
                payload=payload,
                last_error=str(err),
            )
            return AdhocHandoffResult(
                handled=True,
                mode=mode,
                instance_id=inst.id,
                queued_in_outbox=True,
            )

    def escalate_review_item(
        self,
        *,
        manifest: ReviewManifest,
        review_path: Path,
        source_path: Path,
        event_type: str = "unrecognized_review",
    ) -> bool:
        """Reports a staged review_dir item or corrupt quarantine to Media-Harvester."""
        if not self.hcfg.enabled or not self.hcfg.adhoc_handoff.escalate_review_items:
            return False

        hint = (manifest.detected_category_hint or "").lower()
        media_type = _HINT_TO_MEDIA_TYPE.get(hint)
        inst = self.resolve_instance_for_domain(media_type) or (
            self.hcfg.instances[0] if self.hcfg.instances else None
        )
        if inst is None:
            return False

        translator = self.translators.get(inst.id, PathTranslator())
        client = self.clients[inst.id]
        idem_key = f"review-event:{manifest.item_id}"
        payload = {
            "idempotency_key": idem_key,
            "worker_id": self.hcfg.worker_id,
            "event_type": event_type,
            "review_item_id": manifest.item_id,
            "source_path": translator.to_harvester(source_path),
            "review_path": translator.to_harvester(review_path),
            "detected_category_hint": manifest.detected_category_hint,
            "failure_reasons": list(manifest.failure_reasons),
            "total_size_bytes": manifest.total_size_bytes,
            "files": [
                {
                    "relative_path": str(f.relative_path),
                    "size_bytes": f.size_bytes,
                    "extension": f.extension,
                }
                for f in manifest.files
            ],
        }

        try:
            client.submit_review_event(payload)
            return True
        except (HarvesterConnectionError, HarvesterHttpError) as err:
            logger.warning(
                "Harvester '%s' unreachable during review escalation '%s'; buffering in outbox: %s",
                inst.id,
                manifest.item_id,
                err,
            )
            self.outbox.enqueue(
                instance_id=inst.id,
                endpoint=f"{API_PREFIX}/review-events",
                idempotency_key=idem_key,
                payload=payload,
                last_error=str(err),
            )
            return True

    def escalate_corrupt_item(
        self,
        *,
        source_path: Path,
        reason: str,
        media_type: str | None = None,
    ) -> bool:
        """Reports a standalone corrupt-container quarantine event to Media-Harvester."""
        if not self.hcfg.enabled or not self.hcfg.adhoc_handoff.escalate_review_items:
            return False
        inst = self.resolve_instance_for_domain(media_type) or (
            self.hcfg.instances[0] if self.hcfg.instances else None
        )
        if inst is None:
            return False

        translator = self.translators.get(inst.id, PathTranslator())
        client = self.clients[inst.id]
        item_id = f"corrupt_{uuid.uuid4().hex[:8]}"
        idem_key = f"review-event:{item_id}"
        payload = {
            "idempotency_key": idem_key,
            "worker_id": self.hcfg.worker_id,
            "event_type": "corrupt_container",
            "review_item_id": item_id,
            "source_path": translator.to_harvester(source_path),
            "review_path": translator.to_harvester(source_path),
            "detected_category_hint": media_type,
            "failure_reasons": [reason],
        }

        try:
            client.submit_review_event(payload)
            return True
        except (HarvesterConnectionError, HarvesterHttpError) as err:
            self.outbox.enqueue(
                instance_id=inst.id,
                endpoint=f"{API_PREFIX}/review-events",
                idempotency_key=idem_key,
                payload=payload,
                last_error=str(err),
            )
            return True

    def sync_review_status(
        self,
        manifest: ReviewManifest,
        action: ReviewAction,
    ) -> bool:
        """Synchronizes terminal review resolution/discard back to Media-Harvester.

        Per FR-012, ReviewAction.REINGEST leaves the external review event open (no terminal sync).
        """
        if not self.hcfg.enabled or not self.hcfg.adhoc_handoff.escalate_review_items:
            return False

        from media_cron.review.models import ReviewAction

        if action == ReviewAction.ORGANIZE_NOW:
            target_status = "resolved"
        elif action == ReviewAction.DISCARD:
            target_status = "dismissed"
        else:
            # SKIP and REINGEST do not close the external Harvester review event
            return False

        hint = (
            (manifest.user_annotation.category if manifest.user_annotation else None)
            or manifest.detected_category_hint
            or ""
        ).lower()
        media_type = _HINT_TO_MEDIA_TYPE.get(hint)
        inst = self.resolve_instance_for_domain(media_type) or (
            self.hcfg.instances[0] if self.hcfg.instances else None
        )
        if inst is None:
            return False

        client = self.clients[inst.id]
        idem_key = f"review-status:{manifest.item_id}:{target_status}"
        payload = {
            "idempotency_key": idem_key,
            "worker_id": self.hcfg.worker_id,
            "status": target_status,
            "annotation": (
                manifest.user_annotation.to_dict() if manifest.user_annotation else None
            ),
        }
        endpoint = f"{API_PREFIX}/review-events/{manifest.item_id}/status"

        try:
            client.sync_review_status(manifest.item_id, payload)
            return True
        except (HarvesterConnectionError, HarvesterHttpError) as err:
            logger.warning(
                "Harvester '%s' unreachable syncing review status for '%s'; buffering in outbox: %s",
                inst.id,
                manifest.item_id,
                err,
            )
            self.outbox.enqueue(
                instance_id=inst.id,
                endpoint=endpoint,
                idempotency_key=idem_key,
                payload=payload,
                last_error=str(err),
            )
            return True
