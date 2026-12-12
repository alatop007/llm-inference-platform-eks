import json
import sys


def load(path):
    return {r["id"]: r for r in map(json.loads, open(path))}


base, other = load(sys.argv[1]), load(sys.argv[2])
diff = [i for i in base if base[i]["output"] != other[i]["output"]]
print(f"different: {len(diff)}/{len(base)}")
for i in diff:
    print(f"\n=== {i} ({base[i]['kind']})")
    print(f"--- {sys.argv[1]}\n{base[i]['output'][:800]}")
    print(f"--- {sys.argv[2]}\n{other[i]['output'][:800]}")
