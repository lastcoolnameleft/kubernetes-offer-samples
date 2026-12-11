# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
"""Loopback-only administrative app, separate from the public voting process."""

from __future__ import annotations

from datetime import datetime, timezone
import os
import secrets

from azure.core.exceptions import AzureError
from flask import Flask, Response, abort, flash, redirect, render_template, request, session, url_for
import requests
from redis.exceptions import RedisError

from annual_billing import (
    AnnualBilling, BillingConflict, CONFIRMED_STATES, utc_time,
)
from local_demo import seed_completed_hour
from local_mode import simulation_enabled
from runtime import annual_service
from simulator_client import environment_simulator
from vote_billing import VoteUsageStore
from vote_usage import billing_period_seconds, billing_poll_seconds, redis_connection


def create_app(
    billing: AnnualBilling | None = None, votes: VoteUsageStore | None = None,
) -> Flask:
    """Create the private panel; tests can inject a non-network billing service."""
    app = Flask(__name__)
    simulation = simulation_enabled()
    period_seconds = billing_period_seconds()
    app.config.update(
        SECRET_KEY=secrets.token_hex(32),
        SESSION_COOKIE_NAME="annual_billing_admin",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        TRUSTED_HOSTS=["localhost", "127.0.0.1"],
        MAX_CONTENT_LENGTH=4096,
    )
    if billing is not None:
        app.extensions["annual_billing"] = billing

    tabs = {
        "queue": "Queue",
        "submissions": "Submission log",
        "annual": "Annual fee",
        "marketplace": "Marketplace history",
        "configuration": "Configuration",
    }
    if simulation:
        tabs["testing"] = "Local testing"

    @app.template_filter("utc")
    def display_utc(value: str) -> str:
        """Display stored UTC timestamps without hiding their timezone."""
        return utc_time(value).strftime(
            "%d %b %Y, %H:%M:%S UTC" if period_seconds < 3600 else "%d %b %Y, %H:%M UTC",
        )

    def service() -> AnnualBilling:
        if "annual_billing" not in app.extensions:
            app.extensions["annual_billing"] = annual_service()
        return app.extensions["annual_billing"]

    def page(
        *, error: str = "", status: int = 200, history: str = "", tab: str | None = None,
    ) -> tuple[str, int]:
        active_tab = tab or {
            "submit": "annual", "retry": "annual", "history": "marketplace",
            "scenario": "testing", "seed": "testing",
        }.get(request.endpoint, "queue")
        settings = None
        records = {"dry-run": [], "live": []}
        eligible = {"dry-run": False, "live": False}
        vote_records = []
        vote_queue = []
        vote_available = False
        if not error:
            try:
                coordinator = service()
                settings = coordinator.settings
                for mode in records:
                    records[mode] = coordinator.store.history(mode)
                    current = coordinator.store.current(mode)
                    eligible[mode] = current is None or (
                        current.charge.state in CONFIRMED_STATES
                        and datetime.now(timezone.utc) >= utc_time(current.charge.coverage_end)
                    )
                vote_store = votes
                if vote_store is None and os.environ.get("REDIS"):
                    if "vote_store" not in app.extensions:
                        app.extensions["vote_store"] = VoteUsageStore(redis_connection())
                    vote_store = app.extensions["vote_store"]
                if vote_store is not None:
                    vote_queue = vote_store.queued_hours()
                    vote_records = vote_store.history()
                    vote_available = True
            except (ValueError, TypeError, AzureError, RedisError, requests.RequestException) as failure:
                app.logger.error("Could not load billing state: %s", failure)
                error, status = str(failure), 503
        if "csrf_token" not in session:
            session["csrf_token"] = secrets.token_hex(32)
        return render_template(
            "admin.html", settings=settings, records=records,
            eligible=eligible, error=error, history=history,
            csrf_token=session["csrf_token"],
            vote_records=vote_records,
            vote_queue=vote_queue, vote_available=vote_available,
            queue_totals={
                state: sum(int(record["quantity"]) for record in vote_queue if record["state"] in states)
                for state, states in {
                    "collecting": ("Collecting",), "ready": ("Queued",),
                    "confirming": ("Pending", "Unresolved"), "expired": ("Expired",),
                }.items()
            },
            tabs=tabs, active_tab=active_tab,
            refreshed_at=datetime.now(timezone.utc).isoformat(),
            simulation=simulation,
            vote_period_seconds=period_seconds,
            vote_poll_seconds=billing_poll_seconds(period_seconds),
        ), status

    @app.before_request
    def protect_forms() -> None:
        if request.method == "POST":
            expected = session.get("csrf_token", "")
            supplied = request.form.get("csrf_token", "")
            if not expected or not secrets.compare_digest(expected, supplied):
                abort(400, description="Invalid form token. Reload the admin panel.")

    @app.after_request
    def protect_responses(response: Response) -> Response:
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
        )
        return response

    @app.get("/")
    def index() -> tuple[str, int]:
        tab = request.args.get("tab", "queue")
        if tab not in tabs:
            abort(400, description="Select a valid billing admin tab.")
        return page(tab=tab)

    @app.post("/simulation/seed")
    def seed() -> Response:
        if not simulation:
            abort(404)
        hour = seed_completed_hour(votes or VoteUsageStore(redis_connection()))
        flash(f"Seeded seven local votes for completed period {hour}; the worker will process them.")
        return redirect(url_for("index", tab="queue"), code=303)

    @app.post("/simulation/scenario")
    def scenario() -> Response:
        if not simulation:
            abort(404)
        mode = request.form.get("scenario")
        if mode not in ("accepted", "accept-then-timeout"):
            abort(400, description="Select a supported local scenario.")
        response = environment_simulator().scenario(mode)
        response.raise_for_status()
        flash(f"Simulator scenario for the next new event: {mode}.")
        return redirect(url_for("index", tab="testing"), code=303)

    @app.post("/submit")
    def submit() -> Response:
        mode = request.form.get("mode")
        if mode not in ("live", "dry-run"):
            abort(400, description="Select live or dry-run mode.")
        expected = "SUBMIT ANNUAL FEE" if mode == "live" else "SIMULATE"
        if request.form.get("confirmation") != expected:
            abort(400, description=f"Type {expected} to confirm this operation.")
        charge = service().submit(live=mode == "live")
        flash(f"{charge.mode} annual event: {charge.state}. Request ID: {charge.request_id}")
        return redirect(url_for("index", tab="annual"), code=303)

    @app.post("/retry")
    def retry() -> Response:
        if request.form.get("confirmation") != "RETRY ORIGINAL EVENT":
            abort(400, description="Type RETRY ORIGINAL EVENT to confirm.")
        charge = service().retry(request.form.get("charge_id", ""))
        flash(f"Original live event: {charge.state}. Request ID: {charge.request_id}")
        return redirect(url_for("index", tab="annual"), code=303)

    @app.post("/history")
    def history() -> tuple[str, int]:
        meter = request.form.get("meter", "annual")
        if meter not in ("annual", "pervote"):
            abort(400, description="Select the annual or pervote meter.")
        response = service().marketplace_history(per_vote=meter == "pervote")
        details = f"HTTP {response.status_code}\n{response.text[:24000]}"
        if response.status_code != 200:
            app.logger.error("Marketplace history failed: HTTP %s", response.status_code)
            return page(error="Marketplace history lookup failed; the ledger was not changed.",
                        status=502, history=details)
        return page(history=details)

    @app.errorhandler(BillingConflict)
    def conflict(error: BillingConflict) -> tuple[str, int]:
        app.logger.warning("Billing action blocked: %s", error)
        return page(error=str(error), status=409)

    @app.errorhandler(ValueError)
    @app.errorhandler(AzureError)
    @app.errorhandler(requests.RequestException)
    def unavailable(error: Exception) -> tuple[str, int]:
        app.logger.error("Billing action failed: %s", error)
        return page(error=str(error), status=503)

    return app
