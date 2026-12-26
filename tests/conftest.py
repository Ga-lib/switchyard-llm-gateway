import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from redis.asyncio import Redis

from bench.fake import FakeProvider, provider, routes, serve
from switchyard.app import create_app
from switchyard.config import Config
from switchyard.keys import hash_key
from switchyard.telemetry import Telemetry

# Every parallel worker empties its own database before each test: 15, 14, 13 and so on.
WORKER = int(os.environ.get("PYTEST_XDIST_WORKER", "gw0").removeprefix("gw"))
REDIS_URL = f"{os.environ.get('TEST_REDIS_HOST', 'redis://127.0.0.1:6379')}/{15 - WORKER}"
KEY = "sy_test"
OTHER_KEY = "sy_other"


@dataclass
class Rig:
    """A gateway on a real port, in front of fake providers."""

    fake: FakeProvider
    client: httpx.AsyncClient
    redis: Redis
    app: Any
    metrics: InMemoryMetricReader = field(default_factory=InMemoryMetricReader)
    spans: InMemorySpanExporter = field(default_factory=InMemorySpanExporter)

    async def chat(self, model: str = "smart", **options: Any) -> httpx.Response:
        headers = options.pop("headers", {})
        body = {"model": model, "messages": [{"role": "user", "content": "Hi"}], **options}
        return await self.client.post("/v1/chat/completions", json=body, headers=headers)

    async def spent(self) -> float:
        return (await self.client.get("/v1/usage")).json()["spent_usd"]

    def breaker(self, key: str) -> Any:
        return self.app.state.gateway.router.breakers[key]

    def counter(self, name: str) -> dict[tuple[str, ...], float]:
        """Values of one metric, by its sorted label values."""
        found = {}
        data = self.metrics.get_metrics_data()
        for resource in data.resource_metrics if data else []:
            for scope in resource.scope_metrics:
                for metric in scope.metrics:
                    if metric.name == name:
                        for point in metric.data.data_points:
                            labels = tuple(v for _, v in sorted(point.attributes.items()))
                            if point.value:
                                found[labels] = point.value
        return found


@pytest.fixture
async def make_rig() -> AsyncIterator[Any]:
    redis = Redis.from_url(REDIS_URL, decode_responses=True)
    await redis.flushdb()
    async with AsyncExitStack() as stack:

        async def make(
            models: dict[str, list[str]], *, team: dict[str, Any] | None = None, **settings: Any
        ) -> Rig:
            fake = FakeProvider()
            url = await stack.enter_async_context(serve(fake.app))
            generous = {"requests_per_minute": 6000, "burst": 1000, "monthly_budget_usd": 10}
            config = Config.model_validate(
                {
                    "providers": {
                        "groq": provider(url),
                        "gemini": provider(url),
                        "claude": provider(url, "anthropic"),
                    },
                    "models": {name: routes(*names) for name, names in models.items()},
                    "teams": {"test": {**generous, **(team or {})}, "other": generous},
                    "timeouts": {"attempt": 0.3, "idle": 0.3, "total": 1},
                    **settings,
                }
            )
            reader, exporter = InMemoryMetricReader(), InMemorySpanExporter()
            app = create_app(
                config,
                {hash_key(KEY): "test", hash_key(OTHER_KEY): "other"},
                Redis.from_url(REDIS_URL, decode_responses=True),
                Telemetry([reader], [SimpleSpanProcessor(exporter)]),
            )
            base = await stack.enter_async_context(serve(app))
            client = await stack.enter_async_context(
                httpx.AsyncClient(
                    base_url=base, headers={"Authorization": f"Bearer {KEY}"}, timeout=10
                )
            )
            return Rig(fake, client, redis, app, reader, exporter)

        yield make
    await redis.aclose()
