import socket
import subprocess
import sys
from pathlib import Path

import pytest
from scripts.week7_stream import read_stream, overlap, confirm_target

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "kaggle"))
import week7
from week7 import measure, validate, require_t4


def test_deadline_is_not_delete_start():
    # Delete sent at 1, acknowledged at 2, grace deadline 121. Last content at 35.
    assert overlap(0, 1, 2, 35, 36, 10)
    assert not overlap(0, 1, 2, 9, 36, 10)
    assert not overlap(0, 1, 2, 12, 36, 10)
    assert not overlap(3, 1, 2, 35, 36, 10)


def test_refuse_ambiguous_or_replaced_target():
    identity = {"name": "vllm-small-abc", "uid": "original"}
    pod = {"metadata": identity}
    ready = {"targetRef": identity, "conditions": {"ready": True}}
    def check(pods, endpoints):
        confirm_target(pods, [{"endpoints": endpoints}], "vllm-small-abc", "original")
    check([pod], [ready])
    for pods, endpoints in (([pod, pod], [ready]), ([pod], []), ([pod], [ready, ready]),
                            ([pod], [dict(ready, conditions={"ready": False})]),
                            ([{"metadata": dict(identity, uid="new")}], [ready])):
        with pytest.raises(ValueError):
            check(pods, endpoints)


def test_cut_or_empty_stream_is_not_success():
    first = b'data: {"model":"small","choices":[{"delta":{"content":"4"}}]}\n'
    end = b'data: {"model":"small","choices":[{"finish_reason":"stop"}]}\n'
    done = b'data: [DONE]\n'
    assert read_stream([first, end, done], "small")["events"] == 1
    for bad in ([first, end], [first, done], [end, done], [end, first, done],
                [first.replace(b"small", b"chat"), end, done]):
        with pytest.raises(ValueError):
            read_stream(bad, "small")


def test_wrong_card_even_when_another_gpu_is_a_t4():
    require_t4("Tesla T4")
    with pytest.raises(ValueError):
        require_t4("Tesla P100-PCIE-16GB\nTesla T4")


def test_incomplete_or_invalid_result():
    row = dict(completed=100, failed=0, num_prompts=100, duration=200, output_throughput=128,
               total_input_tokens=51200, total_output_tokens=25600, errors=[""] * 100,
               input_lens=[512] * 100, output_lens=[256] * 100,
               ttfts=[1.1] * 100, itls=[[0.025] * 255] * 100,
               p50_ttft_ms=1100, p95_ttft_ms=1100, p50_itl_ms=25, p95_itl_ms=25,
               p50_tpot_ms=25, p95_tpot_ms=25, p50_e2el_ms=7475, p95_e2el_ms=7475)
    validate(row, 100)
    for changes in ({"failed": 1}, {"completed": 99}, {"total_output_tokens": 25599},
                    {"p95_itl_ms": float("nan")}, {"ttfts": []}, {"num_prompts": 101},
                    {"output_lens": [255, 257] + [256] * 98}, {"errors": ["cut"] * 100}):
        with pytest.raises(ValueError):
            validate({**row, **changes}, 100)


def test_first_failed_command_stops_the_sweep(tmp_path):
    with pytest.raises(subprocess.CalledProcessError) as err:
        measure([sys.executable, "-c", "raise SystemExit(7)"], tmp_path, [1, 4], 100)
    assert err.value.returncode == 7
    assert not (tmp_path / "chat-c4.json").exists()


def test_every_load_and_every_run_gets_its_own_prompts(tmp_path):
    seeds = [week7.seed_for(tmp_path / run, cap) for run in ("t4-1", "eks-direct-1", "eks-gateway-1")
             for cap in (1, 4, 8, 16)]
    assert len(set(seeds)) == 12 and all(0 <= s < 2**32 for s in seeds)
    assert week7.seed_for(tmp_path / "t4-1", 4) == seeds[1]


def test_prompts_answered_from_the_cache_stop_the_sweep(tmp_path, monkeypatch):
    fake = """import json, sys
a = sys.argv; get = lambda k: a[a.index(k) + 1]
json.dump(dict(max_concurrency=int(get("--max-concurrency")), p95_ttft_ms=100, p95_itl_ms=20,
               output_throughput=100), open(get("--result-dir") + "/" + get("--result-filename"), "w"))"""
    monkeypatch.setattr(week7, "validate", lambda row, n: None)
    counters = iter([(0, 0), (51200, 512), (51200, 512), (102400, 50000)])
    monkeypatch.setattr(week7, "cache_counters", lambda url: next(counters))
    with pytest.raises(ValueError, match="cache"):
        measure([sys.executable, "-c", fake], tmp_path, [1, 4, 8], 100, url="http://unused")
    rows = (tmp_path / "cache.csv").read_text().splitlines()
    assert [r.split(",")[0] for r in rows] == ["cap", "1", "4"]
    assert rows[1].endswith(",51200,512") and rows[2].endswith(",51200,49488")
    assert (tmp_path / "chat-c4.json").exists() and not (tmp_path / "chat-c8.json").exists()


def test_cache_counters_need_the_real_metric():
    text = """vllm:prefix_cache_queries_total{engine="0",model_name="chat"} 51200.0
vllm:prefix_cache_queries_created{engine="0",model_name="chat"} 1.7e+09
vllm:external_prefix_cache_hits_total{engine="0",model_name="chat"} 7.0
"""
    with pytest.raises(ValueError):
        week7.parse_counters(text)
    text += 'vllm:prefix_cache_hits_total{engine="0",model_name="chat"} 512.0\n'
    assert week7.parse_counters(text) == (51200, 512)


def test_port_check_ignores_a_stopped_server_but_not_a_running_one():
    def listen():
        server = socket.socket()
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        server.listen()
        return server, server.getsockname()[1]
    server, port = listen()
    with socket.create_connection(("127.0.0.1", port)) as client:
        server.accept()[0].close()
        client.recv(1)
    with pytest.raises(OSError):
        week7.check_port(port)
    server.close()
    week7.check_port(port)
