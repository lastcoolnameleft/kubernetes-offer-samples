# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
"""Assemble the same coordinator against production services or explicit local emulators."""

import logging
import os

from azure.core.credentials import AzureNamedKeyCredential
from azure.core.exceptions import ResourceExistsError
from azure.core.pipeline.transport import RequestsTransport
from azure.data.tables import TableClient
from azure.identity import ManagedIdentityCredential
import requests

from annual_billing import AnnualBilling, BillingSettings, TableChargeStore
from local_mode import simulation_enabled
from marketplace import MarketplaceClient, _environment_client

LOGGER = logging.getLogger(__name__)


def annual_service() -> AnnualBilling:
    """Use Azure Tables normally; create a table only in the explicitly selected emulator."""
    settings = BillingSettings.from_env(os.environ)
    if simulation_enabled():
        session = requests.Session()
        session.trust_env = False
        table = TableClient(
            settings.table_endpoint, settings.table_name,
            credential=AzureNamedKeyCredential("billinglocal", os.environ["AZURITE_ACCOUNT_KEY"]),
            transport=RequestsTransport(session=session, session_owner=True),
            retry_total=0, connection_timeout=5, read_timeout=20,
        )
        try:
            table.create_table()
        except ResourceExistsError:
            LOGGER.info("Using existing local Azurite table %s.", settings.table_name)
        marketplace = _environment_client()
    else:
        credential = ManagedIdentityCredential(client_id=settings.client_id)
        table = TableClient(
            settings.table_endpoint, settings.table_name, credential=credential,
            retry_total=0, connection_timeout=5, read_timeout=20,
        )
        marketplace = MarketplaceClient(credential)
    return AnnualBilling(settings, TableChargeStore(table, settings.partition_key), marketplace)
