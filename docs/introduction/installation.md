# Installation

## Install `faststream-redis-timers`

=== "uv"

    ```bash
    uv add faststream-redis-timers
    ```

=== "pip"

    ```bash
    pip install faststream-redis-timers
    ```

=== "poetry"

    ```bash
    poetry add faststream-redis-timers
    ```

## Requirements

- Python 3.11+
- A running Redis 5.0+ or Valkey instance (verified with Valkey 9.2.2)

## Redis

If you don't have a Redis instance, you can start one with Docker:

```bash
docker run -d -p 6379:6379 redis:latest
```

## Valkey

You can also run Valkey as the backend using the same `redis.asyncio.Redis` client
and `redis://` connection URL:

```bash
docker run -d -p 6379:6379 valkey/valkey:9.2.2
```

Compatibility with Valkey 9.2.2 was verified using the full existing test suite
and the Sentinel failover drills for a killed or paused primary and a lost
`EXEC` response. Single-primary and Sentinel deployments are supported.
Cluster mode is unsupported.
