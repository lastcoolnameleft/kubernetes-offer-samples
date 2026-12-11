# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
"""Marketplace metering transport shared by automatic and annual billing."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from uuid import UUID, uuid4

from azure.core.credentials import TokenCredential
from azure.identity import ManagedIdentityCredential
import requests

from local_mode import simulation_enabled
METERING_SCOPE = "20e940b3-4c77-4b0b-9a53-9e16a1b010a7/.default"
METERING_URL = "https://marketplaceapi.microsoft.com/api"


class MarketplaceClient:
    """Call Marketplace with the application's managed identity and timeouts."""

    def __init__(self, credential: TokenCredential) -> None:
        self.credential = credential

    def _request(
        self, method: str, path: str, *, request_id: str,
        params: dict[str, str], payload: dict[str, object] | None = None,
    ) -> requests.Response:
        token = self.credential.get_token(METERING_SCOPE)
        return requests.request(
            method, f"{METERING_URL}/{path}",
            params={"api-version": "2018-08-31", **params},
            json=payload,
            headers={
                "Authorization": f"Bearer {token.token}",
                "x-ms-requestid": request_id,
                "x-ms-correlationid": request_id,
            },
            timeout=(5, 25),
        )

    def submit(self, payload: dict[str, object], request_id: str) -> requests.Response:
        """Submit one persisted usage event without transport-level retries."""
        return self._request(
            "POST", "usageEvent", request_id=request_id, params={}, payload=payload,
        )

    def history(self, filters: dict[str, str]) -> requests.Response:
        """Retrieve reconciliation data without treating it as a charge lock."""
        return self._request(
            "GET", "usageEvents", request_id=str(uuid4()), params=filters,
        )


def _environment_client() -> MarketplaceClient:
    if simulation_enabled():
        from simulator_client import environment_simulator

        return environment_simulator()
    return MarketplaceClient(ManagedIdentityCredential(client_id=os.environ["CLIENT_ID"]))


def confirmed_usage_event(
    response: requests.Response, payload: dict[str, object],
) -> str | None:
    """Confirm acceptance only when the response identifies the exact original event."""
    try:
        if response.status_code not in (200, 409):
            return None
        body = response.json()
        event = body if response.status_code == 200 else body["additionalInfo"]["acceptedMessage"]
        actual_time = datetime.fromisoformat(event["effectiveStartTime"].replace("Z", "+00:00"))
        expected_time = datetime.fromisoformat(str(payload["effectiveStartTime"]).replace("Z", "+00:00"))
        if (
            event["status"] in ("Accepted", "Duplicate")
            and event["resourceUri"].lower() == str(payload["resourceUri"]).lower()
            and all(event[key] == payload[key] for key in ("planId", "dimension", "quantity"))
            and actual_time.tzinfo is not None and expected_time.tzinfo is not None
            and actual_time == expected_time
            and UUID(event["usageEventId"])
        ):
            return event["usageEventId"]
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    return None


def sendCustomUsageToMeteringAPI(quantity: str) -> requests.Response:
    """Preserve the voting application's per-vote meter integration."""
    return _environment_client().submit({
        "resourceUri": os.environ["EXTENSION_RESOURCE_ID"],
        "planId": os.environ["PLAN_ID"],
        "dimension": "pervote",
        "quantity": int(quantity),
        "effectiveStartTime": datetime.now(timezone.utc).isoformat(),
    }, str(uuid4()))


def getCustomUsageFromMeteringAPI() -> requests.Response:
    """Preserve the voting application's last-day usage lookup."""
    return _environment_client().history({
        "usageStartDate": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
        "planId": os.environ["PLAN_ID"],
    })
