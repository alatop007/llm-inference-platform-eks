import importlib.util
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "kaggle"))
import week9


def text(t):
    return {"choices": [{"delta": {"content": t}}]}


USAGE = {"choices": [], "usage": {"prompt_tokens": 7}}


@pytest.mark.parametrize("status,events,done,result,answer", [
    (200, [{"choices": [{"delta": {"role": "assistant"}}]}, text("hel"), text("lo"), USAGE], True, "ok", "hello"),
    (200, [text("hel")], False, "cut off", "hel"),
    (200, [USAGE], True, "empty", ""),
    (503, [], False, "HTTP 503", ""),
])
def test_call(status, events, done, result, answer):
    class Server(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(status)
            self.send_header("x-served-by", "127.0.0.1:8001")
            self.end_headers()
            for e in events:
                self.wfile.write(f"data: {json.dumps(e)}\n\n".encode())
            if done:
                self.wfile.write(b"data: [DONE]\n\n")

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Server)
    threading.Thread(target=server.handle_request, daemon=True).start()
    row = week9.call(server.server_port, [], 4)
    server.server_close()
    assert (row["result"], row["text"]) == (result, answer)
    assert (row["ttft_ms"] is not None) == bool(answer)
    assert row["end"] >= row["start"] > 1.7e9


def test_nobody_listening():
    with HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as server:
        port = server.server_port
    assert week9.call(port, [], 4)["result"].startswith("failed")


def test_summary():
    row = dict(result="ok", prompt_tokens=100, server="127.0.0.1:8001")
    rows = [dict(row, turn=0, ttft_ms=900), *(dict(row, turn=1, ttft_ms=t) for t in range(1, 21)),
            dict(row, turn=1, ttft_ms=None, result="cut off")]
    got = week9.summary(rows, [[100, 10], [0, 0]], [[1100, 510], [1000, 500]])
    assert got["calls"] == 22 and got["failed"] == 1
    assert (got["first_p50_ms"], got["repeat_p50_ms"], got["repeat_p95_ms"]) == (900, 10.5, 19)
    assert (got["all_p50_ms"], got["all_p95_ms"]) == (11, 20)
    assert (got["cached_pct"], got["cache"]) == (50, "measured") and got["per_gpu"] == "21/0"


@pytest.mark.parametrize("before,after,caching,share,why", [
    ([[100, 10]], [[300, 60]], True, 25, "measured"),
    ([[100, 10]], [[300, 10]], True, 0, "measured"),
    ([[0, 0]], [[0, 0]], False, "", "off"),
    ([[0, 0]], [[0, 0]], True, "", "nothing looked up"),
    ([[None, None]], [[None, None]], True, "", "missing"),
    ([[100, 10], [0, 0]], [[300, 60], [None, None]], True, "", "missing"),
    ([[100, 10], [500, 400]], [[300, 60], [200, 150]], True, "", "reset"),
    ([[100, 10]], [[float("nan"), 60]], True, "", "invalid"),
    ([[100, 10]], [[float("inf"), 60]], True, "", "invalid"),
    ([[-100, -10]], [[300, 60]], True, "", "invalid"),
    ([[100, 10]], [[300, 400]], True, "", "invalid"),
    ([[100, 90]], [[110, 105]], True, "", "invalid"),
    # Each engine on its own: together these two would look like 50%.
    ([[0, 0], [0, 0]], [[100, 150], [300, 50]], True, "", "invalid"),
])
def test_no_cache_share_is_not_a_share_of_zero(before, after, caching, share, why):
    assert week9.cached(before, after, caching) == (share, why)


def test_a_run_saves_its_times_and_raw_counters(monkeypatch, tmp_path):
    monkeypatch.setattr(week9, "OUT", tmp_path)
    readings = iter([[10, 5], [20, 5], [110, 55], [20, 5]])
    monkeypatch.setattr(week9, "counters", lambda port: next(readings))
    row = dict(result="ok", ttft_ms=5, prompt_tokens=7, server="", text="x", turn=1, start=1.0, end=2.0)
    got = week9.measure("arm", (8001, 8002), lambda: [row])
    saved = json.loads((tmp_path / "counters-arm.json").read_text())
    assert saved["engines"] == {"8001": {"before": [10, 5], "after": [110, 55]}, "8002": {"before": [20, 5], "after": [20, 5]}}
    assert saved["ended"] >= saved["began"] > 0 and saved["seconds"] == got["seconds"]
    call = json.loads((tmp_path / "calls-arm.jsonl").read_text())
    assert (call["start"], call["end"]) == (1.0, 2.0) and "text" not in call
    assert (got["cached_pct"], got["cache"]) == (50, "measured")


def test_a_garbled_counter_still_leaves_valid_json(monkeypatch, tmp_path):
    monkeypatch.setattr(week9, "OUT", tmp_path)
    readings = iter([[10, 5], [0, 0], [float("nan"), float("inf")], [-float("inf"), None]])
    monkeypatch.setattr(week9, "counters", lambda port: next(readings))
    row = dict(result="ok", ttft_ms=5, prompt_tokens=7, server="", text="x", turn=1, start=1.0, end=2.0)
    got = week9.measure("arm", (8001, 8002), lambda: [row])

    def refuse(constant):
        raise AssertionError(f"{constant} is not JSON")
    saved = json.loads((tmp_path / "counters-arm.json").read_text(), parse_constant=refuse)
    assert saved["engines"]["8001"]["after"] == ["nan", "inf"] and saved["engines"]["8002"]["after"] == ["-inf", None]
    assert got["cached_pct"] == ""


def test_the_kind_script_says_why_an_engine_has_no_number():
    spec = importlib.util.spec_from_file_location("week9_load", Path(__file__).with_name("week9-load.py"))
    load = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(load)
    assert load.line("pod/a", [100, 10], [300, 60]) == "  pod/a: 200 prompt tokens, 50 from cache"
    assert load.line("pod/a", [100, 10], [None, None]) == "  pod/a: missing"
    assert load.line("pod/a", [100, 10], [20, 0]) == "  pod/a: reset"


def test_counters(monkeypatch):
    page = ("vllm:prefix_cache_queries_total{engine=\"0\"} 2048.0\nvllm:prefix_cache_hits_total{engine=\"0\"} 1.5e+03\n"
            "vllm:external_prefix_cache_hits_total{engine=\"0\"} 9.0\n")
    monkeypatch.setattr(week9, "fetch", lambda url: page.encode())
    assert week9.counters(1) == [2048, 1500]


def test_a_counter_that_is_not_a_number_does_not_end_the_run(monkeypatch):
    monkeypatch.setattr(week9, "fetch", lambda url: b"vllm:prefix_cache_queries_total oops\nvllm:prefix_cache_hits_total 1\n")
    assert week9.cached([[0, 0]], [week9.counters(1)]) == ("", "invalid")


def test_missing_counters_are_not_zero(monkeypatch):
    monkeypatch.setattr(week9, "fetch", lambda url: b"vllm:prefix_cache_queries_total 2048.0\n")
    assert week9.counters(1) == [2048, None]

    def gone(url):
        raise ConnectionRefusedError
    monkeypatch.setattr(week9, "fetch", gone)
    assert week9.counters(1) == [None, None]


def test_arms_share_no_cached_prefix(monkeypatch):
    sent = []
    monkeypatch.setattr(week9, "SESSIONS", 3)
    monkeypatch.setattr(week9, "call", lambda port, messages, tokens: sent.append(messages[0]["content"]) or dict(text="x"))
    week9.conversations("route-random-1")
    week9.conversations("route-default-2")
    assert len(sent) == 6 * week9.TURNS
    assert len({s[:40] for s in sent}) == 6


def test_cache_flag_and_card():
    for caching, flag in ((True, "--enable-prefix-caching"), (False, "--no-enable-prefix-caching")):
        cmd, env = week9.engine(1, caching)
        assert flag in cmd and env["CUDA_VISIBLE_DEVICES"] == "1" and str(week9.PORTS[1]) in cmd


def test_cap():
    assert week9.engine(0, True)[0][-2:] == ["--max-num-seqs", "8"]
    assert "--max-num-seqs" not in week9.engine(0, True, None)[0]


@pytest.mark.parametrize("new,turns", [(True, [0, 1, 1, 1]), (False, [1, 1, 1, 1])])
def test_shared_prompt(monkeypatch, new, turns):
    sent = []
    monkeypatch.setattr(week9, "call", lambda port, messages, tokens: sent.append(messages) or {})
    assert [r["turn"] for r in week9.shared_prompt(1, "x", 2, 4, new=new)] == turns
    assert len({m[0]["content"] for m in sent}) == 1 and len({m[1]["content"] for m in sent}) == 4


def test_ready_ignores_another_server_on_the_port(monkeypatch):
    dead = [None, 1]
    proc = type("P", (), {"poll": lambda self: dead.pop(0) if len(dead) > 1 else 1, "args": ["vllm"], "returncode": 1})()
    monkeypatch.setattr(week9, "call", lambda *a: {"result": "ok"})
    monkeypatch.setattr(week9.time, "sleep", lambda s: None)
    with pytest.raises(RuntimeError, match="vllm exited"):
        week9.until_ready(1, proc)


def test_policies():
    plugins = {p: [x["pluginRef"] for x in week9.picker_config(p)["schedulingProfiles"][0]["plugins"]] for p in week9.POLICIES}
    assert plugins["random"] == ["random-picker"]
    assert plugins["default"] == ["queue-scorer", "kv-cache-utilization-scorer", "prefix-cache-scorer"]
    assert plugins["inflight"] == ["active-request-scorer", *plugins["default"][1:]]


def test_wrong_cards_stop_the_run(monkeypatch):
    for out in ("", "Tesla P100-PCIE-16GB, 16384 MiB, 580\n", "Tesla T4, 15360 MiB, 580\n"):
        monkeypatch.setattr(week9.subprocess, "run", lambda *a, out=out, **k: type("R", (), {"stdout": out}))
        with pytest.raises(SystemExit):
            week9.guard()
