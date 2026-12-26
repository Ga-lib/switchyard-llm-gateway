# Design notes

Why Switchyard works the way it does, and what each choice costs.

## When to try the next provider

| The provider says | What happens |
| --- | --- |
| Timeout, dropped connection, 408, 429, 5xx, or a 200 that makes no sense | Next provider. Three failures in a row open the circuit. |
| 429 with `Retry-After` | Next provider. The circuit opens at once, for as long as the provider asked (one hour at most). |
| 401, 402, 403, 404 | Next provider. The circuit opens at once, because a wrong key does not fix itself. |
| 413 | Next provider. Does not count as a failure, since only this request was too big. |
| 400, 422 | Goes back to the caller. Every provider would refuse the same request. |

When the wait is over, one test request goes through. If it fails, the wait doubles, up to five minutes.

## Streaming

A stream can only change provider before the caller has seen any text. The gateway holds the first chunks until one contains words, a tool call or a finish reason. An error up to that point leads to the next provider, and the caller never notices.

After that, a failure ends the stream with an `error` event and no `[DONE]`. Joining half an answer from one model to half an answer from another would look fine and be wrong.

## Budgets that hold under load

Checking the budget first and adding the cost afterwards lets 40 parallel requests all pass the same check. So every request reserves the most it could cost, and swaps that for the real cost at the end.

- The check and the reservation are one Lua script, so Redis runs them as a single step.
- The highest cost assumes one token per byte of input, the full `max_tokens` of output, and the most expensive route.
- Money is stored as whole billionths of a dollar, so there are no rounding errors to add up.
- Reservations expire after six minutes. If the gateway crashes, the money becomes free again.
- A caller who disconnects still pays for the words that were sent.

The price of this: a team close to its limit can be refused a request that would have fitted. The error suggests a smaller `max_tokens`.

A used-up budget returns 402, not 429, because OpenAI's libraries retry a 429 on their own.

## If Redis is down

Requests are refused with a 503. Letting them through would keep apps running, but with no limit on spending.

## What is kept in memory

Circuit breakers live in the gateway process. That saves several Redis commands per request, which matters on a free plan. It also means that several copies of the gateway would each learn about an outage on their own. Limits and budgets are in Redis, so they would still be shared.

## Metrics

Counters report zero at startup, so the first events after a restart are visible. A histogram cannot do that, so the response time panels compare each process with itself at the start of the window. That works because every process has its own `instance` label.

## Privacy

Prompts and answers are never written to logs, metrics or traces. A test checks the metrics and traces. Error messages from a provider are only passed on for a 400 or 422, and only to the caller.
Team keys are 256 random bits, and the gateway only knows their SHA-256 hashes.
