"""Keep N streaming calls going through the gateway and log each one twice: when it is sent, when it ends.

python scripts/week8_load.py OUT.jsonl --model chat --at-once 24

Ctrl-C stops new calls and gives the open ones --drain seconds to finish. A call with no end line
was never accounted for. week8_check.py reads the log.
"""
import argparse
import asyncio
import fcntl
import json
import random
import signal
import time
from contextlib import suppress
from datetime import datetime, timezone
from uuid import uuid4

import httpx


def clock(at):
    return f"{datetime.fromtimestamp(at, timezone.utc):%H:%M:%S}"


async def call(client, url, model, tokens, log):
    """One call. ok is a 200 with text, a normal finish and [DONE]."""
    rid, began = uuid4().hex, time.time()
    log(dict(id=rid, event="start", at=round(began, 3), utc=clock(began)))
    first, text, finish, pod, result = None, False, None, "", "cut off"
    # Random numbers, so no answer comes from the prefix cache.
    body = dict(model=model, stream=True, max_tokens=tokens, ignore_eos=True,
                prompt=" ".join(str(random.randrange(10000)) for _ in range(40)))
    answered = False
    try:
        async with client.stream("POST", f"{url}/v1/completions", json=body, headers={"X-Request-ID": rid}) as r:
            answered = r.status_code == 200
            if not answered:
                result = f"refused {r.status_code}"
            else:
                async for line in r.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    if line[5:].strip() == "[DONE]":
                        result = "ok" if text and finish in ("stop", "length") else "bad answer"
                        break
                    event = json.loads(line[5:])
                    pod = event.get("system_fingerprint") or pod  # the chart puts the pod's name here
                    if event.get("error"):
                        finish = "error"
                    for choice in event.get("choices", []):
                        finish = finish or choice.get("finish_reason")
                        if choice.get("text"):
                            text = True
                            first = first or round(time.time() - began, 3)
    except httpx.HTTPError as exc:
        result = "cut off" if answered else f"refused {type(exc).__name__}"
    except ValueError:
        result = "bad answer"
    except asyncio.CancelledError:
        result = "cancelled"
    ended = time.time()
    row = dict(id=rid, event="end", at=round(ended, 3), utc=clock(ended), started=round(began, 3), ttft=first,
               seconds=round(ended - began, 3), pod=pod, result=result)
    log(row)
    return row


def tally(rows):
    """Refused never started. Cut off started and broke. Cancelled was still open when the drain ran out."""
    first = sorted(r["ttft"] for r in rows if r["result"] == "ok")
    p95 = f"{first[max(0, -(-95 * len(first) // 100) - 1)]:.2f}s" if first else "none"
    ends = " ".join(f"{kind.replace(' ', '_')}={sum(r['result'].startswith(kind) for r in rows)}"
                    for kind in ("cut off", "bad answer", "refused", "cancelled"))
    return f"ok={len(first)} {ends} p95_ttft={p95}"


async def run(url, model, at_once, tokens, seconds, out, drain=120):
    stop, rows = asyncio.Event(), []
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)

    def log(row):
        print(json.dumps(row), file=out, flush=True)

    async def worker(client):
        while not stop.is_set():
            rows.append(await call(client, url, model, tokens, log))
            if rows[-1]["result"] != "ok":
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), 0.5)

    async def report():
        shown = 0
        while True:
            await asyncio.sleep(10)
            print(clock(time.time()), tally(rows[shown:]), flush=True)
            shown = len(rows)

    limits = httpx.Limits(max_connections=None, max_keepalive_connections=0)
    async with httpx.AsyncClient(timeout=httpx.Timeout(300, connect=5), limits=limits, trust_env=False) as client:
        workers = [asyncio.create_task(worker(client)) for _ in range(at_once)]
        reporter = asyncio.create_task(report())
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), seconds)
        stop.set()
        print(f"no new calls, up to {drain} s for the open ones", flush=True)
        _, late = await asyncio.wait(workers, timeout=drain)
        for task in (*late, reporter):
            task.cancel()
        ended = await asyncio.gather(*workers, reporter, return_exceptions=True)
    for problem in ended:
        if isinstance(problem, Exception):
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
    cli.add_argument("--drain", type=int, default=120)
    cli.add_argument("--url", default="http://127.0.0.1:18080")
    a = cli.parse_args()
    with open(a.out, "x") as f:
        fcntl.flock(f, fcntl.LOCK_EX)  # tells week8_check.py that more may come
        asyncio.run(run(a.url, a.model, a.at_once, a.tokens, a.seconds, f, a.drain))
