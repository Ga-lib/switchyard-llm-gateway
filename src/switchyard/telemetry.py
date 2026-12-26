"""Metrics and traces through OpenTelemetry. Prompts and answers are never recorded."""

import logging
import os
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.metrics import CallbackOptions, Observation
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from .breaker import Breaker
from .config import Config

log = logging.getLogger(__name__)

_SECONDS = [0.05, 0.1, 0.25, 0.5, 0.75, 1, 1.5, 2, 3, 5, 7.5, 10, 15, 20, 30, 45]
_COMMON_OUTCOMES = [
    "ok",
    "timeout",
    "connection",
    "bad_response",
    "http_429",
    "http_500",
    "http_503",
]


class Telemetry:
    def __init__(
        self, readers: Iterable[MetricReader] = (), processors: Iterable[SpanProcessor] = ()
    ) -> None:
        resource = Resource.create(
            {"service.name": "switchyard", "service.instance.id": uuid4().hex[:8]}
        )
        self._meters = MeterProvider(metric_readers=list(readers), resource=resource)
        self._traces = TracerProvider(resource=resource)
        for processor in processors:
            self._traces.add_span_processor(processor)
        self.tracer = self._traces.get_tracer("switchyard")

        meter = self._meters.get_meter("switchyard")
        self._meter = meter
        self.requests = meter.create_counter(
            "switchyard.requests", description="Finished requests by team, model and outcome"
        )
        self.duration = meter.create_histogram(
            "switchyard.request.duration", "s", explicit_bucket_boundaries_advisory=_SECONDS
        )
        self.first_word = meter.create_histogram(
            "switchyard.first_word.duration",
            "s",
            "Time until a stream sends its first word",
            explicit_bucket_boundaries_advisory=_SECONDS,
        )
        self.attempts = meter.create_counter(
            "switchyard.attempts", description="Tries per provider, including skipped ones"
        )
        self.attempt_duration = meter.create_histogram(
            "switchyard.attempt.duration", "s", explicit_bucket_boundaries_advisory=_SECONDS
        )
        self.fallbacks = meter.create_counter(
            "switchyard.fallbacks", description="Requests saved by a later provider"
        )
        self.tokens = meter.create_counter("switchyard.tokens")
        self.cost = meter.create_counter(
            "switchyard.cost", "USD", "Cost at list prices, also for free calls"
        )

    def watch(self, breakers: dict[str, Breaker]) -> None:
        def read(_options: CallbackOptions) -> Iterable[Observation]:
            for key, breaker in breakers.items():
                provider, _, model = key.partition("/")
                yield Observation(
                    int(breaker.state != "closed"), {"provider": provider, "route": model}
                )

        self._meter.create_observable_gauge(
            "switchyard.circuit.open", [read], description="1 while a route is being skipped"
        )

    def start_at_zero(self, config: Config) -> None:
        """Report zeros first. Prometheus cannot see the rise to a counter's first value,
        and on a free host, where the service often restarts, that would lose real events."""
        for model, routes in config.models.items():
            for team in config.teams:
                self.requests.add(0, {"team": team, "model": model, "outcome": "ok"})
            for provider in {route.provider for route in routes}:
                self.fallbacks.add(0, {"model": model, "provider": provider})
        for provider in config.providers:
            for outcome in _COMMON_OUTCOMES:
                self.attempts.add(0, {"provider": provider, "outcome": outcome})
            for team in config.teams:
                self.cost.add(0, {"team": team, "provider": provider})
        self._meters.force_flush()

    def close(self) -> None:
        """Send what is left. Free hosts stop idle services, so this matters."""
        self._traces.shutdown()
        self._meters.shutdown()


def from_environment() -> Telemetry:
    """Export with the standard OTEL_EXPORTER_OTLP_* variables, or not at all."""
    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    if not endpoint:
        log.info("telemetry: off, OTEL_EXPORTER_OTLP_ENDPOINT is not set")
        return Telemetry()
    log.info("telemetry: sending to %s", urlsplit(endpoint).hostname)
    reader: Any = PeriodicExportingMetricReader(OTLPMetricExporter())
    return Telemetry([reader], [BatchSpanProcessor(OTLPSpanExporter())])
