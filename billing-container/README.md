---
title: Standalone Marketplace billing container
description: Reusable Redis-backed Marketplace billing worker, private admin UI, and isolated local simulator.
---

## Overview

This proof of concept provides one billing component and a thin voting demo.
The billing image contains the automatic per-vote worker, manual annual-fee
coordinator, and private admin UI. It has no dependency on the voting app.
The [simulator](./simulator/) has its own image and is not included in the
production billing image.

The supported integration contract is Redis, described below. Prometheus input
is deferred; no generic ingestion API, adapter framework, or native annual
subscription billing is implemented.

## Start the complete local demo

Use Podman with `podman-compose` 1.6 or later, or Docker Engine with Compose
2.17 or later. Docker Desktop is not required.

### Podman

On macOS, with Podman already installed, install its Compose provider:

```bash
brew install podman-compose
```

The Podman machine must be running. If it is stopped, run
`podman machine start`. From the repository root:

```bash
cd billing-container
podman-compose --profile demo up --build
```

Calling `podman-compose` directly avoids selecting another Compose provider.
Run it from the Compose directory: `podman-compose` 1.6 resolves additional
build-context paths against the working directory.
Compose supplies the `billing-contract` named build context to both the voting
and simulator image builds so they share the same clock and recording helper.
To use the `podman compose` wrapper from that directory, select the provider
explicitly:

```bash
PODMAN_COMPOSE_PROVIDER="$(command -v podman-compose)" \
  podman compose --profile demo up --build
```

### Docker Compose alternative

With Docker Engine and Compose installed, run from the repository root:

```bash
docker compose -f billing-container/compose.yaml --profile demo up --build
```

### Fast admin UI iteration

For local development, create the ignored `.local/compose.dev.yaml` under this
directory:

```yaml
services:
  admin:
    working_dir: /app/src
    environment:
      PYTHONPATH: /app/contract
      FLASK_DEBUG: "1"
    volumes:
      - ./src:/app/src:ro
      - ./contract:/app/contract:ro
    command:
      - gunicorn
      - --bind=0.0.0.0:8081
      - --workers=1
      - --threads=4
      - --timeout=120
      - --reload
      - --reload-engine=poll
      - admin:create_app()
```

With the normal stack already running, run from `billing-container`:

```bash
podman-compose -f compose.yaml -f .local/compose.dev.yaml --profile demo \
  up -d --no-build --no-deps admin
```

Edit, save, and refresh <http://127.0.0.1:8081>. Python changes restart the
Gunicorn worker; template changes are reloaded by Flask and CSS is served
directly from the mounted source. Python reloads reset admin sessions, so reload
the page before submitting a form after a code edit.

Only the admin uses live source. The billing worker, simulator, voting app, and
stored records are unchanged. Dependency and image changes still require a
rebuild. This override enables Flask's development behavior under Gunicorn,
not the interactive Werkzeug debugger; never use it for production.

To return to the image's packaged source:

```bash
podman-compose --profile demo up -d --no-build --force-recreate --no-deps admin
```

Open:

* Voting: <http://127.0.0.1:8080>
* Billing admin: <http://127.0.0.1:8081>
* Simulator dashboard: <http://127.0.0.1:8082/admin>

The stack runs voting, the billing worker, admin UI, persistent Redis, Azurite
Table storage, and the separate Marketplace simulator. Without `--profile demo`,
the standalone component runs without the voting sample.

No Azure login, subscription, storage account, or Partner Center offer is
required. All identities and the public Azurite key in Compose are local test
values. The Compose network is internal, and only the three UI ports are
published, on host loopback.

### Simulator dashboard

Open <http://127.0.0.1:8082/admin> to inspect the simulator independently of
the billing application:

* **API requests** shows incoming API calls, including errors, history lookups,
  and scenario changes, with request IDs, bodies, and server responses.
* **Billing attempts** filters that log to metering submissions, including
  accepted, duplicate, and rejected attempts.
* **Accepted events** shows the actual deduplicated usage ledger with dimension,
  quantity, plan, resource URI, and usage-event ID.

The dashboard is read-only and does not create usage. Requests in progress are
visible while a lost-acknowledgement scenario delays its response. A recorded
HTTP 200 means the simulator produced that response, not that the caller
received it.

Request logging starts with this version; existing accepted events remain
visible, but earlier API requests cannot be reconstructed. Redis retains all
request records, with 50 rows per page and response previews capped at 4,096
characters. Health checks and dashboard visits are not logged. Use only dummy
test data: bodies are retained, but authorization headers and cookies are not.

### Try the happy path

1. Cast some votes. The local demo uses one-minute, UTC-aligned test periods.
   The admin's **Queue** tab shows the collecting period and its closing time.
2. Optionally, in **Local testing**, click **Seed completed vote period** to add
   seven synthetic votes to the last closed period without changing an existing bucket.
3. Wait for the period to close, then up to five seconds, and click
   **Refresh status**. The accepted period leaves
   the queue and appears in **Submission log** with its original request and
   API response. That log shows the latest 24 reserved vote periods and annual
   records; it is not a separate log row for each retry.
4. Open **Annual fee**, type `SUBMIT ANNUAL FEE` in the annual simulator section,
   and submit. The
   shared Azurite ledger should show `Accepted` and block a second annual fee.
5. Open **Marketplace history** and refresh. This queries only the local
   simulator, not Microsoft.

The tabs use normal links, work without JavaScript, and keep forms in their
own view. **Configuration** contains the deployment identity and shared ledger
settings. All displayed times are UTC. Status is a read-only snapshot refreshed
on request; displaying a queue never reserves or submits an event.
Unresolved events can appear in both the queue and log because the API might
already have accepted them. Expired usage is never marked ready for submission.

### Shortened simulation clock

Compose defaults `BILLING_SIMULATION_PERIOD_SECONDS` to `60`. All voting,
worker, admin, and simulator containers receive the same setting. For example,
votes from 12:34:00 through 12:34:59 UTC are submitted after 12:35:00 UTC.
The worker polls every five seconds with this setting. No early-submit override
is needed, and votes in the following minute belong to a new test period.

Set `BILLING_SIMULATION_PERIOD_SECONDS` in your ignored `.env` to a positive
divisor of 3600, such as `10`, `30`, `60`, or `3600`. A value of `3600` restores
normal UTC-hour behavior and one-minute polling. Short periods require
`BILLING_MODE=simulation`; production rejects them. This is a per-vote test
clock, not a way to send multiple events per real Marketplace hour.

The simulator deduplicates `pervote` submissions by the configured test period,
so multiple test cycles can succeed within one real hour. Other dimensions,
annual coverage, retry leases, and the 24-hour submission window retain real
time. Both dashboards identify the shortened clock.

Changing the period requires fresh local data. Stop and reset the disposable
demo before restarting with a different value:

```bash
podman-compose -f compose.yaml -f .local/compose.dev.yaml --profile demo down --volumes
podman-compose -f compose.yaml -f .local/compose.dev.yaml --profile demo up -d --build
```

Omit the development override if you have not created it. This deletes demo
votes, submission logs, simulator records, and annual test coverage, not source
or images. Redis rejects mixed clock settings instead of reinterpreting usage.

The ledger-only simulation section exercises annual coordination without even
calling the simulator. Its coverage does not count toward API-submitted events.
In local mode the API-submission gate is enabled deliberately, but the
**LOCAL SIMULATION ONLY** banner identifies that no real charges are possible.

### Package feeds behind a corporate network

Container builds do not inherit your host's pip configuration. If the package
index works but downloads from `files.pythonhosted.org` fail, use your
organization's approved package feed rather than disabling TLS verification.

Set `PIP_INDEX_URL` in the ignored `billing-container/.env` file, or export it
before running Compose. To reuse an existing host pip setting:

```bash
export PIP_INDEX_URL="$(python3 -m pip config get global.index-url)"
cd billing-container
podman-compose --profile demo up --build
```

Compose passes this optional setting to every Python image build. Without an
override, builds use public PyPI. The runtime simulator network remains
isolated; changing the build feed does not grant containers external access.
For a direct image build, pass `--build-arg PIP_INDEX_URL` after exporting the
variable. Build arguments may appear in build logs or history: use only
non-secret feed URLs, never URLs containing credentials or tokens.

### Try a lost acknowledgement

On a fresh local annual period, open **Local testing**, select **Accept, then lose the response** and
click **Set simulator scenario** before submitting the annual fee. Alternatively,
set it before seeding an unused completed vote period.

The next new event is persisted by the simulator, then its acknowledgement is
delayed for 30 seconds, beyond the client's 25-second read timeout. The billing
record becomes `Unresolved` even though the simulator accepted the event.

* The vote worker retries the original event automatically on its next poll.
* For an annual event, type `RETRY ORIGINAL EVENT` and retry from the panel.

The retry receives a matching HTTP 409 duplicate response and becomes
`Accepted`. History must contain only one accepted event with the original
quantity, timestamp, and usage-event ID.

The scenario is one-shot and applies to the next new event from any caller.
Stop other demo traffic when testing a specific annual event.

### Restart and stop

From the Compose directory:

```bash
podman-compose --profile demo restart
podman-compose --profile demo down
```

For Docker Engine, use `docker compose` from the same directory.

Redis and Azurite use named volumes; normal restarts and `down` preserve records.
For a completely fresh, disposable local test only, `down --volumes` deletes
those local volumes, including all demo votes and billing history. Never use
that reset against a real deployment.

## Redis integration contract

The POC currently supports the `pervote` dimension. An application records
usage; only the billing component creates and submits Marketplace events.

Use one persistent Redis instance/database per Marketplace deployment, reachable
by the application and its worker. Redis must support Lua, transactions, sorted
sets, and the `TIME` command; this POC is not designed for Redis Cluster.
The provided Kubernetes and Compose configurations enable AOF persistence with
`appendfsync always`. Preserve that store and its deployment identity.

The optional Python producer helper is
[contract/vote_usage.py](./contract/vote_usage.py). It has no Azure dependencies.
Call `record_vote(client, choice)` once per billable application action. It
atomically:

1. Reads Redis's server clock and computes the UTC hour's Unix timestamp.
2. Increments the application's display counter named `choice`.
3. Increments `quantity` in the hash `billing:vote:<hour>`.
4. Adds `<hour>` to `billing:pending-hours`, with the same numeric score.

Choose display-counter keys outside the reserved `billing:` namespace.
Other languages can implement the same Lua operation. Applications are
responsible for business-event idempotency before recording usage; this helper
does not deduplicate repeated application requests.

Applications must never reset, decrement, expire, or edit the billing keys.
They may reset their own display counters and read `billing:last-result`.
The helper and worker bind the database's clock through `billing:period-seconds`;
do not modify this key to change the period of existing usage.
The worker owns:

* The immutable payload and request ID saved in each closed-hour hash
* Processing state, API status, usage-event ID, and response excerpt
* `billing:lock:<hour>` leases and fenced outcome writes
* The pending-hour index and `billing:history` audit index

In production, the worker polls every minute, freezes only closed hours, and retries uncertain
events with the exact original payload. A rejected or expired event remains in
history for manual reconciliation; it is never shifted into another hour.
No new application action is required to flush pending usage.

The annual ledger is separate: all deployments sharing annual coverage must
point at the same Azure Table. Its key groups subscription, publisher, offer,
and plan, not the deployment or dimension. Keep the table and those identities
stable. Coverage is anniversary-based with manual renewal.

A future Prometheus collector would need its own reset, scrape-gap, and
measurement-accuracy policy before producing durable hourly quantities. It
would not replace the billing ledger or change retry identities.

## Build and integrate the production image

From the repository root:

```bash
docker build -t YOUR_ACR.azurecr.io/marketplace-billing:dev billing-container
```

The default command runs `python worker.py`. Run a separate container from the
same billing image with Gunicorn to enable the private UI:

```text
gunicorn --bind=127.0.0.1:8081 --workers=1 --timeout=120 admin:create_app()
```

Keep it inside the deployed Marketplace application, not in an external
publisher-hosted service. The [voting sample](../samples/k8s-offer-azure-vote-upfront-billing/)
demonstrates Helm wiring, publisher/offer configuration, managed identity,
private UI access, and independent voting/billing image selection.

The worker needs `REDIS`, `CLIENT_ID`, `EXTENSION_RESOURCE_ID`, and `PLAN_ID`.
Optional `REDIS_PWD` supplies Redis authentication. Annual/admin configuration
also needs `BILLING_PUBLISHER`, `BILLING_OFFER_ID`, `ANNUAL_DIMENSION`,
`BILLING_TABLE_ENDPOINT`, and `BILLING_TABLE_NAME`. Live annual submission
defaults to disabled and requires `ANNUAL_BILLING_LIVE_ENABLED=true`.

Leave `BILLING_MODE` unset or set it to `production` for Azure. Production
endpoints and identity behavior have not been relaxed. Unknown modes fail.
Simulation requires an explicit local simulator endpoint and a local Azurite
Table endpoint; it never creates a managed-identity client, uses ambient proxy
credentials, follows redirects, or falls back to Marketplace.

The simulator intentionally covers only acceptance, resource/dimension/hour
duplicates, the preceding 24-hour submission window, basic filtered history,
and accepted-but-lost acknowledgements. It does not emulate identity, pricing,
invoices, payments, certification, or every Marketplace error/response shape.
Validate those against a real preview/private plan with zero-priced dimensions;
Azure infrastructure can still incur costs.

## Automated validation

Install `redis-server` to run the real-Redis tests. They start private
Unix-socket instances and never access an existing Redis server.
From this directory:

```bash
uv run --with pytest --with-requirements requirements.txt python -m pytest
```

Tests needing Azurite are explicitly skipped unless `azurite-table` is on PATH
or `AZURITE_TABLE_COMMAND` is set. To include real Table SDK transaction tests:

```bash
AZURITE_TABLE_COMMAND="npm exec --yes --package azurite -- azurite-table" \
  uv run --with pytest --with-requirements requirements.txt python -m pytest
```

The test-owned emulator uses an ephemeral loopback port and temporary storage.
Tests exercise duplicate/lost-response HTTP behavior, worker and Redis restarts,
concurrent annual reservations, the admin UI, and production/simulation
separation without contacting Azure.
