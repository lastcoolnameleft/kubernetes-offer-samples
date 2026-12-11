# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
"""Continuously submit closed vote-usage hours, independently of the admin UI."""

from __future__ import annotations

import json
import logging
import os
import signal
from threading import Event
from uuid import UUID, uuid4

from azure.core.exceptions import AzureError
from redis.exceptions import RedisError
import requests

from local_mode import simulation_enabled
from marketplace import MarketplaceClient, _environment_client, confirmed_usage_event
from vote_billing import BillingLeaseLost, VoteUsageStore
from vote_usage import billing_poll_seconds, redis_connection

LOGGER = logging.getLogger(__name__)


class VoteBillingWorker:
    """Submit persisted hourly events, never moving uncertain usage to another hour."""

    def __init__(
        self, store: VoteUsageStore, marketplace: MarketplaceClient,
        resource_uri: str, plan_id: str,
    ) -> None:
        if not resource_uri or not plan_id or "DONOTMODIFY" in (resource_uri, plan_id):
            raise ValueError("Configure Marketplace EXTENSION_RESOURCE_ID and PLAN_ID before running billing.")
        self.store = store
        self.marketplace = marketplace
        self.resource_uri = resource_uri
        self.plan_id = plan_id

    def run_once(self) -> None:
        """Flush closed hours even if no new votes arrive."""
        if int(self.store.client.get("VOTES") or 0):
            raise ValueError(
                "Legacy VOTES remain unbilled. Stop the old voting app and reconcile them "
                "before upgrading; their original usage hours are unknown."
            )
        now = self.store.now()
        for hour in self.store.pending(now):
            token = str(uuid4())
            if not self.store.acquire(hour, token):
                continue
            try:
                self._submit(hour, self.store.now(), token)
            except BillingLeaseLost as error:
                LOGGER.warning("%s The original persisted event remains authoritative.", error)
            finally:
                self.store.release(hour, token)

    def _submit(self, hour: int, now: int, token: str) -> None:
        record = self.store.reserve(hour, self.resource_uri, self.plan_id)
        if record["state"] in ("Accepted", "Rejected", "Expired"):
            return
        payload = json.loads(record["payload"])
        if (
            payload["resourceUri"].lower() != self.resource_uri.lower()
            or payload["planId"] != self.plan_id
        ):
            raise ValueError("Persisted vote event belongs to another deployment or plan; reconcile before continuing.")
        if now - hour >= 24 * 3600:
            self.store.finish(
                hour, "Expired", "Original 24-hour submission window closed; manual reconciliation required.",
                token=token,
            )
            LOGGER.error("Vote event expired without confirmation: %s", record["request_id"])
            return
        try:
            response = self.marketplace.submit(payload, record["request_id"])
        except (requests.RequestException, AzureError) as error:
            self.store.finish(
                hour, "Unresolved", f"{type(error).__name__}: outcome unknown; retry original event.",
                token=token,
            )
            LOGGER.warning("Vote event outcome unknown: %s (%s)", record["request_id"], type(error).__name__)
            return
        event_id = confirmed_usage_event(response, payload)
        state = "Accepted" if event_id else (
            "Rejected" if response.status_code in (400, 401, 403, 404) else "Unresolved"
        )
        self.store.finish(
            hour, state, response.text, token=token,
            status=response.status_code, event_id=event_id or "",
        )
        if state != "Accepted":
            LOGGER.error("Vote event %s: %s (HTTP %s)", record["request_id"], state, response.status_code)
        else:
            LOGGER.info("Vote event accepted: %s, quantity %s", record["request_id"], payload["quantity"])


def main() -> int:
    """Run the worker until Kubernetes requests shutdown; Redis failures are explicit."""
    logging.basicConfig(level=logging.INFO)
    if simulation_enabled():
        LOGGER.warning("LOCAL SIMULATION ONLY: usage is sent to the local simulator, never Marketplace.")
    for name in ("CLIENT_ID", "EXTENSION_RESOURCE_ID", "PLAN_ID", "REDIS"):
        if not os.environ.get(name) or os.environ[name] == "DONOTMODIFY":
            raise ValueError(f"Configure {name} before starting the billing worker.")
    UUID(os.environ["CLIENT_ID"])
    worker = VoteBillingWorker(
        VoteUsageStore(redis_connection()), _environment_client(),
        os.environ["EXTENSION_RESOURCE_ID"], os.environ["PLAN_ID"],
    )
    stopped = Event()
    poll_seconds = billing_poll_seconds(worker.store.period_seconds)
    LOGGER.info("Vote billing period: %s seconds; polling every %s seconds.",
                worker.store.period_seconds, poll_seconds)
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    while not stopped.is_set():
        try:
            worker.run_once()
        except RedisError:
            LOGGER.exception("Redis billing state unavailable; no replacement store or new event will be used.")
        stopped.wait(poll_seconds)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
