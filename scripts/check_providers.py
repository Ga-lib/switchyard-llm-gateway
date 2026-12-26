"""Send one tiny request to every configured provider, with and without streaming.

Needs the same environment variables as the gateway. Costs a few tokens per route.
"""

import asyncio
import os
import sys

import httpx

from switchyard.app import make_adapters
from switchyard.config import load_config
from switchyard.errors import ProviderError

REQUEST = {
    "messages": [{"role": "user", "content": "Reply with the word ready."}],
    "max_tokens": 300,  # reasoning models think before they answer
}


async def main() -> int:
    config = load_config("config/gateway.yaml", os.environ)
    if not config.providers:
        print("No provider keys are set.")
        return 1
    failed = 0
    print("| Route | Answer | Stream | Counts tokens |\n| --- | --- | --- | --- |")
    async with httpx.AsyncClient(timeout=40) as client:
        adapters = make_adapters(config, client)
        routes = {r.key: r for routes in config.models.values() for r in routes}
        for key, route in routes.items():
            adapter = adapters[route.provider]
            usage = []
            try:
                answer = await adapter.complete(REQUEST, route.model)
                usage.append(answer.get("usage"))
                whole = "ok" if answer["choices"][0]["message"].get("content") else "empty"
            except ProviderError as error:
                whole = f"{error.reason}: {error}"
            try:
                text, last = "", None
                async for chunk in adapter.stream(REQUEST, route.model):
                    last = chunk.get("usage") or last
                    for choice in chunk.get("choices") or []:
                        text += (choice.get("delta") or {}).get("content") or ""
                usage.append(last)
                parts = "ok" if text else "empty"
            except ProviderError as error:
                parts = f"{error.reason}: {error}"
            failed += (whole, parts) != ("ok", "ok")
            print(f"| {key} | {whole} | {parts} | {'yes' if all(usage) else 'not always'} |")
    return int(failed > 0)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
