import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ACCOUNT = "123456789012"
# What a clean account with enough quota says. A test changes one of these.
CLEAN = {"get-caller-identity": ACCOUNT, "L-3819A6DF": "12.0", "L-34B43A08": "32.0", "describe-cluster-versions": "STANDARD_SUPPORT",
         "describe-availability-zones": "us-east-1a\nus-east-1b", "describe-instance-type-offerings": "us-east-1b\nus-east-1a",
         "get-parameter": "ami-0abc", "get-spot-placement-scores": "7",
         "describe-spot-price-history": "g5.xlarge\tus-east-1a\t0.4\ng5.xlarge\tus-east-1b\t0.5"}
CLEAN |= {op: "[]" for op in ("list-clusters", "describe-instances", "describe-nat-gateways", "describe-load-balancers", "describe-volumes",
                              "describe-addresses", "describe-repositories", "describe-vpcs", "describe-log-groups",
                              "list-experiment-templates", "list-roles", "list-queues", "list-rules", "list-aliases")}
NO_CLUSTER = "!An error occurred (ResourceNotFoundException) when calling the DescribeCluster operation: No cluster found for name: llm-w7."
CLEAN["describe-cluster"] = NO_CLUSTER
VPC, CLUSTER = "module.vpc.aws_vpc.this[0]", "module.eks.aws_eks_cluster.this[0]"


@pytest.fixture
def cloud(tmp_path):
    """Runs week7-cloud.sh with a fake aws and terraform. Returns exit code, output and what was called."""
    tools, answers = tmp_path / "bin", tmp_path / "answers"
    tools.mkdir()
    answers.mkdir()
    (tools / "aws").write_text(f"""#!/bin/bash
echo "aws $*" >> {tmp_path}/calls
for word in "$@"; do
  [[ -f {answers}/$word ]] || continue
  said=$(< "{answers}/$word")
  if [[ $said == '!'* ]]; then echo "${{said:1}}" >&2; exit 254; fi
  echo "$said"; exit 0
done
exit 1
""")
    (tools / "terraform").write_text(f"""#!/bin/bash
echo "terraform $*" >> {tmp_path}/calls
case "$*" in *"state list"*) cat {tmp_path}/state.txt;; esac
""")
    for tool in tools.iterdir():
        tool.chmod(0o755)
    state = tmp_path / f".local/state/llm-w7/{ACCOUNT}-us-east-1"

    def run(action, typed="", resources=None, said=None, **env_change):
        for key, value in (CLEAN | (said or {})).items():
            (answers / key).unlink(missing_ok=True)
            if value is not None:
                (answers / key).write_text(value)
        if resources is not None:
            state.mkdir(parents=True, exist_ok=True)
            (state / "terraform.tfstate").write_text("{}")
            (tmp_path / "state.txt").write_text("".join(f"{r}\n" for r in resources))
        env = dict(PATH=f"{tools}:{os.environ['PATH']}", HOME=str(tmp_path), AWS_PROFILE="fixture", AWS_REGION="us-east-1",
                   W7_ACCOUNT=ACCOUNT, W7_CIDR="192.0.2.1/32", W7_STATE=str(state), W7_MAX_USD="10", W7_STOP_UTC="2099-01-01T00:00Z")
        env |= env_change
        p = subprocess.run([shutil.which("bash"), "scripts/week7-cloud.sh", action], cwd=ROOT, env=env, input=typed,
                           capture_output=True, text=True, timeout=30)
        calls = tmp_path / "calls"
        return p.returncode, p.stdout + p.stderr, calls.read_text() if calls.exists() else ""
    return run


@pytest.mark.parametrize("change", [{}, {"said": {"describe-instances": '["leftover"]'}}, {"said": {"describe-repositories": '["leftover"]'}},
                                    {"said": {"list-experiment-templates": '["leftover"]'}}, {"said": {"list-roles": '["leftover"]'}},
                                    {"said": {"list-queues": '["leftover"]'}}, {"said": {"list-aliases": '["leftover"]'}},
                                    {"said": {"list-queues": "null"}}, {"said": {"list-roles": None}},
                                    {"said": {"describe-volumes": None}}, {"said": {"describe-addresses": ""}},
                                    {"said": {"get-caller-identity": "000000000000"}}, {"AWS_REGION": "us-west-2"}],
                         ids=["clean", "ec2", "ecr", "drill", "roles", "queue", "key", "null", "roles denied", "denied", "blank", "account", "region"])
def test_only_a_verified_empty_region_passes(cloud, change):
    code, out, _ = cloud("destroy-check", **change)
    assert (code == 0) == (not change) and ("Inventory complete" in out) == (not change), out


def test_up_checks_the_account_again_and_then_applies(cloud):
    code, out, calls = cloud("up", "CREATE llm-w7\n")
    assert code == 0 and "Ready." in out, out
    assert calls.index("describe-spot-price-history") < calls.index(" apply ")


@pytest.mark.parametrize("said", [{"L-3819A6DF": "7.0"}, {"describe-spot-price-history": "g5.xlarge\tus-east-1a\t0.9"},
                                  {"describe-instance-type-offerings": "us-east-1a"}], ids=["quota", "price", "zone"])
def test_up_stops_when_the_preflight_fails(cloud, said):
    code, out, calls = cloud("up", "CREATE llm-w7\n", said=said)
    assert code != 0 and "Not ready" in out and " apply " not in calls


def test_up_refuses_on_top_of_a_half_built_cluster(cloud):
    code, out, calls = cloud("up", "CREATE llm-w7\n", resources=[VPC])
    assert code != 0 and "previous state" in out and " apply " not in calls


def test_down_never_waits_for_the_preflight(cloud):
    code, out, calls = cloud("down", "DRAINED llm-w7\n", resources=[VPC, CLUSTER], said={
        "describe-spot-price-history": None, "describe-cluster-versions": "EXTENDED_SUPPORT", "describe-availability-zones": None})
    assert code == 0 and " destroy " in calls, out
    assert "service-quotas" not in calls and "spot-price" not in calls


def test_down_works_when_the_cluster_was_never_made(cloud):
    code, _, calls = cloud("down", "DRAINED llm-w7\n", resources=[VPC])
    assert code == 0 and " destroy " in calls


@pytest.mark.parametrize("change", [{}, {"resources": [VPC], "said": {"get-caller-identity": "000000000000"}}], ids=["no state", "wrong account"])
def test_down_stops_when_it_cannot_tell_what_it_owns(cloud, change):
    code, _, calls = cloud("down", "DRAINED llm-w7\n", **change)
    assert code != 0 and " destroy " not in calls


@pytest.mark.parametrize("cluster,resources,code,text", [
    (NO_CLUSTER, [VPC], 0, "EKS: absent"),
    (NO_CLUSTER, [VPC, "module.eks.data.aws_eks_cluster.this"], 0, "EKS: absent"),
    ("ACTIVE", [VPC, CLUSTER], 0, "EKS: ACTIVE"),
    ("CREATING", [VPC, CLUSTER], 0, "EKS: CREATING"),
    ("ACTIVE", [VPC], 1, "disagree"),
    (NO_CLUSTER, [VPC, CLUSTER], 1, "disagree"),
    ("!An error occurred (AccessDeniedException)", [VPC], 1, "lookup failed"),
    (NO_CLUSTER, None, 1, "No dedicated state"),
])
def test_status_after_a_create_that_failed_halfway(cloud, cluster, resources, code, text):
    got, out, calls = cloud("status", resources=resources, said={"describe-cluster": cluster})
    assert got == code and text in out, out
    assert " apply " not in calls and " destroy " not in calls


def test_destroy_check_tells_a_leftover_from_a_failed_lookup(cloud):
    code, out, _ = cloud("destroy-check", said={"list-roles": '["a", "b"]'})
    assert code != 0 and "Roles: 2 left" in out and "lookup failed" not in out
    code, out, _ = cloud("destroy-check", said={"list-queues": None, "list-roles": '["a"]'})
    assert code != 0 and "Queue: lookup failed" in out and "Roles: 1 left" in out and "do not assume clean" in out


def test_role_lookup_finds_the_ones_not_named_after_the_cluster(cloud):
    _, _, calls = cloud("destroy-check")
    query = next(c for c in calls.splitlines() if "list-roles" in c)
    assert all(name in query for name in ("llm-w7", "KarpenterController-", "cpu-eks-node-group-"))


def test_status_shows_leftovers_but_fails_when_a_lookup_does(cloud):
    code, out, _ = cloud("status", resources=[VPC], said={"describe-vpcs": '["v"]'})
    assert code == 0 and "LabVPC: 1 left" in out
    code, out, _ = cloud("status", resources=[VPC], said={"describe-vpcs": '["v"]', "describe-volumes": None})
    assert code != 0 and "EBS: lookup failed" in out and "do not assume clean" in out
