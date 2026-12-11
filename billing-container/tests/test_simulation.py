# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
"""Local HTTP simulator and real Azure Table SDK integration, without Azure access."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import os
import shlex
import shutil
import signal
import socket
import subprocess
from threading import Barrier, Thread
import time
from typing import Iterator
from uuid import uuid4

import pytest
from werkzeug.serving import make_server

from admin import create_app
from annual_billing import AnnualBilling, BillingConflict, BillingSettings
from local_demo import seed_completed_hour
from marketplace import _environment_client
from marketplace_simulator import create_app as simulator_app
from runtime import annual_service
from simulator_client import SimulatorClient
from test_annual_billing import RESOURCE, coordinator, settings, table
from test_vote_billing import closed_hour, redis_server, store
from vote_billing import VoteUsageStore
from worker import VoteBillingWorker


@pytest.fixture
def simulator(store: VoteUsageStore, monkeypatch: pytest.MonkeyPatch) -> Iterator[SimulatorClient]:
    """Expose the real test-double HTTP service only on an ephemeral loopback port."""
    monkeypatch.setenv("BILLING_MODE", "simulation")
    monkeypatch.setenv("SIMULATOR_OFFER_ID", "offer")
    server = make_server("127.0.0.1", 0, simulator_app(store.client, response_delay=0.2), threaded=True)
    thread = Thread(target=server.serve_forever)
    thread.start()
    endpoint = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("BILLING_SIMULATOR_ENDPOINT", endpoint)
    client = SimulatorClient(endpoint)
    try:
        assert client.session.get(f"{endpoint}/health", timeout=2).status_code == 200
        yield client
    finally:
        client.session.close()
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


@pytest.fixture(scope="module")
def azurite(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """Run an optional test-owned Table emulator, never an Azure storage account."""
    command = os.environ.get("AZURITE_TABLE_COMMAND") or shutil.which("azurite-table")
    if not command:
        pytest.skip("Set AZURITE_TABLE_COMMAND or install azurite-table for real Table SDK tests.")
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    directory = tmp_path_factory.mktemp("billing-tables")
    environment = {**os.environ, "AZURITE_ACCOUNTS": "billinglocal:ZGV2ZWxvcG1lbnQtb25seQ=="}
    with subprocess.Popen(
        [*shlex.split(command), "--tableHost", "127.0.0.1", "--tablePort", str(port),
         "--location", str(directory), "--silent"],
        env=environment, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        start_new_session=True,
    ) as process:
        try:
            deadline = time.monotonic() + 30
            while True:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                        break
                except OSError:
                    if process.poll() is not None or time.monotonic() >= deadline:
                        raise RuntimeError("The test Table emulator did not start.")
                    time.sleep(0.05)
            yield f"http://127.0.0.1:{port}/billinglocal"
        finally:
            # npm exec owns a child Node process; terminate this test-owned group.
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=10)


@pytest.fixture
def local_environment(
    simulator: SimulatorClient, azurite: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use non-secret emulator credentials and a distinct table for each scenario."""
    for name, value in {
        "CLIENT_ID": "aaaaaaaa-1111-2222-3333-bbbbbbbbbbbb",
        "EXTENSION_RESOURCE_ID": RESOURCE, "PLAN_ID": "plan",
        "BILLING_PUBLISHER": "publisher", "BILLING_OFFER_ID": "offer",
        "ANNUAL_DIMENSION": "annual", "BILLING_TABLE_ENDPOINT": azurite,
        "BILLING_TABLE_NAME": "Test" + uuid4().hex,
        "AZURITE_ACCOUNT_KEY": "ZGV2ZWxvcG1lbnQtb25seQ==",
        "ANNUAL_BILLING_LIVE_ENABLED": "true",
    }.items():
        monkeypatch.setenv(name, value)


def test_given_duplicate_events_when_simulator_restarts_then_original_acceptance_is_preserved(
    simulator: SimulatorClient, store: VoteUsageStore,
) -> None:
    # Arrange
    payload = {
        "resourceUri": RESOURCE, "planId": "plan", "dimension": "pervote", "quantity": 7,
        "effectiveStartTime": (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat(),
    }

    # Act
    accepted = simulator.submit(payload, "original")
    duplicate = simulator.submit({**payload, "quantity": 99}, "another-request")
    restarted = simulator_app(store.client).test_client()
    history = restarted.get("/api/usageEvents", headers={"X-Billing-Simulation": "true"})

    # Assert
    assert accepted.status_code == 200
    assert duplicate.status_code == 409
    original = duplicate.json()["additionalInfo"]["acceptedMessage"]
    assert original["quantity"] == 7
    assert original["usageEventId"] == accepted.json()["usageEventId"]
    assert len(history.json["usageEvents"]) == 1


@pytest.mark.parametrize("period,next_vote_status", [("60", 200), ("3600", 409)])
def test_given_configured_clock_when_events_share_an_hour_then_only_vote_periods_are_shortened(
    store: VoteUsageStore, monkeypatch: pytest.MonkeyPatch, period: str, next_vote_status: int,
) -> None:
    # Arrange
    store.client.flushdb()
    monkeypatch.setenv("BILLING_MODE", "simulation")
    monkeypatch.setenv("BILLING_SIMULATION_PERIOD_SECONDS", period)
    client = simulator_app(store.client).test_client()
    headers = {"X-Billing-Simulation": "true"}
    hour = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    payload = {
        "resourceUri": RESOURCE, "planId": "plan", "dimension": "pervote", "quantity": 3,
        "effectiveStartTime": (hour + timedelta(minutes=1)).isoformat(),
    }

    # Act / Assert
    assert client.post("/api/usageEvent", json=payload, headers=headers).status_code == 200
    assert client.post("/api/usageEvent", json=payload, headers=headers).status_code == 409
    second = {**payload, "effectiveStartTime": (hour + timedelta(minutes=2)).isoformat()}
    assert client.post("/api/usageEvent", json=second, headers=headers).status_code == next_vote_status
    annual = {**payload, "dimension": "annual-fee", "quantity": 1}
    assert client.post("/api/usageEvent", json=annual, headers=headers).status_code == 200
    annual["effectiveStartTime"] = second["effectiveStartTime"]
    assert client.post("/api/usageEvent", json=annual, headers=headers).status_code == 409


def test_given_lost_http_response_when_worker_retries_then_only_one_event_exists(
    simulator: SimulatorClient, store: VoteUsageStore,
) -> None:
    # Arrange
    closed_hour(store)
    simulator.scenario("accept-then-timeout").raise_for_status()
    simulator.timeout = (1, 0.03)
    first = VoteBillingWorker(store, simulator, RESOURCE, "plan")

    # Act
    first.run_once()
    original = store.history()[0]
    VoteBillingWorker(store, simulator, RESOURCE, "plan").run_once()

    # Assert
    assert original["state"] == "Unresolved"
    assert store.history()[0]["state"] == "Accepted"
    assert store.history()[0]["request_id"] == original["request_id"]
    assert store.history()[0]["payload"] == original["payload"]
    assert len(simulator.history({}).json()["usageEvents"]) == 1


@pytest.mark.parametrize("quantity", [10**400, 0, True])
def test_given_invalid_quantity_when_submitted_then_simulator_rejects_without_recording(
    simulator: SimulatorClient, quantity: int | bool,
) -> None:
    # Arrange
    payload = {
        "resourceUri": RESOURCE, "planId": "plan", "dimension": "pervote", "quantity": quantity,
        "effectiveStartTime": (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat(),
    }

    # Act
    response = simulator.submit(payload, "invalid-quantity")

    # Assert
    assert response.status_code == 400
    assert simulator.history({}).json()["usageEvents"] == []


def test_given_api_activity_when_dashboard_opened_then_attempts_and_accepted_usage_are_distinct(
    store: VoteUsageStore,
) -> None:
    # Arrange
    client = simulator_app(store.client).test_client()
    headers = {"X-Billing-Simulation": "true", "x-ms-requestid": "original-request"}
    payload = {
        "resourceUri": RESOURCE, "planId": "plan", "dimension": "pervote", "quantity": 7,
        "effectiveStartTime": (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat(),
    }

    # Act
    accepted = client.post("/api/usageEvent", json=payload, headers=headers)
    duplicate = client.post("/api/usageEvent", json={**payload, "quantity": 99}, headers={
        **headers, "x-ms-requestid": "duplicate-request",
    })
    rejected = client.post("/api/usageEvent", json={**payload, "quantity": 0}, headers=headers)
    client.get("/api/usageEvents", headers=headers)
    requests_page = client.get("/admin")
    attempts_page = client.get("/admin?view=submissions")
    accepted_page = client.get("/admin?view=accepted")

    # Assert
    assert [accepted.status_code, duplicate.status_code, rejected.status_code] == [200, 409, 400]
    assert requests_page.status_code == attempts_page.status_code == accepted_page.status_code == 200
    assert store.client.zcard("simulator:requests") == 4
    assert store.client.zcard("simulator:submissions") == 3
    assert store.client.zcard("simulator:history") == 1
    assert b"duplicate-request" in attempts_page.data
    assert b"/api/usageEvents" in requests_page.data
    assert b"/api/usageEvents" not in attempts_page.data
    assert accepted.json["usageEventId"].encode() in accepted_page.data


def test_given_refused_request_when_dashboard_restarts_then_request_is_retained_and_viewing_is_read_only(
    store: VoteUsageStore,
) -> None:
    # Arrange
    client = simulator_app(store.client).test_client()
    refused = client.post("/api/usageEvent", json={"quantity": 7})
    restarted = simulator_app(store.client).test_client()

    # Act
    page = restarted.get("/admin")
    stylesheet = restarted.get("/static/admin.css")

    # Assert
    assert refused.status_code == 403
    assert page.status_code == stylesheet.status_code == 200
    assert b"403" in page.data
    assert store.client.zcard("simulator:requests") == 1
    assert store.client.zcard("simulator:history") == 0


def test_given_two_deployments_with_azurite_when_submitting_then_table_transactions_allow_one_fee(
    local_environment: None, simulator: SimulatorClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange
    first = annual_service()
    monkeypatch.setenv("EXTENSION_RESOURCE_ID", RESOURCE.replace("/first", "/second"))
    second = annual_service()
    barrier = Barrier(2)

    def submit(service: AnnualBilling) -> str:
        barrier.wait()
        try:
            return service.submit(live=True).state
        except BillingConflict:
            return "Blocked"

    # Act
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(submit, [first, second]))

    # Assert
    assert sorted(results) == ["Accepted", "Blocked"]
    assert len(first.store.history("live")) == len(second.store.history("live")) == 1
    assert len(simulator.history({"dimension": "annual"}).json()["usageEvents"]) == 1


def test_given_local_admin_with_azurite_when_response_is_lost_then_original_annual_event_recovers(
    local_environment: None, simulator: SimulatorClient, store: VoteUsageStore,
) -> None:
    # Arrange
    billing = annual_service()
    billing.marketplace.timeout = (1, 0.03)
    client = create_app(billing, votes=store).test_client()
    page = client.get("/")
    with client.session_transaction() as state:
        token = state["csrf_token"]
    simulator.scenario("accept-then-timeout").raise_for_status()

    # Act
    submitted = client.post("/submit", data={
        "csrf_token": token, "mode": "live", "confirmation": "SUBMIT ANNUAL FEE",
    }, follow_redirects=True)
    original = billing.store.current("live").charge
    retried = client.post("/retry", data={
        "csrf_token": token, "confirmation": "RETRY ORIGINAL EVENT", "charge_id": original.charge_id,
    }, follow_redirects=True)

    # Assert
    assert page.status_code == submitted.status_code == retried.status_code == 200
    assert b"LOCAL SIMULATION ONLY" in page.data
    assert original.state == "Unresolved"
    assert billing.store.current("live").charge.state == "Accepted"
    assert len(simulator.history({"dimension": "annual"}).json()["usageEvents"]) == 1


@pytest.mark.parametrize("endpoint", [
    "https://marketplaceapi.microsoft.com", "http://example.com:8082",
    "http://user:password@simulator:8082", "http://simulator:8082?redirect=external",
])
def test_given_nonlocal_target_when_simulation_selected_then_no_live_client_is_created(
    endpoint: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange
    monkeypatch.setenv("BILLING_MODE", "simulation")
    monkeypatch.setenv("BILLING_SIMULATOR_ENDPOINT", endpoint)

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("Simulation must never request managed identity.")

    monkeypatch.setattr("marketplace.ManagedIdentityCredential", forbidden)

    # Act / Assert
    with pytest.raises(ValueError, match="local simulator"):
        _environment_client()


def test_given_invalid_mode_when_configured_then_it_never_defaults_to_production(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange
    monkeypatch.setenv("BILLING_MODE", "simulaton")

    # Act / Assert
    with pytest.raises(ValueError, match="BILLING_MODE"):
        _environment_client()


def test_given_local_fixture_controls_when_used_then_existing_hours_are_never_overwritten(
    store: VoteUsageStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange / Act / Assert
    monkeypatch.setenv("BILLING_MODE", "production")
    with pytest.raises(ValueError, match="simulation"):
        seed_completed_hour(store)
    monkeypatch.setenv("BILLING_MODE", "simulation")
    hour = seed_completed_hour(store)
    with pytest.raises(BillingConflict, match="already has"):
        seed_completed_hour(store)
    assert store.client.hget(f"billing:vote:{hour}", "quantity") == "7"


def test_given_production_mode_when_local_controls_are_requested_then_they_are_unavailable(
    store: VoteUsageStore, settings: BillingSettings, table,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange
    monkeypatch.setenv("BILLING_MODE", "production")
    client = create_app(coordinator(settings, table), votes=store).test_client()
    page = client.get("/")
    with client.session_transaction() as state:
        token = state["csrf_token"]

    # Act / Assert
    assert b"LOCAL SIMULATION ONLY" not in page.data
    assert client.post("/simulation/seed", data={"csrf_token": token}).status_code == 404
    assert client.post("/simulation/scenario", data={
        "csrf_token": token, "scenario": "accept-then-timeout",
    }).status_code == 404
    with pytest.raises(ValueError, match="BILLING_MODE"):
        SimulatorClient("http://127.0.0.1:8082")
