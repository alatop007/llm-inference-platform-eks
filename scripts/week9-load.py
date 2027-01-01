#!/usr/bin/env python3
"""Send week9.py's conversations through the router on kind. Usage: week9-load.py <name> [sessions]"""
import pathlib
import subprocess
import sys
import time
from collections import Counter

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "kaggle"))
import week9

CONTEXT = ["kubectl", "--context", "kind-llm-w9"]


def main():
    name = sys.argv[1]
    week9.SESSIONS = int(sys.argv[2]) if len(sys.argv) > 2 else 24
    pods = subprocess.run([*CONTEXT, "get", "pod", "-l", "app=engine", "--field-selector=status.phase=Running", "-o", "name"],
                          check=True, capture_output=True, text=True).stdout.split()
    ports = [8101 + i for i in range(len(pods))]
    targets = [("svc/router-epp", f"{week9.ROUTER}:8081"), *((pod, f"{port}:8000") for pod, port in zip(pods, ports))]
    forwards = [subprocess.Popen([*CONTEXT, "port-forward", *t], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for t in targets]
    try:
        time.sleep(2)
        week9.until_ready(week9.ROUTER, *forwards, seconds=30)
        before = [week9.counters(p) for p in ports]
        rows = week9.conversations(f"{name}-{time.time():.0f}")
        after = []
        for port, old in zip(ports, before):
            try:
                after.append(week9.counters(port))
            except OSError:  # this engine went away during the run
                after.append(old)
        print(name, {k: v for k, v in week9.summary(rows, before, after).items() if v != ""})
        for pod, old, new in zip(pods, before, after):
            asked, hit = (int(n - o) for n, o in zip(new, old))
            print(f"  {pod}: {f'{asked} prompt tokens, {hit} from cache' if asked else 'no numbers'}")
        for result, n in Counter(r["result"] for r in rows if r["result"] != "ok").items():
            print(f"  {n} x {result}")
    finally:
        for f in forwards:
            f.terminate()


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    main()
