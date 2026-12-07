import asyncio
import uuid
from typing import Annotated

import pytest
from faststream import Context
from redis.asyncio import Redis
from redis.exceptions import WatchError

from faststream_redis_timers import TimersBroker
from faststream_redis_timers.message import TimerStreamMessage


async def test_transactional_publish_delivers_after_execute_and_retries(
    broker: TimersBroker, redis_client: Redis
) -> None:
    key = f"assignment:{uuid.uuid4().hex}"
    attempts = []
    delivered = asyncio.Event()

    @broker.subscriber("notifications", lease_ttl=1)
    async def relay(body: dict[str, int], message: Annotated[TimerStreamMessage, Context("message")]) -> None:
        attempts.append(
            (
                body,
                message.raw_message["timer_id"],
                message.correlation_id,
                message.headers["event-type"],
                await redis_client.hget(key, "owner"),
            )
        )
        if len(attempts) == 1:
            error = "Downstream publish failed"
            raise RuntimeError(error)
        delivered.set()

    async with broker, redis_client.pipeline(transaction=True) as pipeline:
        pipeline.hset(key, mapping={"owner": "operator-a"})
        timer_id = await broker.publish(
            {"assignment_id": 42},
            topic="notifications",
            timer_id="assignment:42:v1",
            correlation_id="request-42",
            headers={"event-type": "assigned"},
            pipeline=pipeline,
        )
        assert timer_id == "assignment:42:v1"
        assert await redis_client.hget(key, "owner") is None
        assert not await broker.has_pending("notifications", timer_id)
        assert not attempts

        await pipeline.execute()
        await asyncio.wait_for(delivered.wait(), timeout=5)

    assert attempts == [({"assignment_id": 42}, timer_id, "request-42", "assigned", b"operator-a")] * 2
    assert not await broker.has_pending("notifications", timer_id)
    await redis_client.delete(key)


async def test_transactional_publish_discards_on_context_exit(broker: TimersBroker, redis_client: Redis) -> None:
    key = f"assignment:{uuid.uuid4().hex}"
    async with redis_client.pipeline(transaction=True) as pipeline:
        pipeline.set(key, "operator-a")
        timer_id = await broker.publish("created", topic="notifications", pipeline=pipeline)

    assert await redis_client.get(key) is None
    assert not await broker.has_pending("notifications", timer_id)


async def test_transactional_publish_aborts_on_watch_invalidation(broker: TimersBroker, redis_client: Redis) -> None:
    key = f"assignment:{uuid.uuid4().hex}"
    watched_key = f"{key}:version"
    async with redis_client.pipeline(transaction=True) as pipeline:
        await pipeline.watch(watched_key)
        pipeline.multi()
        pipeline.set(key, "operator-a")
        timer_id = await broker.publish("created", topic="notifications", pipeline=pipeline)

        await redis_client.set(watched_key, "2")
        with pytest.raises(WatchError):
            await pipeline.execute()

    assert await redis_client.get(key) is None
    assert not await broker.has_pending("notifications", timer_id)
    await redis_client.delete(watched_key)


@pytest.mark.parametrize("watch", [False, True])
async def test_transactional_publish_rejects_unbuffered_pipeline(
    broker: TimersBroker, redis_client: Redis, watch: bool
) -> None:
    async with redis_client.pipeline(transaction=watch) as pipeline:
        if watch:
            await pipeline.watch(f"assignment:{uuid.uuid4().hex}")
        with pytest.raises(ValueError, match="transactional pipeline"):
            await broker.publish("created", topic="notifications", timer_id="event", pipeline=pipeline)
        assert not await broker.has_pending("notifications", "event")
        assert await pipeline.execute() == []
