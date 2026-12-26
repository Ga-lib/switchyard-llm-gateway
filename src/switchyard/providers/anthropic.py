"""Anthropic's Messages API, translated to and from the OpenAI format."""

import time
from collections.abc import AsyncGenerator

from ..errors import ProviderError
from .base import Adapter, Json

_FINISH = {"max_tokens": "length", "refusal": "content_filter"}


class AnthropicAdapter(Adapter):
    path = "/messages"

    def headers(self) -> dict[str, str]:
        return {"x-api-key": self.config.api_key, "anthropic-version": "2023-06-01"}

    def supports(self, request: Json) -> bool:
        """Plain chat only. The router skips this route for anything else."""
        messages = request["messages"]
        return (
            not {"tools", "tool_choice", "response_format"} & request.keys()
            and all(m["role"] in ("system", "developer", "user", "assistant") for m in messages)
            and messages[-1]["role"] == "user"
        )

    def _payload(self, request: Json, model: str) -> Json:
        # temperature, top_p and seed are left out: current models refuse them.
        system = [m for m in request["messages"] if m["role"] in ("system", "developer")]
        chat = [m for m in request["messages"] if m["role"] in ("user", "assistant")]
        payload: Json = {
            "model": model,
            "max_tokens": request["max_tokens"],
            "messages": [{"role": m["role"], "content": _text(m)} for m in chat],
        }
        if system:
            payload["system"] = "\n\n".join(_text(m) for m in system)
        if stop := request.get("stop"):
            payload["stop_sequences"] = [stop] if isinstance(stop, str) else stop
        return payload

    async def complete(self, request: Json, model: str) -> Json:
        data = await self._post(self._payload(request, model))
        blocks = data.get("content")
        if not isinstance(blocks, list):
            raise ProviderError("bad_response", "The provider sent no answer.")
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
        return {
            "id": data.get("id", ""),
            "object": "chat.completion",
            "created": int(time.time()),
            "model": data.get("model", model),
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": _FINISH.get(data.get("stop_reason") or "", "stop"),
                }
            ],
            "usage": _usage(data.get("usage") or {}),
        }

    async def stream(self, request: Json, model: str) -> AsyncGenerator[Json]:
        base: Json = {"object": "chat.completion.chunk", "created": int(time.time())}
        usage: Json = {}
        async for event in self._events({**self._payload(request, model), "stream": True}):
            kind = event.get("type")
            if kind == "message_start":
                message = event["message"]
                base |= {"id": message.get("id", ""), "model": message.get("model", model)}
                usage |= message.get("usage") or {}
                yield {**base, "choices": [_delta({"role": "assistant", "content": ""})]}
            elif kind == "content_block_delta" and event["delta"].get("type") == "text_delta":
                yield {**base, "choices": [_delta({"content": event["delta"]["text"]})]}
            elif kind == "message_delta":
                usage |= event.get("usage") or {}
                reason = _FINISH.get(event["delta"].get("stop_reason") or "", "stop")
                yield {**base, "choices": [_delta({}, reason)]}
        if usage:
            yield {**base, "choices": [], "usage": _usage(usage)}


def _text(message: Json) -> str:
    content = message.get("content") or ""
    if isinstance(content, str):
        return content
    return "".join(part["text"] for part in content)


def _delta(delta: Json, finish: str | None = None) -> Json:
    return {"index": 0, "delta": delta, "finish_reason": finish}


def _usage(usage: Json) -> Json:
    read = usage.get("input_tokens", 0)
    written = usage.get("output_tokens", 0)
    return {"prompt_tokens": read, "completion_tokens": written, "total_tokens": read + written}
