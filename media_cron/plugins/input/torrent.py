import logging
import time
from collections.abc import Iterable
from pathlib import Path

from media_cron.models import DiscoveredItem
from media_cron.plugins.base import InputPlugin
from media_cron.plugins.registry import default_registry
from media_cron.recovery.verifier import TransferVerifier
from media_cron.torrent.base import TorrentClientProtocol, TorrentClientRegistry
from media_cron.torrent.models import TorrentClientConfig, TorrentItem
from media_cron.transfer.executor import FileTransferExecutor

logger = logging.getLogger(__name__)


class TorrentInputPlugin(InputPlugin):
    """Input plugin that discovers completed downloads from torrent clients and copies them to staging."""

    def __init__(
        self,
        client: TorrentClientProtocol | None = None,
        config: TorrentClientConfig | None = None,
        target_identifier: str | None = None,
        verifier: TransferVerifier | None = None,
        transfer_executor: FileTransferExecutor | None = None,
        deconfliction_manager: object | None = None,
        harvester_instance_ids: list[str] | None = None,
    ):
        self.config = config or TorrentClientConfig()
        if client:
            self.client = client
        else:
            self.client = TorrentClientRegistry.create_client(self.config)
        self.target_identifier = target_identifier
        self.verifier = verifier if verifier is not None else TransferVerifier()
        self.transfer_executor = (
            transfer_executor if transfer_executor is not None else FileTransferExecutor()
        )
        self.deconfliction_manager = deconfliction_manager
        self.harvester_instance_ids = list(harvester_instance_ids or [])
        self.torrents_skipped_deconfliction: int = 0
        self.processed_torrents: list[TorrentItem] = []

    @property
    def plugin_name(self) -> str:
        return "torrent"

    def discover(
        self, source_path: Path, staging_path: Path, dry_run: bool = False
    ) -> Iterable[DiscoveredItem]:
        """Discovers eligible completed torrents and stages copies of their payloads."""
        if (
            self.deconfliction_manager is not None
            and hasattr(self.deconfliction_manager, "should_skip_all_torrents")
            and self.deconfliction_manager.should_skip_all_torrents(self.harvester_instance_ids)
        ):
            logger.warning(
                "Skipping standalone torrent ingestion due to Media-Harvester fail-closed deconfliction."
            )
            return

        if not self.client.test_connection():
            logger.error("Torrent client connection test failed. Skipping torrent ingestion.")
            return

        torrents: list[TorrentItem] = []
        if self.target_identifier:
            t = self.client.get_torrent(self.target_identifier)
            if t:
                torrents = [t]
            else:
                logger.warning(
                    "Targeted torrent identifier '%s' not found.", self.target_identifier
                )
        else:
            torrents = self.client.list_completed_torrents()

        logger.info("Found %d eligible completed torrent(s) in client.", len(torrents))

        for torrent in torrents:
            if (
                self.deconfliction_manager is not None
                and hasattr(self.deconfliction_manager, "should_skip_torrent")
                and self.deconfliction_manager.should_skip_torrent(torrent)
            ):
                logger.info(
                    "Skipping Harvester-managed torrent '%s' (hash=%s, category=%s) for deconfliction",
                    torrent.name,
                    torrent.info_hash,
                    torrent.category,
                )
                self.torrents_skipped_deconfliction += 1
                continue

            seeding_cfg = self.config.seeding
            if seeding_cfg.completion_tag and seeding_cfg.completion_tag in torrent.tags:
                logger.debug(
                    "Skipping torrent '%s' already tagged with '%s'",
                    torrent.name,
                    seeding_cfg.completion_tag,
                )
                continue
            if (
                seeding_cfg.completion_category
                and torrent.category == seeding_cfg.completion_category
            ):
                logger.debug(
                    "Skipping torrent '%s' with completion category '%s'",
                    torrent.name,
                    seeding_cfg.completion_category,
                )
                continue

            # Reconcile client path with local mount
            local_path = self.config.translate_path(torrent.content_path)
            if not local_path.exists():
                fallback = self.config.translate_path(torrent.save_path) / torrent.name
                if fallback.exists():
                    local_path = fallback
                else:
                    logger.warning(
                        "Torrent payload for '%s' could not be resolved at %s or %s.",
                        torrent.name,
                        local_path,
                        fallback,
                    )
                    continue

            self.processed_torrents.append(torrent)
            is_dir = local_path.is_dir()
            mtime = local_path.stat().st_mtime if local_path.exists() else time.time()

            staging_dest = staging_path / torrent.name

            if dry_run:
                if staging_dest.exists():
                    verify_res = self.verifier.verify_item(
                        source_path=local_path, target_path=staging_dest
                    )
                    if verify_res.can_resume:
                        logger.info(
                            "[DRY-RUN] Staged item '%s' matches source (%d bytes saved)",
                            torrent.name,
                            verify_res.bytes_saved,
                        )
                        self.verifier.summary.items_resumed += 1
                        self.verifier.summary.bytes_saved += verify_res.bytes_saved
                    else:
                        logger.warning(
                            "[DRY-RUN] Staged item '%s' corrupted (%s); would purge and restart",
                            torrent.name,
                            verify_res.overall_status.value,
                        )
                        self.verifier.summary.items_purged += 1
                logger.info("[DRY-RUN] Discovered torrent payload: %s", local_path)
                yield DiscoveredItem(
                    source_path=local_path,
                    file_size=torrent.total_size,
                    modified_time=mtime,
                    is_directory=is_dir,
                )
                continue

            # Live copy into staging
            staging_path.mkdir(parents=True, exist_ok=True)

            if staging_dest.exists():
                verify_res = self.verifier.verify_item(
                    source_path=local_path, target_path=staging_dest
                )
                if verify_res.can_resume:
                    logger.info(
                        "Staged item '%s' verified matching; resuming without re-copying (%d bytes saved)",
                        torrent.name,
                        verify_res.bytes_saved,
                    )
                    self.verifier.summary.items_resumed += 1
                    self.verifier.summary.bytes_saved += verify_res.bytes_saved
                    yield DiscoveredItem(
                        source_path=staging_dest,
                        file_size=torrent.total_size,
                        modified_time=mtime,
                        is_directory=is_dir,
                    )
                    continue
                else:
                    logger.warning(
                        "Corrupted staged candidate '%s' detected (%s); purging and restarting",
                        torrent.name,
                        verify_res.overall_status.value,
                    )
                    self.verifier.purge_item(
                        staging_dest, allowed_parent_roots=[staging_path], dry_run=False
                    )
                    self.verifier.summary.items_purged += 1

            try:
                self.transfer_executor.copy(local_path, staging_dest)

                logger.info(
                    "Copied torrent payload '%s' to staging: %s", torrent.name, staging_dest
                )
                yield DiscoveredItem(
                    source_path=staging_dest,
                    file_size=torrent.total_size,
                    modified_time=mtime,
                    is_directory=is_dir,
                )
            except Exception as e:
                logger.error("Failed to copy torrent '%s' to staging: %s", torrent.name, e)


default_registry.register_input("torrent", TorrentInputPlugin)
