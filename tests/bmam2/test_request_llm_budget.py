"""Per-request LLM budget: counting via instrument_client + headers via middleware."""

import asyncio

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.middleware.llm_budget import LLMBudgetMiddleware
from src.services import openai_cost


class _Create:
    def __init__(self, response):
        self.response = response

    async def create(self, *args, **kwargs):
        await asyncio.sleep(0)
        return self.response


class _Usage:
    prompt_tokens = 3
    completion_tokens = 2
    total_tokens = 5


class _Resp:
    model = "fake"
    usage = _Usage()


class _FakeClient:
    def __init__(self):
        self.chat = type("Chat", (), {})()
        self.chat.completions = _Create(_Resp())
        self.embeddings = _Create(_Resp())


def _app(client):
    app = FastAPI()

    @app.get("/work")
    async def work():
        await client.chat.completions.create(model="fake", messages=[])
        # Concurrent sub-tasks share the request's stats dict.
        await asyncio.gather(
            client.embeddings.create(model="fake", input="a"),
            client.embeddings.create(model="fake", input="b"),
        )
        return {"ok": True}

    @app.get("/idle")
    async def idle():
        return {"ok": True}

    app.add_middleware(LLMBudgetMiddleware)
    return app


def test_headers_count_calls_per_request():
    client = openai_cost.instrument_client(_FakeClient(), scope="t")
    http = TestClient(_app(client))
    r = http.get("/work")
    assert r.headers["x-bmam-llm-calls"] == "1"
    assert r.headers["x-bmam-embedding-calls"] == "2"
    r2 = http.get("/idle")
    assert r2.headers["x-bmam-llm-calls"] == "0"
    assert r2.headers["x-bmam-embedding-calls"] == "0"


def test_no_request_bound_is_noop():
    client = openai_cost.instrument_client(_FakeClient(), scope="t")
    asyncio.run(client.chat.completions.create(model="fake", messages=[]))
    assert openai_cost.current_request_llm_stats() is None
