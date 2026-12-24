"""Integration tests for Helm chart linting, templating, and packaging."""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
CHART_DIR = ROOT_DIR / "charts" / "media-cron"


@pytest.fixture(autouse=True)
def require_helm():
    if not shutil.which("helm"):
        pytest.skip("Helm binary not found on PATH")


def test_helm_lint():
    """Verify that helm lint passes with 0 errors."""
    assert CHART_DIR.exists()
    res = subprocess.run(
        ["helm", "lint", str(CHART_DIR)],
        cwd=ROOT_DIR,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"Helm lint failed:\n{res.stderr}\n{res.stdout}"


def test_helm_template_default_cronjob():
    """Verify default values render a valid batch/v1 CronJob resource."""
    res = subprocess.run(
        ["helm", "template", "test-cron", str(CHART_DIR)],
        cwd=ROOT_DIR,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"Helm template failed:\n{res.stderr}\n{res.stdout}"
    manifest = res.stdout
    assert "kind: CronJob" in manifest
    assert "schedule:" in manifest
    assert "/data" in manifest
    assert "kind: Deployment" not in manifest
    assert "kind: CronWorkflow" not in manifest


def test_helm_template_deployment_mode():
    """Verify setting workloadType=Deployment renders an apps/v1 Deployment resource."""
    res = subprocess.run(
        ["helm", "template", "test-deploy", str(CHART_DIR), "--set", "workloadType=Deployment"],
        cwd=ROOT_DIR,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"Helm template failed:\n{res.stderr}\n{res.stdout}"
    manifest = res.stdout
    assert "kind: Deployment" in manifest
    assert "kind: CronJob" not in manifest
    assert "kind: CronWorkflow" not in manifest


def test_helm_template_cronworkflow_mode():
    """Verify setting workloadType=CronWorkflow renders an argoproj.io/v1alpha1 CronWorkflow."""
    res = subprocess.run(
        [
            "helm",
            "template",
            "test-argo",
            str(CHART_DIR),
            "--set",
            "workloadType=CronWorkflow",
        ],
        cwd=ROOT_DIR,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"Helm template failed:\n{res.stderr}\n{res.stdout}"
    manifest = res.stdout
    assert "kind: CronWorkflow" in manifest
    assert "kind: CronJob" not in manifest
    assert "kind: Deployment" not in manifest

    docs = [d for d in yaml.safe_load_all(manifest) if d]
    cw_docs = [d for d in docs if d.get("kind") == "CronWorkflow"]
    assert len(cw_docs) == 1
    cw = cw_docs[0]

    assert cw["apiVersion"] == "argoproj.io/v1alpha1"
    spec = cw["spec"]
    assert spec["schedule"] == "0 2 * * *"
    assert spec["concurrencyPolicy"] == "Forbid"
    assert spec["successfulJobsHistoryLimit"] == 3
    assert spec["failedJobsHistoryLimit"] == 1
    assert spec["startingDeadlineSeconds"] == 600
    assert spec["suspend"] is False

    wf_spec = spec["workflowSpec"]
    assert wf_spec["entrypoint"] == "media-cron"
    assert wf_spec["securityContext"]["runAsUser"] == 10001
    assert wf_spec["podMetadata"]["labels"]["app.kubernetes.io/name"] == "media-cron"
    assert len(wf_spec["templates"]) == 1

    container = wf_spec["templates"][0]["container"]
    assert container["command"] == ["media-cron"]
    assert container["args"] == ["organize"]
    mount_paths = {m["mountPath"] for m in container["volumeMounts"]}
    assert "/data" in mount_paths
    assert "/cache" in mount_paths


def test_helm_template_cronworkflow_options():
    """Verify Argo-specific CronWorkflow options render accurately."""
    res = subprocess.run(
        [
            "helm",
            "template",
            "test-argo",
            str(CHART_DIR),
            "--set",
            "workloadType=CronWorkflow",
            "--set",
            "cronworkflow.schedules[0]=0 2 * * *",
            "--set",
            "cronworkflow.schedules[1]=0 14 * * *",
            "--set",
            "cronworkflow.timezone=America/New_York",
            "--set",
            "cronworkflow.suspend=true",
            "--set",
            "cronworkflow.activeDeadlineSeconds=3600",
            "--set",
            "cronworkflow.ttlStrategy.secondsAfterSuccess=1800",
            "--set",
            "cronworkflow.podGC.strategy=OnPodCompletion",
            "--set",
            "cronworkflow.retryStrategy.limit=2",
            "--set",
            "cronworkflow.workflowMetadata.labels.team=media",
            "--set",
            "cronworkflow.workflowMetadata.annotations.owner=ops",
            "--set",
            "envFromSecret=media-cron-secrets",
            "--set",
            "persistence.config.enabled=true",
            "--set",
            "persistence.config.existingConfigMap=media-cron-config",
        ],
        cwd=ROOT_DIR,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"Helm template failed:\n{res.stderr}\n{res.stdout}"
    docs = [d for d in yaml.safe_load_all(res.stdout) if d]
    cw = next(d for d in docs if d.get("kind") == "CronWorkflow")

    spec = cw["spec"]
    assert "schedule" not in spec
    assert spec["schedules"] == ["0 2 * * *", "0 14 * * *"]
    assert spec["timezone"] == "America/New_York"
    assert spec["suspend"] is True
    assert spec["workflowMetadata"]["labels"]["team"] == "media"
    assert spec["workflowMetadata"]["annotations"]["owner"] == "ops"

    wf_spec = spec["workflowSpec"]
    assert wf_spec["activeDeadlineSeconds"] == 3600
    assert wf_spec["ttlStrategy"] == {"secondsAfterSuccess": 1800}
    assert wf_spec["podGC"] == {"strategy": "OnPodCompletion"}
    assert wf_spec["templates"][0]["retryStrategy"] == {"limit": 2}

    container = wf_spec["templates"][0]["container"]
    assert container["envFrom"] == [{"secretRef": {"name": "media-cron-secrets"}}]
    mount_paths = {m["mountPath"] for m in container["volumeMounts"]}
    assert "/config" in mount_paths


def test_helm_template_configmap_mount():
    """Verify persistence.config mounts a configMap volume when enabled."""
    res = subprocess.run(
        [
            "helm",
            "template",
            "test-cron",
            str(CHART_DIR),
            "--set",
            "persistence.config.enabled=true",
            "--set",
            "persistence.config.existingConfigMap=media-cron-config",
        ],
        cwd=ROOT_DIR,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"Helm template failed:\n{res.stderr}\n{res.stdout}"
    manifest = res.stdout
    assert "mountPath: /config" in manifest
    assert "name: config" in manifest
    assert "configMap:" in manifest
    assert "name: media-cron-config" in manifest


def test_helm_template_pvc_config_mount():
    """Verify persistence.config mounts a PVC volume when existingClaim is specified."""
    res = subprocess.run(
        [
            "helm",
            "template",
            "test-cron",
            str(CHART_DIR),
            "--set",
            "persistence.config.enabled=true",
            "--set",
            "persistence.config.existingClaim=my-config-pvc",
        ],
        cwd=ROOT_DIR,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"Helm template failed:\n{res.stderr}\n{res.stdout}"
    manifest = res.stdout
    assert "mountPath: /config" in manifest
    assert "persistentVolumeClaim:" in manifest
    assert "claimName: my-config-pvc" in manifest


def test_helm_package(tmp_path):
    """Verify that helm package succeeds and produces a chart archive."""
    res = subprocess.run(
        ["helm", "package", str(CHART_DIR), "-d", str(tmp_path)],
        cwd=ROOT_DIR,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"Helm package failed:\n{res.stderr}\n{res.stdout}"
    packages = list(tmp_path.glob("media-cron-*.tgz"))
    assert len(packages) == 1, f"Expected 1 packaged chart, found {len(packages)}"
