"""Try a model's routes in order until one of them answers."""

import asyncio
import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass, field

from .breaker import Breaker
from .config import Config, Route
from .errors import GatewayError, ProviderError
from .providers import Adapter, Json

log = logging.getLogger(__name__)


@dataclass
class Attempt:
    route: Route
    outcome: str  # "ok", or why it failed or was skipped
    seconds: float = 0.0
    called: bool = True  # False if no request was sent


@dataclass
class Answer[T]:
    value: T
    route: Route
    attempts: list[Attempt] = field(default_factory=list)


Observer = Callable[[Attempt], None]


class Router:
    def __init__(self, config: Config, adapters: dict[str, Adapter]) -> None:
        self._config = config
        self._adapters = adapters
        self.breakers = {
            route.key: Breaker(config.breaker)
            for routes in config.models.values()
            for route in routes
        }

    async def complete(
        self, request: Json, routes: list[Route], broken: set[str], observe: Observer
    ) -> Answer[Json]:
        async def call(adapter: Adapter, route: Route) -> Json:
            return await adapter.complete(request, route.model)

        return await self._first_working(request, routes, broken, observe, call)

    async def stream(
        self, request: Json, routes: list[Route], broken: set[str], observe: Observer
    ) -> Answer[AsyncGenerator[Json]]:
        """Return once a provider has sent its first word. Until then, switching is safe."""

        async def call(adapter: Adapter, route: Route) -> AsyncGenerator[Json]:
            chunks = adapter.stream(request, route.model)
            waiting: list[Json] = []
            try:
                async for chunk in chunks:
                    waiting.append(chunk)
                    if _has_output(chunk):
                        return self._rest(waiting, chunks, route)
            except BaseException:
                await chunks.aclose()
                raise
            raise ProviderError("empty_stream", "The stream ended before the first word.")

        return await self._first_working(request, routes, broken, observe, call)

    async def _rest(
        self, waiting: list[Json], chunks: AsyncGenerator[Json], route: Route
    ) -> AsyncGenerator[Json]:
        finished = False
        try:
            for chunk in waiting:
                finished = finished or _is_finished(chunk)
                yield chunk
            while True:
                try:
                    async with asyncio.timeout(self._config.timeouts.idle):
                        chunk = await anext(chunks)
                except StopAsyncIteration:
                    break
                except Exception as caught:
                    raise _as_provider_error(caught) from caught
                finished = finished or _is_finished(chunk)
                yield chunk
            if not finished:
                raise ProviderError("cut_off", "The provider ended the answer early.")
        except ProviderError:
            self.breakers[route.key].failure()
            raise
        finally:
            await chunks.aclose()

    async def _first_working[T](
        self,
        request: Json,
        routes: list[Route],
        broken: set[str],
        observe: Observer,
        call: Callable[[Adapter, Route], Awaitable[T]],
    ) -> Answer[T]:
        attempts: list[Attempt] = []
        deadline = time.monotonic() + self._config.timeouts.total

        def note(attempt: Attempt) -> None:
            attempts.append(attempt)
            observe(attempt)

        for route in routes:
            adapter = self._adapters[route.provider]
            breaker = self.breakers[route.key]
            if route.provider in broken:
                note(Attempt(route, "simulated_outage", called=False))
                continue
            if not adapter.supports(request):
                note(Attempt(route, "unsupported", called=False))
                continue
            start = time.monotonic()
            if start >= deadline:
                break
            if not breaker.allow():
                note(Attempt(route, "circuit_open", called=False))
                continue
            try:
                async with asyncio.timeout(min(self._config.timeouts.attempt, deadline - start)):
                    value = await call(adapter, route)
            except Exception as caught:
                error = _as_provider_error(caught)
                note(Attempt(route, error.reason, time.monotonic() - start))
                if error.counts:
                    breaker.failure(open_now=error.open_now, retry_after=error.retry_after)
                else:
                    breaker.release()
                if not error.fallback:
                    raise GatewayError(400, "invalid_request", str(error)) from error
            except BaseException:
                breaker.release()
                raise
            else:
                breaker.success()
                note(Attempt(route, "ok", time.monotonic() - start))
                return Answer(value, route, attempts)

        raise self._nobody_answered(attempts)

    def _nobody_answered(self, attempts: list[Attempt]) -> GatewayError:
        if attempts and all(a.outcome == "unsupported" for a in attempts):
            return GatewayError(400, "unsupported", "No provider for this model supports this.")
        waits = [self.breakers[a.route.key].retry_in for a in attempts]
        return GatewayError(
            503,
            "no_provider_available",
            "No provider could answer. Try again shortly.",
            headers={"Retry-After": str(max(1, round(min(waits, default=1))))},
            attempts=[{"provider": a.route.provider, "outcome": a.outcome} for a in attempts],
        )


def _as_provider_error(error: Exception) -> ProviderError:
    if isinstance(error, ProviderError):
        return error
    if isinstance(error, TimeoutError):
        return ProviderError("timeout", "The provider took too long.")
    # The adapter met a reply it does not understand. Another provider may do better.
    log.warning("unexpected reply from a provider: %s", type(error).__name__)
    return ProviderError("bad_response", "The provider sent an unexpected reply.")


def _has_output(chunk: Json) -> bool:
    for choice in chunk.get("choices") or []:
        delta = choice.get("delta") or {}
        if choice.get("finish_reason") or any(
            delta.get(key) for key in ("content", "reasoning", "reasoning_content", "tool_calls")
        ):
            return True
    return False


def _is_finished(chunk: Json) -> bool:
    return any(choice.get("finish_reason") for choice in chunk.get("choices") or [])
