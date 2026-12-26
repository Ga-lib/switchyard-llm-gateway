"""Errors, split by who has to act on them."""

from typing import Any


class GatewayError(Exception):
    """Sent to the caller in the error format that OpenAI clients understand."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        headers: dict[str, str] | None = None,
        **extra: Any,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.headers = headers or {}
        self.body = {"error": {"message": message, "type": "gateway_error", "code": code, **extra}}


class ProviderError(Exception):
    """One provider failed. The router decides whether to try the next one."""

    def __init__(
        self,
        reason: str,
        message: str = "",
        *,
        fallback: bool = True,
        counts: bool = True,
        open_now: bool = False,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message or reason)
        self.reason = reason
        self.fallback = fallback  # try the next provider
        self.counts = counts  # hold it against this route's circuit breaker
        self.open_now = open_now  # no point in waiting for more failures
        self.retry_after = retry_after


def from_status(status: int, message: str, retry_after: float | None) -> ProviderError:
    reason = f"http_{status}"
    if status in (400, 422):
        # The request itself is wrong, so every provider would refuse it.
        return ProviderError(reason, message, fallback=False, counts=False)
    if status == 413:
        # Too big for this provider's limits, which says nothing about its health.
        return ProviderError(reason, message, counts=False)
    if status in (401, 402, 403, 404):
        # Bad key, no credit or a removed model. Waiting will not fix it.
        return ProviderError(reason, message, open_now=True)
    return ProviderError(reason, message, open_now=retry_after is not None, retry_after=retry_after)
