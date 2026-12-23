"""Optional stdlib webhook listener and continuous polling worker for Media-Harvester push triggers."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import signal
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from media_cron.harvester.models import HarvesterConfigError, HarvesterListenerConfig

logger = logging.getLogger(__name__)


def compute_webhook_signature(secret: str, timestamp: str, raw_body: bytes) -> str:
    """Computes the Protocol v1 HMAC-SHA256 webhook signature header value."""
    signed_payload = f"{timestamp}.".encode() + raw_body
    digest = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


class SingleFlightDrainCoordinator:
    """Coalesces overlapping wake-up bursts into at most one queued follow-up drain cycle."""

    def __init__(
        self,
        *,
        drain_callback: Callable[[str | None], None],
        poll_interval_seconds: int = 300,
    ) -> None:
        self._drain_callback = drain_callback
        self._poll_interval = max(1, int(poll_interval_seconds))
        self._cond = threading.Condition()
        self._stop = False
        self._pending = False
        self._pending_instance: str | None = None
        self._thread: threading.Thread | None = None

    def request_drain(self, instance_id: str | None = None) -> None:
        """Signals the background worker to drain pending Harvester jobs (coalescing bursts)."""
        with self._cond:
            if self._pending and self._pending_instance != instance_id:
                # Different instances requested while queued -> drain all instances
                self._pending_instance = None
            elif not self._pending:
                self._pending_instance = instance_id
            self._pending = True
            self._cond.notify()

    def _run(self) -> None:
        while True:
            with self._cond:
                if not self._pending and not self._stop:
                    self._cond.wait(timeout=self._poll_interval)
                if self._stop:
                    return
                # Either woken by request_drain or periodic safety-net poll timeout
                target_inst = self._pending_instance if self._pending else None
                self._pending = False
                self._pending_instance = None

            try:
                self._drain_callback(target_inst)
            except Exception as err:
                logger.error("Error during Harvester drain cycle: %s", err)

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run,
            name="harvester-single-flight-drain",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        with self._cond:
            self._stop = True
            self._cond.notify_all()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)


class HarvesterWebhookServer:
    """Lightweight stdlib ThreadingHTTPServer accepting signed Media-Harvester wake-up hooks."""

    def __init__(
        self,
        *,
        config: HarvesterListenerConfig,
        worker_id: str,
        drain_callback: Callable[[str | None], None],
    ) -> None:
        if not config.webhook_secret or not config.webhook_secret.strip():
            raise HarvesterConfigError(
                "harvester.listener.webhook_secret must be non-empty when running webhook listener."
            )
        self.config = config
        self.worker_id = worker_id
        self.coordinator = SingleFlightDrainCoordinator(
            drain_callback=drain_callback,
            poll_interval_seconds=config.poll_interval_seconds,
        )
        self._server = self._build_server()
        self._http_thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    def _build_server(self) -> ThreadingHTTPServer:
        parent = self

        class WebhookHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                logger.debug("Webhook HTTP: " + format, *args)

            def _send_json(self, status: int, body: dict[str, Any]) -> None:
                encoded = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def do_GET(self) -> None:
                if self.path.rstrip("/") == "/healthz":
                    self._send_json(200, {"ok": True, "worker_id": parent.worker_id})
                    return
                self._send_json(404, {"ok": False, "error": "not_found"})

            def do_POST(self) -> None:
                if self.path.rstrip("/") != "/hooks/harvester":
                    self._send_json(404, {"ok": False, "error": "not_found"})
                    return

                raw_ts = self.headers.get("X-Harvester-Timestamp")
                raw_sig = self.headers.get("X-Harvester-Signature")
                event = self.headers.get("X-Harvester-Event")

                if not raw_ts or not raw_sig or not event:
                    self._send_json(401, {"ok": False, "error": "missing_auth_headers"})
                    return

                try:
                    ts_int = int(raw_ts.strip())
                except ValueError:
                    self._send_json(401, {"ok": False, "error": "invalid_timestamp"})
                    return

                if abs(int(time.time()) - ts_int) > parent.config.replay_window_seconds:
                    self._send_json(401, {"ok": False, "error": "timestamp_out_of_window"})
                    return

                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length) if length > 0 else b""

                expected_sig = compute_webhook_signature(
                    parent.config.webhook_secret, raw_ts.strip(), raw_body
                )
                if not hmac.compare_digest(expected_sig, raw_sig.strip()):
                    self._send_json(403, {"ok": False, "error": "invalid_signature"})
                    return

                payload: dict[str, Any] = {}
                if raw_body:
                    try:
                        parsed = json.loads(raw_body.decode("utf-8"))
                        if isinstance(parsed, dict):
                            payload = parsed
                    except json.JSONDecodeError:
                        self._send_json(400, {"ok": False, "error": "invalid_json"})
                        return

                if event == "media_cron.test":
                    self._send_json(
                        200,
                        {"ok": True, "event": "media_cron.test", "worker_id": parent.worker_id},
                    )
                    return

                if event == "media_cron.job_available":
                    inst_id = payload.get("instance_id")
                    parent.coordinator.request_drain(str(inst_id) if inst_id else None)
                    self._send_json(202, {"ok": True, "accepted": True})
                    return

                self._send_json(202, {"ok": True, "ignored": True})

        server = ThreadingHTTPServer((self.config.host, self.config.port), WebhookHandler)
        server.daemon_threads = True
        return server

    def start_background(self) -> None:
        """Starts the drain coordinator and HTTP server in background threads (for tests/embedding)."""
        self.coordinator.start()
        self._http_thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="harvester-webhook-http",
            daemon=True,
        )
        self._http_thread.start()

    def serve_forever(self, stop_event: threading.Event | None = None) -> None:
        """Runs the webhook listener until interrupted by SIGTERM/SIGINT or stop_event."""
        internal_stop = stop_event or threading.Event()
        self.start_background()

        def _handle_sig(_signum: int, _frame: Any) -> None:
            logger.info("Shutdown signal received; stopping Harvester webhook listener")
            internal_stop.set()

        prev_term = None
        prev_int = None
        is_main = threading.current_thread() is threading.main_thread()
        if is_main:
            prev_term = signal.signal(signal.SIGTERM, _handle_sig)
            prev_int = signal.signal(signal.SIGINT, _handle_sig)

        try:
            logger.info(
                "Media-Cron Harvester webhook listener running on http://%s:%d/hooks/harvester",
                self.config.host,
                self.port,
            )
            while not internal_stop.is_set():
                internal_stop.wait(timeout=0.5)
        finally:
            self.stop()
            if is_main and prev_term is not None and prev_int is not None:
                signal.signal(signal.SIGTERM, prev_term)
                signal.signal(signal.SIGINT, prev_int)

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._http_thread is not None and self._http_thread.is_alive():
            self._http_thread.join(timeout=2.0)
        self.coordinator.stop()


def run_polling_worker(
    *,
    poll_callback: Callable[[], None],
    poll_interval_seconds: int = 300,
    stop_event: threading.Event | None = None,
) -> None:
    """Continuous pull-only polling worker loop with graceful SIGTERM/SIGINT shutdown."""
    internal_stop = stop_event or threading.Event()
    interval = max(1, int(poll_interval_seconds))

    def _handle_sig(_signum: int, _frame: Any) -> None:
        logger.info(
            "Shutdown signal received; stopping Harvester polling worker after active cycle"
        )
        internal_stop.set()

    prev_term = None
    prev_int = None
    is_main = threading.current_thread() is threading.main_thread()
    if is_main:
        prev_term = signal.signal(signal.SIGTERM, _handle_sig)
        prev_int = signal.signal(signal.SIGINT, _handle_sig)

    try:
        while not internal_stop.is_set():
            try:
                poll_callback()
            except Exception as err:
                logger.error("Harvester polling worker cycle error: %s", err)
            if internal_stop.wait(timeout=interval):
                break
    finally:
        if is_main and prev_term is not None and prev_int is not None:
            signal.signal(signal.SIGTERM, prev_term)
            signal.signal(signal.SIGINT, prev_int)
