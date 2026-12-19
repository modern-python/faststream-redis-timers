import asyncio
import logging
import time
import typing
from collections.abc import Sequence
from contextlib import suppress

import anyio
from faststream._internal.endpoint.subscriber import SubscriberSpecification, SubscriberUsecase
from faststream._internal.endpoint.subscriber.mixins import TasksMixin
from faststream.specification.asyncapi.utils import resolve_payloads
from faststream.specification.schema import Message, Operation, SubscriberSpec
from typing_extensions import override

from faststream_redis_timers.message import TimerMessage
from faststream_redis_timers.metrics import _safe_emit
from faststream_redis_timers.parser.parser import TimerParser
from faststream_redis_timers.subscriber.config import TimersSubscriberConfig, TimersSubscriberSpecificationConfig
from faststream_redis_timers.subscriber.schedule import PollSchedule


if typing.TYPE_CHECKING:
    from anyio.abc import TaskGroup
    from faststream._internal.endpoint.publisher import PublisherProto
    from faststream._internal.endpoint.subscriber.call_item import CallsCollection
    from faststream.message import StreamMessage

    from faststream_redis_timers.configs import RedisClient, TimersBrokerConfig


class TimersSubscriberSpecification(SubscriberSpecification["TimersBrokerConfig", TimersSubscriberSpecificationConfig]):
    @property
    def full_topic(self) -> str:
        prefix = getattr(self._outer_config, "prefix", "")
        return f"{prefix}{self.config.topic}"

    @property
    def channel_labels(self) -> list[str]:
        return [self.full_topic]

    def get_schema(self) -> dict[str, SubscriberSpec]:
        return {
            self.name: SubscriberSpec(
                address=self.full_topic,
                description=self.description,
                operation=Operation(
                    message=Message(
                        title=f"{self.name}:Message",
                        payload=resolve_payloads(self.get_payloads()),
                    ),
                    bindings=None,
                ),
                bindings=None,
            )
        }


class TimersSubscriber(TasksMixin, SubscriberUsecase[TimerMessage]):
    _outer_config: "TimersBrokerConfig"  # ty: ignore[incompatible-mutable-override]

    def __init__(
        self,
        config: TimersSubscriberConfig,
        specification: TimersSubscriberSpecification,
        calls: "CallsCollection[typing.Any]",
    ) -> None:
        timer_parser = TimerParser(config)
        config.parser = timer_parser.parse_message
        config.decoder = timer_parser.decode_message
        super().__init__(config, specification, calls)
        self._config = config

    @property
    def _client(self) -> "RedisClient":
        return self._outer_config.connection.client

    @override
    async def start(self) -> None:
        await super().start()
        self._post_start()

        start_signal = anyio.Event()
        if self.calls:
            self.add_task(self._consume, func_kwargs={"start_signal": start_signal})
            consume_task = self.tasks[-1]
            try:
                with anyio.fail_after(self._outer_config.start_timeout):
                    await start_signal.wait()
            except TimeoutError:
                # Start timed out: cancel the spawned poll task and await its
                # completion so a failed start leaves no orphaned task holding a
                # Redis connection (which otherwise deadlocks teardown).
                await self.stop()
                with suppress(asyncio.CancelledError):
                    await consume_task
                raise
        else:
            start_signal.set()

    async def _consume(self, *, start_signal: anyio.Event) -> None:
        with suppress(Exception):
            if await self._client.ping():
                start_signal.set()

        schedule = PollSchedule(
            base=self._config.timer_sub.polling_interval,
            max_idle=self._config.timer_sub.max_polling_interval,
        )

        interval = self._outer_config.topic_lag_interval_seconds
        async with anyio.create_task_group() as sampling:
            if interval is not None:
                sampling.start_soon(self._sample_lag, interval)
            try:
                limiter = anyio.CapacityLimiter(self._config.timer_sub.max_concurrent)
                async with anyio.create_task_group() as tg:
                    while self.running:
                        delay: float = 0.0
                        try:
                            fetched = await self._get_msgs(tg, limiter)
                        except Exception as e:  # noqa: BLE001
                            self._emit("error", operation="fetch")
                            self._log(log_level=logging.ERROR, message=f"Message fetch error: {e!r}", exc_info=e)
                            delay = schedule.delay_after_error()
                        else:
                            delay = schedule.delay_after_fetch(fetched)
                        finally:
                            if not start_signal.is_set():
                                start_signal.set()
                        if delay:
                            await anyio.sleep(delay)
            finally:
                sampling.cancel_scope.cancel()

    async def _get_msgs(
        self,
        tg: "TaskGroup",
        limiter: anyio.CapacityLimiter,
    ) -> int:
        """Fetch and dispatch due timers. Return count fetched, or -1 if back-pressured."""
        stats = limiter.statistics()
        free = int(limiter.total_tokens) - int(stats.borrowed_tokens) - int(stats.tasks_waiting)
        if free <= 0:
            return -1

        now = time.time()
        with anyio.fail_after(self._config.timer_sub.effective_command_timeout):
            timer_ids: list[str] = await self._outer_config.store.due(self._config.full_topic, now, free)
        self._emit("fetched", count=len(timer_ids))
        if not timer_ids:
            return 0

        self._log(log_level=logging.DEBUG, message=f"Fetched {len(timer_ids)} due timers")
        lease_ttl = self._config.timer_sub.lease_ttl
        for timer_id in timer_ids:
            tg.start_soon(self._claim_and_consume, timer_id, lease_ttl, limiter)
        return len(timer_ids)

    async def _claim_and_consume(
        self,
        timer_id: str,
        lease_ttl: int,
        limiter: anyio.CapacityLimiter,
    ) -> None:
        operation = "claim"
        try:
            async with limiter:
                now = time.time()
                with anyio.fail_after(self._config.timer_sub.effective_command_timeout):
                    claim = await self._outer_config.store.claim(self._config.full_topic, timer_id, now, lease_ttl)
                if claim is None:
                    self._log(
                        log_level=logging.DEBUG,
                        message=f"Timer {timer_id!r} claim contested (already leased or canceled)",
                    )
                    return
                msg = TimerMessage(
                    type="timer",
                    channel=self._config.full_topic,
                    timer_id=timer_id,
                    data=claim.payload,
                    claim_token=claim.token,
                )
                self._log(log_level=logging.DEBUG, message=f"Timer {timer_id!r} delivered to handler")
                operation = "consume"
                started = time.monotonic()
                try:
                    await self.consume(msg)
                finally:
                    self._emit("processed", duration_seconds=time.monotonic() - started)
        except Exception as e:  # noqa: BLE001
            self._emit("error", operation=operation)
            self._log(
                log_level=logging.ERROR,
                message=f"Timer {timer_id!r} consume error: {e!r}",
                exc_info=e,
            )

    def _emit(self, event: str, **tags: typing.Any) -> None:
        _safe_emit(self._outer_config.store.metrics_recorder, event, {"topic": self._config.full_topic, **tags})

    async def _sample_lag(self, interval: float) -> None:
        while self.running:
            try:
                with anyio.fail_after(min(interval, self._config.timer_sub.effective_command_timeout)):
                    age = await self._outer_config.store.oldest_due_age(self._config.full_topic)
            except Exception:  # noqa: BLE001
                self._emit("error", operation="lag_sample")
            else:
                self._emit("topic_lag", age_seconds=age, timestamp_seconds=time.time())
            await anyio.sleep(interval)

    @override
    async def stop(self) -> None:
        with anyio.move_on_after(self._outer_config.graceful_timeout):
            await super().stop()

    @override
    async def get_one(self, *, timeout: float = 5.0) -> typing.NoReturn:
        msg = "TimersBroker does not support get_one()"
        raise NotImplementedError(msg)

    @override
    def __aiter__(self) -> typing.NoReturn:
        msg = "TimersBroker does not support iteration"
        raise NotImplementedError(msg)

    def _make_response_publisher(
        self,
        message: "StreamMessage[TimerMessage]",  # noqa: ARG002
    ) -> Sequence["PublisherProto"]:
        return ()

    def get_log_context(
        self,
        message: "StreamMessage[TimerMessage] | None",
    ) -> dict[str, str]:
        if message:
            return {
                "channel": message.raw_message.get("channel", ""),
                "message_id": getattr(message, "message_id", ""),
            }
        return {
            "channel": self._config.timer_sub.topic,
            "message_id": "",
        }
