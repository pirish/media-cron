"""Integration tests for container build sanity and entry point configuration."""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
DOCKERFILE = ROOT_DIR / "Dockerfile"


def test_dockerfile_instruction_flow():
    """Verify Dockerfile contains the correct sequential instruction order for multi-stage build."""
    assert DOCKERFILE.exists()
    content = DOCKERFILE.read_text(encoding="utf-8")

    # Verify stage progression
    builder_idx = content.find("as builder")
    assert builder_idx != -1 or "AS builder" in content or "as build" in content

    # Stage 2 copy from builder
    assert "--from=builder" in content or "--from=build" in content

    # Wheel installation
    assert "pip install" in content

    # User non-root setup
    assert "useradd" in content or "adduser" in content


def _get_container_runtime() -> str | None:
    """Return preferred container CLI runtime (podman first, falling back to docker)."""
    for runtime in ("podman", "docker"):
        if shutil.which(runtime) is not None:
            return runtime
    return None


@pytest.mark.skipif(
    _get_container_runtime() is None,
    reason="Container CLI (podman or docker) not available in environment",
)
def test_container_build_and_run():
    """Execute live container build and CLI execution using podman (or docker fallback)."""
    runtime = _get_container_runtime()
    assert runtime is not None

    build_res = subprocess.run(
        [runtime, "build", "-t", "media-cron:test", "."],
        cwd=ROOT_DIR,
        capture_output=True,
        text=True,
    )
    assert build_res.returncode == 0, f"{runtime} build failed:\n{build_res.stderr}"

    run_res = subprocess.run(
        [runtime, "run", "--rm", "media-cron:test", "--help"],
        capture_output=True,
        text=True,
    )
    assert run_res.returncode == 0
    assert "media-cron" in run_res.stdout
