# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
"""Credential-free transport for the isolated development simulator only."""

import os

import requests

from local_mode import local_endpoint, simulation_enabled
from marketplace import MarketplaceClient


class SimulatorClient(MarketplaceClient):
    """Use a local simulator without managed identity, proxy credentials, or live fallback."""

    def __init__(
        self, endpoint: str, *, timeout: tuple[float, float] = (5, 25),
    ) -> None:
        if not simulation_enabled():
            raise ValueError("SimulatorClient requires BILLING_MODE=simulation.")
        self.endpoint = local_endpoint(endpoint, "simulator")
        self.timeout = timeout
        self.session = requests.Session()
        self.session.trust_env = False

    def _request(
        self, method: str, path: str, *, request_id: str,
        params: dict[str, str], payload: dict[str, object] | None = None,
    ) -> requests.Response:
        response = self.session.request(
            method, f"{self.endpoint}/api/{path}", json=payload,
            params={"api-version": "2018-08-31", **params},
            headers={"x-ms-requestid": request_id, "X-Billing-Simulation": "true"},
            timeout=self.timeout, allow_redirects=False,
        )
        if response.headers.get("X-Billing-Simulator") != "true":
            raise requests.RequestException("The local target did not identify itself as the billing simulator.")
        return response

    def scenario(self, mode: str) -> requests.Response:
        """Configure the simulator's next new event, never a production billing action."""
        return self._request(
            "POST", "scenario", request_id="local-scenario", params={}, payload={"mode": mode},
        )


def environment_simulator() -> SimulatorClient:
    """Require an explicit local endpoint; there is no default live service."""
    return SimulatorClient(os.environ["BILLING_SIMULATOR_ENDPOINT"])
