import subprocess
import sys
from pathlib import Path

import pytest
from scripts.week7_stream import read_stream, overlap, confirm_target

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "kaggle"))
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
