# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
"""Exercise vote accounting against a private, persistent Redis subprocess."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
from typing import Iterator

import pytest
from redis import Redis
from redis.exceptions import ConnectionError, ResponseError
import requests

from admin import create_app
from annual_billing import BillingSettings
from azure.data.tables import TableClient
from test_annual_billing import FakeMarketplace, RESOURCE, coordinator, settings, table
from vote_billing import HOURS, VoteUsageStore
from vote_usage import record_vote
from worker import VoteBillingWorker

COMPONENT = Path(__file__).resolve().parents[1]
DEMO = COMPONENT.parent / "samples/k8s-offer-azure-vote-upfront-billing/apps/vote-app"


@contextmanager
def redis_service(directory: Path) -> Iterator[Redis]:
    """Run an isolated Unix-socket server; never connect to a developer's Redis."""
    executable = shutil.which("redis-server")
    if executable is None:
        pytest.skip("Install redis-server to run the real-Redis billing tests.")
    with TemporaryDirectory(prefix="vr-", dir="/tmp") as sockets, subprocess.Popen(
        [executable, "--port", "0", "--unixsocket", f"{sockets}/redis.sock", "--dir", str(directory),
         "--appendonly", "yes", "--appendfsync", "always", "--save", ""],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    ) as process:
        client = Redis(unix_socket_path=f"{sockets}/redis.sock", decode_responses=True, socket_timeout=2)
        try:
            deadline = time.monotonic() + 10
            while True:
                try:
                    client.ping()
                    break
                except ConnectionError:
                    if process.poll() is not None or time.monotonic() >= deadline:
                        raise RuntimeError("The private test Redis did not start.")
                    time.sleep(0.02)
            yield client
        finally:
            client.close()
            process.terminate()
            process.wait(timeout=10)


@pytest.fixture(scope="module")
def redis_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Redis]:
    """Share only this module's test-owned server, not any external service."""
    with redis_service(tmp_path_factory.mktemp("vote-redis")) as client:
        yield client


@pytest.fixture
def store(redis_server: Redis) -> VoteUsageStore:
    """Reset the private test database between scenarios."""
    redis_server.flushdb()
    return VoteUsageStore(redis_server)


def closed_hour(store: VoteUsageStore, *, age: int = 3600, quantity: int = 7) -> int:
    """Seed votes in an already completed UTC bucket."""
    hour = store.now() // 3600 * 3600 - age
    store.client.hset(f"billing:vote:{hour}", mapping={"quantity": str(quantity)})
    store.client.zadd(HOURS, {str(hour): hour})
    return hour


def test_given_concurrent_votes_when_recorded_then_display_and_hourly_usage_match(
    store: VoteUsageStore,
) -> None:
    # Arrange / Act
    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(lambda _: record_vote(store.client, "Cats"), range(100)))
    marketplace = FakeMarketplace()
    VoteBillingWorker(store, marketplace, RESOURCE, "plan").run_once()

    # Assert
    hour = store.now() // 3600 * 3600
    assert store.client.get("Cats") == "100"
    assert store.client.hget(f"billing:vote:{hour}", "quantity") == "100"
    assert marketplace.calls == []


def test_given_shortened_clock_when_period_closes_then_worker_submits_the_complete_vote_total(
    store: VoteUsageStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange
    store.client.flushdb()
    monkeypatch.setenv("BILLING_MODE", "simulation")
    monkeypatch.setenv("BILLING_SIMULATION_PERIOD_SECONDS", "60")
    shortened = VoteUsageStore(store.client)
    for _ in range(3):
        record_vote(store.client, "Cats")
    period = int(store.client.zrange(HOURS, 0, 0)[0])
    marketplace = FakeMarketplace()
    worker = VoteBillingWorker(shortened, marketplace, RESOURCE, "plan")

    # Act / Assert
    monkeypatch.setattr(shortened, "now", lambda: period + 59)
    worker.run_once()
    assert marketplace.calls == []
    monkeypatch.setattr(shortened, "now", lambda: period + 60)
    worker.run_once()
    worker.run_once()
    assert len(marketplace.calls) == 1
    assert marketplace.calls[0][0]["quantity"] == 3
    assert marketplace.calls[0][0]["effectiveStartTime"] == datetime.fromtimestamp(
        period, timezone.utc,
    ).isoformat()
    assert shortened.history()[0]["state"] == "Accepted"
    monkeypatch.setenv("BILLING_SIMULATION_PERIOD_SECONDS", "3600")
    with pytest.raises(ResponseError, match="Billing period mismatch"):
        record_vote(store.client, "Cats")
    assert store.client.get("Cats") == "3"


@pytest.mark.parametrize("mode,period", [("production", "60"), ("simulation", "7")])
def test_given_invalid_billing_clock_when_recording_then_no_vote_is_counted(
    store: VoteUsageStore, monkeypatch: pytest.MonkeyPatch, mode: str, period: str,
) -> None:
    # Arrange
    monkeypatch.setenv("BILLING_MODE", mode)
    monkeypatch.setenv("BILLING_SIMULATION_PERIOD_SECONDS", period)

    # Act / Assert
    with pytest.raises(ValueError, match="BILLING_"):
        record_vote(store.client, "Cats")
    assert store.client.get("Cats") is None


def test_given_closed_hour_when_worker_runs_then_it_flushes_without_votes_and_preserves_new_votes(
    store: VoteUsageStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange
    hour = closed_hour(store)
    marketplace = FakeMarketplace()
    original_submit = marketplace.submit

    def submit(payload: dict[str, object], request_id: str) -> requests.Response:
        record_vote(store.client, "Dogs")
        return original_submit(payload, request_id)

    monkeypatch.setattr(marketplace, "submit", submit)
    worker = VoteBillingWorker(store, marketplace, RESOURCE, "plan")

    # Act
    worker.run_once()
    worker.run_once()

    # Assert
    assert len(marketplace.calls) == 1
    assert marketplace.calls[0][0]["quantity"] == 7
    assert store.client.hget(f"billing:vote:{hour}", "state") == "Accepted"
    assert store.client.hget(f"billing:vote:{hour + 3600}", "quantity") == "1"


def test_given_lost_response_when_redis_and_worker_restart_then_original_event_is_retried(
    tmp_path: Path,
) -> None:
    # Arrange
    first_api = FakeMarketplace()
    first_api.failure = requests.Timeout("Lost acknowledgement.")
    with redis_service(tmp_path) as client:
        first = VoteUsageStore(client)
        closed_hour(first)
        VoteBillingWorker(first, first_api, RESOURCE, "plan").run_once()
        assert first.history()[0]["state"] == "Unresolved"

    # Act
    second_api = FakeMarketplace()
    second_api.status = 409
    with redis_service(tmp_path) as client:
        restored = VoteUsageStore(client)
        VoteBillingWorker(restored, second_api, RESOURCE, "plan").run_once()

        # Assert
        assert first_api.calls == second_api.calls
        assert restored.history()[0]["state"] == "Accepted"
        assert restored.pending(restored.now()) == []


def test_given_overlapping_workers_when_one_holds_the_lease_then_only_one_sends(
    store: VoteUsageStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange
    closed_hour(store)
    first_api, second_api = FakeMarketplace(), FakeMarketplace()
    entered, finish = Event(), Event()
    original_submit = first_api.submit

    def submit(payload: dict[str, object], request_id: str) -> requests.Response:
        entered.set()
        assert finish.wait(5)
        return original_submit(payload, request_id)

    monkeypatch.setattr(first_api, "submit", submit)

    # Act
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(VoteBillingWorker(store, first_api, RESOURCE, "plan").run_once)
        try:
            assert entered.wait(5)
            VoteBillingWorker(store, second_api, RESOURCE, "plan").run_once()
        finally:
            finish.set()
        pending.result(timeout=5)

    # Assert
    assert len(first_api.calls) == 1
    assert second_api.calls == []


def test_given_expired_lease_when_a_stale_response_returns_then_it_cannot_overwrite_acceptance(
    store: VoteUsageStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange
    hour = closed_hour(store)
    first_api, second_api = FakeMarketplace(), FakeMarketplace()
    first_api.status = 502
    second_api.status = 409
    original_submit = first_api.submit

    def delayed(payload: dict[str, object], request_id: str) -> requests.Response:
        store.client.pexpire(f"billing:lock:{hour}", 1)
        time.sleep(0.02)
        VoteBillingWorker(store, second_api, RESOURCE, "plan").run_once()
        return original_submit(payload, request_id)

    monkeypatch.setattr(first_api, "submit", delayed)

    # Act
    VoteBillingWorker(store, first_api, RESOURCE, "plan").run_once()

    # Assert
    assert first_api.calls == second_api.calls
    assert store.history()[0]["state"] == "Accepted"
    assert store.pending(store.now()) == []


@pytest.mark.parametrize(
    "status,mismatch,state,pending",
    [(400, False, "Rejected", False), (502, False, "Unresolved", True),
     (409, True, "Unresolved", True)],
)
def test_given_unconfirmed_response_when_processed_then_usage_is_not_marked_accepted(
    store: VoteUsageStore, status: int, mismatch: bool, state: str, pending: bool,
) -> None:
    # Arrange
    hour = closed_hour(store)
    marketplace = FakeMarketplace()
    marketplace.status, marketplace.mismatch = status, mismatch

    # Act
    VoteBillingWorker(store, marketplace, RESOURCE, "plan").run_once()

    # Assert
    assert store.history()[0]["state"] == state
    assert store.history()[0]["quantity"] == "7"
    assert (hour in store.pending(store.now())) is pending


def test_given_outcome_storage_failure_when_recovered_then_retry_keeps_original_quantity(
    store: VoteUsageStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange
    closed_hour(store)
    marketplace = FakeMarketplace()
    worker = VoteBillingWorker(store, marketplace, RESOURCE, "plan")
    finish = store.finish

    def unavailable(*args: object, **kwargs: object) -> None:
        raise ConnectionError("Redis unavailable after acceptance.")

    monkeypatch.setattr(store, "finish", unavailable)

    # Act
    with pytest.raises(ConnectionError):
        worker.run_once()
    monkeypatch.setattr(store, "finish", finish)
    marketplace.status = 409
    worker.run_once()

    # Assert
    assert marketplace.calls[0] == marketplace.calls[1]
    assert store.history()[0]["state"] == "Accepted"


@pytest.mark.parametrize("age,expected", [(24 * 3600 - 1, "Accepted"), (24 * 3600, "Expired")])
def test_given_submission_window_boundary_when_processed_then_original_timestamp_is_preserved(
    store: VoteUsageStore, monkeypatch: pytest.MonkeyPatch, age: int, expected: str,
) -> None:
    # Arrange
    hour = closed_hour(store, age=24 * 3600)
    monkeypatch.setattr(store, "now", lambda: hour + age)
    marketplace = FakeMarketplace()

    # Act
    VoteBillingWorker(store, marketplace, RESOURCE, "plan").run_once()

    # Assert
    event = store.history()[0]
    assert event["state"] == expected
    assert datetime.fromisoformat(json.loads(event["payload"])["effectiveStartTime"]).timestamp() == hour
    assert store.client.hget(f"billing:vote:{hour}", "quantity") == "7"
    assert len(marketplace.calls) == (1 if expected == "Accepted" else 0)


def test_given_legacy_unbilled_votes_when_worker_starts_then_it_requires_reconciliation(
    store: VoteUsageStore,
) -> None:
    # Arrange
    closed_hour(store)
    store.client.set("VOTES", "3")
    marketplace = FakeMarketplace()

    # Act / Assert
    with pytest.raises(ValueError, match="Legacy VOTES"):
        VoteBillingWorker(store, marketplace, RESOURCE, "plan").run_once()
    assert marketplace.calls == []
    assert store.client.get("VOTES") == "3"


def test_given_pending_event_when_identity_changes_then_it_is_not_submitted_from_another_resource(
    store: VoteUsageStore,
) -> None:
    # Arrange
    closed_hour(store)
    first_api = FakeMarketplace()
    first_api.failure = requests.Timeout()
    VoteBillingWorker(store, first_api, RESOURCE, "plan").run_once()
    other_api = FakeMarketplace()

    # Act / Assert
    with pytest.raises(ValueError, match="another deployment or plan"):
        VoteBillingWorker(store, other_api, RESOURCE.replace("/first", "/second"), "plan").run_once()
    assert other_api.calls == []


def test_given_open_and_closed_usage_when_queue_is_read_then_quantities_are_visible_without_reserving(
    store: VoteUsageStore,
) -> None:
    # Arrange
    hour = closed_hour(store)
    for _ in range(3):
        record_vote(store.client, "Cats")

    # Act
    queue = store.queued_hours()

    # Assert
    assert [(event["state"], event["quantity"]) for event in queue] == [
        ("Queued", "7"), ("Collecting", "3"),
    ]
    assert queue[0]["hour_start"] == datetime.fromtimestamp(hour, timezone.utc).isoformat()
    assert store.history() == []
    assert store.client.hgetall(f"billing:vote:{hour}") == {"quantity": "7"}


def test_given_uncertain_event_when_accepted_on_retry_then_it_moves_from_queue_to_log(
    store: VoteUsageStore, settings: BillingSettings, table: TableClient,
) -> None:
    # Arrange
    closed_hour(store)
    api = FakeMarketplace()
    api.failure = requests.Timeout()
    worker = VoteBillingWorker(store, api, RESOURCE, "plan")
    worker.run_once()
    original = store.history()[0]
    client = create_app(coordinator(settings, table), votes=store).test_client()

    # Act
    waiting = client.get("/")
    api.failure = None
    worker.run_once()
    completed = client.get("/")
    history = client.get("/?tab=submissions")

    # Assert
    assert waiting.status_code == completed.status_code == history.status_code == 200
    assert b"Unresolved" in waiting.data
    assert original["request_id"].encode() in waiting.data
    assert store.queued_hours() == []
    assert b"No usage waiting" in completed.data
    assert original["request_id"].encode() not in completed.data
    assert b"Accepted" in history.data
    assert original["request_id"].encode() in history.data


def test_given_unprocessed_expired_hour_when_queue_is_read_then_it_is_not_marked_ready(
    store: VoteUsageStore,
) -> None:
    # Arrange
    hour = closed_hour(store, age=25 * 3600)

    # Act
    queue = store.queued_hours()

    # Assert
    assert len(queue) == 1 and queue[0]["state"] == "Expired"
    assert store.client.hgetall(f"billing:vote:{hour}") == {"quantity": "7"}


def test_given_unreserved_votes_when_admin_opened_then_current_and_ready_quantities_are_shown(
    store: VoteUsageStore, settings: BillingSettings, table: TableClient,
) -> None:
    # Arrange
    closed_hour(store, quantity=23)
    record_vote(store.client, "Cats")
    client = create_app(coordinator(settings, table), votes=store).test_client()

    # Act
    queue = client.get("/")
    annual = client.get("/?tab=annual")

    # Assert
    assert queue.status_code == annual.status_code == 200
    assert b'<strong>23</strong>' in queue.data
    assert b'<strong>1</strong>' in queue.data
    assert b"Collecting" in queue.data and b"Queued" in queue.data
    assert b'action="/submit"' not in queue.data
    assert b'action="/submit"' in annual.data
    assert b"Usage waiting for submission" not in annual.data
    assert store.history() == []


@pytest.mark.parametrize("tab", ["unknown", "testing"])
def test_given_invalid_or_local_only_tab_when_production_panel_opened_then_request_is_rejected(
    settings: BillingSettings, table: TableClient, tab: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange
    monkeypatch.setenv("BILLING_MODE", "production")
    client = create_app(coordinator(settings, table)).test_client()

    # Act / Assert
    assert client.get("/", query_string={"tab": tab}).status_code == 400


def test_given_vote_and_annual_submissions_when_log_opened_then_outcomes_and_requests_are_visible(
    store: VoteUsageStore, settings: BillingSettings, table: TableClient,
) -> None:
    # Arrange
    closed_hour(store)
    VoteBillingWorker(store, FakeMarketplace(), RESOURCE, "plan").run_once()
    service = coordinator(settings, table)
    annual = service.submit(live=True)
    client = create_app(service, votes=store).test_client()

    # Act
    response = client.get("/?tab=submissions")
    queue = client.get("/")

    # Assert
    assert response.status_code == 200
    assert b"Automatic per-vote billing" in response.data
    assert b"Quantity: 7" in response.data
    assert b"Accepted" in response.data
    assert store.history()[0]["request_id"].encode() in response.data
    assert annual.request_id.encode() in response.data
    assert b"Covered until" in queue.data
    assert annual.request_id.encode() not in queue.data


def test_given_public_app_when_voting_resetting_or_reading_status_then_no_marketplace_call_occurs(
    store: VoteUsageStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange
    if not DEMO.exists():
        pytest.skip("Optional voting demo is not present beside this standalone component.")
    monkeypatch.setattr("vote_usage.redis_connection", lambda: store.client)
    for name, value in (("VOTE1VALUE", "Cats"), ("VOTE2VALUE", "Dogs"), ("GETVALUE", "Status")):
        monkeypatch.setenv(name, value)

    def forbidden() -> None:
        pytest.fail("The public voting process must not create a Marketplace client.")

    monkeypatch.setattr("marketplace._environment_client", forbidden)
    spec = importlib.util.spec_from_file_location(
        "vote_web_under_test", DEMO / "main.py",
    )
    assert spec is not None and spec.loader is not None
    web = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, web)
    spec.loader.exec_module(web)
    client = web.app.test_client()

    # Act / Assert
    assert client.get("/").status_code == 200
    assert client.post("/", data={"vote": "Cats"}).status_code == 200
    assert client.post("/", data={"vote": "reset"}).status_code == 200
    assert client.post("/", data={"vote": "Status"}).status_code == 200
    assert client.post("/", data={"vote": "billing:pending-hours"}).status_code == 400
    assert client.get("/admin").status_code == 404
    hour = store.now() // 3600 * 3600
    assert store.client.get("Cats") == "0"
    assert store.client.hget(f"billing:vote:{hour}", "quantity") == "1"

    def unavailable(client: Redis, choice: str) -> None:
        raise ConnectionError("Redis unavailable.")

    monkeypatch.setattr(web, "record_vote", unavailable)
    assert client.post("/", data={"vote": "Cats"}).status_code == 503
    assert store.client.hget(f"billing:vote:{hour}", "quantity") == "1"


@pytest.mark.parametrize("application", ["vote-app", "billing"])
def test_given_separate_docker_sources_when_imported_in_isolation_then_no_other_app_is_required(
    tmp_path: Path, application: str,
) -> None:
    # Arrange
    context = DEMO if application == "vote-app" else COMPONENT
    if not context.exists():
        pytest.skip("Optional voting demo is not present beside this standalone component.")
    for line in (context / "Dockerfile").read_text().splitlines():
        if not line.startswith("COPY "):
            continue
        parts = shlex.split(line)
        source, target = parts[-2:]
        origin = COMPONENT / "contract" / source if "--from=billing-contract" in parts else context / source
        destination = tmp_path / Path(target).relative_to("/app")
        if origin.is_dir():
            shutil.copytree(
                origin, destination, dirs_exist_ok=True,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
        else:
            shutil.copy2(origin, destination)
    environment = {
        key: value for key, value in os.environ.items()
        if key not in ("PYTHONPATH", "PYTHONHOME")
    }
    script = """
import importlib.abc
from pathlib import Path
import sys

root, application, *dependencies = sys.argv[1:]
sys.path = [root, *dependencies]

class Boundary(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        forbidden = (
            {"azure", "requests", "admin", "annual_billing", "marketplace", "worker", "vote_billing"}
            if application == "vote-app" else {"main"}
        )
        if fullname.split(".")[0] in forbidden:
            raise ModuleNotFoundError("Cross-image dependency: " + fullname)

sys.meta_path.insert(0, Boundary())
if application == "vote-app":
    import vote_usage
    class LocalRedis:
        def ping(self): return True
        def setnx(self, key, value): return True
        def get(self, key): return "0"
    vote_usage.redis_connection = LocalRedis
    import main
    assert main.app.test_client().get("/").status_code == 200
    assert not (Path(root) / "worker.py").exists()
    assert not (Path(root) / "templates/admin.html").exists()
else:
    import worker
    import admin
    assert "/submit" in {rule.rule for rule in admin.create_app().url_map.iter_rules()}
    assert not (Path(root) / "main.py").exists()
    assert not (Path(root) / "templates/index.html").exists()
"""
    dependencies = [
        path for path in sys.path
        if path and (
            ".local/python-packages" in path
            or not Path(path).resolve().is_relative_to(COMPONENT.parent)
        )
    ]

    # Act
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path), application, *dependencies],
        cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=30,
    )

    # Assert
    assert result.returncode == 0, result.stdout + result.stderr
