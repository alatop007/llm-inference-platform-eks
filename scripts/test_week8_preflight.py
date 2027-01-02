import os
import subprocess
from pathlib import Path

import pytest

GOOD = {"get-caller-identity": "{}", "L-3819A6DF": "12.0", "L-34B43A08": "32.0", "describe-cluster-versions": "STANDARD_SUPPORT",
        "describe-availability-zones": "us-east-1a\nus-east-1b", "describe-instance-type-offerings": "us-east-1b\nus-east-1a",
        "get-parameter": "ami-0abc", "get-spot-placement-scores": "7",
        "describe-spot-price-history": "g5.xlarge\tus-east-1a\t0.4\ng5.xlarge\tus-east-1b\t0.5\ng5.xlarge\tus-east-1f\t0.1"}


@pytest.mark.parametrize("change,code,text", [
    ({}, 0, "ok    GPU Spot quota 12.0"),
    ({}, 0, "g5.xlarge Spot in us-east-1a: $0.400/hr"),
    ({}, 0, "room for a third g5.xlarge, if AWS has one"),
    ({"L-3819A6DF": "11.0"}, 0, "WARN  GPU Spot quota 11.0 vCPUs: skip the Spot drill"),
    ({"L-3819A6DF": "8.0"}, 0, "WARN  GPU Spot quota 8.0 vCPUs: skip the Spot drill"),
    ({"L-3819A6DF": "7.0"}, 1, "FAIL  GPU Spot quota"),
    ({"L-3819A6DF": "0.0"}, 1, "FAIL  GPU Spot quota"),
    ({"L-3819A6DF": None}, 1, "FAIL  GPU Spot quota"),
    ({"L-34B43A08": "2.0"}, 1, "FAIL  standard Spot quota"),
    ({"describe-cluster-versions": "EXTENDED_SUPPORT"}, 1, "FAIL  EKS 1.35"),
    ({"describe-instance-type-offerings": "us-east-1a"}, 1, "FAIL  g5.xlarge is not sold in us-east-1b"),
    ({"describe-availability-zones": None}, 1, "FAIL  could not list zones"),
    ({"describe-availability-zones": "us-east-1f\nus-east-1b\nus-east-1a"}, 0, "ok    g5.xlarge is sold in us-east-1a"),
    ({"describe-spot-price-history": "g5.xlarge\tus-east-1a\t0.4"}, 1, "FAIL  no g5.xlarge Spot price in us-east-1b"),
    ({"describe-spot-price-history": "g5.xlarge\tus-east-1a\t0.4\ng5.xlarge\tus-east-1b\t0.9"}, 1, "over the $0.80 limit"),
    ({"get-parameter": "None"}, 1, "FAIL  no NVIDIA node image"),
    ({"get-caller-identity": None}, 1, "aws login"),
    ({"get-spot-placement-scores": None}, 0, "Ready"),
])
def test_preflight(tmp_path, change, code, text):
    answers = tmp_path / "answers"
    answers.mkdir()
    for key, value in (GOOD | change).items():
        if value is not None:
            (answers / key).write_text(value + "\n")
    aws = tmp_path / "aws"
    aws.write_text(f'#!/bin/bash\nfor word in "$@"; do [[ -f {answers}/$word ]] && exec cat "{answers}/$word"; done\nexit 1\n')
    aws.chmod(0o700)
    env = dict(PATH=f"{tmp_path}:{os.environ['PATH']}", AWS_PROFILE="fixture")
    p = subprocess.run(["bash", Path(__file__).with_name("week8-preflight.sh")], env=env, capture_output=True, text=True)
    assert p.returncode == code and text in p.stdout, p.stdout + p.stderr
    assert ("Ready." in p.stdout) == (code == 0)
