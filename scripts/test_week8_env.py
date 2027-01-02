"""week8-env.sh in both shells, with fake helm and kubectl and a throwaway home."""
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SHELLS = [s for s in ("bash", "zsh") if shutil.which(s)]


def tool(path, body):
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


@pytest.fixture
def home(tmp_path):
    private = tmp_path / ".local/state/llm-w7/private.env"
    private.parent.mkdir(parents=True)
    private.write_text("AWS_PROFILE=lab\nW7_ACCOUNT=123456789012\nW7_CIDR=192.0.2.1/32\n")
    (tmp_path / "bin").mkdir()
    tool(tmp_path / "bin/helm", 'echo "helm $@"\n')
    tool(tmp_path / "bin/kubectl", 'echo "kubectl $@" >> "$HOME/calls"\n')
    return tmp_path


def start(shell, home, script, **more):
    env = dict(HOME=str(home), PATH=f"{home}/bin:{os.environ['PATH']}", **more)
    flag = "-f" if shell == "zsh" else "--norc"
    # A test run started with & inherits an ignored Ctrl-C, and bash can't trap that.
    return subprocess.Popen([shell, flag, "-c", script], cwd=ROOT, env=env, text=True, start_new_session=True,
                            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


def sh(shell, home, script, **more):
    proc = start(shell, home, script, **more)
    return proc.communicate(timeout=20)[0]


@pytest.mark.parametrize("shell", SHELLS)
def test_no_private_file_stops(shell, home):
    (home / ".local/state/llm-w7/private.env").unlink()
    out = sh(shell, home, 'source scripts/week8-env.sh || echo stopped "[$KUBECONFIG]"')
    assert "Missing" in out and "stopped []" in out


@pytest.mark.parametrize("shell", SHELLS)
def test_r2_keys_do_not_reach_aws(shell, home):
    out = sh(shell, home, 'source scripts/week8-env.sh; echo "$AWS_PROFILE [$AWS_ACCESS_KEY_ID$AWS_ENDPOINT_URL_S3]"',
             AWS_ACCESS_KEY_ID="r2", AWS_ENDPOINT_URL_S3="https://r2.invalid")
    assert "lab []" in out


@pytest.mark.parametrize("shell", SHELLS)
def test_state_path_is_the_one_week7_cloud_accepts(shell, home):
    out = sh(shell, home, 'source scripts/week8-env.sh; echo "$W7_STATE"; ls -d "$DAY"')
    assert f"{home}/.local/state/llm-w7/123456789012-us-east-1\n" in out
    assert "No such file" not in out


@pytest.mark.parametrize("shell", SHELLS)
def test_deploy_keeps_extra_flags(shell, home):
    out = sh(shell, home, "source scripts/week8-env.sh; gpu_deploy chat -f lab/values/autoscale.yaml --set autoscale.max=1")
    assert "helm --kube-context week7-eks -n week7 upgrade --install vllm-chat" in out
    assert "lab/values/chat-cpu.yaml -f lab/values/gpu.yaml" in out
    assert "@sha256:" in out and "-f lab/values/autoscale.yaml --set autoscale.max=1" in out


@pytest.mark.parametrize("shell", SHELLS)
def test_forward_comes_back_and_ctrl_c_ends_it(shell, home):
    # kubectl exits 0 on Ctrl-C, so a plain loop would start it again.
    tool(home / "bin/kubectl", 'echo "$@" >> "$HOME/calls"\n[ "$(wc -l < "$HOME/calls")" -lt 2 ] && exit 1\n'
                               'trap "exit 0" INT\nwhile :; do sleep 0.1; done\n')
    proc = start(shell, home, "source scripts/week8-env.sh; forward week7 svc/gateway 18080:8080")
    calls = home / "calls"
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not (calls.exists() and len(calls.read_text().splitlines()) == 2):
        time.sleep(0.05)
    time.sleep(0.3)
    os.killpg(proc.pid, signal.SIGINT)
    proc.communicate(timeout=5)
    time.sleep(1.3)
    assert calls.read_text().splitlines() == ["--context week7-eks -n week7 port-forward svc/gateway 18080:8080"] * 2


@pytest.mark.parametrize("shell", SHELLS)
def test_forwards_all_stop_together(shell, home):
    tool(home / "bin/kubectl", 'echo $$ >> "$HOME/pids"\nexec sleep 60\n')
    proc = start(shell, home, "source scripts/week8-env.sh; forwards")
    pids = home / "pids"
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not (pids.exists() and len(pids.read_text().split()) == 4):
        time.sleep(0.05)
    os.killpg(proc.pid, signal.SIGINT)
    proc.communicate(timeout=5)
    time.sleep(1.3)
    left = pids.read_text().split()
    assert len(left) == 4  # none came back
    assert not [p for p in left if Path(f"/proc/{p}").exists()]


@pytest.mark.parametrize("shell", SHELLS)
def test_stamp_is_as_exact_as_the_request_log(shell, home):
    out = sh(shell, home, "source scripts/week8-env.sh; stamp")
    assert re.fullmatch(r"\d{10}\.\d{3}", out.split()[-1]) and abs(float(out.split()[-1]) - time.time()) < 10


@pytest.mark.parametrize("account,update,allowed,works", [
    ("123456789012", 0, 0, True), ("000000000000", 0, 0, False), ("123456789012", 1, 0, False), ("123456789012", 0, 1, False)],
    ids=["good", "wrong account", "no cluster", "no access"])
@pytest.mark.parametrize("shell", SHELLS)
def test_reconnect_proves_access_before_anything_else(shell, home, account, update, allowed, works):
    tool(home / "bin/aws", f'case "$*" in *get-caller-identity*) echo {account};; *) echo "aws $@" >> "$HOME/calls"; exit {update};; esac\n')
    tool(home / "bin/kubectl", f'echo "kubectl $@" >> "$HOME/calls"\nexit {allowed}\n')
    out = sh(shell, home, "source scripts/week8-env.sh; reconnect && echo next-step")
    assert ("next-step" in out) == works and ("No access" in out) == (not works)
    if works:
        calls = (home / "calls").read_text().splitlines()
        assert "eks update-kubeconfig --name llm-w7" in calls[0] and "--context week7-eks auth can-i list secrets -n kube-system" in calls[1]
