# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
"""Durable, deployment-local hourly vote counters and immutable usage events."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from uuid import uuid4

from redis import Redis

from vote_usage import HOURS, LAST_RESULT, billing_period_seconds, configure_billing_period

HISTORY = "billing:history"

_UNLOCK = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""

_FINISH = """
if redis.call('GET', KEYS[2]) ~= ARGV[1] then
    return 0
end
redis.call('HSET', KEYS[1], 'state', ARGV[2], 'response', ARGV[3],
           'http_status', ARGV[4], 'usage_event_id', ARGV[5])
redis.call('SET', KEYS[4], ARGV[7])
if ARGV[2] == 'Accepted' or ARGV[2] == 'Rejected' or ARGV[2] == 'Expired' then
    redis.call('ZREM', KEYS[3], ARGV[6])
end
return 1
"""


class BillingLeaseLost(RuntimeError):
    """A newer worker owns the hourly event; a stale result must not overwrite it."""


class VoteUsageStore:
    """Keep counters, reservations, and outcomes on the same persistent Redis."""

    def __init__(self, client: Redis) -> None:
        self.client = client
        self.period_seconds = billing_period_seconds()
        configure_billing_period(client, self.period_seconds)

    def now(self) -> int:
        """Use Redis's clock for both vote bucketing and hour closure."""
        return int(self.client.time()[0])

    def pending(self, now: int) -> list[int]:
        """Return closed hours only, including events needing original-event retries."""
        boundary = now // self.period_seconds * self.period_seconds
        return [
            int(hour) for hour in self.client.zrangebyscore(
                HOURS, "-inf", boundary - 1, start=0, num=100,
            )
        ]

    def queued_hours(self) -> list[dict[str, str]]:
        """Read outstanding usage, including open hours, without reserving or submitting it."""
        hours = self.client.zrange(HOURS, 0, -1)
        with self.client.pipeline() as transaction:
            transaction.time()
            for hour in hours:
                transaction.hgetall(f"billing:vote:{hour}")
            clock, *records = transaction.execute()
        now = int(clock[0])
        result = []
        for value, record in zip(hours, records):
            hour = int(value)
            if "quantity" not in record or int(record["quantity"]) <= 0:
                raise ValueError(f"Missing or invalid vote counter for hour {hour}; reconcile Redis.")
            if record.get("state") in ("Accepted", "Rejected", "Expired"):
                continue
            boundary = now // self.period_seconds * self.period_seconds
            state = record.get("state", "Collecting" if hour >= boundary else "Queued")
            if now - hour >= 24 * 3600:
                state = "Expired"
            result.append({
                **record, "state": state,
                "hour_start": datetime.fromtimestamp(hour, timezone.utc).isoformat(),
                "hour_end": datetime.fromtimestamp(hour + self.period_seconds, timezone.utc).isoformat(),
            })
        return result

    def reserve(self, hour: int, resource_uri: str, plan_id: str) -> dict[str, str]:
        """Persist the final quantity and original identity before any HTTP request."""
        key = f"billing:vote:{hour}"
        with self.client.pipeline() as transaction:
            transaction.watch(key)
            record = transaction.hgetall(key)
            if not record or int(record["quantity"]) <= 0:
                raise ValueError(f"Missing or invalid vote counter for hour {hour}; reconcile Redis.")
            if "payload" in record:
                return record
            payload = {
                "resourceUri": resource_uri, "planId": plan_id, "dimension": "pervote",
                "quantity": int(record["quantity"]),
                "effectiveStartTime": datetime.fromtimestamp(hour, timezone.utc).isoformat(),
            }
            record.update(
                payload=json.dumps(payload), request_id=str(uuid4()), state="Pending",
            )
            transaction.multi()
            transaction.hset(key, mapping=record)
            transaction.zadd(HISTORY, {str(hour): hour})
            transaction.execute()
            return record

    def finish(
        self, hour: int, state: str, response: str, *, token: str,
        status: int = 0, event_id: str = "",
    ) -> None:
        """Fence stale workers while atomically saving outcomes and retiring events."""
        saved = self.client.eval(
            _FINISH, 4, f"billing:vote:{hour}", f"billing:lock:{hour}", HOURS, LAST_RESULT,
            token, state, response[:2000], str(status), event_id, str(hour),
            f"{hour}: {state} (HTTP {status or 'not received'})",
        )
        if not saved:
            raise BillingLeaseLost(f"Lease expired for vote hour {hour}; preserve the current owner's outcome.")

    def acquire(self, hour: int, token: str) -> bool:
        """Lease an hour across overlapping worker pods; API deduplication is the backstop."""
        return bool(self.client.set(f"billing:lock:{hour}", token, nx=True, ex=120))

    def release(self, hour: int, token: str) -> None:
        """Release only this worker's lease, never a successor's lease."""
        self.client.eval(_UNLOCK, 1, f"billing:lock:{hour}", token)

    def history(self) -> list[dict[str, str]]:
        """Read the latest 24 reserved hours for the private admin panel."""
        hours = self.client.zrevrange(HISTORY, 0, 23)
        return [
            {
                **self.client.hgetall(f"billing:vote:{hour}"),
                "hour_start": datetime.fromtimestamp(int(hour), timezone.utc).isoformat(),
            }
            for hour in hours
        ]
