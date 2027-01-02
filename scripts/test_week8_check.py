import fcntl
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).with_name("week8_check.py")
OLD, NEW = "vllm-chat-old", "vllm-chat-new"


def check(*args):
    p = subprocess.run([sys.executable, SCRIPT, *map(str, args)], capture_output=True, text=True, timeout=30)
    return p.returncode, p.stdout + p.stderr


def write(path, *calls):
    """Each call: start, end or None when it never ended, result, pod."""
    with path.open("w") as f:
        for i, (start, end, result, pod) in enumerate(calls):
            f.write(json.dumps(dict(id=f"{i:032x}", event="start", at=start, utc="")) + "\n")
            if end is not None:
                f.write(json.dumps(dict(id=f"{i:032x}", event="end", at=end, started=start, pod=pod, result=result)) + "\n")
    return path


# The pod is deleted at 100, gone at 160, and two are ready again at 200.
GOOD = [(50, 90, "ok", OLD), (80, 110, "ok", OLD), (85, 112, "ok", NEW), (105, 130, "ok", NEW), (190, 230, "ok", OLD + "2")]


def loss(log, *more, began="100.000", drained="160.000", recovered="200.000"):
    return check("loss", log, "--began", began, "--drained", drained, "--recovered", recovered, "--leaving", OLD, "--staying", NEW, *more)


def add(log, **row):
    with log.open("a") as f:
        f.write(json.dumps(dict(dict(id=f"{1:032x}", event="end", at=110.5, started=80, pod=NEW, result="ok"), **row)) + "\n")


def test_loss_passes_when_every_call_in_the_window_finished(tmp_path):
    code, out = loss(write(tmp_path / "log", *GOOD))
    assert code == 0 and "PASS" in out
    assert "4 calls: 4 completed, 0 lost, 0 cancelled, 0 unresolved" in out and "1 open on vllm-chat-old" in out and "1 sent during the drain and answered by vllm-chat-new" in out


@pytest.mark.parametrize("result", ["cut off", "refused 502", "refused ConnectError", "bad answer"])
def test_loss_fails_on_any_lost_call(tmp_path, result):
    code, out = loss(write(tmp_path / "log", *GOOD, (120, 121, result, "")))
    assert code == 1 and "LOST 1 of 5" in out and result in out


def test_a_loss_outside_the_window_is_not_counted(tmp_path):
    assert loss(write(tmp_path / "log", *GOOD, (10, 11, "cut off", ""), (210, 211, "cut off", "")))[0] == 0


@pytest.mark.parametrize("calls,why", [
    ([], "no calls"),
    ([(50, 90, "ok", OLD)], "no calls"),
    ([*GOOD, (150, None, "", "")], "1 unresolved"),
    ([*GOOD, (20, None, "", "")], "1 unresolved"),
    ([c for c in GOOD if c != (105, 130, "ok", NEW)] + [(170, 180, "ok", NEW)], "vllm-chat-new answered no call sent during the drain"),
    ([*GOOD, (150, 300, "cancelled", "")], "1 cancelled, 0 unresolved"),
    ([c for c in GOOD if c != (80, 110, "ok", OLD)], "no call was open on vllm-chat-old"),
    ([c for c in GOOD if c != (105, 130, "ok", NEW)], "vllm-chat-new answered no call sent during the drain"),
])
def test_loss_is_inconclusive_without_the_evidence(tmp_path, calls, why):
    code, out = loss(write(tmp_path / "log", *calls))
    assert code == 2 and "INCONCLUSIVE" in out and why in out


def test_a_lost_call_outranks_missing_evidence(tmp_path):
    assert loss(write(tmp_path / "log", (80, None, "", ""), (110, 111, "cut off", "")))[0] == 1


def test_a_failure_in_the_last_fraction_of_a_second_counts(tmp_path):
    log = write(tmp_path / "log", *GOOD, (200.7, 200.8, "refused 502", ""))
    assert loss(log, recovered="200.900")[0] == 1
    assert loss(log, recovered="200.600")[0] == 0


@pytest.mark.parametrize("times,why", [
    (dict(recovered="200"), "milliseconds"), (dict(began="100"), "milliseconds"), (dict(drained=""), "milliseconds"),
    (dict(recovered="nan"), "milliseconds"), (dict(drained="99.000"), "order"), (dict(recovered="150.000"), "order")])
def test_times_must_be_as_exact_as_the_log_and_in_order(tmp_path, times, why):
    code, out = loss(write(tmp_path / "log", *GOOD), **times)
    assert code == 2 and why in out


def test_a_spot_drain_starts_after_the_submission(tmp_path):
    calls = [(50, 90, "ok", OLD), (80, 130, "ok", OLD), (105, 130, "ok", NEW), (125, 140, "ok", NEW)]
    code, out = loss(write(tmp_path / "log", *calls), "--draining", "120.000")
    assert code == 0 and "1 open on vllm-chat-old" in out and "1 sent during the drain" in out
    code, out = loss(write(tmp_path / "log2", *calls[:3]), "--draining", "120.000")
    assert code == 2 and "during the drain" in out
    # Lost between the submission and the drain is still lost.
    assert loss(write(tmp_path / "log3", *calls, (101, 102, "cut off", "")), "--draining", "120.000")[0] == 1


@pytest.mark.parametrize("first,second", [("cut off", "ok"), ("ok", "cut off")])
def test_a_second_ending_cannot_hide_a_loss(tmp_path, first, second):
    log = write(tmp_path / "log", *GOOD, (120, 125, first, NEW))
    add(log, id=f"{len(GOOD):032x}", at=126, started=120, result=second)
    code, out = loss(log)
    assert code == 1 and "LOST 1 of 5" in out and "ended twice" in out and "there may be more" in out


@pytest.mark.parametrize("row,why", [
    (dict(), "ended twice"),
    (dict(event="start", at=81), "started twice"),
    (dict(id="never", started=90), "never started"),
    (dict(id=7), "not a start or an end"),
    (dict(event="middle"), "not a start or an end"),
    (dict(id=f"{9:032x}", event="start", at=float("nan")), "impossible time"),
    (dict(id=f"{9:032x}", event="start", at=-5), "impossible time"),
    (dict(id=f"{9:032x}", event="start", at="120"), "impossible time"),
    (dict(id=f"{9:032x}", event="start", at=time.time() + 3600), "impossible time"),
])
def test_a_bad_record_is_never_a_pass_and_never_waited_for(tmp_path, row, why):
    log = write(tmp_path / "log", *GOOD)
    add(log, **row)
    with log.open("a") as f:  # a writer is active, so only the bad record can end the wait
        fcntl.flock(f, fcntl.LOCK_EX)
        began = time.monotonic()
        code, out = loss(log, "--wait", 10)
        assert check("first", log, NEW, "--wait", 10)[0] == 2
    assert code == 2 and why in out and "line " in out and time.monotonic() - began < 5


@pytest.mark.parametrize("end,why", [
    (dict(at=70), "before it started"), (dict(started=79), "before it started"), (dict(result="fine"), "unknown ending"),
    (dict(result=None), "unknown ending"), (dict(pod=None), "unknown ending")])
def test_an_ending_that_cannot_be_true(tmp_path, end, why):
    log = write(tmp_path / "log", GOOD[0], (80, None, "", ""), *GOOD[2:])
    add(log, **end)
    code, out = loss(log)
    assert code == 2 and why in out


@pytest.mark.parametrize("line", ["{oops", "[]", "3", "", "\udcff"])
def test_a_broken_line_in_the_middle_is_not_skipped(tmp_path, line):
    log = write(tmp_path / "log", *GOOD)
    log.write_text(log.read_text() + line + "\n", errors="surrogateescape")
    code, out = loss(log)
    assert code == 2 and "line 11" in out and "Traceback" not in out


def later(log, seconds, text):
    """Somebody is still writing the log: holds the lock, then adds this and stops."""
    f = log.open("a")
    fcntl.flock(f, fcntl.LOCK_EX)

    def finish():
        time.sleep(seconds)
        f.write(text)
        f.close()
    threading.Thread(target=finish).start()


def test_wait_reads_again_while_calls_are_open_and_the_log_is_being_written(tmp_path):
    log = write(tmp_path / "log", *GOOD, (150, None, "", ""))
    later(log, 1, json.dumps(dict(id=f"{len(GOOD):032x}", event="end", at=240, started=150, pod=NEW, result="ok")) + "\n")
    assert loss(log, "--wait", 10)[0] == 0


def ending(call, result, at=240, started=150):
    return json.dumps(dict(id=f"{call:032x}", event="end", at=at, started=started, pod=NEW, result=result)) + "\n"


LATE = [(80, 110, "ok", OLD), (105, 130, "ok", NEW), (120, 121, "cut off", ""), (150, None, "", "")]


@pytest.mark.parametrize("result,verdict,counts", [
    ("cut off", "LOST 2 of 4", "2 completed, 2 lost, 0 cancelled, 0 unresolved"),
    ("ok", "LOST 1 of 4", "3 completed, 1 lost, 0 cancelled, 0 unresolved"),
    ("cancelled", "LOST 1 of 4", "2 completed, 1 lost, 1 cancelled, 0 unresolved")])
def test_a_known_loss_still_waits_for_the_calls_that_are_open(tmp_path, result, verdict, counts):
    log = write(tmp_path / "log", *LATE)
    later(log, 1, ending(3, result))
    code, out = loss(log, "--wait", 10)
    assert code == 1 and verdict in out and counts in out and "may be higher" not in out


def test_a_loss_with_calls_still_open_says_it_may_be_higher(tmp_path):
    log = write(tmp_path / "log", *LATE)
    with log.open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        began = time.monotonic()
        code, out = loss(log, "--wait", 2)
        assert time.monotonic() - began >= 2
    assert code == 1 and "LOST 1 of 4" in out and "2 completed, 1 lost, 0 cancelled, 1 unresolved" in out and "may be higher" in out
    began = time.monotonic()
    code, out = loss(log, "--wait", 10)  # the writer is gone
    assert code == 1 and "nothing is writing" in out and time.monotonic() - began < 5


def test_a_known_loss_with_nothing_open_is_reported_at_once(tmp_path):
    log = write(tmp_path / "log", *LATE[:3], (210, None, "", ""))  # the open call is outside the window
    with log.open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        began = time.monotonic()
        assert loss(log, "--wait", 10)[0] == 1 and time.monotonic() - began < 5


def test_a_broken_log_still_waits_for_open_calls_that_may_be_lost(tmp_path):
    log = write(tmp_path / "log", *GOOD, (150, None, "", ""))
    log.write_text(log.read_text() + "{oops\n")
    later(log, 1, ending(5, "cut off"))
    code, out = loss(log, "--wait", 10)
    assert code == 1 and "LOST 1 of 5" in out and "not JSON" in out


@pytest.mark.parametrize("tail,why", [("{oops\n", "line 11: not JSON"), (ending(1, "ok", 110.5, 80), "ended twice"),
                                      ('{"id": "ab', "last line is unfinished")])
@pytest.mark.parametrize("lost", [False, True])
def test_a_damaged_log_never_says_pass(tmp_path, tail, why, lost):
    log, saved = write(tmp_path / "log", *GOOD, *[(120, 121, "cut off", "")] * lost), tmp_path / "delete.txt"
    log.write_text(log.read_text() + tail)
    code, out = loss(log, "--save", saved)
    for text in (out, saved.read_text()):
        assert "PASS" not in text and why.replace("11", "13" if lost else "11") in text
        assert ("LOST 1 of 5" in text) == lost and ("INCONCLUSIVE" in text) == (not lost)
    assert code == (1 if lost else 2)
    saved.unlink()
    code, out = check("first", log, OLD, NEW, "--save", saved)
    assert code == 2 and all("INCONCLUSIVE" in text for text in (out, saved.read_text()))


@pytest.mark.parametrize("leaving,staying", [(OLD, OLD), ("", NEW), (OLD, "")])
def test_loss_needs_two_different_pods(tmp_path, leaving, staying):
    # One pod both answered a call open at the start and took a new one, so only the names give it away.
    log, saved = write(tmp_path / "log", *GOOD, (106, 131, "ok", OLD)), tmp_path / "delete.txt"
    code, out = loss(log, "--leaving", leaving, "--staying", staying, "--save", saved)
    for text in (out, saved.read_text()):
        assert "INCONCLUSIVE" in text and "two different pods" in text and "PASS" not in text
    assert code == 2


def test_an_unfinished_last_line_is_read_again_while_the_log_is_being_written(tmp_path):
    log = write(tmp_path / "log", *GOOD)
    log.write_text(log.read_text() + '{"id": "ab')
    assert loss(log)[0] == 2
    later(log, 1, 'c", "event": "start", "at": 300}\n')
    assert loss(log, "--wait", 10)[0] == 0


@pytest.mark.parametrize("tail", ['{"id": "ab', '{"id": "ab", "event": "start", "at": 150}\n'])
def test_nothing_is_waited_for_once_the_writer_is_gone(tmp_path, tail):
    log = write(tmp_path / "log", *GOOD)
    log.write_text(log.read_text() + tail)
    began = time.monotonic()
    code, out = loss(log, "--wait", 10)
    assert code == 2 and "nothing is writing" in out and time.monotonic() - began < 5


def test_saving_keeps_the_exit_code_and_every_verdict(tmp_path):
    log, saved = write(tmp_path / "log", *GOOD, (120, 121, "cut off", "")), tmp_path / "delete.txt"
    assert loss(log, "--save", saved)[0] == 1
    assert loss(write(tmp_path / "log2", *GOOD), "--save", saved)[0] == 0
    assert loss(tmp_path / "missing", "--save", saved)[0] == 2
    assert loss(log, "--save", saved, drained="")[0] == 2
    text = saved.read_text()
    assert "LOST 1 of 5" in text and "PASS" in text and [text.count(f"exit {n}") for n in (0, 1, 2)] == [1, 1, 2]


def test_first_gives_the_first_whole_answer_from_each_pod(tmp_path):
    log = write(tmp_path / "log", *GOOD, (60, 70, "cut off", NEW))
    code, out = check("first", log, OLD, NEW)
    assert code == 0 and f"{OLD} 00:01:30" in out and f"{NEW} 00:01:52" in out
    assert f"{2:032x}" in out


def test_first_is_inconclusive_while_a_pod_has_answered_nothing(tmp_path):
    code, out = check("first", write(tmp_path / "log", *GOOD, (60, 70, "cut off", "vllm-chat-idle")), NEW, "vllm-chat-idle")
    assert code == 2 and "vllm-chat-idle has finished no answer" in out


BENCH = dict(num_prompts=4, completed=4, failed=0, duration=9.5, output_throughput=40.1, p50_ttft_ms=90.0, p95_ttft_ms=100.5,
             p50_itl_ms=9.0, p95_itl_ms=12.5)
TIMELINE = "utc,seconds,waiting,running,kv,wanted,replicas,ready,nodes\n10:00:00,0,3.0,8.0,0.1,1,1,1,0\n"


def spike(tmp_path, bench=None, timeline=TIMELINE):
    if bench is not None:
        (tmp_path / "bench.json").write_text(bench if isinstance(bench, str) else json.dumps(bench))
    if timeline is not None:
        (tmp_path / "timeline.csv").write_text(timeline)
    return check("spike", tmp_path, 4)


def test_spike_accepts_a_whole_run(tmp_path):
    code, out = spike(tmp_path, BENCH)
    assert code == 0 and "'completed': 4" in out


@pytest.mark.parametrize("bench,why", [
    (None, "bench.json"), ("{half", "bench.json"), ("[]", "bench.json"),
    (BENCH | {"failed": 1}, "failed"), (BENCH | {"completed": 3}, "completed"), (BENCH | {"num_prompts": 3}, "num_prompts"),
    (BENCH | {"p95_ttft_ms": float("nan")}, "p95_ttft_ms"), (BENCH | {"p95_itl_ms": float("inf")}, "p95_itl_ms"),
    (BENCH | {"duration": 0}, "duration"), ({k: v for k, v in BENCH.items() if k != "p95_itl_ms"}, "p95_itl_ms"),
])
def test_spike_rejects_a_bad_result(tmp_path, bench, why):
    code, out = spike(tmp_path, bench)
    assert code == 1 and why in out and "Traceback" not in out


@pytest.mark.parametrize("timeline", [None, TIMELINE.splitlines()[0] + "\n", TIMELINE.replace("3.0", "")])
def test_spike_rejects_a_recording_with_no_queue_readings(tmp_path, timeline):
    code, out = spike(tmp_path, BENCH, timeline)
    assert code == 1 and "queue" in out and "Traceback" not in out


@pytest.mark.parametrize("old,new", [("3.0", "nan"), ("3.0", "inf"), ("3.0", "-1.0"), ("3.0", "x"), ("8.0", "nan"), ("8.0", "-2")])
def test_spike_rejects_an_impossible_queue_reading(tmp_path, old, new):
    good = "10:00:02,2,4.0,8.0,0.1,1,1,1,0\n"
    code, out = spike(tmp_path, BENCH, TIMELINE.replace(old, new) + good)
    assert code == 1 and new in out and "Traceback" not in out
