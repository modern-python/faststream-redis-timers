# Observability

`TimersBroker` accepts a callable recorder through `metrics_recorder`.
The recorder receives an event name and a mapping of tags. It runs synchronously
on the event loop, so keep it non-blocking. Exceptions from the recorder are
logged at DEBUG level and do not interrupt timer processing.

## Prometheus

```bash
uv add 'faststream-redis-timers[prometheus]'
```

```python
from faststream_redis_timers import TimersBroker
from faststream_redis_timers.metrics.prometheus import PrometheusRecorder
from prometheus_client import REGISTRY

broker = TimersBroker(
    redis_client,
    metrics_recorder=PrometheusRecorder(registry=REGISTRY, app_name="reminders"),
    topic_lag_interval_seconds=60,
)
```

Expose the registry with `prometheus_client.make_asgi_app` or your application's
existing Prometheus integration. Metrics are labeled by application and topic.
They use separate `faststream_redis_timers_*` names so they can coexist with
FastStream middleware and outbox metrics.

## OpenTelemetry

```bash
uv add 'faststream-redis-timers[opentelemetry]'
```

```python
from faststream_redis_timers.metrics.opentelemetry import OpenTelemetryRecorder

broker = TimersBroker(
    redis_client,
    metrics_recorder=OpenTelemetryRecorder(),
    topic_lag_interval_seconds=60,
)
```

The recorder uses the configured global meter provider by default, or accepts an
explicit `meter_provider` or `meter`. An application configures its own metric
exporter. Instruments use the `messaging.redis_timers.*` prefix.

## Events

All events carry `topic` (including any router prefix).

| Event | Additional tags | Meaning |
| --- | --- | --- |
| `published` | `status`, `duration_seconds` | Scheduling completed; `queued` means the caller's Redis pipeline still owns the commit. |
| `fetched` | `count` | Due IDs returned by Redis, including empty fetches. |
| `claimed` | `delay_seconds`, `reclaimed` | A lease was acquired atomically. Reclaimed timers had a previous claim token. |
| `claim_contested` | | No claim acquired. |
| `committed` | | The current claim removed the timer. |
| `lease_lost` | | A commit found that its claim no longer owned the timer. |
| `nacked` | | A delivery was nacked and left to lease expiry. |
| `processed` | `duration_seconds` | Time spent in the consume pipeline, including settlement and interrupted processing. |
| `error` | `operation` | An exception during publish, fetch, claim, consume, commit or sampling. |
| `topic_lag` | `age_seconds`, `timestamp_seconds` | Successful sample of oldest due timer age. |

Claim delay measures the time since the timer last became due. For reclaimed
timers this is the delay after lease expiration. Legacy timers with no claim
token cannot be identified as reclaimed. No message ID, payload or exception
message is recorded.

Queue lag sampling is opt-in. The subscriber checks its sampling interval
during the normal poll loop, including while its handler capacity is full.
Each sample reads at most one sorted-set entry. An empty due set reports zero.
Future activations and active leases are excluded. Failed samples leave the
previous age and timestamp intact. Alert separately on missing or stale samples.

Fake `TestTimersBroker` delivery bypasses Redis and therefore does not produce
real Redis lifecycle or lag metrics. Use a real broker to verify observability.

## Operational queries

| Signal | PromQL |
| --- | --- |
| Oldest due timer | `faststream_redis_timers_oldest_due_timer_age_seconds` |
| Lag sample freshness | `time() - faststream_redis_timers_lag_last_success_timestamp_seconds` |
| Reclaimed timers | `sum(rate(faststream_redis_timers_claim_delay_seconds_count{reclaimed="true"}[5m]))` |
| Lost leases | `sum(rate(faststream_redis_timers_events_total{event="lease_lost"}[5m]))` |
| Operation failures | `sum by (operation) (rate(faststream_redis_timers_errors_total[5m]))` |

Alert on due age exceeding your timer delivery objective, sustained lease losses,
and stale samples. Reclaimed timers may reflect worker interruption or handlers
exceeding their lease.
