import typing
from collections.abc import Callable, Sequence

from faststream._internal.constants import EMPTY
from faststream.message import StreamMessage
from faststream.prometheus import ConsumeAttrs, MetricsSettingsProvider
from faststream.prometheus.middleware import PrometheusMiddleware
from prometheus_client import CollectorRegistry

from faststream_redis_timers.message import TimerMessage
from faststream_redis_timers.metrics import BROKER_SYSTEM
from faststream_redis_timers.response import TimerPublishCommand


class TimersMetricsSettingsProvider(MetricsSettingsProvider[TimerMessage, TimerPublishCommand]):
    messaging_system = BROKER_SYSTEM

    def get_consume_attrs_from_message(self, msg: StreamMessage[TimerMessage]) -> ConsumeAttrs:
        return {
            "message_size": len(msg.body),
            "destination_name": msg.raw_message["channel"],
            "messages_count": 1,
        }

    def get_publish_destination_name_from_cmd(self, cmd: TimerPublishCommand) -> str:
        return cmd.destination


class TimersPrometheusMiddleware(PrometheusMiddleware[TimerMessage, TimerPublishCommand]):
    def __init__(
        self,
        *,
        registry: CollectorRegistry,
        app_name: str = EMPTY,
        metrics_prefix: str = "faststream",
        received_messages_size_buckets: Sequence[float] | None = None,
        custom_labels: dict[str, str | Callable[[typing.Any], str]] | None = None,
    ) -> None:
        super().__init__(
            settings_provider_factory=lambda _: TimersMetricsSettingsProvider(),
            registry=registry,
            app_name=app_name,
            metrics_prefix=metrics_prefix,
            received_messages_size_buckets=received_messages_size_buckets,
            custom_labels=custom_labels,
        )
