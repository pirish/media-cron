"""Zero-dependency stdlib HTTP client for Media-Harvester Integration Protocol v1."""

from __future__ import annotations

import json
import logging
import ssl
import time
import urllib.error
import urllib.request
from typing import Any

from media_cron.harvester.models import (
    PROTOCOL_VERSION,
    HandshakeResult,
    HarvesterConnectionError,
    HarvesterHttpError,
    HarvesterInstanceConfig,
    HarvesterLeaseLostError,
    HarvesterProtocolMismatchError,
)

logger = logging.getLogger(__name__)

API_PREFIX = "/api/v1/integrations/media-cron"
RETRYABLE_STATUS_CODES = {429, 502, 503, 504}


class HarvesterHttpClient:
    """Protocol v1 REST client built strictly on Python stdlib urllib.request."""

    def __init__(
        self,
        instance: HarvesterInstanceConfig,
        *,
        app_version: str = "0.4.0",
        backoff_base: float = 0.5,
    ) -> None:
        self.instance = instance
        self.app_version = app_version
        self.backoff_base = backoff_base
        self._ssl_context = (
            ssl.create_default_context()
            if instance.verify_tls
            else ssl._create_unverified_context()
        )

    def _build_headers(self, has_body: bool) -> dict[str, str]:
        headers = {
            "X-Api-Key": self.instance.api_key,
            "X-Integration-Protocol": str(PROTOCOL_VERSION),
            "User-Agent": f"media-cron/{self.app_version}",
            "Accept": "application/json",
        }
        if has_body:
            headers["Content-Type"] = "application/json"
        return headers

    def request_json(
        self,
        method: str,
        endpoint: str,
        payload: dict[str, Any] | None = None,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Executes an HTTP request with exponential backoff retries on transient failures."""
        if not endpoint.startswith("/"):
            endpoint = "/" + endpoint
        url = f"{self.instance.url}{endpoint}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = self._build_headers(has_body=data is not None)
        if extra_headers:
            headers.update(extra_headers)

        max_attempts = max(1, self.instance.max_retries + 1)
        last_exc: Exception | None = None

        for attempt in range(1, max_attempts + 1):
            req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
            try:
                with urllib.request.urlopen(
                    req,
                    timeout=self.instance.timeout_seconds,
                    context=self._ssl_context,
                ) as resp:
                    status = int(resp.getcode() or 200)
                    raw = resp.read().decode("utf-8", errors="replace").strip()
                    parsed = json.loads(raw) if raw else {}
                    return status, parsed if isinstance(parsed, dict) else {"data": parsed}
            except urllib.error.HTTPError as err:
                status = int(err.code)
                raw_body = ""
                try:
                    raw_body = err.read().decode("utf-8", errors="replace").strip()
                except Exception:
                    pass

                if status == 426:
                    raise HarvesterProtocolMismatchError(
                        f"Media-Harvester instance '{self.instance.id}' rejected integration "
                        f"protocol v{PROTOCOL_VERSION} (HTTP 426 Upgrade Required): {raw_body}"
                    ) from err

                if status == 409:
                    raise HarvesterLeaseLostError(
                        f"Lease conflict (HTTP 409) from '{self.instance.id}' on {endpoint}: {raw_body}"
                    ) from err

                if status in RETRYABLE_STATUS_CODES and attempt < max_attempts:
                    delay = min(8.0, self.backoff_base * (2 ** (attempt - 1)))
                    logger.warning(
                        "Transient HTTP %d from Harvester '%s' (%s), retrying in %.2fs (%d/%d)",
                        status,
                        self.instance.id,
                        endpoint,
                        delay,
                        attempt,
                        max_attempts,
                    )
                    time.sleep(delay)
                    last_exc = HarvesterHttpError(status, raw_body or str(err), endpoint, raw_body)
                    continue

                raise HarvesterHttpError(
                    status_code=status,
                    message=raw_body or str(err.reason),
                    endpoint=endpoint,
                    body=raw_body,
                ) from err
            except (urllib.error.URLError, TimeoutError, OSError) as err:
                last_exc = HarvesterConnectionError(
                    f"Failed to reach Media-Harvester '{self.instance.id}' at {url}: {err}"
                )
                if attempt < max_attempts:
                    delay = min(8.0, self.backoff_base * (2 ** (attempt - 1)))
                    logger.warning(
                        "Connection error reaching Harvester '%s' (%s), retrying in %.2fs (%d/%d)",
                        self.instance.id,
                        endpoint,
                        delay,
                        attempt,
                        max_attempts,
                    )
                    time.sleep(delay)
                    continue
                raise last_exc from err

        if last_exc is not None:
            raise last_exc
        raise HarvesterConnectionError(f"Request to {url} failed after {max_attempts} attempts")

    def handshake(self) -> HandshakeResult:
        _, data = self.request_json("GET", f"{API_PREFIX}/handshake")
        result = HandshakeResult.from_dict(data)
        if result.protocol_version and result.protocol_version != PROTOCOL_VERSION:
            raise HarvesterProtocolMismatchError(
                f"Incompatible Media-Harvester protocol version: expected {PROTOCOL_VERSION}, "
                f"server reported {result.protocol_version}"
            )
        return result

    def send_worker_heartbeat(self, payload: dict[str, Any]) -> dict[str, Any]:
        _, data = self.request_json("POST", f"{API_PREFIX}/workers/heartbeat", payload)
        return data

    def get_managed_downloads(self) -> dict[str, Any]:
        _, data = self.request_json("GET", f"{API_PREFIX}/managed-downloads")
        return data

    def claim_jobs(
        self,
        worker_id: str,
        *,
        max_jobs: int = 10,
        lease_seconds: int = 900,
        media_types: list[str] | None = None,
        dry_run: bool = False,
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "worker_id": worker_id,
            "max_jobs": max_jobs,
            "lease_seconds": lease_seconds,
            "dry_run": dry_run,
        }
        if media_types:
            payload["media_types"] = list(media_types)
        _, data = self.request_json("POST", f"{API_PREFIX}/jobs/claim", payload)
        jobs = data.get("jobs", [])
        return list(jobs) if isinstance(jobs, list) else []

    def heartbeat_job(
        self,
        job_id: str,
        lease_token: str,
        *,
        progress_bytes: int | None = None,
        total_bytes: int | None = None,
        stage: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"lease_token": lease_token}
        if progress_bytes is not None:
            payload["progress_bytes"] = progress_bytes
        if total_bytes is not None:
            payload["total_bytes"] = total_bytes
        if stage:
            payload["stage"] = stage
        _, data = self.request_json("POST", f"{API_PREFIX}/jobs/{job_id}/heartbeat", payload)
        return data

    def complete_job(self, job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        _, data = self.request_json("POST", f"{API_PREFIX}/jobs/{job_id}/complete", payload)
        return data

    def fail_job(self, job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        _, data = self.request_json("POST", f"{API_PREFIX}/jobs/{job_id}/fail", payload)
        return data

    def submit_adhoc_intake(self, payload: dict[str, Any]) -> dict[str, Any]:
        _, data = self.request_json("POST", f"{API_PREFIX}/adhoc-intake", payload)
        return data

    def submit_review_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        _, data = self.request_json("POST", f"{API_PREFIX}/review-events", payload)
        return data

    def sync_review_status(self, review_item_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        _, data = self.request_json(
            "POST", f"{API_PREFIX}/review-events/{review_item_id}/status", payload
        )
        return data
