"""Compare calling a provider directly with calling it through the gateway.

Uses fake providers, so it is free and repeatable. Needs Redis on REDIS_URL.

  python -m bench.run            prints a table and writes bench/results.json
"""

import asyncio
import json
import os
import platform
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

import httpx
import yaml

from switchyard.keys import hash_key

from .fake import provider, routes

FAKE, GATEWAY = "http://127.0.0.1:9101", "http://127.0.0.1:9102"
KEY = "sy_bench"
TIMEOUT = 2.0  # how long both sides wait for a provider
REQUESTS, USERS = 400, 20

SCENARIOS = {
    "Healthy": "ok-50ms",
    "30% of calls fail": "flaky-30",
    "Quota used up (429)": "quota",
    "Provider down (503)": "status-503",
    "Provider hangs": "hang",
}

Call = Callable[[httpx.AsyncClient], Awaitable[httpx.Response]]


def _config() -> dict[str, Any]:
    return {
        "providers": {"primary": provider(FAKE), "backup": provider(FAKE)},
        "models": {
            "plain": routes("primary:ok"),
            **{m: routes(f"primary:{m}", "backup:ok-50ms") for m in SCENARIOS.values()},
        },
        "teams": {"bench": {"requests_per_minute": 1e9, "burst": 10**9, "monthly_budget_usd": 1e6}},
        "timeouts": {"attempt": TIMEOUT, "idle": TIMEOUT, "total": 10},
    }


@asynccontextmanager
async def _servers() -> AsyncIterator[None]:
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "gateway.yaml"
        path.write_text(yaml.safe_dump(_config()))
        env = os.environ | {
            "SWITCHYARD_CONFIG": str(path),
            "SWITCHYARD_KEYS": f"bench:{hash_key(KEY)}",
            "REDIS_URL": os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/9"),
        }
        gateway = ["uvicorn", "--factory", "switchyard.app:from_env", "--port", GATEWAY[-4:]]
        quiet = ["--log-level", "critical", "--no-access-log"]
        processes = [
            await asyncio.create_subprocess_exec(sys.executable, "-m", "bench.fake", FAKE[-4:]),
            await asyncio.create_subprocess_exec(sys.executable, "-m", *gateway, *quiet, env=env),
        ]
        try:
            async with httpx.AsyncClient() as client:
                await _wait(client, f"{FAKE}/docs")
                await _wait(client, f"{GATEWAY}/readyz")
            yield
        finally:
            for process in processes:
                process.terminate()
            for process in processes:
                await asyncio.wait_for(process.wait(), 10)


async def _wait(client: httpx.AsyncClient, url: str) -> None:
    for _ in range(100):
        try:
            if (await client.get(url)).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        await asyncio.sleep(0.1)
    raise RuntimeError(f"{url} did not start")


def _chat(base: str, model: str) -> Call:
    body = {"model": model, "messages": [{"role": "user", "content": "Hi"}], "max_tokens": 100}

    async def call(client: httpx.AsyncClient) -> httpx.Response:
        url = f"{base}/v1/chat/completions"
        return await client.post(url, json=body, headers={"Authorization": f"Bearer {KEY}"})

    return call


async def _measure(call: Call, requests: int, users: int, patience: float) -> dict[str, float]:
    seconds: list[float] = []
    good = 0
    queue = iter(range(requests))

    async def user(client: httpx.AsyncClient) -> None:
        nonlocal good
        for _ in queue:
            start = time.perf_counter()
            with suppress(httpx.HTTPError):
                response = await call(client)
                good += response.status_code == 200
            seconds.append(time.perf_counter() - start)

    async with httpx.AsyncClient(timeout=patience) as client:
        await call(client) if users == 1 else None  # open the connection first
        await asyncio.gather(*(user(client) for _ in range(users)))
    seconds.sort()
    return {
        "success_percent": round(100 * good / requests, 1),
        "p50_ms": round(1000 * seconds[len(seconds) // 2], 1),
        "p95_ms": round(1000 * seconds[int(len(seconds) * 0.95)], 1),
    }


async def main() -> None:
    rows: dict[str, Any] = {}
    async with _servers():
        for name, model in SCENARIOS.items():
            # Every direct call to a hanging provider takes the full timeout.
            count = REQUESTS // 2 if model == "hang" else REQUESTS
            rows[name] = {
                "requests": count,
                "direct": await _measure(_chat(FAKE, model), count, USERS, TIMEOUT),
                "gateway": await _measure(_chat(GATEWAY, model), count, USERS, 15),
            }
        overhead = {
            "direct": await _measure(_chat(FAKE, "ok"), 1000, 1, 5),
            "gateway": await _measure(_chat(GATEWAY, "plain"), 1000, 1, 5),
        }

    print("| Primary provider | Direct: success | Gateway: success | Gateway p50 | Gateway p95 |")
    print("| --- | --- | --- | --- | --- |")
    for name, row in rows.items():
        direct, gateway = row["direct"], row["gateway"]
        print(
            f"| {name} | {direct['success_percent']:g}% | {gateway['success_percent']:g}% "
            f"| {gateway['p50_ms']:.0f} ms | {gateway['p95_ms']:.0f} ms |"
        )
    added = {k: round(overhead["gateway"][k] - overhead["direct"][k], 1) for k in ("p50_ms",)}
    print(f"\nAdded by the gateway, one request at a time: {added['p50_ms']} ms (median)")
    result = {
        "machine": f"{platform.system()} {platform.machine()}, {os.cpu_count()} CPUs",
        "python": platform.python_version(),
        "parallel_users": USERS,
        "scenarios": rows,
        "overhead": overhead,
    }
    Path(__file__).with_name("results.json").write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    asyncio.run(main())
