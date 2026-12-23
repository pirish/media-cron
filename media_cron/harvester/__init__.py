"""Media-Harvester integration & delegated worker subsystem."""

from media_cron.harvester.client import HarvesterHttpClient
from media_cron.harvester.deconfliction import DeconflictionManager
from media_cron.harvester.listener import (
    HarvesterWebhookServer,
    SingleFlightDrainCoordinator,
    compute_webhook_signature,
    run_polling_worker,
)
from media_cron.harvester.models import (
    PROTOCOL_VERSION,
    AdhocHandoffMode,
    CallbackOutboxEntry,
    DeconflictionSnapshot,
    DelegatedFailureCode,
    DelegatedFileMapping,
    DelegatedJobContext,
    DelegatedJobDirectives,
    HandshakeResult,
    HarvesterAdhocConfig,
    HarvesterBatchSummary,
    HarvesterConfigError,
    HarvesterConnectionError,
    HarvesterDeconflictionConfig,
    HarvesterError,
    HarvesterHttpError,
    HarvesterInstanceConfig,
    HarvesterIntegrationConfig,
    HarvesterLeaseLostError,
    HarvesterListenerConfig,
    HarvesterOutboxConfig,
    HarvesterProtocolMismatchError,
    PathPrefixMapping,
    PathTraversalError,
    UpgradeExistingFile,
)
from media_cron.harvester.outbox import DurableOutbox, OutboxDrainResult
from media_cron.harvester.paths import PathTranslator


def __getattr__(name: str):
    if name == "HarvesterCoordinator":
        from media_cron.harvester.coordinator import HarvesterCoordinator

        return HarvesterCoordinator
    if name in ("DelegatedJobExecutor", "DelegatedJobOutcome", "LeaseHeartbeatWorker"):
        from media_cron.harvester import executor

        return getattr(executor, name)
    if name in ("AdhocHandoffManager", "AdhocHandoffResult"):
        from media_cron.harvester import handoff

        return getattr(handoff, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "PROTOCOL_VERSION",
    "AdhocHandoffManager",
    "AdhocHandoffMode",
    "AdhocHandoffResult",
    "CallbackOutboxEntry",
    "DeconflictionManager",
    "DeconflictionSnapshot",
    "DelegatedFailureCode",
    "DelegatedFileMapping",
    "DelegatedJobContext",
    "DelegatedJobDirectives",
    "DelegatedJobExecutor",
    "DelegatedJobOutcome",
    "DurableOutbox",
    "HandshakeResult",
    "HarvesterAdhocConfig",
    "HarvesterBatchSummary",
    "HarvesterConfigError",
    "HarvesterConnectionError",
    "HarvesterCoordinator",
    "HarvesterDeconflictionConfig",
    "HarvesterError",
    "HarvesterHttpClient",
    "HarvesterHttpError",
    "HarvesterInstanceConfig",
    "HarvesterIntegrationConfig",
    "HarvesterLeaseLostError",
    "HarvesterListenerConfig",
    "HarvesterOutboxConfig",
    "HarvesterProtocolMismatchError",
    "HarvesterWebhookServer",
    "LeaseHeartbeatWorker",
    "OutboxDrainResult",
    "PathPrefixMapping",
    "PathTranslator",
    "PathTraversalError",
    "SingleFlightDrainCoordinator",
    "UpgradeExistingFile",
    "compute_webhook_signature",
    "run_polling_worker",
]
