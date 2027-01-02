"""week8-spike.sh with a fake vllm, kubectl and a Prometheus that isn't there or answers 3."""
import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).with_name("week8-spike.sh")
RESULT = dict(num_prompts=4, completed=4, failed=0, duration=9.5, output_throughput=40.1, p50_ttft_ms=90.0, p95_ttft_ms=100.5,
              p50_itl_ms=9.0, p95_itl_ms=12.5)


@pytest.fixture
def prometheus():
    class Answer(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"data":{"result":[{"value":[0,"3"]}]}}')

        def log_message(self, *_):
            pass
    server = HTTPServer(("127.0.0.1", 0), Answer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def spike(tmp_path, url, bench, kubectl='case "$*" in *get*) echo \'{"items":[]}\';; esac'):
    tools = tmp_path / "bin"
    tools.mkdir()
    for name, body in (("vllm", bench), ("kubectl", kubectl)):
        (tools / name).write_text("#!/bin/bash\n" + body + "\n")
        (tools / name).chmod(0o755)
    env = dict(PATH=f"{tools}:{os.environ['PATH']}", KUBE_CONTEXT="fake", VLLM=str(tools / "vllm"), MODEL_DIR="x", PROMETHEUS=url)
    p = subprocess.run(["bash", SCRIPT, tmp_path / "out", "2", "4", "1"], env=env, capture_output=True, text=True, timeout=30)
    return p.returncode, p.stdout + p.stderr


SAVE = f"""while (( $# )); do [[ $1 == --result-dir ]] && dir=$2; shift; done
echo '{json.dumps(RESULT)}' > "$dir/bench.json"
"""


def test_a_good_spike_passes(tmp_path, prometheus):
    code, out = spike(tmp_path, prometheus, SAVE)
    assert code == 0 and "'completed': 4" in out and "waiting=3.0" in out, out


def test_a_failed_load_fails_even_with_a_result_file(tmp_path, prometheus):
    code, out = spike(tmp_path, prometheus, SAVE + "exit 3")
    assert code != 0 and "load failed with 3" in out
    assert "waiting=3.0" in out  # the recording is still shown


def test_a_load_that_saved_nothing_fails(tmp_path, prometheus):
    code, out = spike(tmp_path, prometheus, "true")
    assert code != 0 and "bench.json" in out


def test_no_queue_readings_fails(tmp_path):
    code, out = spike(tmp_path, "http://127.0.0.1:1", SAVE)
    assert code != 0 and "queue" in out


def test_a_dead_recorder_fails(tmp_path, prometheus):
    code, out = spike(tmp_path, prometheus, SAVE, kubectl="exit 1")
    assert code != 0 and "recorder failed" in out
