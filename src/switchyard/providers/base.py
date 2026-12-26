"""What every provider adapter shares: HTTP, server-sent events and error mapping."""

import json
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator
from email.utils import parsedate_to_datetime
from time import time
from typing import Any

import httpx

from ..config import ProviderConfig
from ..errors import ProviderError, from_status

Json = dict[str, Any]


class Adapter(ABC):
    """Takes and returns OpenAI-style JSON, whatever the provider speaks."""

    path: str

    def __init__(self, config: ProviderConfig, client: httpx.AsyncClient) -> None:
        self.config = config
        self._client = client

    def supports(self, request: Json) -> bool:
        return True

    @abstractmethod
    def headers(self) -> dict[str, str]: ...

    @abstractmethod
    async def complete(self, request: Json, model: str) -> Json: ...

    @abstractmethod
    def stream(self, request: Json, model: str) -> AsyncGenerator[Json]: ...

    async def _post(self, payload: Json) -> Json:
        try:
            response = await self._client.post(
                self.config.base_url + self.path, json=payload, headers=self.headers()
            )
        except httpx.HTTPError as error:
            raise _network(error) from error
        if response.status_code != 200:
            raise _refused(response)
        try:
            data = response.json()
        except ValueError as error:
            raise ProviderError("bad_response", "The provider sent invalid JSON.") from error
        if not isinstance(data, dict):
            raise ProviderError("bad_response", "The provider sent an unexpected reply.")
        return data

    async def _events(self, payload: Json) -> AsyncGenerator[Json]:
        """Yield the JSON of each event. Ends at [DONE] or when the connection closes."""
        try:
            async with self._client.stream(
                "POST", self.config.base_url + self.path, json=payload, headers=self.headers()
            ) as response:
                if response.status_code != 200:
                    await response.aread()
                    raise _refused(response)
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue  # event names, comments and keep-alives
                    data = line[5:].strip()
                    if data == "[DONE]":
                        return
                    try:
                        event = json.loads(data)
                    except ValueError as error:
                        raise ProviderError("bad_response", "Invalid JSON in stream.") from error
                    if not isinstance(event, dict):
                        raise ProviderError("bad_response", "Unexpected data in stream.")
                    if event.get("error"):
                        raise ProviderError("stream_error", error_message(event))
                    yield event
        except httpx.HTTPError as error:
            raise _network(error) from error


def _network(error: httpx.HTTPError) -> ProviderError:
    if isinstance(error, httpx.TimeoutException):
        return ProviderError("timeout", "The provider took too long.")
    return ProviderError("connection", "The connection to the provider failed.")


def _refused(response: httpx.Response) -> ProviderError:
    try:
        message = error_message(response.json())
    except ValueError:
        message = f"The provider answered {response.status_code}."
    return from_status(response.status_code, message, _retry_after(response.headers))


def error_message(body: Any) -> str:
    # Gemini wraps its error object in a list.
    if isinstance(body, list) and body:
        body = body[0]
    error = body.get("error") if isinstance(body, dict) else None
    text = error.get("message") if isinstance(error, dict) else error
    return str(text)[:500] if text else "The provider reported an error."


def _retry_after(headers: httpx.Headers) -> float | None:
    value = headers.get("retry-after")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        return max(0.0, parsedate_to_datetime(value).timestamp() - time())
    except ValueError:
        return None
