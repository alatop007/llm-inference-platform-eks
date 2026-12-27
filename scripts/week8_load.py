"""Keep N streaming calls going through the gateway and log every one. Ctrl-C stops it.

python scripts/week8_load.py OUT.jsonl --model chat --at-once 24
"""
import argparse
import asyncio
import json
import random
import signal
import time
from datetime import datetime, timezone

import httpx


async def call(client, url, model, tokens):
    """One call: when it started, time to first token, total time and how it ended."""
    began, first, result = time.time(), None, "cut off"
    # Random numbers, so no answer comes from the prefix cache.
    body = dict(model=model, stream=True, max_tokens=tokens, ignore_eos=True,
                prompt=" ".join(str(random.randrange(10000)) for _ in range(40)))
    try:
        async with client.stream("POST", f"{url}/v1/completions", json=body) as r:
            if r.status_code != 200:
                result = f"refused {r.status_code}"
            else:
                async for line in r.aiter_lines():
                    if line == "data: [DONE]":
                        result = "ok"
                        break
                    if first is None and line.startswith("data:"):
                        first = round(time.time() - began, 3)
    except httpx.HTTPError as exc:
        result = "cut off" if first is not None else f"refused {type(exc).__name__}"
    return dict(start=round(began, 3), utc=f"{datetime.fromtimestamp(began, timezone.utc):%H:%M:%S}",
                ttft=first, seconds=round(time.time() - began, 3), result=result)


def tally(rows):
    """Cut off means the answer had started. Refused means it never did."""
    first = sorted(r["ttft"] for r in rows if r["result"] == "ok")
    p95 = f"{first[max(0, -(-95 * len(first) // 100) - 1)]:.2f}s" if first else "none"
    return (f"ok={len(first)} cut_off={sum(r['result'] == 'cut off' for r in rows)} "
            f"refused={sum(r['result'].startswith('refused') for r in rows)} p95_ttft={p95}")


async def run(url, model, at_once, tokens, seconds, out):
    stop, rows = asyncio.Event(), []
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)

    async def worker(client):
        while True:
            row = await call(client, url, model, tokens)
            rows.append(row)
            print(json.dumps(row), file=out, flush=True)
            if row["result"] != "ok":
                await asyncio.sleep(0.5)

    async def report():
        shown = 0
        while True:
            await asyncio.sleep(10)
            print(f"{datetime.now(timezone.utc):%H:%M:%S}", tally(rows[shown:]), flush=True)
            shown = len(rows)

    limits = httpx.Limits(max_connections=None, max_keepalive_connections=0)
    async with httpx.AsyncClient(timeout=httpx.Timeout(300, connect=5), limits=limits, trust_env=False) as client:
        tasks = [asyncio.create_task(t) for t in (*(worker(client) for _ in range(at_once)), report())]
        try:
            await asyncio.wait_for(stop.wait(), seconds)
        except TimeoutError:
            pass
        for t in tasks:
            t.cancel()
        ended = await asyncio.gather(*tasks, return_exceptions=True)
    for problem in ended:
        if not isinstance(problem, asyncio.CancelledError):
            raise problem
    print("total", tally(rows))
    return rows


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("out")
    cli.add_argument("--model", default="chat")
    cli.add_argument("--at-once", type=int, default=24)
    cli.add_argument("--tokens", type=int, default=128)
    cli.add_argument("--seconds", type=int, default=3600)
    cli.add_argument("--url", default="http://127.0.0.1:18080")
    a = cli.parse_args()
    with open(a.out, "x") as f:
        asyncio.run(run(a.url, a.model, a.at_once, a.tokens, a.seconds, f))
