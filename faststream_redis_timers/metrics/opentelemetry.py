import threading
import typing
from collections.abc import Iterable, Mapping

from opentelemetry import metrics
from opentelemetry.metrics import CallbackOptions, Meter, MeterProvider, Observation

from faststream_redis_timers.metrics import BROKER_SYSTEM


class OpenTelemetryRecorder:
    def __init__(self, *, meter_provider: MeterProvider | None = None, meter: Meter | None = None) -> None:
        provider = meter_provider if meter_provider is not None else metrics.get_meter_provider()
        meter = meter if meter is not None else provider.get_meter(__name__)
        prefix = "messaging.redis_timers"
        self._events = meter.create_counter(f"{prefix}.events")
        self._errors = meter.create_counter(f"{prefix}.errors")
        self._published = meter.create_counter(f"{prefix}.published")
        self._fetched = meter.create_counter(f"{prefix}.fetched")
        self._delay = meter.create_histogram(f"{prefix}.claim.delay", unit="s")
        self._processing = meter.create_histogram(f"{prefix}.processing.duration", unit="s")
        self._publishing = meter.create_histogram(f"{prefix}.publish.duration", unit="s")
        self._samples: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()
        meter.create_observable_gauge(f"{prefix}.oldest_due_timer.age", [self._ages], unit="s")
        meter.create_observable_gauge(f"{prefix}.lag.last_success", [self._timestamps], unit="s")

    @staticmethod
    def _attributes(topic: str) -> dict[str, typing.Any]:
        return {"messaging.system": BROKER_SYSTEM, "messaging.destination.name": topic}

    def _ages(self, _options: CallbackOptions) -> Iterable[Observation]:
        with self._lock:
            return [Observation(age, self._attributes(topic)) for topic, (age, _) in self._samples.items()]

    def _timestamps(self, _options: CallbackOptions) -> Iterable[Observation]:
        with self._lock:
            return [Observation(timestamp, self._attributes(topic)) for topic, (_, timestamp) in self._samples.items()]

    def __call__(self, event: str, tags: Mapping[str, typing.Any]) -> None:
        attributes = self._attributes(tags["topic"])
        self._events.add(1, {**attributes, "event": event})
        if event == "error":
            self._errors.add(1, {**attributes, "operation": tags["operation"]})
        elif event == "published":
            self._published.add(1, {**attributes, "status": tags["status"]})
            self._publishing.record(tags["duration_seconds"], attributes)
        elif event == "fetched":
            self._fetched.add(tags["count"], attributes)
        elif event == "claimed":
            self._delay.record(tags["delay_seconds"], {**attributes, "reclaimed": tags["reclaimed"]})
        elif event == "processed":
            self._processing.record(tags["duration_seconds"], attributes)
        elif event == "topic_lag":
            with self._lock:
                self._samples[tags["topic"]] = (tags["age_seconds"], tags["timestamp_seconds"])
