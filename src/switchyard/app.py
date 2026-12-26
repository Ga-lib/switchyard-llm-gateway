"""The HTTP interface."""

import asyncio
import json
import logging
import os
import time
from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from opentelemetry import trace
from opentelemetry.trace import Span, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from pydantic import BaseModel, ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError

from .config import Config, Route, Team, load_config
from .errors import GatewayError, ProviderError
from .keys import hash_key, parse_keys
from .limits import Limiter, Reservation
from .providers import Adapter, AnthropicAdapter, Json, OpenAIAdapter
from .router import Answer, Attempt, Router
from .schema import ChatRequest, DemoQuestion, input_bytes
from .telemetry import Telemetry, from_environment

log = logging.getLogger(__name__)

DEMO = Path(__file__).with_name("demo")
MAX_BODY = 256 * 1024
# Providers add their own chat template around the messages.
TEMPLATE_TOKENS = 200
# How long a stream may run in total. Also the life of a budget reservation.
MAX_REQUEST_SECONDS = 300


def make_adapters(config: Config, client: httpx.AsyncClient) -> dict[str, Adapter]:
    kinds = {"openai": OpenAIAdapter, "anthropic": AnthropicAdapter}
    return {name: kinds[p.kind](p, client) for name, p in config.providers.items()}


class Gateway:
    """Everything one request needs. Holds no request data itself."""

    def __init__(
        self,
        config: Config,
        keys: dict[str, str],
        redis: Redis,
        client: httpx.AsyncClient,
        telemetry: Telemetry,
    ) -> None:
        self.config = config
        self.redis = redis
        self.telemetry = telemetry
        self._teams = {digest: config.teams[team] for digest, team in keys.items()}
        self.limiter = Limiter(redis, MAX_REQUEST_SECONDS + 60)
        self.router = Router(config, make_adapters(config, client))
        self.telemetry.watch(self.router.breakers)
        self._background: set[asyncio.Task[None]] = set()
        self.later(asyncio.to_thread(telemetry.start_at_zero, config))

    def team(self, request: Request) -> Team:
        scheme, _, key = request.headers.get("authorization", "").partition(" ")
        team = self._teams.get(hash_key(key.strip())) if scheme.lower() == "bearer" else None
        if team is None:
            raise GatewayError(401, "invalid_key", "Send your team key as a Bearer token.")
        return team

    async def chat(self, team: Team, chat: ChatRequest, http: Request) -> Response:
        call = _Call(self, team, chat, http)
        try:
            return await call.run()
        except GatewayError as error:
            call.close(error.code)
            raise
        except BaseException:
            call.close("internal_error")
            raise

    def later(self, work: Any) -> None:
        """Finish work even if the caller has gone and its own task is cancelled."""
        task = asyncio.create_task(work)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def close(self) -> None:
        if self._background:
            await asyncio.wait(self._background, timeout=5)
        await asyncio.to_thread(self.telemetry.close)


class _Call:
    """One chat request, from admission to its final cost."""

    def __init__(self, gateway: Gateway, team: Team, chat: ChatRequest, http: Request) -> None:
        self._gateway = gateway
        self._team = team
        self._chat = chat
        self._started = time.monotonic()
        self._reservation: Reservation | None = None
        self._settled = False
        self._failed_before = False
        self._closed = False
        self._request = chat.for_provider(team.max_output_tokens)
        self._input_bytes = input_bytes(self._request)
        self._broken = _broken_providers(team, http)
        # Unknown names share one label. Otherwise callers could create endless metrics.
        self._model = chat.model if chat.model in gateway.config.models else "unknown"
        self._span: Span = gateway.telemetry.tracer.start_span(
            f"chat {self._model}",
            context=TraceContextTextMapPropagator().extract(dict(http.headers)),
            kind=trace.SpanKind.SERVER,
            attributes={
                "gen_ai.operation.name": "chat",
                "gen_ai.request.model": self._model,
                "gen_ai.request.max_tokens": self._request["max_tokens"],
                "switchyard.team": team.name,
                "switchyard.stream": chat.stream,
            },
        )

    async def run(self) -> Response:
        routes = self._routes()
        output = self._request["max_tokens"]
        # A token is at least one byte, so this can only be too high.
        worst = max(r.cost_nano(self._input_bytes + TEMPLATE_TOKENS, output) for r in routes)
        self._reservation = await self._gateway.limiter.admit(self._team, worst)

        router = self._gateway.router
        if self._chat.stream:
            stream = await router.stream(self._request, routes, self._broken, self._observe)
            self._gateway.telemetry.first_word.record(
                time.monotonic() - self._started, {"model": self._model}
            )
            return StreamingResponse(
                self._relay(stream.value, stream.route),
                media_type="text/event-stream",
                headers=self._headers(stream) | {"Cache-Control": "no-cache"},
            )
        answer = await router.complete(self._request, routes, self._broken, self._observe)
        text = json.dumps(answer.value["choices"])
        self._charge(answer.route, answer.value.get("usage"), len(text))
        self.close("ok")
        return JSONResponse(answer.value, headers=self._headers(answer))

    def _routes(self) -> list[Route]:
        config = self._gateway.config
        name = self._chat.model
        allowed = self._team.models
        if name not in config.models or (allowed is not None and name not in allowed):
            names = ", ".join(allowed or config.models)
            raise GatewayError(404, "model_not_found", f"Use one of these models: {names}.")
        if not config.models[name]:
            raise GatewayError(503, "not_configured", f"No provider is set up for {name}.")
        return config.models[name]

    async def _relay(self, chunks: AsyncGenerator[Json], route: Route) -> AsyncIterator[str]:
        usage: Json | None = None
        written = 0
        outcome = "client_left"
        wants_usage = self._chat.stream_options and self._chat.stream_options.include_usage
        try:
            async with asyncio.timeout(MAX_REQUEST_SECONDS):
                async for chunk in chunks:
                    usage = chunk.get("usage") or usage
                    if chunk.get("choices"):
                        written += _output_bytes(chunk)
                    elif not wants_usage:
                        continue
                    yield _event(chunk)
            outcome = "ok"
            yield "data: [DONE]\n\n"
        except (ProviderError, TimeoutError) as error:
            # Part of the answer is already out, so another provider cannot take over.
            outcome = "stream_broken"
            reason = error.reason if isinstance(error, ProviderError) else "timeout"
            yield _event(
                GatewayError(
                    502, "stream_broken", f"The answer stopped early ({reason}). Please retry."
                ).body
            )
        finally:
            self._charge(route, usage, written)
            self.close(outcome)
            self._gateway.later(chunks.aclose())

    def _observe(self, attempt: Attempt) -> None:
        telemetry = self._gateway.telemetry
        labels = {"provider": attempt.route.provider, "outcome": attempt.outcome}
        telemetry.attempts.add(1, labels)
        if attempt.called:
            telemetry.attempt_duration.record(attempt.seconds, labels)
        if attempt.outcome == "ok" and self._failed_before:
            telemetry.fallbacks.add(1, {"model": self._model, "provider": attempt.route.provider})
        self._failed_before = True
        now = time.time_ns()
        span = telemetry.tracer.start_span(
            f"{attempt.route.provider} {attempt.outcome}",
            context=trace.set_span_in_context(self._span),
            kind=trace.SpanKind.CLIENT,
            start_time=now - int(attempt.seconds * 1e9),
            attributes={
                "gen_ai.provider.name": attempt.route.provider,
                "gen_ai.request.model": attempt.route.model,
                "switchyard.outcome": attempt.outcome,
            },
        )
        if attempt.outcome != "ok":
            span.set_status(Status(StatusCode.ERROR, attempt.outcome))
        span.end(now)

    def _headers(self, answer: Answer[Any]) -> dict[str, str]:
        assert self._reservation  # noqa: S101
        return {
            "X-Switchyard-Provider": answer.route.provider,
            "X-Switchyard-Model": answer.route.model,
            "X-Switchyard-Attempts": ", ".join(
                f"{a.route.provider}={a.outcome}" for a in answer.attempts
            ),
            "X-RateLimit-Remaining": str(self._reservation.remaining_requests),
            "X-Trace-Id": trace.format_trace_id(self._span.get_span_context().trace_id),
        }

    def _charge(self, route: Route, usage: Json | None, output_bytes: int) -> None:
        """Replace the reservation with the real cost, or an estimate if none was sent."""
        if usage and usage.get("prompt_tokens") is not None:
            read = int(usage["prompt_tokens"])
            # Some providers count reasoning only in the total.
            written = max(
                int(usage.get("completion_tokens") or 0), int(usage.get("total_tokens") or 0) - read
            )
        else:
            read, written = -(-self._input_bytes // 4), -(-output_bytes // 4)
        cost = route.cost_nano(read, written)
        self._settle(cost)

        telemetry = self._gateway.telemetry
        labels = {"team": self._team.name, "provider": route.provider}
        telemetry.tokens.add(read, {**labels, "direction": "input"})
        telemetry.tokens.add(written, {**labels, "direction": "output"})
        telemetry.cost.add(cost / 1e9, labels)
        self._span.set_attributes(
            {
                "gen_ai.provider.name": route.provider,
                "gen_ai.response.model": route.model,
                "gen_ai.usage.input_tokens": read,
                "gen_ai.usage.output_tokens": written,
                "switchyard.cost_usd": cost / 1e9,
            }
        )

    def _settle(self, cost: int) -> None:
        if self._reservation and not self._settled:
            self._settled = True
            self._gateway.later(_logged(self._gateway.limiter.settle(self._reservation, cost)))

    def close(self, outcome: str) -> None:
        if self._closed:
            return
        self._closed = True
        self._settle(0)  # does nothing if the cost is already known
        labels = {"team": self._team.name, "model": self._model, "outcome": outcome}
        self._gateway.telemetry.requests.add(1, labels)
        self._gateway.telemetry.duration.record(time.monotonic() - self._started, labels)
        self._span.set_attribute("switchyard.outcome", outcome)
        if outcome not in ("ok", "client_left"):
            self._span.set_status(Status(StatusCode.ERROR, outcome))
        self._span.end()


def create_app(
    config: Config,
    keys: dict[str, str],
    redis: Redis,
    telemetry: Telemetry | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        limits = httpx.Limits(max_connections=200, max_keepalive_connections=50)
        # The router sets the real deadlines. These only catch a stuck connection.
        timeout = httpx.Timeout(MAX_REQUEST_SECONDS, connect=5)
        async with httpx.AsyncClient(limits=limits, timeout=timeout) as client:
            app.state.gateway = Gateway(config, keys, redis, client, telemetry or Telemetry())
            for name, routes in config.models.items():
                log.info("model %s: %s", name, " > ".join(r.key for r in routes) or "no provider")
            yield
            await app.state.gateway.close()
        await redis.aclose()

    app = FastAPI(
        title="Switchyard",
        description="One URL for every LLM call, with fallback, budgets and rate limits.",
        lifespan=lifespan,
    )

    @app.exception_handler(GatewayError)
    async def refuse(_: Request, error: GatewayError) -> JSONResponse:
        return JSONResponse(error.body, error.status, error.headers)

    @app.exception_handler(RedisError)
    async def no_redis(_: Request, error: RedisError) -> JSONResponse:
        # Without Redis there are no budgets, so letting requests through could cost money.
        log.error("redis: %r", error)
        body = GatewayError(503, "limits_unavailable", "Limits cannot be checked right now.").body
        return JSONResponse(body, 503, {"Retry-After": "5"})

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request) -> Response:
        gateway: Gateway = request.app.state.gateway
        team = gateway.team(request)
        return await gateway.chat(team, await _read(request, ChatRequest), request)

    @app.get("/v1/models")
    async def models(request: Request) -> Json:
        gateway: Gateway = request.app.state.gateway
        team = gateway.team(request)
        names = team.models if team.models is not None else list(config.models)
        return {
            "object": "list",
            "data": [{"id": n, "object": "model", "owned_by": "switchyard"} for n in names],
        }

    @app.get("/v1/usage")
    async def usage(request: Request) -> Json:
        """What the team has spent this month, at list prices."""
        gateway: Gateway = request.app.state.gateway
        team = gateway.team(request)
        spent = await gateway.limiter.spent(team) / 1e9
        return {
            "team": team.name,
            "spent_usd": round(spent, 6),
            "budget_usd": team.monthly_budget_usd,
            "remaining_usd": round(max(0.0, team.monthly_budget_usd - spent), 6),
        }

    @app.get("/status")
    async def status(request: Request) -> Json:
        """Which routes are in use right now. Public, so it holds no team data."""
        breakers = request.app.state.gateway.router.breakers
        return {
            "models": {
                name: [
                    {"provider": r.provider, "model": r.model, "circuit": breakers[r.key].state}
                    for r in routes
                ]
                for name, routes in config.models.items()
            }
        }

    @app.get("/healthz")
    async def healthz() -> Json:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz(request: Request) -> Json:
        await request.app.state.gateway.redis.ping()
        return {"status": "ready"}

    if config.demo_team:
        demo_team = config.teams[config.demo_team]
        app.mount("/static", StaticFiles(directory=DEMO))

        @app.get("/", include_in_schema=False)
        async def demo() -> FileResponse:
            return FileResponse(
                DEMO / "index.html",
                headers={"Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'"},
            )

        @app.post("/demo/chat", include_in_schema=False)
        async def demo_chat(request: Request) -> Response:
            """Needs no key. The demo team's rate limit and budget keep it from costing much."""
            gateway: Gateway = request.app.state.gateway
            question = await _read(request, DemoQuestion)
            return await gateway.chat(demo_team, question.as_chat(), request)

    return app


async def _read[T: BaseModel](request: Request, kind: type[T]) -> T:
    body = bytearray()
    async for part in request.stream():
        body += part
        if len(body) > MAX_BODY:
            raise GatewayError(413, "too_large", f"The limit is {MAX_BODY // 1024} KB.")
    try:
        return kind.model_validate_json(bytes(body))
    except ValidationError as error:
        first = error.errors(include_url=False, include_input=False)[0]
        where = ".".join(str(part) for part in first["loc"])
        message = f"{where}: {first['msg']}" if where else first["msg"]
        raise GatewayError(400, "invalid_request", message) from None


def _broken_providers(team: Team, request: Request) -> set[str]:
    """Teams with allow_break can pretend that a provider is down, for one request."""
    header = request.headers.get("x-switchyard-break")
    if not header:
        return set()
    if not team.allow_break:
        raise GatewayError(403, "break_not_allowed", "This team cannot simulate outages.")
    return {name.strip() for name in header.split(",")}


def _output_bytes(chunk: Json) -> int:
    total = 0
    for choice in chunk["choices"]:
        delta = choice.get("delta") or {}
        for key in ("content", "reasoning", "reasoning_content"):
            total += len((delta.get(key) or "").encode())
        if delta.get("tool_calls"):
            total += len(json.dumps(delta["tool_calls"]))
    return total


def _event(data: Json) -> str:
    return f"data: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}\n\n"


async def _logged(work: Any) -> None:
    try:
        await work
    except RedisError as error:
        # The reservation stays until it expires, so the team is not undercharged at once.
        log.error("could not record a cost: %r", error)


def from_env(env: Mapping[str, str] = os.environ) -> FastAPI:
    """Entry point: uvicorn --factory switchyard.app:from_env"""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    config = load_config(env.get("SWITCHYARD_CONFIG", "config/gateway.yaml"), env)
    keys = parse_keys(env.get("SWITCHYARD_KEYS", ""))
    if unknown := set(keys.values()) - config.teams.keys():
        raise ValueError(f"SWITCHYARD_KEYS names unknown teams: {', '.join(sorted(unknown))}")
    redis = Redis.from_url(env["REDIS_URL"], decode_responses=True, socket_timeout=5)
    return create_app(config, keys, redis, from_environment())
