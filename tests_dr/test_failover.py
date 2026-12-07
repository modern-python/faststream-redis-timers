"""Sentinel failover drills. Run via ``just test-dr``, one fresh cluster per scenario."""

import asyncio
import os
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
from redis.asyncio import Redis
from redis.asyncio.client import Pipeline
from redis.asyncio.retry import Retry
from redis.asyncio.sentinel import Sentinel
from redis.backoff import NoBackoff
from redis.exceptions import ConnectionError as RedisConnectionError

from faststream_redis_timers import TimersBroker


SENTINELS = [
    (host, int(port)) for host, port in (s.split(":") for s in os.environ.get("SENTINELS", "").split(",") if s)
]
SERVICE = "mymaster"
DOCKER_SOCKET = "/var/run/docker.sock"
PRIMARY_CONTAINER = "timers-dr-primary"
PRIMARY_HOST = "redis-primary"
TOPIC = "dr"
BEFORE = 50
DURING = 50
AFTER = 50
DURING_SPREAD_SECONDS = 10.0
LEASE_TTL_SECONDS = 5
RECOVERY_BUDGET_SECONDS = 90.0
PUBLISH_ATTEMPT_TIMEOUT_SECONDS = 5.0
TEST_BUDGET_SECONDS = 240.0

pytestmark = pytest.mark.skipif(not SENTINELS, reason="needs the docker-compose.dr.yml cluster")


async def _docker(method: str, path: str) -> None:
    reader, writer = await asyncio.open_unix_connection(DOCKER_SOCKET)
    writer.write(f"{method} {path} HTTP/1.1\r\nHost: docker\r\nConnection: close\r\nContent-Length: 0\r\n\r\n".encode())
    await writer.drain()
    status_line = await reader.readline()
    writer.close()
    assert int(status_line.split(b" ", 2)[1]) < 300, status_line.decode(errors="replace")


async def _kill_primary() -> None:
    await _docker("POST", f"/containers/{PRIMARY_CONTAINER}/kill")


async def _pause_primary() -> None:
    """Freeze the primary: its name resolves and the kernel accepts connects, but nothing ever answers."""
    await _docker("POST", f"/containers/{PRIMARY_CONTAINER}/pause")


async def _wait_until(predicate: Callable[[], bool], *, deadline: float, what: str) -> None:
    while not predicate():
        if time.monotonic() > deadline:
            msg = f"timed out waiting for {what}"
            raise AssertionError(msg)
        await asyncio.sleep(0.1)


async def _wait_sentinels_see_replica() -> None:
    deadline = time.monotonic() + 30
    for host, port in SENTINELS:
        sentinel = Redis(host=host, port=port, decode_responses=True)
        try:
            while not await sentinel.sentinel_slaves(SERVICE):
                assert time.monotonic() < deadline, f"{host} never discovered the replica"
                await asyncio.sleep(0.5)
        finally:
            await sentinel.aclose()  # ty: ignore[missing-attribute]


async def _wait_failed_over(deadline: float) -> None:
    while True:
        sentinel_client = Redis(host=SENTINELS[0][0], port=SENTINELS[0][1], decode_responses=True)
        try:
            address = await sentinel_client.sentinel_get_master_addr_by_name(SERVICE)
        finally:
            await sentinel_client.aclose()  # ty: ignore[missing-attribute]
        if address and address[0] != PRIMARY_HOST:
            return
        assert time.monotonic() < deadline, "sentinels never promoted the replica"
        await asyncio.sleep(0.2)


async def _publish(broker: TimersBroker, n: int, activate_in: timedelta = timedelta(0)) -> None:
    await broker.publish({"n": n}, topic=TOPIC, timer_id=f"t-{n}", activate_in=activate_in)


async def _publish_until_accepted(broker: TimersBroker, n: int, deadline: float) -> None:
    while True:
        try:
            async with asyncio.timeout(PUBLISH_ATTEMPT_TIMEOUT_SECONDS):
                await _publish(broker, n)
        except Exception:
            if time.monotonic() > deadline:
                raise
            await asyncio.sleep(0.5)
        else:
            return


@pytest.mark.parametrize("fail_primary", [_kill_primary, _pause_primary], ids=["kill", "pause"])
async def test_timers_survive_failover(fail_primary: Callable[[], Awaitable[None]]) -> None:
    sentinel = Sentinel(SENTINELS)
    client = sentinel.master_for(SERVICE)
    broker = TimersBroker(client)
    handled_at: dict[int, float] = {}
    deliveries: list[int] = []

    @broker.subscriber(TOPIC, lease_ttl=LEASE_TTL_SECONDS)
    async def handle(body: dict[str, int]) -> None:
        deliveries.append(body["n"])
        handled_at.setdefault(body["n"], time.monotonic())

    await _wait_sentinels_see_replica()
    async with asyncio.timeout(TEST_BUDGET_SECONDS), broker:
        for n in range(BEFORE):
            await _publish(broker, n)
        await _wait_until(
            lambda: len(handled_at) == BEFORE,
            deadline=time.monotonic() + 30,
            what="pre-failover timers",
        )
        step = DURING_SPREAD_SECONDS / DURING
        for i, n in enumerate(range(BEFORE, BEFORE + DURING)):
            await _publish(broker, n, activate_in=timedelta(seconds=1 + i * step))
        assert await client.execute_command("WAIT", 1, 5000) == 1, "replica did not acknowledge the writes"

        failed_at = time.monotonic()
        await fail_primary()
        deadline = failed_at + RECOVERY_BUDGET_SECONDS
        await _wait_failed_over(deadline)
        promoted = time.monotonic() - failed_at
        total = BEFORE + DURING + AFTER
        for n in range(BEFORE + DURING, total):
            await _publish_until_accepted(broker, n, deadline)
        publish_recovered = time.monotonic() - failed_at
        await _wait_until(
            lambda: len(handled_at) == total,
            deadline=deadline,
            what="post-failover timers",
        )
        subscriber_recovered = max(handled_at[n] for n in range(BEFORE, total)) - failed_at

        while leftover := await broker.get_pending_timers(TOPIC):
            assert time.monotonic() < deadline, f"timers never acked: {leftover}"
            await asyncio.sleep(0.5)

    print(  # noqa: T201
        f"\npromoted {promoted:.1f}s, publish recovered {publish_recovered:.1f}s, "
        f"subscriber recovered {subscriber_recovered:.1f}s, redeliveries {len(deliveries) - len(handled_at)}",
    )
    await client.aclose()  # ty: ignore[missing-attribute]


@asynccontextmanager
async def _primary_proxy(drop_exec: asyncio.Event, exec_dropped: asyncio.Event) -> AsyncGenerator[int]:
    """Forward RESP status replies but withhold the EXEC array when armed."""

    async def proxy(client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter) -> None:
        primary_reader, primary_writer = await asyncio.open_connection(PRIMARY_HOST, 6379)

        async def forward_requests() -> None:
            try:
                while data := await client_reader.read(65536):
                    primary_writer.write(data)
                    await primary_writer.drain()
            finally:
                primary_writer.close()
                await primary_writer.wait_closed()

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(forward_requests())
            try:
                while data := await primary_reader.readline():
                    if drop_exec.is_set() and data.startswith(b"*"):
                        exec_dropped.set()
                    if exec_dropped.is_set():
                        continue
                    client_writer.write(data)
                    await client_writer.drain()
            finally:
                client_writer.close()
                await client_writer.wait_closed()

    async with await asyncio.start_server(proxy, "127.0.0.1", 0) as server:
        yield server.sockets[0].getsockname()[1]


async def _queue_outbox_event(broker: TimersBroker, pipeline: Pipeline, event_id: str) -> None:
    pipeline.incr(f"business:{event_id}")
    await broker.publish({"event_id": event_id}, topic="outbox", timer_id=event_id, pipeline=pipeline)


async def test_outbox_lost_exec_response_survives_sentinel_failover() -> None:
    sentinel = Sentinel(SENTINELS)
    before, after = "before-failover", "after-failover"
    drop_exec = asyncio.Event()
    exec_dropped = asyncio.Event()
    delivered: dict[str, bytes | None] = {}
    await _wait_sentinels_see_replica()
    async with (
        asyncio.timeout(TEST_BUDGET_SECONDS),
        sentinel.master_for(SERVICE) as client,
        Redis(host="redis-replica") as replica,
        _primary_proxy(drop_exec, exec_dropped) as proxy_port,
        Redis.from_url(
            f"redis://127.0.0.1:{proxy_port}?protocol=2",
            max_connections=1,
            retry=Retry(NoBackoff(), 0),
            socket_timeout=None,
        ) as producer,
    ):
        broker = TimersBroker(client)
        replica_broker = TimersBroker(replica)

        @broker.subscriber("outbox", lease_ttl=LEASE_TTL_SECONDS)
        async def relay(body: dict[str, str]) -> None:
            event_id = body["event_id"]
            delivered[event_id] = await client.get(f"business:{event_id}")

        await client.ping()
        await producer.ping()
        async with producer.pipeline(transaction=True) as pipeline:
            await _queue_outbox_event(broker, pipeline, before)
            drop_exec.set()

            async def execute() -> None:
                with pytest.raises(RedisConnectionError):
                    await pipeline.execute()

            async with asyncio.TaskGroup() as tasks:
                execution = tasks.create_task(execute())
                async with asyncio.timeout(10):
                    await exec_dropped.wait()
                    while True:
                        if await replica.get(f"business:{before}") == b"1":
                            break
                        await asyncio.sleep(0.1)
                    assert await replica_broker.has_pending("outbox", before)
                assert not execution.done()
                await _kill_primary()
                await asyncio.wait_for(execution, timeout=10)

        deadline = time.monotonic() + RECOVERY_BUDGET_SECONDS
        await _wait_failed_over(deadline)
        assert await client.get(f"business:{before}") == b"1"
        assert await broker.has_pending("outbox", before)

        async with broker, client.pipeline(transaction=True) as pipeline:
            await _queue_outbox_event(broker, pipeline, after)
            await pipeline.execute()
            await _wait_until(lambda: len(delivered) == 2, deadline=deadline, what="both outbox deliveries")
            while pending := await broker.get_pending_timers("outbox"):
                assert time.monotonic() < deadline, f"outbox timers never acked: {pending}"
                await asyncio.sleep(0.1)

        assert delivered == {before: b"1", after: b"1"}
