"""The queue alert, run through promtool in a container. Skipped without Docker."""
import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
RULE = ROOT / "monitoring/queue-rule.yaml"
IMAGE = os.environ.get("PROM_IMAGE", "prom/prometheus:v3.7.3")

WAITING = 'vllm:num_requests_waiting{namespace="week7",service="%s",pod="%s"}'
SERIES = {
    WAITING % ("vllm-chat", "a"): "3 3 3 3 0",
    WAITING % ("vllm-chat", "b"): "2 3 3 3 0",
    WAITING % ("vllm-small", "c"): "20 20 20 20 20",
}


def load():
    return yaml.safe_load(RULE.read_text())


def promtool(tmp_path, groups):
    if subprocess.run(["docker", "info"], capture_output=True).returncode:
        pytest.skip("needs Docker")
    alert = load()["spec"]["groups"][0]["rules"][0]
    firing = [{"exp_labels": alert["labels"], "exp_annotations": alert["annotations"]}]
    checks = [{"eval_time": f"{m}m", "alertname": "ChatQueueSustained",
               "exp_alerts": firing if m == 3 else []} for m in range(5)]
    test = {"rule_files": ["rules.yml"], "evaluation_interval": "1m", "tests": [{
        "interval": "1m", "alert_rule_test": checks,
        "input_series": [{"series": s, "values": v} for s, v in SERIES.items()]}]}
    # JSON is valid YAML
    (tmp_path / "rules.yml").write_text(json.dumps({"groups": groups}))
    (tmp_path / "test.yml").write_text(json.dumps(test))
    return subprocess.run(
        ["docker", "run", "--rm", "--network=none", "--user", f"{os.getuid()}:{os.getgid()}",
         "-v", f"{tmp_path}:/rules:ro", "--entrypoint", "promtool", IMAGE,
         "test", "rules", "/rules/test.yml"], capture_output=True, text=True)


def test_fires_once_six_have_waited_two_minutes(tmp_path):
    p = promtool(tmp_path, load()["spec"]["groups"])
    assert p.returncode == 0, p.stdout + p.stderr


@pytest.mark.parametrize("field, old, new", [
    ("expr", "> 5", "> 50"),
    ("expr", "> 5", ">= 5"),
    ("expr", "sum(", "max("),
    ("expr", ',service="vllm-chat"', ""),
    ("for", "2m", "1m"),
    ("for", "2m", "3m"),
])
def test_a_wrong_rule_is_caught(tmp_path, field, old, new):
    groups = load()["spec"]["groups"]
    rule = groups[0]["rules"][0]
    assert old in rule[field]
    rule[field] = rule[field].replace(old, new)
    p = promtool(tmp_path, groups)
    assert p.returncode == 1 and "FAILED" in p.stdout + p.stderr, p.stdout + p.stderr


def test_it_watches_what_the_autoscaler_watches():
    p = subprocess.run(["helm", "template", "vllm-chat", "charts/vllm", "-n", "week7",
                        "-f", "lab/values/chat-cpu.yaml", "-f", "lab/values/autoscale.yaml"],
                       cwd=ROOT, capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    scaler = next(d for d in yaml.safe_load_all(p.stdout) if d and d["kind"] == "ScaledObject")
    queue = scaler["spec"]["triggers"][0]["metadata"]
    assert load()["spec"]["groups"][0]["rules"][0]["expr"] == f'{queue["query"]} > {queue["threshold"]}'


def test_prometheus_will_pick_it_up():
    monitors = list(yaml.safe_load_all((ROOT / "monitoring/servicemonitors.yaml").read_text()))
    for key in ("namespace", "labels"):
        assert load()["metadata"][key] == monitors[0]["metadata"][key]
