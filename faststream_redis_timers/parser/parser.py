import logging
import typing
from functools import partial

import anyio
from faststream.message import decode_message

from faststream_redis_timers.envelope import TimerMessageFormat
from faststream_redis_timers.message import TimerStreamMessage
from faststream_redis_timers.metrics import _safe_emit


if typing.TYPE_CHECKING:
    from faststream_redis_timers.message import TimerMessage
    from faststream_redis_timers.subscriber.config import TimersSubscriberConfig


class TimerParser:
    def __init__(self, config: "TimersSubscriberConfig") -> None:
        self._config = config

    async def parse_message(self, msg: "TimerMessage") -> TimerStreamMessage:
        timer_id = msg["timer_id"]
        token = msg.get("claim_token")
        discard_corrupt = None
        try:
            body, headers = TimerMessageFormat.parse(msg["data"])
        except ValueError as e:
            body, headers = msg["data"], {}
            discard_corrupt = partial(self._discard_corrupt, timer_id, token, len(msg["data"]), e)
        return TimerStreamMessage(
            raw_message=msg,
            body=body,
            headers=headers,
            content_type=headers.get("content-type"),
            message_id=timer_id,
            correlation_id=headers.get("correlation_id", timer_id),
            reply_to=headers.get("reply_to", ""),
            _remove=partial(self._remove, timer_id, token),
            _on_nack=self._on_nack,
            _discard_corrupt=discard_corrupt,
        )

    def _on_nack(self) -> None:
        _safe_emit(
            self._config._outer_config.store.metrics_recorder,  # noqa: SLF001
            "nacked",
            {"topic": self._config.full_topic},
        )

    async def _remove(self, timer_id: str, token: str | None) -> None:
        if token is None:
            return
        store = self._config._outer_config.store  # noqa: SLF001
        try:
            with anyio.fail_after(self._config.timer_sub.effective_command_timeout):
                await store.commit(self._config.full_topic, timer_id, token)
        except Exception:
            _safe_emit(store.metrics_recorder, "error", {"topic": self._config.full_topic, "operation": "commit"})
            raise

    async def _discard_corrupt(self, timer_id: str, token: str | None, size: int, error: ValueError) -> typing.NoReturn:
        outer_config = self._config._outer_config  # noqa: SLF001
        await self._remove(timer_id, token)
        outer_config.logger.log(
            f"Timer {timer_id!r} on {self._config.full_topic!r} removed if still owned: "
            f"its {size}-byte payload cannot be parsed",
            logging.ERROR,
            exc_info=error,
        )
        raise error

    async def decode_message(self, msg: TimerStreamMessage) -> typing.Any:
        return decode_message(msg)
