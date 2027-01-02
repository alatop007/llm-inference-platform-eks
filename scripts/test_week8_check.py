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


# The pod is deleted at 100 and two are ready again at 200.
GOOD = [(50, 90, "ok", OLD), (80, 110, "ok", OLD), (85, 112, "ok", NEW), (105, 130, "ok", NEW), (190, 230, "ok", OLD + "2")]


def loss(log, *more):
    return check("loss", log, "--began", 100, "--ended", 200, "--leaving", OLD, "--staying", NEW, *more)


def test_loss_passes_when_every_call_in_the_window_finished(tmp_path):
    code, out = loss(write(tmp_path / "log", *GOOD))
    assert code == 0 and "PASS" in out
    assert "4 calls" in out and "1 open on vllm-chat-old" in out and "1 new ones answered by vllm-chat-new" in out


@pytest.mark.parametrize("result", ["cut off", "refused 502", "refused ConnectError", "bad answer"])
def test_loss_fails_on_any_lost_call(tmp_path, result):
    code, out = loss(write(tmp_path / "log", *GOOD, (120, 121, result, "")))
    assert code == 1 and "LOST 1 of 5" in out and result in out


def test_a_loss_outside_the_window_is_not_counted(tmp_path):
    assert loss(write(tmp_path / "log", *GOOD, (10, 11, "cut off", ""), (210, 211, "cut off", "")))[0] == 0


@pytest.mark.parametrize("calls,why", [
    ([], "no calls"),
    ([(50, 90, "ok", OLD)], "no calls"),
    ([*GOOD, (150, None, "", "")], "1 without an ending"),
    ([*GOOD, (20, None, "", "")], "1 without an ending"),
    ([*GOOD, (150, 300, "cancelled", "")], "1 cancelled"),
    ([c for c in GOOD if c != (80, 110, "ok", OLD)], "no call was open on vllm-chat-old"),
    ([c for c in GOOD if c != (105, 130, "ok", NEW)], "vllm-chat-new answered no new call"),
])
def test_loss_is_inconclusive_without_the_evidence(tmp_path, calls, why):
    code, out = loss(write(tmp_path / "log", *calls))
    assert code == 2 and "INCONCLUSIVE" in out and why in out


def test_a_lost_call_outranks_missing_evidence(tmp_path):
    assert loss(write(tmp_path / "log", (80, None, "", ""), (110, 111, "cut off", "")))[0] == 1


def test_wait_reads_the_log_again_until_the_open_calls_end(tmp_path):
    log = write(tmp_path / "log", *GOOD, (150, None, "", ""))

    def finish():
        time.sleep(1)
        with log.open("a") as f:
            f.write(json.dumps(dict(id=f"{len(GOOD):032x}", event="end", at=240, started=150, pod=NEW, result="ok")) + "\n")
    threading.Thread(target=finish).start()
    assert loss(log, "--wait", 10)[0] == 0


def test_a_half_written_last_line_is_not_an_error(tmp_path):
    log = write(tmp_path / "log", *GOOD)
    log.write_text(log.read_text() + '{"id": "ab')
    assert loss(log)[0] == 0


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
