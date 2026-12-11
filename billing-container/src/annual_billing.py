# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
"""Subscription-scoped annual fees coordinated through shared Azure Tables."""

from __future__ import annotations

import calendar
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import logging
import re
from typing import Mapping, Protocol
from urllib.parse import urlparse
from uuid import UUID, uuid4

from azure.core import MatchConditions
from azure.core.exceptions import AzureError, HttpResponseError, ResourceNotFoundError
from azure.data.tables import TableClient, UpdateMode
import requests

from marketplace import MarketplaceClient, confirmed_usage_event
from local_mode import local_endpoint, simulation_enabled

LOGGER = logging.getLogger(__name__)
CONFIRMED_STATES = {"Accepted", "Simulated"}


class BillingConflict(ValueError):
    """An annual charge is already covered, unresolved, or unsafe to retry."""


def utc_time(value: str) -> datetime:
    """Parse a persisted UTC timestamp, rejecting timezone-naive values."""
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("Billing timestamps must include a UTC offset.")
    return result.astimezone(timezone.utc)


def _anniversary(start: datetime) -> datetime:
    year = start.year + 1
    day = min(start.day, calendar.monthrange(year, start.month)[1])
    return start.replace(year=year, day=day)


@dataclass(frozen=True)
class BillingSettings:
    """Deployment identity and explicitly configured billing infrastructure."""

    resource_uri: str
    subscription_id: str
    publisher: str
    offer_id: str
    plan_id: str
    dimension: str
    table_endpoint: str
    table_name: str
    client_id: str
    live_enabled: bool = False

    @classmethod
    def from_env(cls, environment: Mapping[str, str]) -> BillingSettings:
        """Validate configuration before opening storage or metering connections."""
        names = (
            "EXTENSION_RESOURCE_ID", "BILLING_PUBLISHER", "BILLING_OFFER_ID",
            "PLAN_ID", "ANNUAL_DIMENSION", "BILLING_TABLE_ENDPOINT",
            "BILLING_TABLE_NAME", "CLIENT_ID",
        )
        values = {name: environment.get(name, "").strip() for name in names}
        missing = [name for name, value in values.items() if not value or value == "DONOTMODIFY"]
        if missing:
            raise ValueError(f"Configure billing before use: {', '.join(missing)}.")
        resource = values["EXTENSION_RESOURCE_ID"].rstrip("/")
        match = re.fullmatch(
            r"/subscriptions/([^/]+)/resourceGroups/[^/]+/providers/"
            r"Microsoft\.(?:ContainerService/managedClusters|Kubernetes/connectedClusters)/"
            r"[^/]+/providers/Microsoft\.KubernetesConfiguration/extensions/[^/]+",
            resource, flags=re.IGNORECASE,
        )
        if not match:
            raise ValueError("EXTENSION_RESOURCE_ID must identify a Kubernetes extension.")
        subscription = str(UUID(match.group(1)))
        UUID(values["CLIENT_ID"])
        endpoint = urlparse(values["BILLING_TABLE_ENDPOINT"])
        if simulation_enabled(environment):
            local_endpoint(values["BILLING_TABLE_ENDPOINT"], "azurite", "/billinglocal")
        elif (
            endpoint.scheme != "https"
            or not re.fullmatch(r"[a-z0-9]{3,24}\.table\.core\.windows\.net", endpoint.netloc)
            or endpoint.path not in ("", "/") or endpoint.query or endpoint.fragment
        ):
            raise ValueError("BILLING_TABLE_ENDPOINT must be a public-Azure HTTPS Table endpoint without credentials.")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{2,62}", values["BILLING_TABLE_NAME"]):
            raise ValueError("BILLING_TABLE_NAME must contain 3-63 alphanumeric characters and start with a letter.")
        live = environment.get("ANNUAL_BILLING_LIVE_ENABLED", "false").lower()
        if live not in ("true", "false"):
            raise ValueError("ANNUAL_BILLING_LIVE_ENABLED must be true or false.")
        if values["ANNUAL_DIMENSION"].lower() == "pervote":
            raise ValueError("The annual dimension must be distinct from the pervote dimension.")
        return cls(
            resource, subscription, values["BILLING_PUBLISHER"].lower(),
            values["BILLING_OFFER_ID"].lower(), values["PLAN_ID"].lower(),
            values["ANNUAL_DIMENSION"], values["BILLING_TABLE_ENDPOINT"].rstrip("/"),
            values["BILLING_TABLE_NAME"], values["CLIENT_ID"], live == "true",
        )

    @property
    def partition_key(self) -> str:
        """Share one customer/offer/plan gate, independently of deployment or dimension."""
        identity = ["subscription", self.subscription_id.lower(), self.publisher.lower(),
                    self.offer_id.lower(), self.plan_id.lower()]
        return sha256(json.dumps(identity).encode()).hexdigest()


@dataclass(frozen=True)
class Charge:
    """The immutable event identity plus its persisted processing state."""

    charge_id: str
    mode: str
    resource_uri: str
    plan_id: str
    dimension: str
    effective_start: str
    coverage_end: str
    request_id: str
    state: str
    updated_at: str
    response: str = ""
    http_status: int = 0
    usage_event_id: str = ""

    @property
    def payload(self) -> dict[str, object]:
        """Return the original event, unchanged for every retry."""
        return {
            "resourceUri": self.resource_uri, "planId": self.plan_id,
            "dimension": self.dimension, "quantity": 1,
            "effectiveStartTime": self.effective_start,
        }


@dataclass(frozen=True)
class Snapshot:
    """A charge and the ETag protecting its current customer/plan state."""

    charge: Charge
    etag: str


class ChargeStore(Protocol):
    """Persistence operations needed by the annual-charge coordinator."""

    def current(self, mode: str) -> Snapshot | None: ...

    def save(self, charge: Charge, previous: Snapshot | None, *, new: bool) -> None: ...

    def history(self, mode: str) -> list[Charge]: ...


class TableChargeStore:
    """Atomically update the entitlement gate and its period audit record."""

    def __init__(self, table: TableClient, partition_key: str) -> None:
        self.table = table
        self.partition_key = partition_key

    def current(self, mode: str) -> Snapshot | None:
        """Read the gate; missing infrastructure or denied access is an error."""
        try:
            entity = self.table.get_entity(self.partition_key, f"{mode}:current")
        except ResourceNotFoundError as error:
            if error.error_code == "ResourceNotFound":
                return None
            raise
        return Snapshot(Charge(**json.loads(entity["Payload"])), entity.metadata["etag"])

    def save(self, charge: Charge, previous: Snapshot | None, *, new: bool) -> None:
        """Reserve or update a period using a same-partition conditional transaction."""
        common = {
            "PartitionKey": self.partition_key, "Mode": charge.mode,
            "Payload": json.dumps(asdict(charge)),
        }
        head = {**common, "RowKey": f"{charge.mode}:current", "Kind": "current"}
        period = {
            **common, "RowKey": f"{charge.mode}:period:{charge.charge_id}", "Kind": "period",
        }
        head_operation = ("create", head) if previous is None else (
            "update", head, {
                "mode": UpdateMode.REPLACE, "etag": previous.etag,
                "match_condition": MatchConditions.IfNotModified,
            },
        )
        period_operation = ("create", period) if new else (
            "update", period, {"mode": UpdateMode.REPLACE},
        )
        try:
            self.table.submit_transaction([head_operation, period_operation])
        except HttpResponseError as error:
            if error.status_code in (409, 412):
                raise BillingConflict("Another deployment changed this annual period. Refresh before proceeding.") from error
            raise

    def history(self, mode: str) -> list[Charge]:
        """Read period records for this verified subscription, offer, and plan."""
        entities = self.table.query_entities(
            "PartitionKey eq @partition and Mode eq @mode and Kind eq 'period'",
            parameters={"partition": self.partition_key, "mode": mode},
        )
        return sorted(
            (Charge(**json.loads(entity["Payload"])) for entity in entities),
            key=lambda charge: charge.effective_start, reverse=True,
        )


class AnnualBilling:
    """Coordinate manual annual charges while failing closed on uncertain outcomes."""

    def __init__(
        self, settings: BillingSettings, store: ChargeStore, marketplace: MarketplaceClient,
    ) -> None:
        self.settings = settings
        self.store = store
        self.marketplace = marketplace

    def submit(self, *, live: bool, now: datetime | None = None) -> Charge:
        """Reserve one period across deployments before simulating or submitting it."""
        now = now or datetime.now(timezone.utc)
        mode = self._mode(live)
        previous = self.store.current(mode)
        if previous is not None:
            charge = previous.charge
            if charge.state not in CONFIRMED_STATES:
                raise BillingConflict("The previous annual event is unresolved. Inspect it; do not create a new charge.")
            if now < utc_time(charge.coverage_end):
                raise BillingConflict(f"Annual coverage already exists until {charge.coverage_end}.")
        charge = Charge(
            str(uuid4()), mode, self.settings.resource_uri, self.settings.plan_id,
            self.settings.dimension, now.isoformat(), _anniversary(now).isoformat(),
            str(uuid4()), "Submitting" if live else "Simulated", now.isoformat(),
            response="" if live else "Local simulation only; no Marketplace API was called.",
        )
        self.store.save(charge, previous, new=True)
        if not live:
            return charge
        return self._send(charge)

    def retry(self, charge_id: str, *, now: datetime | None = None) -> Charge:
        """Retry only the original live event from its original deployment."""
        now = now or datetime.now(timezone.utc)
        self._mode(True)
        previous = self.store.current("live")
        if previous is None or previous.charge.charge_id != charge_id:
            raise BillingConflict("The selected live event is no longer current. Refresh the panel.")
        charge = previous.charge
        if charge.resource_uri.lower() != self.settings.resource_uri.lower():
            raise BillingConflict("Retry from the original deployment; another resource must not emit this event.")
        if charge.state in CONFIRMED_STATES:
            raise BillingConflict("This event is already confirmed.")
        if charge.state == "Submitting" and now < utc_time(charge.updated_at) + timedelta(minutes=2):
            raise BillingConflict("The original request may still be running. Wait at least two minutes.")
        if not timedelta(0) <= now - utc_time(charge.effective_start) < timedelta(hours=24):
            raise BillingConflict("The original 24-hour submission window has closed. Manual reconciliation is required.")
        charge = replace(charge, state="Submitting", updated_at=now.isoformat())
        self.store.save(charge, previous, new=False)
        return self._send(charge)

    def _mode(self, live: bool) -> str:
        if live and not self.settings.live_enabled:
            raise BillingConflict("Live annual metering is disabled. Use a dry run or explicitly enable it after validation.")
        return "live" if live else "dry-run"

    def _send(self, charge: Charge) -> Charge:
        snapshot = self.store.current("live")
        if snapshot is None or snapshot.charge != charge:
            raise BillingConflict("The reservation changed before submission. No new request was sent.")
        try:
            response = self.marketplace.submit(charge.payload, charge.request_id)
        except (requests.RequestException, AzureError) as error:
            LOGGER.warning("Annual submission outcome unknown for %s: %s", charge.request_id, type(error).__name__)
            result = replace(
                charge, state="Unresolved",
                response=f"{type(error).__name__}: outcome unknown. Retry the original event only.",
            )
        else:
            result = self._result(charge, response)
        self.store.save(result, snapshot, new=False)
        return result

    @staticmethod
    def _result(charge: Charge, response: requests.Response) -> Charge:
        state = "Rejected" if response.status_code in (400, 401, 403, 404) else "Unresolved"
        event_id = confirmed_usage_event(response, charge.payload)
        if event_id:
            state = "Accepted"
        else:
            LOGGER.warning("Marketplace returned an unconfirmed response for %s (HTTP %s).",
                           charge.request_id, response.status_code)
        return replace(
            charge, state=state, http_status=response.status_code,
            response=response.text[:2000] + (
                "\n[Response truncated to fit the durable audit record.]"
                if len(response.text) > 2000 else ""
            ), usage_event_id=event_id or "",
        )

    def marketplace_history(
        self, *, per_vote: bool = False, now: datetime | None = None,
    ) -> requests.Response:
        """Display reconciliation data without unlocking uncertain annual charges."""
        now = now or datetime.now(timezone.utc)
        current = self.store.current("live")
        start = (
            utc_time(current.charge.effective_start)
            if current and not per_vote else now - timedelta(days=1)
        )
        dimension = current.charge.dimension if current else self.settings.dimension
        return self.marketplace.history({
            "usageStartDate": start.isoformat(), "UsageEndDate": now.isoformat(),
            "offerId": self.settings.offer_id, "planId": self.settings.plan_id,
            "dimension": "pervote" if per_vote else dimension,
            "azureSubscriptionId": self.settings.subscription_id,
        })
