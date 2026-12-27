import json
import socket
import threading
import time
from contextlib import contextmanager

import anyio
import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from gateway import app as gw

PATH = "/v1/chat/completions"


@contextmanager
def client(app):
    with serve(app) as url, httpx.Client(base_url=url, trust_env=False) as connection:
        yield connection


@pytest.mark.parametrize("alias,path", [("small", PATH), ("chat", "/v1/completions")])
def test_routes_by_model(alias, path):
    def echo(req):
        return httpx.Response(200, json={"url": str(req.url), "data": json.loads(req.content)})
    body = {"model": alias, "temperature": 0}
    with client(gw.create_app(httpx.MockTransport(echo))) as c:
        assert c.post(path, json=body).json() == {
            "url": f"http://vllm-{alias}:8000{path}", "data": body}


def test_rejects_unknown():
    def unexpected(req):
        pytest.fail("Rejected input reached a model")
    with client(gw.create_app(httpx.MockTransport(unexpected))) as c:
        for data in (b"{", b"{}", b'{"model":[]}', b'{"model":"missing"}',
                     b'{"model":"small","temperature":NaN}'):
            assert c.post(PATH, content=data).status_code == 400


@pytest.mark.parametrize("status", [429, 503, 502, 504])
def test_passes_errors(status):
    def fail(req):
        if status == 502:
            raise httpx.ConnectError("offline")
        if status == 504:
            raise httpx.ReadTimeout("late")
        return httpx.Response(status, json={"error": "busy"})
    with client(gw.create_app(httpx.MockTransport(fail))) as c:
        assert c.post(PATH, json={"model": "chat"}).status_code == status


class Events(httpx.AsyncByteStream):
    def __init__(self, partial=False):
        self.partial = partial
        self.release = threading.Event()
        self.closed = threading.Event()

    async def __aiter__(self):
        yield b'data: {"choices":[{"delta":{"content":"first"}}]}\n'
        yield b'\n'
        if self.partial:
            return
        with anyio.fail_after(5):
            while not self.release.is_set():
                await anyio.sleep(0.01)
        yield b'data: {"choices":[{"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'

    async def aclose(self):
        self.closed.set()


def streaming_app(events):
    def source(req):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=events)
    return gw.create_app(httpx.MockTransport(source))


def test_truncated_stream():
    with client(streaming_app(Events(partial=True))) as c:
        result = c.post(PATH, json={"model": "chat", "stream": True})
        assert "first" in result.text and "[DONE]" not in result.text
        assert 'week7_requests_total{model="chat",outcome="truncated"} 1.0' in c.get("/metrics").text


@contextmanager
def serve(app):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", ws="none"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started:
                if time.monotonic() > deadline or not thread.is_alive():
                    pytest.fail("Gateway did not start")
                time.sleep(0.01)
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(7)
            assert not thread.is_alive()


@pytest.mark.parametrize("disconnect", [False, True], ids=["before_finish", "client_disconnect"])
def test_streams_before_finish(disconnect):
    events = Events()
    with client(streaming_app(events)) as c:
        with c.stream("POST", PATH, json={"model": "small", "stream": True}) as r:
            assert r.headers["content-type"].startswith("text/event-stream")
            lines = r.iter_lines()
            assert "first" in next(lines)
            if not disconnect:
                events.release.set()
                assert "data: [DONE]" in list(lines)
        assert events.closed.wait(3)
        outcome = "cancelled" if disconnect else "complete"
        assert f'week7_requests_total{{model="small",outcome="{outcome}"}} 1.0' in c.get("/metrics").text


def test_every_call_opens_a_new_connection(monkeypatch):
    # A reused connection stays on the pod it first reached, so a new replica would get nothing.
    model = FastAPI()

    @model.post(PATH)
    async def port(request: Request):
        return {"port": request.client.port}

    with serve(model) as url:
        monkeypatch.setitem(gw.TARGETS, "small", url)
        with client(gw.create_app()) as c:
            assert len({c.post(PATH, json={"model": "small"}).json()["port"] for _ in range(3)}) == 3
