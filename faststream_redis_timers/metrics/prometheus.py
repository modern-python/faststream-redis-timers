import typing
from collections.abc import Mapping

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram


class PrometheusRecorder:
    def __init__(self, *, registry: CollectorRegistry, app_name: str = "", metrics_prefix: str = "faststream") -> None:
        self._app_name = app_name
        prefix = f"{metrics_prefix}_redis_timers"
        labels = ("app_name", "topic")
        self._events = Counter(
            f"{prefix}_events_total", "Timer lifecycle events", (*labels, "event"), registry=registry
        )
        self._errors = Counter(
            f"{prefix}_errors_total", "Timer operation errors", (*labels, "operation"), registry=registry
        )
        self._published = Counter(
            f"{prefix}_published_total", "Timer scheduling calls", (*labels, "status"), registry=registry
        )
        self._fetched = Counter(f"{prefix}_fetched_total", "Due timer IDs fetched", labels, registry=registry)
        self._claim_delay = Histogram(
            f"{prefix}_claim_delay_seconds",
            "Delay since timer became due at claim",
            (*labels, "reclaimed"),
            registry=registry,
        )
        self._processing = Histogram(
            f"{prefix}_processing_seconds", "Timer processing duration", labels, registry=registry
        )
        self._publishing = Histogram(
            f"{prefix}_publish_seconds", "Timer scheduling duration", labels, registry=registry
        )
        self._age = Gauge(f"{prefix}_oldest_due_timer_age_seconds", "Oldest due timer age", labels, registry=registry)
        self._sample_time = Gauge(
            f"{prefix}_lag_last_success_timestamp_seconds", "Last successful lag sample", labels, registry=registry
        )

    def __call__(self, event: str, tags: Mapping[str, typing.Any]) -> None:
        labels = (self._app_name, tags["topic"])
        self._events.labels(*labels, event).inc()
        if event == "error":
            self._errors.labels(*labels, tags["operation"]).inc()
        elif event == "published":
            self._published.labels(*labels, tags["status"]).inc()
            self._publishing.labels(*labels).observe(tags["duration_seconds"])
        elif event == "fetched":
            self._fetched.labels(*labels).inc(tags["count"])
        elif event == "claimed":
            self._claim_delay.labels(*labels, str(tags["reclaimed"]).lower()).observe(tags["delay_seconds"])
        elif event == "processed":
            self._processing.labels(*labels).observe(tags["duration_seconds"])
        elif event == "topic_lag":
            self._age.labels(*labels).set(tags["age_seconds"])
            self._sample_time.labels(*labels).set(tags["timestamp_seconds"])
