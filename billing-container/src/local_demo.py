# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
"""Local-only fixture seeding; not part of the production usage ingestion contract."""

from annual_billing import BillingConflict
from local_mode import simulation_enabled
from vote_billing import VoteUsageStore
from vote_usage import HOURS


def seed_completed_hour(store: VoteUsageStore) -> int:
    """Seed seven votes in the last closed period without changing any existing event."""
    if not simulation_enabled():
        raise ValueError("Local fixtures require BILLING_MODE=simulation.")
    period = store.period_seconds
    hour = store.now() // period * period - period
    key = f"billing:vote:{hour}"
    with store.client.pipeline() as transaction:
        transaction.watch(key)
        if transaction.exists(key):
            raise BillingConflict("The previous period already has votes or a billing event; it was not changed.")
        transaction.multi()
        transaction.hset(key, mapping={"quantity": "7"})
        transaction.zadd(HOURS, {str(hour): hour})
        transaction.execute()
    return hour
