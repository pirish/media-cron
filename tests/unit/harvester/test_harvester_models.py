"""Unit tests for Media-Harvester integration config models, validation, and telemetry."""

from __future__ import annotations

from pathlib import Path

import pytest

from media_cron.config import MediaCronConfig
from media_cron.harvester.models import (
    AdhocHandoffMode,
    HarvesterBatchSummary,
    HarvesterConfigError,
    HarvesterInstanceConfig,
    HarvesterIntegrationConfig,
    HarvesterListenerConfig,
    PathPrefixMapping,
)


def test_harvester_disabled_by_default():
    cfg = MediaCronConfig()
    assert cfg.harvester.enabled is False
    assert cfg.harvester.instances == []
    assert cfg.paths.cache_dir == Path.home() / ".media-cron" / "cache"


def test_paths_cache_dir_yaml_and_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("paths:\n  cache_dir: /custom/cache\n", encoding="utf-8")
    cfg = MediaCronConfig.load(config_path=cfg_file)
    assert cfg.paths.cache_dir == Path("/custom/cache")

    monkeypatch.setenv("MEDIA_CRON_CACHE_DIR", "/env/cache")
    cfg2 = MediaCronConfig.load(config_path=cfg_file)
    assert cfg2.paths.cache_dir == Path("/env/cache")


def test_single_instance_shorthand_and_repr_redaction(tmp_path: Path):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
harvester:
  enabled: true
  worker_id: "worker-01"
  url: "http://harvester:8989/"
  api_key: "mh_live_supersecret123"
  timeout_seconds: 15.0
  max_jobs_per_run: 5
  lease_seconds: 600
  verify_tls: false
  path_mappings:
    - harvester_prefix: "/downloads"
      local_prefix: "/data/downloads"
  deconfliction:
    enabled: true
    cache_ttl_seconds: 1800
    fail_closed: true
  adhoc_handoff:
    mode: "staged_for_import"
    handoff_dir: "/data/handoff"
    per_media_mode:
      music: "disabled"
    escalate_review_items: true
  outbox:
    max_age_hours: 72
  listener:
    webhook_secret: "whsec_topsecret456"
""",
        encoding="utf-8",
    )
    cfg = MediaCronConfig.load(config_path=cfg_file)
    h = cfg.harvester
    assert h.enabled is True
    assert h.worker_id == "worker-01"
    assert len(h.instances) == 1
    inst = h.instances[0]
    assert inst.id == "default"
    assert inst.url == "http://harvester:8989"
    assert inst.api_key == "mh_live_supersecret123"
    assert inst.verify_tls is False
    assert inst.timeout_seconds == 15.0
    assert h.adhoc_handoff.mode == AdhocHandoffMode.STAGED_FOR_IMPORT
    assert h.adhoc_handoff.handoff_dir == Path("/data/handoff")
    assert h.adhoc_handoff.per_media_mode == {"music": AdhocHandoffMode.DISABLED}
    assert h.listener.host == "127.0.0.1"
    assert h.listener.port == 8990
    assert "mh_live_supersecret123" not in repr(inst)
    assert "whsec_topsecret456" not in repr(h.listener)
    assert "***REDACTED***" in repr(inst)
    assert "***REDACTED***" in repr(h.listener)


def test_single_and_multi_instance_conflict_raises(tmp_path: Path):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
harvester:
  enabled: true
  url: "http://single:8989"
  api_key: "key1"
  instances:
    - id: "movies"
      url: "http://movies:8989"
      api_key: "key2"
""",
        encoding="utf-8",
    )
    with pytest.raises(HarvesterConfigError):
        MediaCronConfig.load(config_path=cfg_file)


def test_env_var_placeholder_expansion_and_missing_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
harvester:
  enabled: true
  instances:
    - id: "harvester-movies"
      url: "http://harvester-movies:8989"
      api_key: "${HARVESTER_MOVIES_API_KEY}"
      media_types: ["movies"]
  listener:
    webhook_secret: "${HARVESTER_WH_SECRET}"
""",
        encoding="utf-8",
    )
    monkeypatch.delenv("HARVESTER_MOVIES_API_KEY", raising=False)
    monkeypatch.delenv("HARVESTER_WH_SECRET", raising=False)
    with pytest.raises(HarvesterConfigError, match="HARVESTER_MOVIES_API_KEY"):
        MediaCronConfig.load(config_path=cfg_file)

    monkeypatch.setenv("HARVESTER_MOVIES_API_KEY", "mh_movies_secret")
    monkeypatch.setenv("HARVESTER_WH_SECRET", "whsec_fleet_secret")
    cfg = MediaCronConfig.load(config_path=cfg_file)
    assert cfg.harvester.instances[0].api_key == "mh_movies_secret"
    assert cfg.harvester.listener.webhook_secret == "whsec_fleet_secret"


def test_harvester_env_overrides(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MEDIA_CRON_HARVESTER_ENABLED", "true")
    monkeypatch.setenv("MEDIA_CRON_HARVESTER_URL", "https://mh.example.com:8989")
    monkeypatch.setenv("MEDIA_CRON_HARVESTER_API_KEY", "mh_env_key")
    monkeypatch.setenv("MEDIA_CRON_HARVESTER_WORKER_ID", "env-worker")
    monkeypatch.setenv("MEDIA_CRON_HARVESTER_TIMEOUT_SECONDS", "45.5")
    monkeypatch.setenv("MEDIA_CRON_HARVESTER_MAX_JOBS", "20")
    monkeypatch.setenv("MEDIA_CRON_HARVESTER_ADHOC_MODE", "already_organized")
    monkeypatch.setenv("MEDIA_CRON_HARVESTER_HANDOFF_DIR", "/tmp/custom-handoff")
    monkeypatch.setenv("MEDIA_CRON_HARVESTER_FAIL_CLOSED", "false")
    monkeypatch.setenv("MEDIA_CRON_HARVESTER_LISTEN_HOST", "0.0.0.0")
    monkeypatch.setenv("MEDIA_CRON_HARVESTER_LISTEN_PORT", "9001")
    monkeypatch.setenv("MEDIA_CRON_HARVESTER_WEBHOOK_SECRET", "whsec_env")
    monkeypatch.setenv("MEDIA_CRON_HARVESTER_POLL_INTERVAL", "120")

    cfg = MediaCronConfig.load(config_path=Path("/nonexistent/config.yaml"))
    h = cfg.harvester
    assert h.enabled is True
    assert h.worker_id == "env-worker"
    assert h.max_jobs_per_run == 20
    assert h.instances[0].url == "https://mh.example.com:8989"
    assert h.instances[0].api_key == "mh_env_key"
    assert h.instances[0].timeout_seconds == 45.5
    assert h.adhoc_handoff.mode == AdhocHandoffMode.ALREADY_ORGANIZED
    assert h.adhoc_handoff.handoff_dir == Path("/tmp/custom-handoff")
    assert h.deconfliction.fail_closed is False
    assert h.listener.host == "0.0.0.0"
    assert h.listener.port == 9001
    assert h.listener.webhook_secret == "whsec_env"
    assert h.listener.poll_interval_seconds == 120


def test_validation_invariants():
    with pytest.raises(HarvesterConfigError):
        HarvesterInstanceConfig(id="a", url="ftp://invalid", api_key="k")
    with pytest.raises(HarvesterConfigError):
        HarvesterListenerConfig(port=70000)
    with pytest.raises(HarvesterConfigError):
        HarvesterIntegrationConfig(enabled=True, instances=[])
    with pytest.raises(HarvesterConfigError):
        PathPrefixMapping(harvester_prefix="", local_prefix="/data")


def test_batch_summary_serialization():
    s = HarvesterBatchSummary(
        enabled=True,
        instances_contacted=2,
        instances_unreachable=1,
        jobs_claimed=4,
        jobs_completed=3,
        jobs_failed=1,
        leases_lost=1,
        torrents_skipped_deconfliction=12,
        adhoc_items_submitted=2,
        review_events_escalated=1,
        outbox_replayed=3,
        outbox_pending=1,
        outbox_expired=2,
        media_server_rescans_suppressed=3,
    )
    d = s.to_dict()
    assert d["instances_contacted"] == 2
    assert d["outbox_expired"] == 2
    assert d["media_server_rescans_suppressed"] == 3
