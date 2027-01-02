"""week8_drill.py with a fake aws, kubectl, terraform and load generator."""
import contextlib
import fcntl
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import week8_drill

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


def pods(*on, ready="True", going=()):
    return json.dumps({"items": [{"metadata": {"name": f"chat-{i[2:5]}", **({"deletionTimestamp": "t"} if i in going else {})},
                                  "spec": {"nodeName": f"node-{i[2:5]}"},
                                  "status": {"conditions": [{"type": "Ready", "status": ready}]}} for i in on]})


def events(node=None, at="NOW"):
    """Karpenter's own record that the notice arrived. NOW becomes the time the experiment was submitted, LATE an hour more."""
    return json.dumps({"items": [{"reason": "SpotInterrupted", "involvedObject": {"kind": "Node", "name": node},
                                  "metadata": {"creationTimestamp": at}, "firstTimestamp": at, "eventTime": None}] if node else []})


GOOD = {"get-caller-identity": "123456789012", "L-3819A6DF": "12.0", "describe-instances": f"{A}\t{B}", "nodes": nodes(A, B), "pods": pods(A, B),
        "start-experiment": "EXP1", "events": events(), "get-experiment": experiment("pending", "pending") + "\n" + experiment("completed"),
        "list-experiment-resolved-targets": resolved(A), "output": "EXT1"}
# What kubectl says about the pods from the first check on, when B's node is taken. live looks twice before submitting.
DRAIN = [pods(A, B)] * 3 + [pods(A, B, going=[B])] * 3
LIVE = dict(pods="\n".join([*DRAIN, pods(A), pods(A, OTHER)]), get_experiment=experiment("running", "running", "run-all") + "\n" + experiment("completed", "completed", "run-all"),
            list_experiment_resolved_targets='{"resolvedTargets": []}\n' + resolved(B))


@contextlib.contextmanager
def load(log):
    """week8_load.py, as far as the drill can tell: holds the lock, and logs calls answered by load.pod."""
    def write():
        for n in range(10**6):
            at = round(time.time(), 3)
            call = dict(id=f"{n:032x}", at=at)
            f.write(json.dumps(call | dict(event="start")) + "\n")
            f.write(json.dumps(call | dict(event="end", started=at, pod=load.pod, result=load.result)) + "\n")
            f.flush()
            if over.wait(0.1):
                return

    load.pod, load.result, over = "chat-0cc", "ok", threading.Event()
    with log.open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        writer = threading.Thread(target=write)
        writer.start()
        load.stop = lambda: (over.set(), writer.join(), fcntl.flock(f, fcntl.LOCK_UN))
        try:
            yield
        finally:
            load.stop()


@pytest.fixture
def drill(tmp_path):
    with load(tmp_path / "load.jsonl"):
        yield fake_tools(tmp_path)


def fake_tools(tmp_path):
    tools, answers = tmp_path / "bin", tmp_path / "answers"
    tools.mkdir()
    answers.mkdir()
    # Each line of an answer is used once, and the last one stays. FAIL is an error.
    for tool in ("aws", "kubectl", "terraform"):
        (tools / tool).write_text(f"""#!/bin/bash
echo "{tool} $*" >> {tmp_path}/calls
if [[ " $* " == *" start-experiment "* ]]; then date +%s > {tmp_path}/submitted; fi
at() {{ date -u -d "@$(( $(< {tmp_path}/submitted) + $1 ))" +%Y-%m-%dT%H:%M:%SZ; }}
for word in "$@"; do
  f={answers}/$word
  [[ -f $f ]] || continue
  if [[ -f $f.slow ]]; then sleep "$(< "$f.slow")"; fi
  line=$(head -1 "$f")
  if (( $(wc -l < "$f") > 1 )); then sed -i 1d "$f"; fi
  if [[ $line == FAIL ]]; then exit 1; fi
  if [[ $line == *NOW* ]]; then line=${{line//NOW/$(at 0)}}; fi
  if [[ $line == *LATE* ]]; then line=${{line//LATE/$(at 3600)}}; fi
  echo "$line"
  exit 0
done
exit 1
""")
        (tools / tool).chmod(0o755)

    def run(action, typed="INTERRUPT llm-w7\n", minutes=60, slow=None, wait=8, **change):
        for old in answers.glob("*.slow"):
            old.unlink()
        for key, seconds in (slow or {}).items():
            (answers / f"{key}.slow").write_text(str(seconds))
        for key, value in (GOOD | {k.replace("_", "-"): v for k, v in change.items()}).items():
            (answers / key).unlink(missing_ok=True)
            if value is not None:
                (answers / key).write_text(value + "\n")
        (tmp_path / "calls").write_text("")
        run.env = env = dict(PATH=f"{tools}:{os.environ['PATH']}", W7_CTX="fake", W7_ACCOUNT="123456789012", AWS_PROFILE="fixture", DAY=str(tmp_path),
                   W7_STOP_UTC=f"{datetime.now(timezone.utc) + timedelta(minutes=minutes):%Y-%m-%dT%H:%MZ}")
        p = subprocess.run([sys.executable, "scripts/week8_drill.py", action, "--wait", str(wait), "--every", "0.1"], cwd=ROOT, env=env,
                           input=typed, capture_output=True, text=True, timeout=30)
        calls = (tmp_path / "calls").read_text()
        fired = [c for c in calls.splitlines() if "start-experiment" in c and "skip-all" not in c]
        return p.returncode, p.stdout + p.stderr, fired
    run.folder = tmp_path
    return run


def saved(drill):
    return dict(line.split("=", 1) for line in (drill.folder / "spot.env").read_text().split())


def test_dry_run_interrupts_nothing(drill):
    code, out, fired = drill("preview")
    assert code == 0 and "Dry run passed" in out and not fired, out


@pytest.mark.parametrize("what", ["get-experiment", "list-experiment-resolved-targets", "nodes"])
def test_a_dry_run_that_answers_late_does_not_count(drill, what):
    began = time.monotonic()
    code, out, _ = drill("preview", wait=1.5, slow={what: 20})
    assert code != 0 and "in time" in out and time.monotonic() - began < 6
    assert not (drill.folder / "spot-preview-passed").exists()


def test_a_dry_run_needs_time_for_the_drill_after_it(drill):
    code, out, _ = drill("preview", minutes=19)
    assert code != 0 and "minutes to teardown" in out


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


def test_live_submits_one_experiment_and_times_the_drain(drill):
    assert drill("preview")[0] == 0
    code, out, fired = drill("live", **LIVE)
    assert code == 0 and len(fired) == 1, out
    got = saved(drill)
    assert (got["LEAVING"], got["STAYING"], got["SPOT_EXPERIMENT"]) == ("chat-0bb", "chat-0aa", "EXP1")
    times = [got[k] for k in ("SPOT_SUBMITTED", "DRAINING", "DRAINED", "RECOVERED", "ANSWERED")]
    assert all(len(t.split(".")[1]) == 3 for t in times) and [float(t) for t in times] == sorted(map(float, times))
    assert abs(float(times[0]) - time.time()) < 30 and float(times[0]) < float(times[1]) < float(times[2])
    assert json.loads((drill.folder / "spot-EXP1.json").read_text())["targets"] == [B]


@pytest.mark.parametrize("pod,result", [("chat-0aa", "ok"), ("chat-0cc", "cut off"), ("chat-0cc", "bad answer")])
def test_a_ready_replacement_that_answers_nothing_is_not_a_result(drill, pod, result):
    assert drill("preview")[0] == 0
    load.pod, load.result = pod, result
    code, out, fired = drill("live", wait=3, **LIVE)
    assert code == 2 and len(fired) == 1 and "a whole answer from chat-0cc" in out, out
    assert "RECOVERED" in saved(drill) and "ANSWERED" not in saved(drill)
    load.pod, load.result = "chat-0cc", "ok"
    code, out, _ = drill("follow", **LIVE | dict(pods=pods(A, OTHER)))
    assert code == 0 and "whole answer from chat-0cc" in out
    assert float(saved(drill)["ANSWERED"]) >= float(saved(drill)["RECOVERED"])


@pytest.mark.parametrize("damage", ["{oops", None], ids=["garbled", "gone"])
def test_a_log_that_cannot_be_trusted_proves_no_answer(drill, damage):
    assert drill("preview")[0] == 0
    load.pod = "chat-0aa"
    assert drill("live", wait=2, **LIVE)[0] == 2
    load.stop()
    log = drill.folder / "load.jsonl"
    at = round(time.time(), 3)
    answer = dict(id="after", at=at, started=at, pod="chat-0cc", result="ok")
    log.write_text("".join(json.dumps(answer | dict(event=e)) + "\n" for e in ("start", "end")) + f"{damage}\n")
    if damage is None:
        log.unlink()
    code, out, _ = drill("follow", wait=2, **LIVE | dict(pods=pods(A, OTHER)))
    assert code == 2 and "load.jsonl" in out and "ANSWERED" not in saved(drill) and "Traceback" not in out, out


def test_live_needs_the_load_running(drill):
    assert drill("preview")[0] == 0
    load.stop()
    code, out, fired = drill("live", **LIVE)
    assert code == 1 and "load" in out and not fired and "Type INTERRUPT" not in out
    (drill.folder / "load.jsonl").unlink()
    code, out, fired = drill("live", **LIVE)
    assert code == 1 and "load" in out and not fired and "Traceback" not in out


def test_a_second_experiment_is_never_submitted(drill):
    assert drill("preview")[0] == 0 and drill("live", **LIVE)[0] == 0
    for action in ("preview", "live"):
        code, out, fired = drill(action)
        assert code != 0 and "already" in out and "EXP1" in out and not fired


@pytest.mark.parametrize("status,action", [("failed", "failed"), ("failed", "completed"), ("completed", "failed"), ("stopped", "stopped"), ("completed", "skipped")])
def test_live_needs_the_action_and_the_experiment_to_succeed(drill, status, action):
    assert drill("preview")[0] == 0
    code, out, fired = drill("live", **LIVE | dict(get_experiment=experiment(status, action, "run-all")))
    assert code == 1 and len(fired) == 1 and "EXP1" in out and "Don't submit another" in out
    assert saved(drill)["SPOT_EXPERIMENT"] == "EXP1"
    # Submitted is all that is known. Nobody saw a notice.
    assert "experiment submitted: EXP1" in out and "notice sent" not in out.lower() and "recovery" not in out
    assert "NOTICED" not in saved(drill)


def test_the_time_from_notice_to_recovery_needs_the_notice(drill):
    assert drill("preview")[0] == 0
    code, out, _ = drill("live", **LIVE, events=events("node-0bb"))
    got = saved(drill)
    assert code == 0 and "notice reached Karpenter" in out and "Notice to recovery" in out
    assert float(got["SPOT_SUBMITTED"]) <= float(got["NOTICED"]) <= float(got["RECOVERED"])


def test_a_notice_after_its_own_drain_gives_no_duration(drill):
    assert drill("preview")[0] == 0
    code, out, _ = drill("live", **LIVE, events=events("node-0bb", "LATE"))
    assert code == 0 and "clocks disagree" in out and "Notice to" not in out and "-" not in out.split("Submission to")[1]
    assert "NOTICED" not in saved(drill)
    assert "3600" not in out and json.loads((drill.folder / "spot-EXP1.json").read_text())["notices"]  # the evidence stays


@pytest.mark.parametrize("noticed,possible", [(99.999, False), (100, True), (103, True), (105, True), (105.001, False), (109, False), (200, False)])
def test_a_notice_belongs_between_submission_and_drain(noticed, possible):
    spot = dict(SPOT_SUBMITTED="100.000", DRAINING="105.000", RECOVERED="110.000", NOTICED=f"{noticed:.3f}")
    assert week8_drill.notice_fits(spot) is possible


def test_the_earliest_notice_counts(drill):
    both = json.loads(events("node-0bb", "LATE"))["items"] + json.loads(events("node-0bb"))["items"]
    assert drill("preview")[0] == 0
    code, out, _ = drill("live", **LIVE, events=json.dumps({"items": both}))
    assert code == 0 and "Notice to" in out and "clocks disagree" not in out


def test_times_that_run_backwards_prove_nothing(drill):
    assert drill("preview")[0] == 0 and drill("live", **LIVE)[0] == 0
    env = drill.folder / "spot.env"  # the laptop's clock was set back during the drill
    env.write_text(env.read_text().replace(saved(drill)["SPOT_SUBMITTED"], f"{time.time() + 500:.3f}"))
    code, out, _ = drill("follow", **LIVE | dict(pods=pods(A, OTHER)))
    assert code == 2 and "out of order" in out and "Submission to" not in out


@pytest.mark.parametrize("seen", [events(), events("node-0aa"), events("node-0bb", "2027-01-01T00:00:00Z"), "{oops", None],
                         ids=["none", "another node", "an older one", "garbage", "no answer"])
def test_without_the_notice_there_is_only_a_time_since_submission(drill, seen):
    assert drill("preview")[0] == 0
    code, out, _ = drill("live", **LIVE, events=seen)
    assert code == 0 and "Submission to recovery" in out and "Notice to recovery" not in out
    assert "nobody saw the notice" in out and "NOTICED" not in saved(drill)


BRIEF = [*DRAIN, pods(A), pods(A, OTHER)]
LATER = "i-0ddddddddddddddddd"
# AWS is asked at most once per look at the pods, so the experiment can't end before the last of them.
SLOW = "\n".join([experiment("running", "running", "run-all")] * 10 + [experiment("completed", "completed", "run-all")])


@pytest.mark.parametrize("after,missing", [
    (pods(OTHER), "chat-0aa"), (pods(A, OTHER, going=[A]), "chat-0aa"), (pods(OTHER, LATER), "chat-0aa"),
    (pods(A, OTHER, going=[OTHER]), "chat-0cc"), (pods(A), "chat-0cc"), (pods(A, LATER), "chat-0cc"),
    (pods(A, OTHER, ready="False"), "chat-0aa and chat-0cc")],
    ids=["survivor gone", "survivor going", "survivor replaced", "replacement going", "replacement gone", "replacement replaced", "not ready"])
def test_a_brief_recovery_is_not_a_result(drill, after, missing):
    assert drill("preview")[0] == 0
    code, out, fired = drill("live", **LIVE | dict(pods="\n".join([*BRIEF, after]), get_experiment=SLOW))
    assert code == 2 and len(fired) == 1 and "two ready pods" in out and f"{missing} to be ready" in out, out
    first = saved(drill)["RECOVERED"]
    # follow starts from a saved recovery, and looks again too.
    done = LIVE | dict(get_experiment=experiment("completed", "completed", "run-all"), list_experiment_resolved_targets=resolved(B))
    code, out, _ = drill("follow", wait=1.5, **done | dict(pods=after))
    assert code == 2 and f"{missing} to be ready" in out, out
    code, out, _ = drill("follow", wait=1.5, **done | dict(pods=None))
    assert code == 2 and "kubectl never answered" in out, out
    code, out, _ = drill("follow", **done | dict(pods=pods(A, OTHER)))
    assert code == 0 and saved(drill)["RECOVERED"] == first and saved(drill)["REPLACEMENT"] == "chat-0cc"


def test_the_last_look_must_be_a_fresh_one(drill):
    assert drill("preview")[0] == 0
    code, out, _ = drill("live", **LIVE | dict(pods="\n".join([*BRIEF, "FAIL"]), get_experiment=SLOW))
    assert code == 2 and "a fresh look at the pods" in out and "RECOVERED" in saved(drill), out


@pytest.mark.parametrize("change,missing", [
    (dict(get_experiment=experiment("running", "running", "run-all")), "the experiment to end"),
    (dict(pods=pods(A, B)), "chat-0bb to leave"),
    (dict(pods="\n".join([pods(A, B)] * 3 + [pods(A, B, going=[B])] * 3 + [pods(A)])), "two ready pods"),
    (dict(pods="\n".join([pods(A, B)] * 3 + [pods(A, B, going=[B])] * 3 + [pods(OTHER, "i-0ddddddddddddddddd")])), "two ready pods"),
    (dict(list_experiment_resolved_targets=resolved()), "AWS to name its target"),
    (dict(get_experiment=None), "the experiment to end"),
])
def test_an_unclear_outcome_keeps_the_experiment_and_sends_nothing_more(drill, change, missing):
    assert drill("preview")[0] == 0
    code, out, fired = drill("live", wait=2, **LIVE | change)
    assert code == 2 and len(fired) == 1 and missing in out and "EXP1" in out and "Don't submit another" in out, out
    assert saved(drill)["SPOT_EXPERIMENT"] == "EXP1"


def test_follow_picks_up_where_live_stopped(drill):
    assert drill("preview")[0] == 0
    assert drill("live", wait=1, **LIVE | dict(get_experiment=experiment("running", "running", "run-all"), pods=pods(A, B)))[0] == 2
    began = saved(drill)["SPOT_SUBMITTED"]
    code, out, fired = drill("follow", **LIVE)
    assert code == 0 and not fired, out
    assert saved(drill)["SPOT_SUBMITTED"] == began and "RECOVERED" in saved(drill)


def test_follow_after_teardown_time_keeps_the_evidence(drill):
    assert drill("preview")[0] == 0 and drill("live", **LIVE)[0] == 0
    before = [(drill.folder / name).read_text() for name in ("spot.env", "spot-EXP1.json")]
    past = before[0].replace(saved(drill)["SPOT_STOP_UTC"], "2027-01-01T00:00Z")
    (drill.folder / "spot.env").write_text(past)
    assert drill("follow")[0] == 2
    assert [(drill.folder / name).read_text() for name in ("spot.env", "spot-EXP1.json")] == [past, before[1]]


def test_a_drain_nobody_saw_is_not_a_result(drill):
    assert drill("preview")[0] == 0
    code, out, fired = drill("live", **LIVE | dict(pods="\n".join([pods(A, B)] * 3 + [pods(A, OTHER)])))
    assert code == 2 and len(fired) == 1 and "nobody saw" in out and "DRAINED" not in saved(drill)


def test_follow_needs_something_to_follow(drill):
    code, out, fired = drill("follow")
    assert code != 0 and "nothing to follow" in out and not fired


@pytest.mark.parametrize("slow,answer", [({"start-experiment": 20}, "EXP1"), ({}, None)], ids=["no answer", "an error"])
def test_a_submission_with_no_clear_answer_blocks_another(drill, slow, answer):
    assert drill("preview")[0] == 0
    code, out, fired = drill("live", wait=1.5, slow=slow, start_experiment=answer)
    assert code == 2 and len(fired) == 1 and "may have been submitted" in out and "list-experiments" in out
    assert float(saved(drill)["SPOT_SUBMITTED"]) > 1.7e9 and saved(drill)["SPOT_TOKEN"] in fired[0]
    assert drill("preview")[0] != 0


@pytest.mark.parametrize("target", [resolved(OTHER), resolved(A, B)])
def test_an_unexpected_target_stops_with_the_experiment_saved(drill, target):
    assert drill("preview")[0] == 0
    code, out, fired = drill("live", **LIVE | dict(list_experiment_resolved_targets=target))
    assert code == 1 and len(fired) == 1 and "EXP1" in out and "LEAVING" not in saved(drill)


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


@pytest.mark.parametrize("change,why", [
    (dict(get_caller_identity="123456789012\n000000000000"), "account"),
    ({"L-3819A6DF": "12.0\n8.0"}, "quota"),
    (dict(pods=pods(A, B) + "\n" + pods(A)), "Ready"),
    (dict(output="EXT2"), "dry run"),
], ids=["account", "quota", "replica", "template"])
def test_everything_is_checked_again_after_the_confirmation(drill, change, why):
    assert drill("preview")[0] == 0
    code, out, fired = drill("live", **change)
    assert code != 0 and why in out and not fired, out


@pytest.mark.parametrize("slow", ["nothing", "the answer", "the last checks", "the load stops"])
def test_what_changes_since_the_first_check_can_stop_the_drill(drill, monkeypatch, slow):
    assert drill("preview")[0] == 0
    clock, seen, account = [0], [], week8_drill.account

    def answer(_):
        clock[0] += 41 * 60 * (slow == "the answer")
        if slow == "the load stops":
            load.stop()
        return "INTERRUPT llm-w7"

    def check(until):
        account(until)
        seen.append(until)
        clock[0] += 41 * 60 * (slow == "the last checks" and len(seen) == 2)

    monkeypatch.setattr(week8_drill, "now", lambda: time.time() + clock[0])
    monkeypatch.setattr(week8_drill, "account", check)
    monkeypatch.setattr("builtins.input", answer)
    for key, value in drill.env.items():
        monkeypatch.setenv(key, value)
    for key, value in (GOOD | {k.replace("_", "-"): v for k, v in LIVE.items()}).items():
        (drill.folder / "answers" / key).write_text(value + "\n")
    (drill.folder / "calls").write_text("")
    monkeypatch.chdir(ROOT)
    with pytest.raises(SystemExit) as stopped:
        week8_drill.main(["live", "--wait", "4", "--every", "0.1"])
    fired = [c for c in (drill.folder / "calls").read_text().splitlines() if "start-experiment" in c]
    if slow == "nothing":
        assert stopped.value.code == 0 and len(fired) == 1
    elif slow == "the load stops":
        assert "load" in stopped.value.code and not fired
    else:
        assert "minutes to teardown" in stopped.value.code and not fired
