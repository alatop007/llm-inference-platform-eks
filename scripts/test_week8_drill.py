"""week8_drill.py with a fake aws, kubectl and terraform."""
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
A, B, OTHER = "i-0aaaaaaaaaaaaaaaa", "i-0bbbbbbbbbbbbbbbb", "i-0cccccccccccccccc"


def experiment(status, action="skipped", mode="skip-all"):
    return json.dumps({"experiment": {"id": "EXP1", "state": {"status": status}, "experimentOptions": {"actionsMode": mode},
                                      "actions": {"interrupt": {"state": {"status": action}}}}})


def resolved(*ids):
    return json.dumps({"resolvedTargets": [{"resourceType": "aws:ec2:spot-instance", "targetName": "one-gpu-node",
                       "targetInformation": {"arn": f"arn:aws:ec2:us-east-1:123456789012:instance/{i}"}} for i in ids]})


def nodes(*ids):
    return json.dumps({"items": [{"metadata": {"name": f"node-{i[2:5]}"}, "spec": {"providerID": f"aws:///us-east-1a/{i}"}} for i in ids]})


def pods(*on, ready="True"):
    return json.dumps({"items": [{"metadata": {"name": f"chat-{i[2:5]}"}, "spec": {"nodeName": f"node-{i[2:5]}"},
                                  "status": {"conditions": [{"type": "Ready", "status": ready}]}} for i in on]})


GOOD = {"get-caller-identity": "123456789012", "L-3819A6DF": "12.0", "describe-instances": f"{A}\t{B}", "nodes": nodes(A, B), "pods": pods(A, B),
        "start-experiment": "EXP1", "get-experiment": experiment("pending", "pending") + "\n" + experiment("completed"),
        "list-experiment-resolved-targets": resolved(A), "output": "EXT1"}


@pytest.fixture
def drill(tmp_path):
    tools, answers = tmp_path / "bin", tmp_path / "answers"
    tools.mkdir()
    answers.mkdir()
    # Each line of an answer is used once, and the last one stays.
    for tool in ("aws", "kubectl", "terraform"):
        (tools / tool).write_text(f"""#!/bin/bash
echo "{tool} $*" >> {tmp_path}/calls
for word in "$@"; do
  f={answers}/$word
  [[ -f $f ]] || continue
  head -1 "$f"
  if (( $(wc -l < "$f") > 1 )); then sed -i 1d "$f"; fi
  exit 0
done
exit 1
""")
        (tools / tool).chmod(0o755)

    def run(action, typed="INTERRUPT llm-w7\n", minutes=60, **change):
        for key, value in (GOOD | {k.replace("_", "-"): v for k, v in change.items()}).items():
            (answers / key).unlink(missing_ok=True)
            if value is not None:
                (answers / key).write_text(value + "\n")
        (tmp_path / "calls").write_text("")
        env = dict(PATH=f"{tools}:{os.environ['PATH']}", W7_CTX="fake", W7_ACCOUNT="123456789012", AWS_PROFILE="fixture", DAY=str(tmp_path),
                   W7_STOP_UTC=f"{datetime.now(timezone.utc) + timedelta(minutes=minutes):%Y-%m-%dT%H:%MZ}")
        p = subprocess.run([sys.executable, "scripts/week8_drill.py", action, "--wait", "1", "--every", "0.1"], cwd=ROOT, env=env,
                           input=typed, capture_output=True, text=True, timeout=30)
        calls = (tmp_path / "calls").read_text()
        fired = [c for c in calls.splitlines() if "start-experiment" in c and "skip-all" not in c]
        return p.returncode, p.stdout + p.stderr, fired
    run.folder = tmp_path
    return run


def test_dry_run_interrupts_nothing(drill):
    code, out, fired = drill("preview")
    assert code == 0 and "Dry run passed" in out and not fired, out


@pytest.mark.parametrize("change,why", [
    (dict(get_experiment=experiment("failed")), "failed"),
    (dict(get_experiment=experiment("running", "running")), "still running"),
    (dict(get_experiment=experiment("completed", "completed")), "completed"),
    (dict(get_experiment=experiment("completed", mode="run-all")), "run-all"),
    (dict(list_experiment_resolved_targets=resolved()), "0 targets"),
    (dict(list_experiment_resolved_targets=resolved(A, B)), "2 targets"),
    (dict(list_experiment_resolved_targets=resolved(OTHER)), "not one of"),
    (dict(start_experiment=None), "start-experiment"),
], ids=lambda v: v if isinstance(v, str) else "")
def test_a_dry_run_that_did_not_work_blocks_the_real_one(drill, change, why):
    assert drill("preview")[0] == 0  # an older pass must not count
    code, out, fired = drill("preview", **change)
    assert code != 0 and why in out and not fired, out
    code, out, fired = drill("live")
    assert code != 0 and "dry run" in out and not fired


UNSAFE = [
    (dict(describe_instances=f"{A}\t{B}\t{OTHER}"), "tagged"),
    (dict(describe_instances=A), "tagged"),
    (dict(nodes=nodes(A), pods=pods(A), describe_instances=A), "two"),
    (dict(pods=pods(A)), "Ready"),
    (dict(pods=pods(A, B, ready="False")), "Ready"),
    (dict(pods=pods(A, A)), "Ready"),
    (dict(get_caller_identity="000000000000"), "account"),
    ({"L-3819A6DF": "8.0"}, "quota"),
]


@pytest.mark.parametrize("change,why", UNSAFE)
def test_neither_runs_unless_two_replicas_sit_on_the_two_tagged_nodes(drill, change, why):
    code, out, fired = drill("preview", **change)
    assert code != 0 and why in out and not fired, out
    assert drill("preview")[0] == 0
    code, out, fired = drill("live", **change)
    assert code != 0 and why in out and not fired, out


def test_live_sends_one_notice_and_says_which_pod_leaves(drill):
    assert drill("preview")[0] == 0
    code, out, fired = drill("live", get_experiment=experiment("running", "running", "run-all"),
                             list_experiment_resolved_targets='{"resolvedTargets": []}\n' + resolved(B))
    assert code == 0 and len(fired) == 1, out
    saved = dict(line.split("=", 1) for line in (drill.folder / "spot.env").read_text().split())
    assert saved["LEAVING"] == "chat-0bb" and saved["STAYING"] == "chat-0aa" and saved["SPOT_EXPERIMENT"] == "EXP1"
    assert abs(float(saved["SPOT_BEGAN"]) - datetime.now().timestamp()) < 30
    code, out, fired = drill("live")  # one dry run buys one notice
    assert code != 0 and not fired


def test_live_looks_again_after_the_confirmation(drill):
    assert drill("preview")[0] == 0
    code, out, fired = drill("live", describe_instances=f"{A}\t{B}\n{A}\t{B}\t{OTHER}")
    assert code != 0 and "tagged" in out and not fired


def test_live_needs_the_nodes_the_dry_run_saw(drill):
    assert drill("preview")[0] == 0
    code, out, fired = drill("live", describe_instances=f"{A}\t{OTHER}", nodes=nodes(A, OTHER), pods=pods(A, OTHER))
    assert code != 0 and "dry run" in out and not fired


@pytest.mark.parametrize("more", [dict(typed="yes\n"), dict(typed=""), dict(minutes=19)], ids=["wrong words", "no answer", "too late"])
def test_live_needs_the_words_and_the_time(drill, more):
    assert drill("preview")[0] == 0
    code, _, fired = drill("live", **more)
    assert code != 0 and not fired


@pytest.mark.parametrize("target", [resolved(), resolved(OTHER)])
def test_a_notice_with_no_clear_target_still_saves_when_it_was_sent(drill, target):
    assert drill("preview")[0] == 0
    code, out, fired = drill("live", list_experiment_resolved_targets=target)
    assert code != 0 and len(fired) == 1 and "was sent" in out
    saved = (drill.folder / "spot.env").read_text()
    assert "SPOT_BEGAN=" in saved and "SPOT_EXPERIMENT=EXP1" in saved and "LEAVING" not in saved
