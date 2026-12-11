# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
"""Annual billing behavior tested without Azure or Marketplace side effects."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from threading import Barrier, Lock

from azure.core.credentials import AzureSasCredential
from azure.core.exceptions import HttpResponseError, ResourceNotFoundError, ServiceRequestError
from azure.data.tables import TableClient
from flask.testing import FlaskClient
import pytest
import requests

from admin import create_app
from annual_billing import (
    AnnualBilling, BillingConflict, BillingSettings, Charge, TableChargeStore, utc_time,
)
from marketplace import MarketplaceClient, sendCustomUsageToMeteringAPI

NOW = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
SUBSCRIPTION = "11111111-2222-3333-4444-555555555555"
RESOURCE = (
    f"/subscriptions/{SUBSCRIPTION}/resourceGroups/test/providers/"
    "Microsoft.ContainerService/managedClusters/cluster/providers/"
    "Microsoft.KubernetesConfiguration/extensions/first"
)


class StoredEntity(dict):
    """Supply the Table SDK's ETag metadata in the in-memory service double."""

    def __init__(self, value: dict[str, object], etag: str) -> None:
        super().__init__(value)
        self.metadata = {"etag": etag}


class TableBackend:
    """Apply same-partition transactions atomically, including ETag preconditions."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], StoredEntity] = {}
        self.lock = Lock()
        self.version = 0

    def get_entity(self, partition: str, row: str) -> StoredEntity:
        """Return a detached entity or the documented missing-entity error."""
        with self.lock:
            if (partition, row) not in self.rows:
                error = ResourceNotFoundError("No entity.")
                error.error_code = "ResourceNotFound"
                raise error
            return deepcopy(self.rows[partition, row])

    def submit_transaction(self, operations: list[tuple]) -> None:
        """Reject conflicting transactions without partially applying their writes."""
        with self.lock:
            updated = deepcopy(self.rows)
            for operation in operations:
                action, entity, *options = operation
                key = (entity["PartitionKey"], entity["RowKey"])
                existing = updated.get(key)
                status = 0
                if action == "create" and existing is not None:
                    status = 409
                elif action == "update" and existing is None:
                    status = 404
                elif options and "etag" in options[0] and options[0]["etag"] != existing.metadata["etag"]:
                    status = 412
                if status:
                    error = HttpResponseError("Transaction conflict.")
                    error.status_code = status
                    raise error
                self.version += 1
                updated[key] = StoredEntity(entity, str(self.version))
            self.rows = updated

    def query_entities(
        self, query: str, *, parameters: dict[str, str],
    ) -> list[StoredEntity]:
        """Return this partition's period records, not another customer's history."""
        with self.lock:
            return [
                deepcopy(entity) for entity in self.rows.values()
                if entity["PartitionKey"] == parameters["partition"]
                and entity["Mode"] == parameters["mode"] and entity["Kind"] == "period"
            ]


class FakeMarketplace(MarketplaceClient):
    """Return controllable responses and record every attempted billable event."""

    def __init__(self) -> None:
        self.calls: list[tuple[dict[str, object], str]] = []
        self.failure: Exception | None = None
        self.status = 200
        self.mismatch = False
        self.history_filters: list[dict[str, str]] = []

    def submit(self, payload: dict[str, object], request_id: str) -> requests.Response:
        """Record the submitted payload, optionally simulating an ambiguous timeout."""
        self.calls.append((payload, request_id))
        if self.failure:
            raise self.failure
        event = {
            **payload, "usageEventId": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            "status": "Duplicate" if self.status == 409 else "Accepted",
        }
        if self.mismatch:
            event["quantity"] = 2
        response = requests.Response()
        response.status_code = self.status
        response._content = json.dumps(
            {"additionalInfo": {"acceptedMessage": event}} if self.status == 409 else event,
        ).encode()
        return response

    def history(self, filters: dict[str, str]) -> requests.Response:
        """Return no history; an empty result must never authorize another charge."""
        self.history_filters.append(filters)
        response = requests.Response()
        response.status_code = 200
        response._content = b"[]"
        return response


@pytest.fixture
def settings() -> BillingSettings:
    """Use a valid deployment identity with live calls routed only to a fake."""
    return BillingSettings.from_env({
        "EXTENSION_RESOURCE_ID": RESOURCE, "BILLING_PUBLISHER": "publisher",
        "BILLING_OFFER_ID": "offer", "PLAN_ID": "plan",
        "ANNUAL_DIMENSION": "annual", "BILLING_TABLE_ENDPOINT": "https://testaccount.table.core.windows.net",
        "BILLING_TABLE_NAME": "AnnualCharges",
        "CLIENT_ID": "aaaaaaaa-1111-2222-3333-bbbbbbbbbbbb",
        "ANNUAL_BILLING_LIVE_ENABLED": "true",
    })


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> TableClient:
    """Replace only the service calls, retaining the real SDK's client interface."""
    client = TableClient(
        "https://testaccount.table.core.windows.net", "AnnualCharges",
        credential=AzureSasCredential("test-only"),
    )
    backend = TableBackend()
    monkeypatch.setattr(client, "get_entity", backend.get_entity)
    monkeypatch.setattr(client, "submit_transaction", backend.submit_transaction)
    monkeypatch.setattr(client, "query_entities", backend.query_entities)
    return client


def coordinator(settings: BillingSettings, table: TableClient) -> AnnualBilling:
    """Connect the real coordinator/store to the non-network service doubles."""
    return AnnualBilling(settings, TableChargeStore(table, settings.partition_key), FakeMarketplace())


def test_given_two_deployments_when_submitting_concurrently_then_only_one_event_is_sent(
    settings: BillingSettings, table: TableClient,
) -> None:
    # Arrange
    first = coordinator(settings, table)
    second = coordinator(replace(settings, resource_uri=RESOURCE.replace("/first", "/second")), table)
    barrier = Barrier(2)

    def submit(service: AnnualBilling) -> str:
        barrier.wait()
        try:
            return service.submit(live=True, now=NOW).state
        except BillingConflict:
            return "Blocked"

    # Act
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(submit, [first, second]))

    # Assert
    assert sorted(results) == ["Accepted", "Blocked"]
    assert len(first.marketplace.calls) + len(second.marketplace.calls) == 1
    assert len(first.store.history("live")) == 1


def test_given_another_plan_when_submitting_then_it_has_separate_coverage(
    settings: BillingSettings, table: TableClient,
) -> None:
    # Arrange
    first = coordinator(settings, table)
    second = coordinator(replace(settings, plan_id="another-plan"), table)
    first.submit(live=True, now=NOW)

    # Act
    result = second.submit(live=True, now=NOW)

    # Assert
    assert result.state == "Accepted"
    assert len(first.store.history("live")) == len(second.store.history("live")) == 1


def test_given_new_dimension_when_coverage_exists_then_it_does_not_bypass_the_gate(
    settings: BillingSettings, table: TableClient,
) -> None:
    # Arrange
    coordinator(settings, table).submit(live=True, now=NOW)
    changed = coordinator(replace(settings, dimension="replacement-annual"), table)

    # Act / Assert
    with pytest.raises(BillingConflict, match="coverage already exists"):
        changed.submit(live=True, now=NOW)
    assert changed.marketplace.calls == []


def test_given_simulated_coverage_when_live_submitted_then_simulation_does_not_count_as_payment(
    settings: BillingSettings, table: TableClient,
) -> None:
    # Arrange
    service = coordinator(settings, table)
    simulated = service.submit(live=False, now=NOW)

    # Act
    live = service.submit(live=True, now=NOW)

    # Assert
    assert simulated.state == "Simulated"
    assert live.state == "Accepted"
    assert len(service.marketplace.calls) == 1


def test_given_live_disabled_when_submitting_then_no_reservation_or_request_is_made(
    settings: BillingSettings, table: TableClient,
) -> None:
    # Arrange
    service = coordinator(replace(settings, live_enabled=False), table)

    # Act / Assert
    with pytest.raises(BillingConflict, match="disabled"):
        service.submit(live=True, now=NOW)
    assert service.store.current("live") is None
    assert service.marketplace.calls == []


def test_given_storage_failure_when_reserving_then_marketplace_is_not_called(
    settings: BillingSettings, table: TableClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange
    service = coordinator(settings, table)

    def unavailable(operations: list[tuple]) -> None:
        raise ServiceRequestError("Storage unavailable.")

    monkeypatch.setattr(table, "submit_transaction", unavailable)

    # Act / Assert
    with pytest.raises(ServiceRequestError):
        service.submit(live=True, now=NOW)
    assert service.marketplace.calls == []


def test_given_accepted_event_when_outcome_write_fails_then_reservation_blocks_new_charges(
    settings: BillingSettings, table: TableClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange
    service = coordinator(settings, table)
    transaction = table.submit_transaction

    def fail_outcome(operations: list[tuple]) -> None:
        if operations[0][0] == "update":
            raise ServiceRequestError("Storage unavailable after Marketplace acceptance.")
        transaction(operations)

    monkeypatch.setattr(table, "submit_transaction", fail_outcome)

    # Act
    with pytest.raises(ServiceRequestError):
        service.submit(live=True, now=NOW)
    monkeypatch.setattr(table, "submit_transaction", transaction)
    reservation = service.store.current("live").charge
    other = coordinator(replace(settings, resource_uri=RESOURCE.replace("/first", "/second")), table)
    with pytest.raises(BillingConflict, match="unresolved"):
        other.submit(live=True, now=NOW + timedelta(minutes=5))
    service.marketplace.status = 409
    recovered = service.retry(reservation.charge_id, now=NOW + timedelta(minutes=5))

    # Assert
    assert reservation.state == "Submitting"
    assert other.marketplace.calls == []
    assert recovered.state == "Accepted"
    assert service.marketplace.calls[0] == service.marketplace.calls[1]
    assert len(service.store.history("live")) == 1


def test_given_timeout_when_retried_then_original_event_is_reused_and_duplicate_is_confirmed(
    settings: BillingSettings, table: TableClient,
) -> None:
    # Arrange
    service = coordinator(settings, table)
    service.marketplace.failure = requests.Timeout("Lost response.")
    original = service.submit(live=True, now=NOW)
    service.marketplace.failure = None
    service.marketplace.status = 409

    # Act
    result = service.retry(original.charge_id, now=NOW + timedelta(minutes=5))

    # Assert
    assert original.state == "Unresolved"
    assert result.state == "Accepted"
    assert service.marketplace.calls[0] == service.marketplace.calls[1]
    assert len(service.store.history("live")) == 1


def test_given_unresolved_event_when_history_is_empty_then_new_charge_remains_blocked(
    settings: BillingSettings, table: TableClient,
) -> None:
    # Arrange
    service = coordinator(settings, table)
    service.marketplace.failure = requests.Timeout()
    service.submit(live=True, now=NOW)

    # Act
    response = service.marketplace_history(now=NOW + timedelta(days=2))

    # Assert
    assert response.json() == []
    with pytest.raises(BillingConflict, match="unresolved"):
        service.submit(live=True, now=NOW + timedelta(days=2))
    assert len(service.marketplace.calls) == 1


@pytest.mark.parametrize("other_deployment", [True, False])
def test_given_unresolved_event_when_retry_is_unsafe_then_no_new_request_is_sent(
    settings: BillingSettings, table: TableClient, other_deployment: bool,
) -> None:
    # Arrange
    first = coordinator(settings, table)
    first.marketplace.failure = requests.Timeout()
    charge = first.submit(live=True, now=NOW)
    target = coordinator(
        replace(settings, resource_uri=RESOURCE.replace("/first", "/second"))
        if other_deployment else settings, table,
    )
    retry_time = NOW + (timedelta(minutes=5) if other_deployment else timedelta(hours=24))

    # Act / Assert
    with pytest.raises(BillingConflict, match="original deployment|24-hour"):
        target.retry(charge.charge_id, now=retry_time)
    assert target.marketplace.calls == []


@pytest.mark.parametrize("status", [200, 409])
def test_given_mismatched_response_when_submitted_then_coverage_is_not_confirmed(
    settings: BillingSettings, table: TableClient, status: int,
) -> None:
    # Arrange
    service = coordinator(settings, table)
    service.marketplace.status = status
    service.marketplace.mismatch = True

    # Act
    result = service.submit(live=True, now=NOW)

    # Assert
    assert result.state == "Unresolved"
    with pytest.raises(BillingConflict):
        service.submit(live=True, now=NOW)


def test_given_expired_leap_year_period_when_manually_renewed_then_history_is_retained(
    settings: BillingSettings, table: TableClient,
) -> None:
    # Arrange
    service = coordinator(settings, table)
    start = datetime(2024, 2, 29, 12, tzinfo=timezone.utc)
    original = service.submit(live=True, now=start)
    end = utc_time(original.coverage_end)

    # Act / Assert
    assert end == datetime(2025, 2, 28, 12, tzinfo=timezone.utc)
    with pytest.raises(BillingConflict):
        service.submit(live=True, now=end - timedelta(seconds=1))
    renewed = service.submit(live=True, now=end)
    assert renewed.charge_id != original.charge_id
    assert len(service.store.history("live")) == 2


def test_given_stale_snapshot_when_saved_then_the_newer_state_is_not_overwritten(
    settings: BillingSettings, table: TableClient,
) -> None:
    # Arrange
    service = coordinator(settings, table)
    service.submit(live=False, now=NOW)
    stale = service.store.current("dry-run")
    updated = replace(stale.charge, response="Newer audit state.")
    service.store.save(updated, stale, new=False)

    # Act / Assert
    with pytest.raises(BillingConflict):
        service.store.save(stale.charge, stale, new=False)
    assert service.store.current("dry-run").charge.response == "Newer audit state."


def test_given_stopped_submitter_when_recovered_then_only_original_event_can_be_retried(
    settings: BillingSettings, table: TableClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange
    service = coordinator(settings, table)

    def stopped(charge: Charge) -> Charge:
        raise RuntimeError("Process stopped after reserving, before submission.")

    with monkeypatch.context() as patch:
        patch.setattr(service, "_send", stopped)
        with pytest.raises(RuntimeError, match="Process stopped"):
            service.submit(live=True, now=NOW)
    original = service.store.current("live").charge

    # Act / Assert
    with pytest.raises(BillingConflict, match="two minutes"):
        service.retry(original.charge_id, now=NOW + timedelta(minutes=1))
    result = service.retry(original.charge_id, now=NOW + timedelta(minutes=3))
    assert result.state == "Accepted"
    assert service.marketplace.calls == [(original.payload, original.request_id)]


def test_given_large_invalid_api_response_when_recorded_then_it_fits_a_table_string_property(
    settings: BillingSettings, table: TableClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange
    service = coordinator(settings, table)

    def invalid(payload: dict[str, object], request_id: str) -> requests.Response:
        response = requests.Response()
        response.status_code = 502
        response._content = ("\x00" * 20000).encode()
        return response

    monkeypatch.setattr(service.marketplace, "submit", invalid)

    # Act
    charge = service.submit(live=True, now=NOW)

    # Assert
    assert charge.state == "Unresolved"
    assert "truncated" in charge.response
    assert len(json.dumps(charge.__dict__).encode("utf-16-le")) < 65536


def test_given_history_lookup_when_selecting_vote_meter_then_scope_and_dimension_are_filtered(
    settings: BillingSettings, table: TableClient,
) -> None:
    # Arrange
    service = coordinator(settings, table)

    # Act
    service.marketplace_history(per_vote=True, now=NOW)

    # Assert
    filters = service.marketplace.history_filters[0]
    assert filters["dimension"] == "pervote"
    assert filters["azureSubscriptionId"] == SUBSCRIPTION
    assert filters["planId"] == settings.plan_id
    assert utc_time(filters["usageStartDate"]) == NOW - timedelta(days=1)


def _form_token(client: FlaskClient) -> str:
    client.get("/")
    with client.session_transaction() as state:
        return state["csrf_token"]


def test_given_admin_panel_when_simulating_then_csrf_and_live_gate_are_enforced(
    settings: BillingSettings, table: TableClient,
) -> None:
    # Arrange
    service = coordinator(replace(settings, live_enabled=False), table)
    client = create_app(service).test_client()

    # Act / Assert
    assert client.post("/submit", data={"mode": "dry-run", "confirmation": "SIMULATE"}).status_code == 400
    token = _form_token(client)
    assert client.post("/submit", data={
        "csrf_token": token, "mode": "live", "confirmation": "SUBMIT ANNUAL FEE",
    }).status_code == 409
    response = client.post("/submit", data={
        "csrf_token": token, "mode": "dry-run", "confirmation": "SIMULATE",
    }, follow_redirects=True)
    assert response.status_code == 200
    assert response.request.args["tab"] == "annual"
    assert b"Simulated" in response.data
    assert response.headers["Cache-Control"] == "no-store"
    assert service.marketplace.calls == []
    assert client.get("/", headers={"Host": "untrusted.example"}).status_code == 400


def test_given_missing_configuration_when_panel_opened_then_explicit_error_replaces_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange
    monkeypatch.delenv("ANNUAL_DIMENSION", raising=False)
    client = create_app().test_client()

    # Act
    response = client.get("/")

    # Assert
    assert response.status_code == 503
    assert b"Configure billing before use" in response.data
    assert b'action="/submit"' not in response.data


def test_given_vote_usage_when_sent_then_existing_dimension_and_quantity_are_preserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange
    client = FakeMarketplace()
    monkeypatch.setattr("marketplace._environment_client", lambda: client)
    monkeypatch.setenv("EXTENSION_RESOURCE_ID", RESOURCE)
    monkeypatch.setenv("PLAN_ID", "plan")

    # Act
    response = sendCustomUsageToMeteringAPI("7")

    # Assert
    assert response.status_code == 200
    payload, _ = client.calls[0]
    assert payload["dimension"] == "pervote"
    assert payload["quantity"] == 7
    assert payload["resourceUri"] == RESOURCE
    assert utc_time(payload["effectiveStartTime"]).tzinfo is not None
