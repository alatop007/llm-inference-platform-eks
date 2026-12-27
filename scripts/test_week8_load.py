import asyncio
import io
import json

from fastapi import FastAPI, Response
from fastapi.responses import StreamingResponse
from gateway.test_app import serve

from scripts.week8_load import run, tally


def test_tells_finished_cut_off_and_refused_apart():
    engine, turn = FastAPI(), iter(range(10**6))

    @engine.post("/v1/completions")
    async def complete():
        kind = next(turn) % 3
        if kind == 2:
            return Response(status_code=502)

        async def stream():
            yield 'data: {"choices":[{"text":"a"}]}\n\n'
            if kind == 0:
                yield "data: [DONE]\n\n"
        return StreamingResponse(stream(), media_type="text/event-stream")

    out = io.StringIO()
    with serve(engine) as url:
        rows = asyncio.run(run(url, "chat", 3, 8, 1.5, out))
    assert {r["result"] for r in rows} == {"ok", "cut off", "refused 502"}
    assert [json.loads(line) for line in out.getvalue().splitlines()] == rows
    assert all((r["ttft"] is None) == r["result"].startswith("refused") for r in rows)


def test_p95_is_the_slowest_of_a_small_sample():
    rows = [dict(ttft=t, result="ok") for t in (0.1, 0.2, 9.0)] + [dict(ttft=0.1, result="cut off")]
    assert tally(rows) == "ok=3 cut_off=1 refused=0 p95_ttft=9.00s"
