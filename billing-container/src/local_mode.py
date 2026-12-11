# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
"""Explicit local-only settings; never redirect production clients to test services."""

import os
from typing import Mapping
from urllib.parse import urlparse


def simulation_enabled(environment: Mapping[str, str] | None = None) -> bool:
    """Reject unknown modes rather than silently selecting a live backend."""
    mode = (os.environ if environment is None else environment).get("BILLING_MODE", "production")
    if mode not in ("production", "simulation"):
        raise ValueError("BILLING_MODE must be production or simulation.")
    return mode == "simulation"


def local_endpoint(value: str, host: str, path: str = "") -> str:
    """Permit only the named Compose service or loopback, without credentials or redirects."""
    endpoint = urlparse(value)
    if (
        endpoint.scheme != "http"
        or endpoint.hostname not in (host, "localhost", "127.0.0.1")
        or endpoint.username is not None or endpoint.password is not None
        or endpoint.port is None
        or endpoint.path.rstrip("/") != path
        or endpoint.query or endpoint.fragment
    ):
        raise ValueError(f"Simulation requires an explicit local {host} HTTP endpoint.")
    return value.rstrip("/")
