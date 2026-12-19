import asyncio
import uuid

from faststream.exceptions import NackMessage
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from prometheus_client import CollectorRegistry
from redis.asyncio import Redis

from faststream_redis_timers import TimersBroker
from faststream_redis_timers.metrics.prometheus import PrometheusRecorder
from faststream_redis_timers.opentelemetry import TimersTelemetryMiddleware
from faststream_redis_timers.prometheus import TimersPrometheusMiddleware


async def test_native_middleware_and_recorder_observe_distinct_outcomes(redis_client: Redis) -> None:
    registry = CollectorRegistry()
    reader = InMemoryMetricReader()
    meter_provider = MeterProvider(metric_readers=[reader])
    exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))
    recorder = PrometheusRecorder(registry=registry, app_name="reminders")
    processed = asyncio.Event()
    attempts = 0

    def record(event, tags):
        recorder(event, tags)
        if event == "processed" and attempts == 2:
            processed.set()

    broker = TimersBroker(
        redis_client,
        timeline_key=uuid.uuid4().hex,
        payloads_key=uuid.uuid4().hex,
        middlewares=[
            TimersPrometheusMiddleware(registry=registry, app_name="reminders"),
            TimersTelemetryMiddleware(meter_provider=meter_provider, tracer_provider=tracer_provider),
        ],
        metrics_recorder=record,
    )

    @broker.subscriber("reminders", polling_interval=0.01, lease_ttl=1)
    async def handler(_body: str) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise NackMessage

    try:
        async with broker:
            await broker.publish("hello", topic="reminders")
            async with asyncio.timeout(5):
                await processed.wait()

        labels = {"app_name": "reminders", "broker": "redis_timers", "handler": "reminders"}
        assert registry.get_sample_value("faststream_received_messages_total", labels) == 2
        for status in ("acked", "nacked"):
            assert (
                registry.get_sample_value("faststream_received_processed_messages_total", {**labels, "status": status})
                == 1
            )
        assert (
            registry.get_sample_value(
                "faststream_redis_timers_events_total",
                {"app_name": "reminders", "topic": "reminders", "event": "committed"},
            )
            == 1
        )
        assert (
            registry.get_sample_value(
                "faststream_redis_timers_events_total",
                {"app_name": "reminders", "topic": "reminders", "event": "nacked"},
            )
            == 1
        )

        data = reader.get_metrics_data()
        assert data is not None
        instruments = {
            metric.name
            for resource in data.resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
        }
        assert {"messaging.process.duration", "messaging.publish.duration"} <= instruments
        spans = exporter.get_finished_spans()
        process_spans = [span for span in spans if (span.attributes or {}).get("messaging.operation") == "process"]
        publish_spans = [span for span in spans if (span.attributes or {}).get("messaging.operation") == "publish"]
        assert len(process_spans) == 2
        assert len(publish_spans) == 1
        assert all((span.attributes or {}).get("messaging.system") == "redis_timers" for span in process_spans)
        assert all(span.context.trace_id == publish_spans[0].context.trace_id for span in process_spans)
    finally:
        meter_provider.shutdown()
        tracer_provider.shutdown()
