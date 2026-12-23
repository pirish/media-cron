"""Contract tests for Harvester CLI commands, exit codes, config precedence, and secret redaction."""

from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from media_cron.cli import app
from media_cron.logging import setup_logging
from media_cron.logging.models import LogDestination, LogFormat, LoggingConfig, LogLevel

runner = CliRunner()


class _SimpleHarvesterMock:
    def __init__(self, *, protocol_version: int = 1, return_426: bool = False):
        self.protocol_version = protocol_version
        self.return_426 = return_426
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def _reply(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                if parent.return_426:
                    self._reply(426, {"error": "upgrade required"})
                    return
                if self.path.endswith("/handshake"):
                    self._reply(
                        200,
                        {
                            "instance_id": "harvester-cli-test",
                            "protocol_version": parent.protocol_version,
                            "harvester_version": "0.5.0",
                            "enabled_media_types": ["movies", "books"],
                            "delegated_media_types": ["movies"],
                            "default_lease_seconds": 900,
                        },
                    )
                    return
                self._reply(404, {"error": "not found"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                if self.path.endswith("/jobs/claim"):
                    self._reply(200, {"jobs": [{"job_id": "j_pending"}]})
                    return
                self._reply(200, {"ok": True})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_harvester_test_and_status_exit_codes_and_json_output(tmp_path: Path):
    mounted_dir = tmp_path / "mounted"
    mounted_dir.mkdir()
    cache_dir = tmp_path / "cache"
    secret_key = "mh_live_TOPSECRET_KEY_98765"
    wh_secret = "whsec_TOPSECRET_WH_54321"

    srv = _SimpleHarvesterMock()
    try:
        cfg_file = tmp_path / "config.yaml"
        cfg_file.write_text(
            f"""
paths:
  staging_dir: "{tmp_path / "staging"}"
  cache_dir: "{cache_dir}"
harvester:
  enabled: true
  worker_id: "cli-worker"
  url: "{srv.url}"
  api_key: "{secret_key}"
  path_mappings:
    - harvester_prefix: "/media"
      local_prefix: "{mounted_dir}"
  listener:
    webhook_secret: "{wh_secret}"
""",
            encoding="utf-8",
        )

        # 1. harvester test -> exit 0, clean JSON, zero secrets leaked
        res = runner.invoke(
            app, ["harvester", "test", "--config", str(cfg_file), "--format", "json"]
        )
        assert res.exit_code == 0, res.output
        assert secret_key not in res.output
        assert wh_secret not in res.output
        payload = json.loads(res.stdout)
        assert payload["ok"] is True
        assert payload["instances"][0]["protocol_version"] == 1

        # 2. harvester status -> exit 0, pending_jobs == 1
        res_st = runner.invoke(
            app, ["harvester", "status", "--config", str(cfg_file), "--format", "json"]
        )
        assert res_st.exit_code == 0, res_st.output
        assert secret_key not in res_st.output
        st_payload = json.loads(res_st.stdout)
        assert st_payload["instances"][0]["reachable"] is True
        assert st_payload["instances"][0]["pending_jobs"] == 1
    finally:
        srv.close()

    # 3. Unreachable server -> harvester test exits 3
    res_down = runner.invoke(
        app, ["harvester", "test", "--config", str(cfg_file), "--format", "json"]
    )
    assert res_down.exit_code == 3


def test_harvester_test_426_exits_config_error_2(tmp_path: Path):
    srv = _SimpleHarvesterMock(return_426=True)
    try:
        cfg_file = tmp_path / "config.yaml"
        cfg_file.write_text(
            f"""
harvester:
  enabled: true
  url: "{srv.url}"
  api_key: "mh_key"
""",
            encoding="utf-8",
        )
        res = runner.invoke(
            app, ["harvester", "test", "--config", str(cfg_file), "--format", "json"]
        )
        assert res.exit_code == 2
        data = json.loads(res.stdout)
        assert data["protocol_error"] is True
    finally:
        srv.close()


def test_harvester_listen_empty_secret_exits_2(tmp_path: Path):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
harvester:
  enabled: true
  url: "http://127.0.0.1:19999"
  api_key: "mh_key"
  listener:
    webhook_secret: ""
""",
        encoding="utf-8",
    )
    res = runner.invoke(app, ["harvester", "listen", "--config", str(cfg_file)])
    assert res.exit_code == 2


def test_secret_redaction_in_rotating_log_file(tmp_path: Path):
    log_file = tmp_path / "harvester.log"
    setup_logging(
        LoggingConfig(
            level=LogLevel.DEBUG,
            destination=LogDestination.FILE,
            file_path=log_file,
            format=LogFormat.JSON,
        )
    )
    log = logging.getLogger("media_cron.harvester.test_redaction")
    log.info(
        "Connecting with X-Api-Key: mh_secret_abc123 and webhook_secret=whsec_xyz999 and X-Harvester-Signature: sha256=deadbeef"
    )
    for h in logging.getLogger("media_cron").handlers:
        h.flush()

    contents = log_file.read_text(encoding="utf-8")
    assert "mh_secret_abc123" not in contents
    assert "whsec_xyz999" not in contents
    assert "sha256=deadbeef" not in contents
    assert "***REDACTED***" in contents
