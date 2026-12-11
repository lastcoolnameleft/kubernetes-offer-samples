# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
"""Redis vote-recording protocol shared by the independent application images."""

import os

from redis import Redis

HOURS = "billing:pending-hours"
LAST_RESULT = "billing:last-result"

_CLOCK = """
local period = tonumber(ARGV[1])
if period ~= 3600 and redis.call('EXISTS', KEYS[#KEYS]) == 0
    and redis.call('EXISTS', 'billing:pending-hours', 'billing:history', 'simulator:history') > 0 then
    return redis.error_reply('Existing hourly data; reset disposable local data before shortening the clock.')
end
redis.call('SETNX', KEYS[#KEYS], ARGV[1])
if redis.call('GET', KEYS[#KEYS]) ~= ARGV[1] then
    return redis.error_reply('Billing period mismatch; reset disposable local data before changing clocks.')
end
"""

_RECORD = _CLOCK + """
local hour = math.floor(tonumber(redis.call('TIME')[1]) / period) * period
redis.call('INCR', KEYS[1])
redis.call('HINCRBY', 'billing:vote:' .. hour, 'quantity', 1)
redis.call('ZADD', KEYS[2], hour, tostring(hour))
return hour
"""


def billing_period_seconds() -> int:
    """Keep real UTC hours unless an explicit simulation-only test period is configured."""
    seconds = int(os.environ.get("BILLING_SIMULATION_PERIOD_SECONDS", "3600"))
    if seconds < 1 or seconds > 3600 or 3600 % seconds:
        raise ValueError("BILLING_SIMULATION_PERIOD_SECONDS must be a positive divisor of 3600.")
    if seconds != 3600 and os.environ.get("BILLING_MODE") != "simulation":
        raise ValueError("A shortened billing period requires BILLING_MODE=simulation.")
    return seconds


def billing_poll_seconds(period: int) -> int:
    """Poll every minute normally and several times per shortened simulation period."""
    return min(60, max(1, period // 12))


def configure_billing_period(client: Redis, seconds: int) -> None:
    """Reject mixed billing clocks in the same persistent Redis database."""
    client.eval(_CLOCK, 1, "billing:period-seconds", seconds)


def redis_connection() -> Redis:
    """Connect to the release's Redis without creating a fallback store."""
    seconds = billing_period_seconds()
    client = Redis(
        host=os.environ["REDIS"], password=os.environ.get("REDIS_PWD"),
        decode_responses=True, socket_connect_timeout=5, socket_timeout=5,
    )
    configure_billing_period(client, seconds)
    return client


def record_vote(client: Redis, choice: str) -> None:
    """Atomically count the visible vote and its billable UTC-aligned period."""
    client.eval(_RECORD, 3, choice, HOURS, "billing:period-seconds", billing_period_seconds())
