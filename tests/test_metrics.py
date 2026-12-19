import asyncio
import time
import uuid
from collections.abc import Mapping
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import Gauge, InMemoryMetricReader
from prometheus_client import CollectorRegistry
from redis.asyncio import Redis

from faststream_redis_timers import TimersBroker
from faststream_redis_timers.metrics import _safe_emit
from faststream_redis_timers.metrics.opentelemetry import OpenTelemetryRecorder
from faststream_redis_timers.metrics.prometheus import PrometheusRecorder


def test_recorder_failure_is_isolated() -> None:
    def broken(_event: str, _tags: Mapping[str, Any]) -> None:
        raise RuntimeError

    _safe_emit(broken, "committed", {"topic": "reminders"})


@pytest.mark.parametrize("interval", [0.0, -1.0, float("nan"), float("inf")])
def test_invalid_lag_interval(interval: float) -> None:
    with pytest.raises(ValueError, match="finite and positive"):
        TimersBroker(topic_lag_interval_seconds=interval)


async def test_claim_metrics_reflect_atomic_ownership(redis_client: Redis) -> None:
    events: list[tuple[str, Mapping[str, Any]]] = []
    broker = TimersBroker(
        redis_client, timeline_key=uuid.uuid4().hex, metrics_recorder=lambda e, t: events.append((e, t))
    )
    store = broker.config.broker_config.store
    now = time.time()
    await store.schedule("reminders", "one", b"payload", now - 2)
    assert await store.oldest_due_age("reminders") >= 2
    first = await store.claim("reminders", "one", now, 1)
    assert first is not None
    assert await store.oldest_due_age("reminders") == 0
    assert await store.claim("reminders", "one", now, 1) is None
    second = await store.claim("reminders", "one", now + 2, 1)
    assert second is not None
    await store.commit("reminders", "one", first.token)
    await store.commit("reminders", "one", second.token)
    assert [event for event, _ in events] == ["claimed", "claim_contested", "claimed", "lease_lost", "committed"]
    assert events[0][1]["delay_seconds"] == pytest.approx(2)
    assert events[0][1]["reclaimed"] is False
    assert events[2][1]["reclaimed"] is True


async def test_broker_records_delivery_and_lag(redis_client: Redis) -> None:
    events: list[tuple[str, Mapping[str, Any]]] = []
    observed = asyncio.Event()

    def record(event: str, tags: Mapping[str, Any]) -> None:
        events.append((event, tags))
        if {"committed", "processed", "topic_lag"} <= {name for name, _ in events}:
            observed.set()

    broker = TimersBroker(
        redis_client,
        timeline_key=uuid.uuid4().hex,
        payloads_key=uuid.uuid4().hex,
        metrics_recorder=record,
        topic_lag_interval_seconds=0.01,
    )

    @broker.subscriber("reminders", polling_interval=0.01)
    async def handler(_body: str) -> None:
        pass

    async with broker:
        await broker.publish("hello", topic="reminders", activate_in=timedelta(seconds=0))
        async with asyncio.timeout(3):
            await observed.wait()
    names = {event for event, _ in events}
    assert {"published", "fetched", "claimed", "committed", "processed", "topic_lag"} <= names


async def test_nack_records_redelivery_and_transactional_queued_publish(redis_client: Redis) -> None:
    events: list[tuple[str, Mapping[str, Any]]] = []
    committed = asyncio.Event()

    def record(event: str, tags: Mapping[str, Any]) -> None:
        events.append((event, tags))
        if event == "committed":
            committed.set()

    broker = TimersBroker(
        redis_client,
        timeline_key=uuid.uuid4().hex,
        payloads_key=uuid.uuid4().hex,
        metrics_recorder=record,
    )
    attempts = 0

    @broker.subscriber("reminders", polling_interval=0.01, lease_ttl=1)
    async def handler(_body: str) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError

    async with broker, redis_client.pipeline(transaction=True) as pipeline:
        await broker.publish("hello", topic="reminders", pipeline=pipeline)
        assert not committed.is_set()
        await pipeline.execute()
        async with asyncio.timeout(5):
            await committed.wait()

    assert attempts == 2
    assert [tags["status"] for event, tags in events if event == "published"] == ["queued"]
    assert [tags["reclaimed"] for event, tags in events if event == "claimed"] == [False, True]
    assert sum(event == "nacked" for event, _ in events) == 1
    assert sum(event == "committed" for event, _ in events) == 1


async def test_sampling_failure_does_not_prevent_delivery(redis_client: Redis) -> None:
    events: list[tuple[str, Mapping[str, Any]]] = []
    broker = TimersBroker(
        redis_client,
        timeline_key=uuid.uuid4().hex,
        metrics_recorder=lambda e, t: events.append((e, t)),
        topic_lag_interval_seconds=0.01,
    )
    delivered = asyncio.Event()

    @broker.subscriber("reminders", polling_interval=0.01)
    async def handler(_body: str) -> None:
        delivered.set()

    with patch.object(broker.config.broker_config.store, "oldest_due_age", AsyncMock(side_effect=RuntimeError)):
        async with broker:
            await broker.publish("hello", topic="reminders", activate_in=timedelta(seconds=0))
            async with asyncio.timeout(3):
                await delivered.wait()
    assert ("error", {"topic": "reminders", "operation": "lag_sample"}) in events


def _record_all(recorder: Any) -> None:
    for event, tags in [
        ("error", {"operation": "claim"}),
        ("published", {"status": "queued", "duration_seconds": 0.1}),
        ("fetched", {"count": 2}),
        ("claimed", {"delay_seconds": 2.0, "reclaimed": True}),
        ("processed", {"duration_seconds": 0.3}),
        ("topic_lag", {"age_seconds": 1.0, "timestamp_seconds": 123.0}),
        ("committed", {}),
    ]:
        recorder(event, {"topic": "reminders", **tags})


def test_prometheus_recorder() -> None:
    registry = CollectorRegistry()
    _record_all(PrometheusRecorder(registry=registry))
    labels = {"app_name": "", "topic": "reminders"}
    prefix = "faststream_redis_timers"
    assert registry.get_sample_value(f"{prefix}_oldest_due_timer_age_seconds", labels) == 1
    assert registry.get_sample_value(f"{prefix}_lag_last_success_timestamp_seconds", labels) == 123
    assert registry.get_sample_value(f"{prefix}_events_total", {**labels, "event": "committed"}) == 1
    assert registry.get_sample_value(f"{prefix}_claim_delay_seconds_count", {**labels, "reclaimed": "true"}) == 1


def test_opentelemetry_recorder() -> None:
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    try:
        _record_all(OpenTelemetryRecorder(meter_provider=provider))
        data = reader.get_metrics_data()
        assert data is not None
        values = {
            metric.name: metric.data
            for resource in data.resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
        }
        assert len(values) == 9
        gauge = values["messaging.redis_timers.oldest_due_timer.age"]
        assert isinstance(gauge, Gauge)
        assert gauge.data_points[0].value == 1.0
    finally:
        provider.shutdown()


async def test_blocked_lag_sample_does_not_block_delivery_and_is_cancelled(redis_client: Redis) -> None:
    sampling = asyncio.Event()
    cancelled = asyncio.Event()
    committed = asyncio.Event()

    def record(event: str, _tags: Mapping[str, Any]) -> None:
        if event == "committed":
            committed.set()

    async def blocked_sample(_topic: str) -> float:
        sampling.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        return 0.0

    broker = TimersBroker(
        redis_client,
        timeline_key=uuid.uuid4().hex,
        payloads_key=uuid.uuid4().hex,
        metrics_recorder=record,
        topic_lag_interval_seconds=60,
    )

    @broker.subscriber("reminders", polling_interval=0.01, command_timeout=30)
    async def handler(_body: str) -> None:
        pass

    with patch.object(broker.config.broker_config.store, "oldest_due_age", side_effect=blocked_sample):
        async with broker, asyncio.timeout(3):
            await sampling.wait()
            await broker.publish("hello", topic="reminders")
            await committed.wait()
            assert not cancelled.is_set()
        await asyncio.wait_for(cancelled.wait(), timeout=3)
