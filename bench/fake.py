"""A fake provider that speaks both API formats and can fail in every way we care about.

The behaviour is chosen by the model name in the request:
  ok, ok-20ms         answer, optionally after a delay
  status-503          refuse with that status
  quota               429 with a long Retry-After
  flaky-30            refuse 30 of 100 requests with a 503
  hang                never answer
  garbage             200 with a body that is not JSON
  empty               200 without an answer, or a stream without words
  no-usage            answer without token counts
  cut                 stream two words, then drop the connection
  stall               stream two words, then go silent
  late-error          stream an error event before the first word
"""

import asyncio
import json
import random
import sys
from collections import Counter
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

WORDS = ["Trains", " switch", " tracks", "."]
USAGE = {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14}


class FakeProvider:
    def __init__(self, seed: int = 1) -> None:
        self.calls: Counter[str] = Counter()
        self.requests: list[dict[str, Any]] = []
        self.headers: list[dict[str, str]] = []
        self.override: dict[str, str] = {}  # change a model's behaviour while running
        self.keep = True
        self._random = random.Random(seed)
        self.app = FastAPI()
        self.app.post("/v1/chat/completions")(self._openai)
        self.app.post("/v1/messages")(self._anthropic)

    async def _behave(self, request: Request) -> tuple[dict[str, Any], str, Response | None]:
        body = await request.json()
        model = body["model"]
        self.calls[model] += 1
        if self.keep:
            self.requests.append(body)
            self.headers.append(dict(request.headers))
        mode = self.override.get(model, model)
        kind, _, value = mode.partition("-")
        if kind == "ok" and value:
            await asyncio.sleep(float(value.removesuffix("ms")) / 1000)
        elif kind == "hang":
            await asyncio.sleep(3600)
        elif kind == "flaky" and self._random.random() < int(value) / 100:
            return body, mode, _refuse(503)
        elif kind == "status":
            return body, mode, _refuse(int(value))
        elif kind == "quota":
            return body, mode, _refuse(429, {"Retry-After": "600"})
        elif kind == "garbage":
            return body, mode, Response("<html>oops</html>", media_type="text/html")
        return body, mode, None

    async def _openai(self, request: Request) -> Response:
        body, mode, refusal = await self._behave(request)
        if refusal:
            return refusal
        base = {"id": "chatcmpl-fake", "created": 0, "model": body["model"]}
        if body.get("stream"):
            return _sse(self._openai_stream(base, mode))
        message = {"role": "assistant", "content": "".join(WORDS)}
        choices = [{"index": 0, "message": message, "finish_reason": "stop"}]
        answer: dict[str, Any] = {
            **base,
            "object": "chat.completion",
            "choices": [] if mode == "empty" else choices,
        }
        if mode != "no-usage":
            answer["usage"] = USAGE
        return JSONResponse(answer)

    async def _openai_stream(self, base: dict[str, Any], mode: str) -> AsyncIterator[str]:
        def chunk(delta: dict[str, Any], finish: str | None = None) -> str:
            choice = {"index": 0, "delta": delta, "finish_reason": finish}
            return _data({**base, "object": "chat.completion.chunk", "choices": [choice]})

        yield ": keep-alive\n\n"
        yield chunk({"role": "assistant", "content": ""})
        if mode == "late-error":
            yield _data({"error": {"message": "overloaded", "code": 502}})
            return
        if mode == "empty":
            yield "data: [DONE]\n\n"
            return
        async for word in _speak(mode):
            yield chunk({"content": word})
        yield chunk({}, "stop")
        if mode != "no-usage":
            yield _data({**base, "object": "chat.completion.chunk", "choices": [], "usage": USAGE})
        yield "data: [DONE]\n\n"

    async def _anthropic(self, request: Request) -> Response:
        body, mode, refusal = await self._behave(request)
        if refusal:
            return refusal
        if body.get("stream"):
            return _sse(self._anthropic_stream(body["model"], mode))
        thinking = {"type": "thinking", "thinking": "", "signature": "x"}
        return JSONResponse(
            {
                "id": "msg_fake",
                "type": "message",
                "role": "assistant",
                "model": body["model"],
                "content": [thinking, {"type": "text", "text": "".join(WORDS)}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 10, "output_tokens": 4},
            }
        )

    async def _anthropic_stream(self, model: str, mode: str) -> AsyncIterator[str]:
        def event(kind: str, **fields: Any) -> str:
            return f"event: {kind}\n" + _data({"type": kind, **fields})

        usage = {"input_tokens": 10, "output_tokens": 1}
        yield event("message_start", message={"id": "msg_fake", "model": model, "usage": usage})
        yield event("content_block_start", index=0, content_block={"type": "text", "text": ""})
        yield event("ping")
        async for word in _speak(mode):
            yield event("content_block_delta", index=0, delta={"type": "text_delta", "text": word})
        yield event("content_block_stop", index=0)
        yield event(
            "message_delta", delta={"stop_reason": "max_tokens"}, usage={"output_tokens": 4}
        )
        yield event("message_stop")


async def _speak(mode: str) -> AsyncIterator[str]:
    for position, word in enumerate(WORDS):
        if position == 2 and mode == "cut":
            raise ConnectionResetError("dropped on purpose")
        if position == 2 and mode == "stall":
            await asyncio.sleep(3600)
        yield word


def _refuse(status: int, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"error": {"message": f"fake {status}"}}, status, headers)


def _data(value: Any) -> str:
    return f"data: {json.dumps(value)}\n\n"


def _sse(events: AsyncIterator[str]) -> StreamingResponse:
    return StreamingResponse(events, media_type="text/event-stream")


@asynccontextmanager
async def serve(app: FastAPI) -> AsyncIterator[str]:
    """Run an app on a free local port and give its address."""
    config = uvicorn.Config(
        app, port=0, log_level="critical", access_log=False, timeout_graceful_shutdown=1
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            if task.done():
                task.result()
                raise RuntimeError("the server stopped while starting")
            await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


def provider(url: str, kind: str = "openai") -> dict[str, str]:
    return {"kind": kind, "base_url": f"{url}/v1", "api_key": "fake-key"}


def routes(*names: str) -> list[dict[str, Any]]:
    """Turn "groq:ok" into a route. Prices make the fake answer cost 18,000 nano-USD."""
    pairs: Iterable[list[str]] = (name.split(":") for name in names)
    return [{"provider": p, "model": m, "input": 1.0, "output": 2.0} for p, m in pairs]


if __name__ == "__main__":
    fake = FakeProvider()
    fake.keep = False
    uvicorn.run(
        fake.app,
        port=int(sys.argv[1]),
        log_level="critical",
        access_log=False,
        timeout_graceful_shutdown=1,
    )
