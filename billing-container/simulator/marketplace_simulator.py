# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
"""A deliberately incomplete, local-only Marketplace usage-event test double."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import math
import os
import time
from uuid import UUID, uuid4

from flask import Flask, Response, abort, g, jsonify, render_template, request
from redis import Redis
from redis.exceptions import RedisError

from vote_usage import billing_period_seconds, configure_billing_period

_ACCEPT = """
local previous = redis.call('GET', KEYS[1])
if previous then return {0, previous, 'accepted'} end
redis.call('SET', KEYS[1], ARGV[1])
redis.call('ZADD', KEYS[2], ARGV[2], KEYS[1])
local scenario = redis.call('GET', KEYS[3]) or 'accepted'
redis.call('DEL', KEYS[3])
return {1, ARGV[1], scenario}
"""


def _utc(value: str) -> datetime:
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("A UTC offset is required.")
    return result.astimezone(timezone.utc)


def create_app(store: Redis | None = None, *, response_delay: float = 30) -> Flask:
    """Create the simulator with durable Redis state and a one-shot lost-response scenario."""
    app = Flask(__name__)
    app.config.update(MAX_CONTENT_LENGTH=4096, TRUSTED_HOSTS=["simulator", "localhost", "127.0.0.1"])
    database = store if store is not None else Redis(
        host=os.environ["REDIS"], db=1, decode_responses=True,
        socket_connect_timeout=5, socket_timeout=5,
    )
    period_seconds = billing_period_seconds()
    configure_billing_period(database, period_seconds)

    @app.before_request
    def require_simulation() -> None:
        if request.path.startswith("/api/"):
            received = datetime.now(timezone.utc)
            g.audit_key = "simulator:request:" + str(uuid4())
            if request.content_length is None:
                body = "[Body length unavailable; not captured.]" if request.method == "POST" else ""
            elif request.content_length > app.config["MAX_CONTENT_LENGTH"]:
                body = "[Body exceeds the request size limit; not captured.]"
            else:
                body = request.get_data(cache=True, as_text=True)
            with database.pipeline() as transaction:
                transaction.hset(g.audit_key, mapping={
                    "received_at": received.isoformat(),
                    "method": request.method, "path": request.path,
                    "query": request.query_string.decode(errors="replace")[:4096],
                    "request_id": request.headers.get("x-ms-requestid", "")[:200],
                    "body": body, "status": "In progress", "response": "",
                })
                transaction.zadd("simulator:requests", {g.audit_key: received.timestamp()})
                if request.method == "POST" and request.path == "/api/usageEvent":
                    transaction.zadd("simulator:submissions", {g.audit_key: received.timestamp()})
                transaction.execute()
        if (
            request.endpoint not in ("health", "admin", "static")
            and request.headers.get("X-Billing-Simulation") != "true"
        ):
            abort(403, description="This is a local simulator; use an explicit simulation client.")

    @app.after_request
    def identify(response: Response) -> Response:
        if getattr(g, "audit_key", None):
            try:
                text = response.get_data(as_text=True)
                database.hset(g.audit_key, mapping={
                    "status": str(response.status_code),
                    "response": text[:4096] + ("\n[Response preview truncated.]" if len(text) > 4096 else ""),
                })
            except RedisError as error:
                app.logger.error("Could not save simulator request outcome: %s", error)
                response = app.make_response((jsonify(
                    error="Simulator request logging failed; the usage outcome may be unknown.",
                ), 503))
        response.headers["X-Billing-Simulator"] = "true"
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
        )
        return response

    @app.template_filter("utc")
    def display_utc(value: str) -> str:
        """Display request and usage timestamps consistently in UTC."""
        return _utc(value).strftime("%d %b %Y, %H:%M:%S UTC")

    @app.get("/admin")
    def admin() -> str:
        """Read simulator requests and accepted events without creating billing activity."""
        views = {
            "requests": ("API requests", "simulator:requests"),
            "submissions": ("Billing attempts", "simulator:submissions"),
            "accepted": ("Accepted events", "simulator:history"),
        }
        view = request.args.get("view", "requests")
        if view not in views:
            abort(400, description="Select a valid simulator view.")
        try:
            page = int(request.args.get("page", "1"))
        except ValueError:
            abort(400, description="Page must be a positive integer.")
        if page < 1:
            abort(400, description="Page must be a positive integer.")
        index = views[view][1]
        keys = database.zrevrange(index, (page - 1) * 50, page * 50 - 1)
        if view == "accepted":
            records = [json.loads(database.get(key)) for key in keys]
        else:
            records = [database.hgetall(key) for key in keys]
        counts = {name: database.zcard(value[1]) for name, value in views.items()}
        return render_template(
            "admin.html", views=views, view=view, records=records,
            counts=counts, page=page, has_more=page * 50 < counts[view],
            vote_period_seconds=period_seconds,
        )

    @app.get("/health")
    def health() -> Response:
        database.ping()
        return jsonify(simulation=True)

    @app.post("/api/scenario")
    def scenario() -> Response:
        body = request.get_json()
        if not isinstance(body, dict) or body.get("mode") not in ("accepted", "accept-then-timeout"):
            abort(400, description="Choose accepted or accept-then-timeout.")
        database.set("simulator:scenario", body["mode"])
        return jsonify(next_event=body["mode"])

    @app.post("/api/usageEvent")
    def submit() -> tuple[Response, int] | Response:
        body = request.get_json()
        try:
            if not isinstance(body, dict):
                raise ValueError("A usage-event object is required.")
            resource, dimension, plan = (body[name] for name in ("resourceUri", "dimension", "planId"))
            if not all(isinstance(value, str) and value for value in (resource, dimension, plan)):
                raise ValueError("Resource, plan, and dimension are required.")
            if not resource.lower().startswith("/subscriptions/"):
                raise ValueError("A subscription resource URI is required.")
            UUID(resource.split("/")[2])
            quantity = body["quantity"]
            if isinstance(quantity, bool) or not isinstance(quantity, (int, float)):
                raise ValueError("Quantity must be numeric.")
            if not math.isfinite(quantity) or quantity <= 0:
                raise ValueError("Quantity must be positive and finite.")
            effective = _utc(body["effectiveStartTime"])
            now = datetime.now(timezone.utc)
            if not now - timedelta(hours=24) < effective <= now:
                raise ValueError("Usage must be within the preceding 24 hours.")
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as error:
            abort(400, description=str(error))
        seconds = period_seconds if dimension == "pervote" else 3600
        hour = datetime.fromtimestamp(
            int(effective.timestamp()) // seconds * seconds, timezone.utc,
        ).isoformat()
        identity = json.dumps([resource.lower(), dimension, hour])
        key = "simulator:event:" + sha256(identity.encode()).hexdigest()
        event = {
            "resourceUri": resource, "dimension": dimension, "planId": plan,
            "quantity": quantity, "effectiveStartTime": body["effectiveStartTime"],
            "status": "Accepted", "usageEventId": str(uuid4()),
            "requestId": request.headers.get("x-ms-requestid", ""),
            "offerId": os.environ.get("SIMULATOR_OFFER_ID", "demo-offer"),
        }
        accepted, stored, selected = database.eval(
            _ACCEPT, 3, key, "simulator:history", "simulator:scenario",
            json.dumps(event), effective.timestamp(),
        )
        event = json.loads(stored)
        if not accepted:
            event["status"] = "Duplicate"
            return jsonify(additionalInfo={"acceptedMessage": event}, code="Conflict"), 409
        if selected == "accept-then-timeout":
            app.logger.warning("Simulator persisted %s; delaying its acknowledgement.", event["usageEventId"])
            time.sleep(response_delay)
        return jsonify(event)

    @app.get("/api/usageEvents")
    def history() -> Response:
        filters = {name.lower(): value for name, value in request.args.items()}
        try:
            now = datetime.now(timezone.utc)
            start = _utc(filters.get("usagestartdate", (now - timedelta(days=1)).isoformat()))
            end = _utc(filters.get("usageenddate", now.isoformat()))
            if start > end:
                raise ValueError("The history start must precede its end.")
        except (ValueError, TypeError) as error:
            abort(400, description=str(error))
        events = []
        for key in database.zrangebyscore("simulator:history", start.timestamp(), end.timestamp()):
            event = json.loads(database.get(key))
            if any(
                name in filters and event[field] != filters[name]
                for name, field in (("planid", "planId"), ("dimension", "dimension"), ("offerid", "offerId"))
            ):
                continue
            if (
                "azuresubscriptionid" in filters
                and event["resourceUri"].split("/")[2].lower() != filters["azuresubscriptionid"].lower()
            ):
                continue
            events.append(event)
        return jsonify(usageEvents=events)

    @app.errorhandler(RedisError)
    def unavailable(error: RedisError) -> tuple[Response, int]:
        app.logger.error("Simulator storage unavailable: %s", error)
        return jsonify(error="Simulator storage unavailable; no acceptance was confirmed."), 503

    return app
