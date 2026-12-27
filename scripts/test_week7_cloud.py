import shutil
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("case", ["clean", "ec2", "ecr", "denied", "blank", "account", "region"])
def test_only_a_verified_empty_region_passes(tmp_path, case):
    (tmp_path / "python3").symlink_to(sys.executable)
    aws = tmp_path / "aws"
    aws.write_text("""#!/usr/bin/env python3
import os, sys
case = os.environ["CASE"]
op = sys.argv[2]
if op == "get-caller-identity":
    print("000000000000" if case == "account" else "123456789012")
elif op == "describe-volumes" and case == "denied":
    sys.exit(1)
elif op == "describe-addresses" and case == "blank":
    sys.exit(0)
elif (op, case) in (("describe-instances", "ec2"), ("describe-repositories", "ecr")):
    print('["leftover"]')
else:
    print("[]")
""")
    aws.chmod(0o700)
    env = dict(PATH=str(tmp_path), CASE=case, AWS_PROFILE="fixture",
               AWS_REGION="us-west-2" if case == "region" else "us-east-1",
               W7_ACCOUNT="123456789012")
    script = Path(__file__).with_name("week7-cloud.sh")
    p = subprocess.run([shutil.which("bash"), script, "destroy-check"], env=env,
                       capture_output=True, text=True)
    if case == "clean":
        assert p.returncode == 0 and "Inventory complete" in p.stdout, p.stderr
    else:
        assert p.returncode != 0 and "Inventory complete" not in p.stdout
