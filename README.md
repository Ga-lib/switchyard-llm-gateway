# Switchyard

[![CI](https://github.com/Ga-lib/switchyard-llm-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/Ga-lib/switchyard-llm-gateway/actions/workflows/ci.yml)

One URL for every LLM call. If a provider fails, Switchyard asks the next one, and it keeps each team inside its rate limit and monthly budget.

**[Try the live demo](https://switchyard-gq71.onrender.com)**: break an AI provider and see who answers. It runs on a free plan, so the first visit can take about a minute.

Any app that uses the OpenAI library can switch to it by changing the base URL and the key:

```python
from openai import OpenAI

client = OpenAI(base_url="https://YOUR-GATEWAY/v1", api_key="sy_...")
reply = client.chat.completions.create(
    model="smart",
    messages=[{"role": "user", "content": "Hello"}],
)
```

## Demo page

The gateway serves a page at `/` where anyone can break a provider and watch the question move to the next one. The server adds the demo team's identity, so no key reaches the browser, and that team's rate limit and budget keep the cost down.

![The demo page after breaking Groq and Gemini, with Cloudflare answering](docs/demo.png)

*Taken with fake providers.*

## Results

Success rate when the first provider has a problem, measured on a [GitHub Actions machine](https://github.com/Ga-lib/switchyard-llm-gateway/actions/runs/51915035707):

| First provider | Called directly | Through Switchyard | Median time | 95th percentile |
| --- | --- | --- | --- | --- |
| Healthy | 100% | 100% | 59 ms | 104 ms |
| 30% of calls fail | 68% | 100% | 58 ms | 164 ms |
| Quota used up (429) | 0% | 100% | 59 ms | 103 ms |
| Down (503) | 0% | 100% | 59 ms | 94 ms |
| Hangs | 0% | 100% | 61 ms | 2,098 ms |

Each row is 400 requests from 20 parallel users (200 for the hanging provider). The gateway itself adds 2.3 ms to a request.

These numbers come from fake providers that answer in 50 ms, with a healthy second provider, so they measure the gateway and not the models. Direct calls had no retries. When a provider hangs, the first requests wait for the 2-second timeout used in this test. After that the circuit breaker skips it. The [benchmark](bench/run.py) runs again on every change to the code.

## How it works

```mermaid
flowchart LR
    App -->|team key| Auth[Check key]
    Auth --> Limits[Rate limit and budget]
    Limits <--> Redis[(Redis)]
    Limits --> Router
    Router -->|1st| Groq
    Router -.->|2nd| Gemini
    Router -.->|3rd| Cloudflare
    Router -.->|4th| OpenRouter
    Router --> Cost[Record real cost]
    Router -.-> Grafana[Metrics and traces in Grafana]
```

- **Fallback.** Timeouts, dropped connections, used-up quotas, server errors and unreadable replies all lead to the next provider. A stream can switch until its first word is sent.
- **Circuit breakers.** After three failures in a row a provider is skipped for 30 seconds, then gets one test request.
- **Rate limits.** Each team has a token bucket in Redis.
- **Budgets.** Every request reserves its highest possible cost first, so parallel requests cannot overspend together.
- **Monitoring.** OpenTelemetry sends metrics and traces to Grafana. Prompts and answers are never recorded.

The reasons behind these choices are in the [design notes](docs/design.md).

![Grafana dashboard during a simulated outage](docs/dashboard.png)

*The dashboard during a test with fake providers. Groq was made to fail, then Gemini too for a while, and the next provider took over each time. Some requests got no answer because `fast` had only those two providers in this test.*

## Providers

| Provider | Plan | Status |
| --- | --- | --- |
| Groq, Gemini, Cloudflare Workers AI, OpenRouter | Free tier | On when a key is set |
| OpenAI, Anthropic, Ollama Cloud | Paid | Off until a key is set |

All adapters are tested against a fake server that speaks the same format. The [provider check](.github/workflows/providers.yml) calls the real free ones, and all six of their routes [passed on 26 December 2026](https://github.com/Ga-lib/switchyard-llm-gateway/actions/runs/51921071573), with and without streaming. The three paid ones have not been called for real.

Models, prices, teams and limits are in [`config/gateway.yaml`](config/gateway.yaml). `smart` and `fast` are names defined there, each with its own list of providers.

## API

| Path | What it does |
| --- | --- |
| `POST /v1/chat/completions` | Chat, in OpenAI's format, with or without streaming |
| `GET /v1/models` | Models your team may use |
| `GET /v1/usage` | What your team has spent this month |
| `GET /status` | Which providers are being used or skipped (public) |

Every answer says who wrote it and what was tried:

```
X-Switchyard-Provider: gemini
X-Switchyard-Attempts: groq=http_503, gemini=ok
```

To see a fallback without waiting for an outage, a team with `allow_break` can send `X-Switchyard-Break: groq`.

## Put it online

You need a Redis database (Upstash has a free one) and at least one provider key.

1. On Render, choose New > Blueprint and pick this repository. It asks for the values listed in [`render.yaml`](render.yaml). The demo page works after this step.
2. To let your own apps in, run `python -m switchyard.keys product`. It prints a key for the app and a hash. Add the hash on Render as `SWITCHYARD_KEYS`.
3. For dashboards, add the two `OTEL_` variables from Grafana Cloud and import [`observability/dashboard.json`](observability/dashboard.json).

## Run the tests

With [uv](https://docs.astral.sh/uv/) and Redis on port 6379:

```bash
uv sync
uv run pytest
uv run python -m bench.run
```

The tests start the real gateway and fake providers on local ports. They cover each kind of failure, and 40 parallel requests against a limit that allows only a few.

## What is where

| Folder | Contents |
| --- | --- |
| `src/switchyard` | The gateway, with the demo page in `demo` |
| `config` | Models, prices, teams and limits |
| `tests` | 69 tests |
| `bench` | Fake provider and benchmark |
| `scripts` | Checks of the real providers and the live site |
| `observability` | Grafana dashboard |
| `docs` | Design notes |

## Limits

- Text and tool calls only. No images, audio or embeddings. The Anthropic adapter has no tool calls, so those requests skip it.
- Once a stream has started, a failure ends it with an error. The app has to ask again.
- Each copy of the gateway has its own circuit breakers.
- When a provider sends no token counts, the cost is an estimate.
- Free-tier calls are counted at list prices, so the spend shown is what they would have cost.
- Free tiers change often. The prices and model names were checked on 26 December 2026.

## License

[MIT](LICENSE)
