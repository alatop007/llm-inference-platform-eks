"""Does a second replica get calls? A fake engine, a steady load and a summary."""
import asyncio
import json
import os
import statistics
import sys
import time
from collections import Counter


def engine():
    """Like vLLM capped at 8: each call takes 2 s, the rest wait. Replies name the pod."""
    from fastapi import FastAPI, Request
    from fastapi.responses import StreamingResponse

    app, slots, pod = FastAPI(), asyncio.Semaphore(8), os.environ["HOSTNAME"]
    choice = {"text": "ok", "finish_reason": "stop"}

    @app.get("/health")
    async def health():
        return "ok"

    @app.post("/v1/completions")
    async def complete(request: Request):
        async def stream():
            async with slots:
                await asyncio.sleep(2)
                yield "data: " + json.dumps({"system_fingerprint": pod, "choices": [choice]}) + "\n\n"
            yield "data: [DONE]\n\n"

        if (await request.json()).get("stream"):
            return StreamingResponse(stream(), media_type="text/event-stream")
        async with slots:
            await asyncio.sleep(2)
        return {"system_fingerprint": pod, "choices": [choice]}

    return app


async def load(seconds, at_once):
    """Plain calls to small and streaming calls to chat, each through a gateway of its own."""
    import httpx

    async def worker(client, model):
        while (began := time.time()) < stop:
            pod, result = "", "ok"
            try:
                r = await client.post(f"http://gateway-{model}:8080/v1/completions", json={"model": model, "stream": model == "chat"})
                if r.status_code != 200:
                    result = str(r.status_code)
                elif model == "chat" and "[DONE]" not in r.text:
                    result = "cut off"
                else:
                    pod = json.loads(r.text.split("data: ")[1] if model == "chat" else r.text)["system_fingerprint"]
            except httpx.HTTPError as exc:
                result = type(exc).__name__
            print(json.dumps([round(began, 2), round(time.time() - began, 2), model, pod, result]), flush=True)
            if result != "ok":
                await asyncio.sleep(0.5)

    limits = httpx.Limits(max_connections=None)
    async with httpx.AsyncClient(timeout=60, limits=limits) as client:
        for m in ("small", "chat"):
            while True:
                try:
                    await client.get(f"http://gateway-{m}:8080/health")
                    break
                except httpx.HTTPError:
                    await asyncio.sleep(0.2)
        stop = time.time() + seconds
        await asyncio.gather(*(worker(client, m) for m in ("small", "chat") for _ in range(at_once)))


def summary(rows, ready, leaving):
    """Split by when each call started: one replica, two replicas, the first one leaving."""
    first = {m: next(r[3] for r in rows if r[2] == m and r[3]) for m in ("small", "chat")}
    phases = (("one replica", 0, ready), ("two replicas", ready, leaving), ("first one leaving", leaving, 1e12))
    out = []
    for model, kind in (("small", "plain"), ("chat", "stream")):
        for phase, start, end in phases:
            calls = [r for r in rows if r[2] == model and start <= r[0] < end]
            done = [r for r in calls if r[4] == "ok"]
            out.append(dict(calls=kind, phase=phase, first=sum(r[3] == first[model] for r in done),
                            second=sum(r[3] != first[model] for r in done),
                            failed=dict(Counter(r[4] for r in calls if r[4] != "ok")),
                            median_s=round(statistics.median(r[1] for r in done), 1) if done else None))
    return out


if __name__ == "__main__":
    if sys.argv[1] == "load":
        asyncio.run(load(float(sys.argv[2]), int(sys.argv[3])))
    else:
        with open(sys.argv[2]) as f:
            for line in summary([json.loads(x) for x in f], float(sys.argv[3]), float(sys.argv[4])):
                print(" ".join(f"{k}={v}" for k, v in line.items()))
