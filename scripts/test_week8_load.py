import asyncio
import fcntl
import io
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.responses import StreamingResponse
from gateway.test_app import serve

from scripts.week8_load import run, tally

TEXT = 'data: {"choices":[{"text":"a","finish_reason":null}]}\n\n'
END = 'data: {"choices":[{"text":"","finish_reason":"length"}],"system_fingerprint":"vllm-chat-b"}\n\n'
DONE = "data: [DONE]\n\n"


def engine(answer):
    """answer(n) gives the status, the chunks and how long to wait after the first one."""
    app, seen = FastAPI(), []

    @app.post("/v1/completions")
    async def complete(request: Request):
        seen.append(request.headers.get("x-request-id"))
        status, chunks, wait = answer(len(seen) - 1)
        if status != 200:
            return Response(status_code=status)

        async def stream():
            for i, chunk in enumerate(chunks):
                yield chunk
                if i == 0:
                    await asyncio.sleep(wait)
        return StreamingResponse(stream(), media_type="text/event-stream")
    return app, seen


def load(answer, at_once=1, seconds=0.5, drain=5):
    app, seen = engine(answer)
    out = io.StringIO()
    with serve(app) as url:
        rows = asyncio.run(run(url, "chat", at_once, 8, seconds, out, drain))
    return rows, [json.loads(line) for line in out.getvalue().splitlines()], seen


def test_every_call_is_logged_before_it_is_sent_and_again_when_it_ends():
    rows, log, seen = load(lambda n: (200, [TEXT, END, DONE], 0), at_once=3)
    starts = [r["id"] for r in log if r["event"] == "start"]
    assert len(starts) == len(set(starts)) > 3
    assert sorted(starts) == sorted(seen) == sorted(r["id"] for r in rows)
    assert all(len(i) == 32 and i.isalnum() for i in starts)  # the gateway replaces any other kind
    order = [(r["id"], r["event"]) for r in log]
    assert all(order.index((i, "start")) < order.index((i, "end")) for i in starts)
    assert {r["result"] for r in rows} == {"ok"} and {r["pod"] for r in rows} == {"vllm-chat-b"}


def test_only_a_whole_answer_is_ok():
    cases = [(200, [TEXT, END, DONE], "ok"), (502, [], "refused 502"), (200, [TEXT], "cut off"), (200, [], "cut off"),
             (200, [TEXT, END], "cut off"), (200, [TEXT, DONE], "bad answer"), (200, [END, DONE], "bad answer"),
             (200, [TEXT, 'data: {"error":{"message":"x"}}\n\n', DONE], "bad answer"),
             (200, [TEXT, "data: {oops\n\n", DONE], "bad answer")]
    for status, chunks, result in cases:
        rows, _, _ = load(lambda n: (status, chunks, 0), seconds=0.1)
        assert {r["result"] for r in rows} == {result}, (status, chunks)


def test_nobody_listening_is_refused():
    rows = asyncio.run(run("http://127.0.0.1:1", "chat", 1, 8, 0.1, io.StringIO(), 1))
    assert {r["result"] for r in rows} == {"refused ConnectError"}


def test_stopping_lets_open_answers_finish_and_sends_nothing_new():
    rows, log, seen = load(lambda n: (200, [TEXT, END, DONE], 1), at_once=4, seconds=0.3)
    assert len(seen) == 4 and [r["result"] for r in rows] == ["ok"] * 4
    assert len(log) == 8


def test_an_answer_still_open_at_the_deadline_is_recorded_as_cancelled():
    rows, log, _ = load(lambda n: (200, [TEXT, END, DONE], 0 if n == 0 else 3), at_once=2, seconds=0.3, drain=0.5)
    assert sorted(r["result"] for r in rows).count("cancelled") == 2 and rows[0]["result"] == "ok"
    assert sum(r["event"] == "start" for r in log) == sum(r["event"] == "end" for r in log)


def test_ctrl_c_drains_too():
    def answer(n):
        if n == 1:
            os.kill(os.getpid(), signal.SIGINT)
        return 200, [TEXT, END, DONE], 0.5
    rows, _, seen = load(answer, at_once=2, seconds=30)
    assert len(seen) == 2 and [r["result"] for r in rows] == ["ok", "ok"]


def test_tally_counts_each_ending_and_p95_is_the_slowest_of_a_small_sample():
    rows = [dict(ttft=t, result="ok") for t in (0.1, 0.2, 9.0)] + [
        dict(ttft=0.1, result="cut off"), dict(ttft=None, result="refused 502"), dict(ttft=0.1, result="cancelled")]
    assert tally(rows) == "ok=3 cut_off=1 bad_answer=0 refused=1 cancelled=1 p95_ttft=9.00s"


def test_the_log_is_locked_while_it_is_being_written(tmp_path):
    def locked():
        with log.open() as f:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False
    app, seen = engine(lambda n: (200, [TEXT, END, DONE], 0.3))
    log = tmp_path / "log"
    with serve(app) as url:
        p = subprocess.Popen([sys.executable, Path(__file__).with_name("week8_load.py"), log, "--at-once", "1", "--url", url])
        try:
            for _ in range(100):
                if seen:
                    break
                time.sleep(0.1)
            assert locked()
            p.send_signal(signal.SIGINT)
            assert p.wait(10) == 0 and not locked()
        finally:
            p.kill()
            p.wait()
