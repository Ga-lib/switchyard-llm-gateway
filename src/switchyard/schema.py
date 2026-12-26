"""The request format: the part of OpenAI's chat completions that providers share."""

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .providers import Json


class _Part(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["text"]  # images and audio are not supported
    text: str


class _Message(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["system", "developer", "user", "assistant", "tool"]
    content: str | list[_Part] | None = None
    name: str | None = None
    tool_calls: list[Json] | None = None
    tool_call_id: str | None = None


class _StreamOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    include_usage: bool = False


class ChatRequest(BaseModel):
    """Unknown fields are refused. Dropping them silently would hide mistakes."""

    model_config = ConfigDict(extra="forbid")

    model: str
    messages: list[_Message] = Field(min_length=1)
    max_tokens: int | None = Field(default=None, gt=0)
    max_completion_tokens: int | None = Field(default=None, gt=0)
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, ge=0, le=1)
    stop: str | list[str] | None = None
    seed: int | None = None
    n: Literal[1] | None = None
    tools: list[Json] | None = None
    tool_choice: str | Json | None = None
    response_format: Json | None = None
    stream: bool = False
    stream_options: _StreamOptions | None = None
    user: str | None = None  # accepted, but not passed on

    def for_provider(self, max_output: int) -> Json:
        """What adapters receive. max_tokens is always set, so cost has an upper limit."""
        request: dict[str, Any] = self.model_dump(
            exclude_none=True,
            exclude={"model", "stream", "stream_options", "user", "n", "max_completion_tokens"},
        )
        wanted = self.max_completion_tokens or self.max_tokens or max_output
        request["max_tokens"] = min(wanted, max_output)
        return request


class DemoQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=1, max_length=300)

    def as_chat(self) -> ChatRequest:
        system = "Answer in one or two short sentences of plain text."
        messages = [
            _Message(role="system", content=system),
            _Message(role="user", content=self.question),
        ]
        return ChatRequest(model="smart", messages=messages, stream=True)


def input_bytes(request: Json) -> int:
    content = {k: request[k] for k in ("messages", "tools", "response_format") if k in request}
    return len(json.dumps(content, ensure_ascii=False).encode())
