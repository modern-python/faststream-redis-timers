import typing

from faststream.message import StreamMessage
from faststream.opentelemetry import TelemetrySettingsProvider
from faststream.opentelemetry.consts import MESSAGING_DESTINATION_PUBLISH_NAME
from faststream.opentelemetry.middleware import TelemetryMiddleware
from opentelemetry.metrics import Meter, MeterProvider
from opentelemetry.trace import TracerProvider

from faststream_redis_timers.message import TimerMessage
from faststream_redis_timers.metrics import BROKER_SYSTEM
from faststream_redis_timers.response import TimerPublishCommand


class TimersTelemetrySettingsProvider(TelemetrySettingsProvider[TimerMessage, TimerPublishCommand]):
    messaging_system = BROKER_SYSTEM

    def get_consume_attrs_from_message(self, msg: StreamMessage[TimerMessage]) -> dict[str, typing.Any]:
        return {
            "messaging.system": self.messaging_system,
            "messaging.message.id": msg.message_id,
            "messaging.message.conversation_id": msg.correlation_id,
            "messaging.message.payload_size_bytes": len(msg.body),
            MESSAGING_DESTINATION_PUBLISH_NAME: msg.raw_message["channel"],
        }

    def get_consume_destination_name(self, msg: StreamMessage[TimerMessage]) -> str:
        return msg.raw_message["channel"]

    def get_publish_attrs_from_cmd(self, cmd: TimerPublishCommand) -> dict[str, typing.Any]:
        return {
            "messaging.system": self.messaging_system,
            "messaging.destination.name": cmd.destination,
            "messaging.message.conversation_id": cmd.correlation_id,
        }

    def get_publish_destination_name(self, cmd: TimerPublishCommand) -> str:
        return cmd.destination


class TimersTelemetryMiddleware(TelemetryMiddleware[TimerPublishCommand]):
    def __init__(
        self,
        *,
        tracer_provider: TracerProvider | None = None,
        meter_provider: MeterProvider | None = None,
        meter: Meter | None = None,
        include_messages_counters: bool = True,
    ) -> None:
        super().__init__(
            settings_provider_factory=lambda _: TimersTelemetrySettingsProvider(),
            tracer_provider=tracer_provider,
            meter_provider=meter_provider,
            meter=meter,
            include_messages_counters=include_messages_counters,
        )
