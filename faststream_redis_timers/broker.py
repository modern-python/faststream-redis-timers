import logging
import math
import sys
import typing
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta
from weakref import WeakSet

from fast_depends.dependencies import Dependant
from faststream import BaseMiddleware
from faststream._internal.basic_types import LoggerProto, SendableMessage
from faststream._internal.broker import BrokerUsecase
from faststream._internal.broker.registrator import Registrator
from faststream._internal.configs import BrokerConfig
from faststream._internal.constants import EMPTY
from faststream._internal.di import FastDependsConfig
from faststream._internal.logger import DefaultLoggerStorage, make_logger_state
from faststream._internal.logger.logging import get_broker_logger
from faststream._internal.types import BrokerMiddleware, CustomCallable
from faststream.message import gen_cor_id
from faststream.response.publish_type import PublishType
from faststream.specification.schema import BrokerSpec
from faststream.specification.schema.extra import Tag, TagDict
from redis.asyncio.cluster import RedisCluster
from redis.asyncio.connection import SSLConnection
from typing_extensions import override

from faststream_redis_timers.configs import ConnectionState, RedisClient, TimersBrokerConfig
from faststream_redis_timers.message import TimerMessage
from faststream_redis_timers.metrics import MetricsRecorder, _noop_recorder
from faststream_redis_timers.publisher.producer import TimersProducer
from faststream_redis_timers.registrator import TimersRegistrator
from faststream_redis_timers.response import TimerPublishCommand, resolve_activate_at
from faststream_redis_timers.store import TimerStore
from faststream_redis_timers.subscriber.usecase import TimersSubscriber


if typing.TYPE_CHECKING:
    from faststream._internal.context.repository import ContextRepo
    from redis.asyncio.client import Pipeline


def _require_topic(topic: str) -> None:
    if not topic:
        msg = "topic must be a non-empty string"
        raise ValueError(msg)


def _spec_url(client: "RedisClient | None", timeline_key: str) -> list[str]:
    """AsyncAPI server URL(s) for the broker spec.

    **Must be non-empty.** Upstream collects channels only for brokers that reach its
    ``broker_servers`` mapping, which it fills inside ``for url in specification.url``;
    an empty list renders a document with no servers, channels or operations while every
    per-endpoint ``get_schema()`` stays correct. Rebuilt from the pool's connection
    parameters rather than the caller's DSN, so no credential can reach the document.
    """
    if client is None:
        return [f"redis://timers/{timeline_key}"]

    connection_kwargs = client.connection_pool.connection_kwargs
    if socket_path := connection_kwargs.get("path"):
        return [f"unix://{socket_path}"]

    scheme = "rediss" if issubclass(client.connection_pool.connection_class, SSLConnection) else "redis"
    host = connection_kwargs.get("host", "localhost")
    port = connection_kwargs.get("port", 6379)
    db = connection_kwargs.get("db", 0)
    return [f"{scheme}://{host}:{port}/{db}"]


class TimersParamsStorage(DefaultLoggerStorage):
    _max_channel_name = 7

    def register_subscriber(self, params: dict[str, typing.Any]) -> None:
        self._max_channel_name = max(self._max_channel_name, len(params.get("channel", "")))

    def get_logger(self, *, context: "ContextRepo") -> LoggerProto:
        if logger := self._get_logger_ref():
            return logger
        logger = get_broker_logger(
            name="timers",
            default_context={"channel": "", "message_id": ""},
            message_id_ln=sys.maxsize,
            fmt=(f"%(asctime)s %(levelname)-8s - %(channel)-{self._max_channel_name}s | %(message_id)s - %(message)s"),
            context=context,
            log_level=self.logger_log_level,
        )
        self._logger_ref.add(logger)
        return logger


class TimersBroker(
    TimersRegistrator,
    BrokerUsecase[
        TimerMessage,
        RedisClient,
        BrokerConfig,  # Use BrokerConfig to avoid typing issues when passing to FastStream app
    ],
):
    """FastStream broker for Redis-backed distributed timer scheduling.

    The supplied Redis client is *not* closed by the broker; the caller owns the
    client's lifecycle. Use ``async with Redis.from_url(...) as client:`` (or call
    ``await client.aclose()`` in a ``finally`` block) so the connection is released
    when your application shuts down. The same client may be shared across multiple
    brokers; making the broker close it would break that pattern.
    """

    _subscribers: WeakSet[TimersSubscriber]  # ty: ignore[incompatible-attribute-override]

    @property
    @override
    def subscribers(self) -> list[TimersSubscriber]:  # ty: ignore[incompatible-property-override]
        return typing.cast("list[TimersSubscriber]", super().subscribers)

    def __init__(  # noqa: PLR0913
        self,
        client: "RedisClient | None" = None,
        *,
        timeline_key: str = "timers_timeline",
        payloads_key: str = "timers_payloads",
        claims_key: str | None = None,
        start_timeout: float = 3.0,
        metrics_recorder: MetricsRecorder | None = None,
        topic_lag_interval_seconds: float | None = None,
        decoder: CustomCallable | None = None,
        parser: CustomCallable | None = None,
        dependencies: Sequence[Dependant] = (),
        middlewares: Sequence[type[BaseMiddleware] | BrokerMiddleware[TimerMessage, typing.Any]] = (),
        graceful_timeout: float | None = 15.0,
        routers: Sequence[Registrator[TimerMessage]] = (),
        # Logging args
        logger: LoggerProto | None = EMPTY,
        log_level: int = logging.INFO,
        # FastDepends args
        apply_types: bool = True,
        # AsyncAPI args
        description: str | None = None,
        tags: Iterable[Tag | TagDict] = (),
    ) -> None:
        if isinstance(client, RedisCluster):
            msg = (
                "TimersBroker does not support RedisCluster clients: the timeline and "
                "payload keys for a topic must live on the same node. Use a single-primary "
                "Redis (Sentinel-managed primary/replica setups are supported)."
            )
            raise TypeError(msg)
        if topic_lag_interval_seconds is not None and (
            not math.isfinite(topic_lag_interval_seconds) or topic_lag_interval_seconds <= 0
        ):
            msg = "topic_lag_interval_seconds must be finite and positive"
            raise ValueError(msg)
        fd_config = FastDependsConfig(use_fastdepends=apply_types)
        connection = ConnectionState(client)
        store = TimerStore(
            connection,
            timeline_key,
            payloads_key,
            claims_key,
            metrics_recorder if metrics_recorder is not None else _noop_recorder,
        )
        broker_config = TimersBrokerConfig(
            connection=connection,
            start_timeout=start_timeout,
            store=store,
            topic_lag_interval_seconds=topic_lag_interval_seconds,
            broker_middlewares=middlewares,
            broker_parser=parser,
            broker_decoder=decoder,
            logger=make_logger_state(
                logger=logger,
                log_level=log_level,
                default_storage_cls=TimersParamsStorage,
            ),
            fd_config=fd_config,
            broker_dependencies=dependencies,
            graceful_timeout=graceful_timeout,
            extra_context={"broker": self},
            producer=TimersProducer(
                store=store,
                serializer=fd_config._serializer,  # noqa: SLF001
            ),
        )
        specification = BrokerSpec(
            url=_spec_url(client, timeline_key),
            protocol="redis",
            protocol_version="5.0",
            description=description,
            tags=tags,
            security=None,
        )
        super().__init__(config=broker_config, specification=specification, routers=routers)

    @override
    async def _connect(self) -> "RedisClient":
        return self.config.broker_config.connection.client

    @override
    async def __aenter__(self) -> typing.Self:
        await self.start()
        return self

    @override
    async def start(self) -> None:
        await self.connect()
        await super().start()

    @override
    async def ping(self, timeout: float | None = None) -> bool:
        try:
            client = self.config.broker_config.connection.client
        except Exception:  # noqa: BLE001
            return False
        try:
            if not typing.cast("bool", await client.ping()):
                return False
        except Exception:  # noqa: BLE001
            return False
        for subscriber in self._subscribers:
            for task in subscriber.tasks:
                if task.done():
                    return False
        return True

    async def publish(  # noqa: PLR0913
        self,
        message: "SendableMessage",
        topic: str,
        *,
        timer_id: str = "",
        activate_in: timedelta = timedelta(0),
        activate_at: datetime | None = None,
        correlation_id: str | None = None,
        headers: dict[str, typing.Any] | None = None,
        pipeline: "Pipeline | None" = None,
    ) -> str:
        _require_topic(topic)
        if not timer_id:
            timer_id = gen_cor_id()
        cmd = TimerPublishCommand(
            message,
            _publish_type=PublishType.PUBLISH,
            destination=f"{self.config.broker_config.prefix}{topic}",
            timer_id=timer_id,
            activate_at=resolve_activate_at(activate_in, activate_at),
            correlation_id=correlation_id or timer_id,
            headers=headers,
            pipeline=pipeline,
        )
        await self._basic_publish(cmd, producer=self.config.producer)
        return timer_id

    async def cancel_timer(self, topic: str, timer_id: str) -> None:
        """Cancel a pending timer. No-op if the timer has already fired or does not exist."""
        _require_topic(topic)
        full_topic = f"{self.config.broker_config.prefix}{topic}"
        producer = typing.cast("TimersProducer", self.config.broker_config.producer)
        await producer.cancel(full_topic, timer_id)

    async def has_pending(self, topic: str, timer_id: str) -> bool:
        """Return True if a timer with this ID is still pending on *topic*."""
        _require_topic(topic)
        full_topic = f"{self.config.broker_config.prefix}{topic}"
        return await self.config.broker_config.store.is_pending(full_topic, timer_id)

    async def get_pending_timers(self, topic: str, before: datetime | None = None) -> list[str]:
        """Return pending timer IDs on *topic*. If *before* is given, restrict to timers due by then.

        Note that timers currently being processed have their score pushed ``lease_ttl`` seconds
        into the future, so they appear in the default (``before=None``) result but are excluded
        once *before* is set to the current time.
        """
        _require_topic(topic)
        full_topic = f"{self.config.broker_config.prefix}{topic}"
        return await self.config.broker_config.store.pending(
            full_topic, before.timestamp() if before is not None else None
        )

    async def cancel_all(self, topic: str) -> int:
        """Cancel every pending timer on *topic*. Returns the number removed.

        Handlers already executing for a leased timer continue to run to completion;
        their final commit is a no-op because the keys are gone.
        """
        _require_topic(topic)
        full_topic = f"{self.config.broker_config.prefix}{topic}"
        return await self.config.broker_config.store.cancel_all(full_topic)

    async def request(self, *args: typing.Any, **kwargs: typing.Any) -> typing.Any:
        msg = "TimersBroker does not support request-reply"
        raise NotImplementedError(msg)

    async def publish_batch(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        msg = "Use multiple publish() calls for multiple timers"
        raise NotImplementedError(msg)
