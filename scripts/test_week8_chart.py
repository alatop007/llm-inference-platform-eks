import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def render(*extra):
    return subprocess.run(["helm", "template", "vllm-small", "charts/vllm", "-f",
                           "lab/values/small-cpu.yaml", *extra], cwd=ROOT, capture_output=True, text=True)


def test_autoscaling_is_off_by_default():
    out = render().stdout
    assert "replicas: 1" in out and "ScaledObject" not in out and "--max-num-seqs" not in out


def test_autoscaling_needs_a_cap_on_running_requests():
    p = render("--set", "autoscale.enabled=true")
    assert p.returncode != 0 and "maxSeqs" in p.stderr


def test_autoscaled_release():
    p = render("-f", "lab/values/autoscale.yaml")
    assert p.returncode == 0, p.stderr
    out = p.stdout
    assert '- --max-num-seqs\n            - "8"' in out
    # KEDA owns the count, or every helm upgrade would reset it.
    assert "replicas:" not in out.replace("maxReplicas", "")
    assert out.count('ignoreNullValues: "false"') == 2
    assert "stabilizationWindowSeconds: 60" in out and "cooldownPeriod" not in out
    dashboard = json.dumps(json.loads((ROOT / "monitoring/inference.json").read_text()))
    for metric in ("vllm:num_requests_waiting", "vllm:kv_cache_usage_perc"):
        assert metric in out and metric in dashboard


def test_every_answer_names_its_pod():
    out = render().stdout
    assert "--fingerprint-mode\n            - custom\n            - --fingerprint-value\n            - $(POD_NAME)" in out
    assert "{name: POD_NAME, valueFrom: {fieldRef: {fieldPath: metadata.name}}}" in out


@pytest.mark.parametrize("name", ["max", "queue", "kv"])
def test_values_reach_the_scaled_object(name):
    value = {"max": "3", "queue": "7", "kv": "0.91"}[name]
    p = render("-f", "lab/values/autoscale.yaml", "--set", f"autoscale.{name}={value}")
    field = {"max": "maxReplicaCount: 3", "queue": 'threshold: "7"', "kv": 'threshold: "0.91"'}[name]
    assert field in p.stdout
