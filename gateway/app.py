import json
import logging
from contextlib import asynccontextmanager
from uuid import uuid4

import anyio
import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from prometheus_client import CollectorRegistry, Counter, Gauge, generate_latest
from prometheus_client.exposition import CONTENT_TYPE_LATEST

TARGETS = {"small": "http://vllm-small:8000", "chat": "http://vllm-chat:8000"}
log = logging.getLogger("uvicorn.error")


def create_app(transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    registry = CollectorRegistry()
    requests = Counter("week7_requests", "Valid requests by outcome",
                       ["model", "outcome"], registry=registry)
    active = Gauge("week7_inflight_requests", "Active calls", ["model"], registry=registry)
    for alias in TARGETS:
        active.labels(alias)
        for outcome in ("complete", "error", "truncated", "cancelled"):
            requests.labels(alias, outcome)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        timeout = httpx.Timeout(180, connect=5, pool=5)
        # A kept connection stays on one pod, so calls would never reach a new replica.
        limits = httpx.Limits(max_connections=100, max_keepalive_connections=0)
        async with httpx.AsyncClient(timeout=timeout, limits=limits, trust_env=False,
                                     transport=transport) as client:
            app.state.client = client
            yield

    api = FastAPI(lifespan=lifespan)

    @api.get("/health")
    async def health():
        return {"status": "up"}

    @api.get("/metrics")
    async def metrics():
        return Response(generate_latest(registry), headers={"content-type": CONTENT_TYPE_LATEST})

    @api.post("/v1/chat/completions")
    @api.post("/v1/completions")
    async def route(request: Request):
        try:
            body = await request.json()
        except (ValueError, UnicodeError) as exc:
            raise HTTPException(400, "Invalid JSON") from exc
        model = body.get("model") if isinstance(body, dict) else None
        if not isinstance(model, str) or model not in TARGETS:
            raise HTTPException(400, "model must be small or chat")
        if not isinstance(body.get("stream", False), bool) or body.get("n", 1) != 1:
            raise HTTPException(400, "Use a Boolean stream flag and one completion")
        rid = request.headers.get("x-request-id", "")
        if len(rid) != 32 or not rid.isascii() or not rid.isalnum():
            rid = uuid4().hex
        client = request.app.state.client
        try:
            upstream = client.build_request("POST", TARGETS[model] + request.url.path,
                                            json=body, headers={"X-Request-ID": rid})
        except ValueError as exc:
            raise HTTPException(400, "Body is not valid JSON") from exc
        active.labels(model).inc()

        def finish(result: str):
            active.labels(model).dec()
            requests.labels(model, result).inc()
            log.info("id=%s model=%s outcome=%s", rid, model, result)

        try:
            reply = await client.send(upstream, stream=True)
        except httpx.TimeoutException as exc:
            finish("error")
            raise HTTPException(504, "Model timed out") from exc
        except httpx.HTTPError as exc:
            finish("error")
            raise HTTPException(502, "Model unavailable") from exc
        except anyio.get_cancelled_exc_class():
            finish("cancelled")
            raise

        media = reply.headers.get("content-type", "application/json").split(";")[0]
        if not reply.is_success or not body.get("stream"):
            result = "error"
            try:
                data = await reply.aread()
                if reply.is_success:
                    result = "complete"
                return Response(data, status_code=reply.status_code, media_type=media)
            except httpx.TimeoutException as exc:
                raise HTTPException(504, "Body timeout") from exc
            except httpx.HTTPError as exc:
                raise HTTPException(502, "Incomplete body") from exc
            finally:
                finish(result)
                with anyio.CancelScope(shield=True):
                    await reply.aclose()
        if media != "text/event-stream":
            finish("error")
            await reply.aclose()
            raise HTTPException(502, "Expected an event stream")

        async def stream():
            result = "truncated"
            content = ended = False
            try:
                async for line in reply.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        if not (content and ended):
                            return
                        yield b"data: [DONE]\n\n"
                        result = "complete"
                        return
                    event = json.loads(data)
                    if "error" in event:
                        result = "error"
                        yield f"{line}\n\n".encode()
                        return
                    for choice in event["choices"]:
                        delta = choice.get("delta") or {}
                        content |= bool(delta.get("content") or choice.get("text"))
                        ended |= choice.get("finish_reason") in ("stop", "length")
                    yield f"{line}\n\n".encode()
            except (GeneratorExit, anyio.get_cancelled_exc_class()):
                result = "cancelled"
                raise
            except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
                log.warning("id=%s interrupted: %s", rid, type(exc).__name__)
            finally:
                finish(result)
                with anyio.CancelScope(shield=True):
                    await reply.aclose()

        return StreamingResponse(stream(), media_type=media, headers={"X-Request-ID": rid})

    return api


app = create_app()
