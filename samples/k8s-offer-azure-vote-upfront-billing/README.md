---
page_type: sample
languages:
- yaml
- json
products:
- azure-kubernetes-service
- azure-marketplace
---

# Annual Fee and Usage Billing for Kubernetes Applications

This sample demonstrates custom meters in a Kubernetes application. A public
Flask application records votes in persistent Redis. A separate billing worker
submits completed hourly vote totals to Marketplace automatically. An optional
private admin UI runs alongside the worker for billing status and manual annual
fees.

Billing implementation and simulator sources live in the standalone
[billing container](../../billing-container/). This sample contains the voting
app and its Marketplace packaging, not another copy of the billing service.
For a complete offline demo with both UIs, start from the repository root:

```bash
cd billing-container
podman-compose --profile demo up --build
```

Open voting at <http://127.0.0.1:8080> and billing at <http://127.0.0.1:8081>.
See the [local testing walkthrough](../../billing-container/README.md#start-the-complete-local-demo)
for Podman prerequisites, the Docker Compose alternative, synthetic completed-period
usage, annual submissions, and lost-response tests.
The local demo defaults to one-minute per-vote test periods; production keeps
UTC-hour billing. See the [shortened simulation clock](../../billing-container/README.md#shortened-simulation-clock)
for configuration and reset requirements.

For more detail about custom meter and how it can be setup in the partner center, please refer to [documentation](https://learn.microsoft.com/en-us/partner-center/marketplace/azure-container-metered-billing#sample-custom-pricing-options)

## Separate local testing from shared changes

Keep personal Azure settings in `.local/config.yaml`, which Git ignores.
Keep functional changes in the normal sample files. The
[preparation helper](./tools/prepare_local.py) merges local overrides into a
fresh `.local/build-*/bundle/` directory without changing the source files.
It does not build images, deploy resources, publish bundles, or submit charges.

### Set up personal configuration

Run these commands from this sample directory. The helper requires
[uv](https://docs.astral.sh/uv/) and Python 3.11 or later; uv resolves its
declared PyYAML dependency separately from the voting application's dependencies.
The first uv run needs package-index access. If Python 3.11 or later and PyYAML
6.x are already installed in your environment, you can instead run
`python3 tools/prepare_local.py`.

```bash
mkdir -p .local
cp -n local.example.yaml .local/config.yaml
```

Edit `.local/config.yaml` using [local.example.yaml](./local.example.yaml) as
the reference:

* `manifest` overrides your application name, publisher, ACR registry, and other
  existing manifest settings. Artifact paths cannot be overridden.
* `values` recursively overrides Helm values, such as your voting and billing
  image registries and tags. Mappings merge; scalar values and lists replace defaults.
* `parameters` contains ARM parameter entries in `value` or Key Vault
  `reference` form, with names matching
  [mainTemplate.json](./mainTemplate.json).

Do not store credentials in the configuration or image layers. Authenticate to
Azure and ACR separately. Leave Marketplace-populated `DONOTMODIFY` values
intact; the helper rejects overrides of these Helm placeholders and copies ARM
templates unchanged.

### Prepare and use a local build

```bash
uv run tools/prepare_local.py
```

The helper reports the exact generated paths. Each run creates a new build so
old files and previous CPA outputs cannot contaminate the next bundle.
Parameters are written beside, not inside, the bundle:

```text
.local/
  config.yaml
  build-<unique-id>/
    parameters.json
    bundle/
      manifest.yaml
      mainTemplate.json
      createUIDefinition.json
      azure-vote-custom/
```

Use the reported `bundle` directory as `/data` when running CPA, rather than
mounting the sample root. It contains only the referenced chart, templates, and
merged manifest. Local configuration and tooling are not copied into it;
personal files such as `.local`, `.env`, and `*.local.*` inside the chart are
also excluded. Generated files can still contain your environment identifiers:
do not commit or distribute them as the portable sample.

For a direct Helm test, install the generated chart:

```bash
helm upgrade --install upfront-test .local/build-<unique-id>/bundle/azure-vote-custom
```

Replace `<unique-id>` with the generated directory suffix. A direct Helm
installation does not supply Marketplace identity or create a billable
Marketplace extension. To test metering, use the Marketplace deployment flow.

For a direct ARM deployment, supply the generated `parameters.json` to your
deployment command. These parameters do not change Marketplace portal defaults
and are not consumed by CPA. Runtime ARM `configurationSettings`, including the
title and voting options, can override the chart's packaged values.

### Files to edit and commit

* Keep registry, publisher, test image tags, cluster names, and deployment
  parameter values in `.local/config.yaml`, not in tracked defaults.
* Commit new configuration keys and portable defaults in
  [values.yaml](./azure-vote-custom/values.yaml), and their wiring in
  [Helm templates](./azure-vote-custom/templates/).
* Commit new ARM parameters and portal controls together in
  [mainTemplate.json](./mainTemplate.json) and
  [createUIDefinition.json](./createUIDefinition.json).
* Keep public voting routes, assets, dependencies, and its Dockerfile in
  [apps/vote-app](./apps/vote-app/).
* Keep automatic submission, annual coordination, private admin UI, billing
  dependencies, and its Dockerfile in [billing-container](../../billing-container/).
* Keep the small shared Redis recording protocol in
  [contract/vote_usage.py](../../billing-container/contract/vote_usage.py). It has no Marketplace
  or Azure dependencies and does not submit usage.
* Keep any personal Docker Compose override under `.local/` and pass it
  explicitly with Compose's `-f` option. Resolve its relative paths against the
  base Compose file; it is not consumed by the preparation helper.

Git ignore rules do not exclude files from Docker build contexts or Helm
packages. Use the voting application's own folder as its build context, with
the Redis contract supplied as a named BuildKit context. Use the standalone
billing directory for the billing image. Each Dockerfile copies only its
application and the Redis contract. Do not use the sample root as a Docker
build context.

Check `git status --short` and the staged diff before committing. Personal
configuration and generated builds should not appear. Do not use
`assume-unchanged` or `skip-worktree` on functional files.

To run the preparation helper's tests:

```bash
uv run --with pytest --with 'PyYAML>=6.0.2,<7' python -m pytest tools/test_prepare_local.py
```

## Annual-fee proof of concept

The sample implements a shared Azure Table ledger, a separate private admin
panel, local simulations, and explicitly gated live annual submissions.
Per-vote billing remains independent. Automated renewals, tenant-wide customer
enrollment, and organization-wide enrollment are not implemented.

> [!WARNING]
> Live annual metering is disabled by default. The annual panel's ledger-only
> simulation does not contact Marketplace, but a production billing worker
> still emits live per-vote usage. In the separate local Compose stack,
> all API calls go to the simulator instead.
> Use a preview/private plan with zero-priced dimensions for all initial tests.
> Live identity access, Marketplace reconciliation, image packaging, and
> end-to-end billing must be validated in your Azure environment before enabling
> a nonzero-priced annual meter.

### Automatic hourly vote billing

The chart always deploys a public voting application, Redis, and a billing
worker. `admin.enabled` controls only the private UI sidecar in the billing pod;
it does not disable automatic metering. The worker does not need the annual
dimension or Azure Table configuration to submit votes.

Each vote atomically increments its display counter and its billable UTC-hour
bucket using Redis's clock. Every minute, the worker checks for completed
hours, even when no new votes arrive. It does not submit an incomplete hour.
The voting site's status button reads the latest local worker result; only the
private panel queries Marketplace history.

Before sending a completed hour, the worker persists its original resource,
plan, quantity, dimension, effective UTC hour, and request ID. A Redis lease
coordinates overlapping workers during rollouts. If a response is lost, the
worker retries exactly that event, and accepts a matching Marketplace duplicate
response as confirmation. Votes arriving during a submission belong to the
new hour and are not cleared by the completed event.

Uncertain events retry every minute within the original 24-hour submission
window. Rejected events and events that expire without confirmation remain in
the audit history and emit error logs; they are never shifted into a new hour
to bypass Marketplace constraints. They need operator reconciliation. The
panel displays the latest 24 reserved hours; the underlying records are not
automatically deleted. Monitor Redis memory and disk usage.

Redis uses a retained, release-specific PersistentVolumeClaim and append-only
persistence with `appendfsync always`. Set `redis.storageSize` and, if needed,
`redis.storageClassName` in local Helm overrides. The cluster must have a
suitable persistent-volume provisioner. Keep the claim and its data when
restarting or reinstalling the same deployment. Namespace deletion or volume
loss can still destroy this ledger; this single-node POC is not highly
available and needs backups. Do not mount the same Redis data into independent
Marketplace deployments.

Display resets never erase new billable-hour counters.

### Configure the shared ledger

Use one customer-owned Azure Storage account with an existing table, such as
`AnnualCharges`. Every deployment sharing coverage must use exactly the same
endpoint and table. Use the primary, strongly consistent endpoint, not a
read-access geo-redundant secondary. This POC supports public-Azure Table
endpoints only, not Cosmos DB Table endpoints, SAS tokens, or account keys.

An administrator with the appropriate data role can create the table:

```bash
az storage table create \
  --account-name YOUR_STORAGE_ACCOUNT \
  --name AnnualCharges \
  --auth-mode login
```

Grant each deployed application's managed identity the
`Storage Table Data Contributor` role, preferably scoped to that table. The
client ID is the Marketplace-populated `CLIENT_ID` in the release's ConfigMap;
it is not necessarily the AKS cluster identity. Resolve its service-principal
object ID with an authorized administrator before assigning the role:

```bash
az role assignment create \
  --assignee-object-id APPLICATION_IDENTITY_OBJECT_ID \
  --assignee-principal-type ServicePrincipal \
  --role "Storage Table Data Contributor" \
  --scope "/subscriptions/SUBSCRIPTION_ID/resourceGroups/RESOURCE_GROUP/providers/Microsoft.Storage/storageAccounts/ACCOUNT/tableServices/default/tables/AnnualCharges"
```

Role propagation can take time. Ensure the pods can reach both Azure Tables
and their managed-identity endpoint. Storage access failures block annual
submissions; the application does not create a replacement ledger or fall back
to Redis.

See [Table data authorization](https://learn.microsoft.com/en-us/azure/storage/tables/assign-azure-role-data-access).

### Build the worker and enable the optional admin panel

The voting app and billing service have separate source folders, dependency
lists, Dockerfiles, and images. Build and push both images before deploying
this chart. Run these commands from the repository root:

```bash
docker build --build-context billing-contract=./billing-container/contract \
  -t YOUR_ACR.azurecr.io/azure-vote-custom-front:dev \
  samples/k8s-offer-azure-vote-upfront-billing/apps/vote-app
docker build -t YOUR_ACR.azurecr.io/azure-vote-billing:dev billing-container
docker push YOUR_ACR.azurecr.io/azure-vote-custom-front:dev
docker push YOUR_ACR.azurecr.io/azure-vote-billing:dev
```

Both images use Python 3.12, but the voting image contains no billing worker,
admin UI, Marketplace transport, or Azure SDK dependencies. It runs Gunicorn
on port 80. The billing image contains no voting routes or voting assets.
Its default command runs `python worker.py`, independently of web requests.
When enabled, the admin sidecar uses the billing image with a Gunicorn command
bound only to `127.0.0.1:8081` inside the billing pod; there is deliberately no
billing/admin Service or Ingress. The two applications communicate through Redis,
not through Python imports of each other's source.

The [Compose file](./apps/docker-compose.yaml) is a local voting/Redis smoke
test only. From this sample directory, run
`docker compose -f apps/docker-compose.yaml up --build`.
For the full local billing stack, use the
[standalone Compose file](../../billing-container/compose.yaml) instead.
Neither local stack validates live Marketplace integration; use the Kubernetes
Marketplace application deployment for that.

Set the new options in your ignored `.local/config.yaml`, using
[local.example.yaml](./local.example.yaml) as a reference. Existing local files
are not overwritten when the example changes.

* Set `global.azure.images.frontend` to your voting image registry, name, and tag.
* Set `global.azure.images.billing` independently to your billing image.
* Enable `admin.enabled` for packaged/direct Helm tests.
* Configure `billing.annualDimension`, `billing.tableEndpoint`, and
  `billing.tableName`. Leave `billing.liveEnabled` false.
* For Marketplace/ARM deployments, enable the private admin checkbox and supply
  the annual dimension and shared table details in the portal, or use the
  corresponding `billing-admin-enabled`, `annual-dimension`,
  `billing-table-endpoint`, and `billing-table-name` ARM parameters.

The ARM template supplies the publisher and offer from the existing
Marketplace-replaced variables. Resource URI, identity client ID, and plan ID
remain Marketplace-injected values. Direct Helm installs do not populate these
values and cannot validate Marketplace metering.

Run the local preparation helper again after changing the source or your
configuration, and package the newly generated bundle. No test settings are
written into tracked defaults.

### Use the panel

After enabling the UI, port-forward the billing deployment, substituting your
namespace and Helm release name:

```bash
kubectl --namespace YOUR_NAMESPACE port-forward \
  deployment/vote-billing-YOUR_RELEASE 8081:8081
```

Open <http://127.0.0.1:8081>. Keep the port-forward bound to localhost; do not
use `--address 0.0.0.0`. Kubernetes RBAC for pod port-forwarding is the
administrative access boundary. There is no Entra sign-in in this POC.
Anyone able to reach the forwarded local port can use the panel; do not
forward it on shared or untrusted hosts.
The app also validates Host headers, uses session-bound anti-CSRF tokens, and
does not cache billing pages. Sessions reset when the admin process restarts.

The panel provides:

* Separate Queue, Submission log, Annual fee, Marketplace history, and
  Configuration tabs, plus Local testing in the offline simulator stack
* Current-hour vote quantities, completed-hour usage ready for the worker,
  uncertain retries, and expired usage needing reconciliation
* Subscription, offer, plan, dimension, deployment, and ledger configuration
* Separate simulation and live event histories, including proposed coverage,
  state, event payload, HTTP status, request ID, and usage-event ID
* An explicit confirmation before simulating or submitting one annual unit
* Original-event retries, restricted to the original deployment and timestamp
* Read-only Marketplace reconciliation for the annual or per-vote dimension
* The latest 24 hourly vote events, including quantities, outcomes, and original
  request payloads

Simulation writes durable records under a separate mode; it never sends a
Marketplace request and never counts as live paid coverage. Live submission
requires both an explicitly enabled `billing.liveEnabled` setting and typing
`SUBMIT ANNUAL FEE`. Keep it disabled until the Azure integration checks below
have passed. On an existing extension, use the standard extension
configuration update mechanism to set `billing.liveEnabled=true` only when
you intend to permit billable annual events.

### Validate before live billing

1. Build both images, package the bundle with CPA, and deploy a zero-priced test
   plan. Verify the injected identity can access the shared table.
2. Deploy the same plan twice in the same subscription, preferably in separate
   namespaces. Run a simulation from each panel. Only one should reserve the
   annual period; both should show the same simulation record.
3. Use a second plan to verify separate annual coverage. Ensure the same offer
   and plan use the same ledger even across different clusters.
4. On the zero-priced plan, explicitly enable live annual submissions. Confirm
   only one deployment emits an annual event, and inspect its actual response.
5. Verify history access and its returned resource identifiers. Marketplace
   history is displayed as returned, not automatically treated as an
   entitlement or proof of customer payment.
6. Exercise a lost-response/restart scenario. A new annual event must remain
   blocked; only the persisted original event may be retried within 24 hours.

Run the local automated tests without contacting Azure. Install `redis-server`
on the test machine to run the worker integration tests. They start their own
Unix-socket Redis instances and never access an existing Redis server; without
the executable, those tests are reported as skipped.

```bash
uv run --with pytest --with 'PyYAML>=6.0.2,<7' \
  --with-requirements apps/vote-app/requirements.txt \
  --with-requirements ../../billing-container/requirements.txt python -m pytest
helm lint azure-vote-custom
helm lint azure-vote-custom --set admin.enabled=true
```

Storage tests exercise reservation and ETag behavior through a service double;
optional Azurite tests use real Azure Table SDK transactions across deployment
identities. Worker tests use private real Redis, including AOF recovery after
restart. HTTP simulator tests cover duplicate acceptance and lost responses.
See the [test prerequisites](../../billing-container/README.md#automated-validation)
to include Azurite tests. These checks do not prove Azure RBAC, network
reachability, CPA packaging, or live Marketplace reconciliation.

The intended behavior is to retain deployment-specific vote usage and add a
manually submitted annual fee, charged once per customer and plan across
deployments. The annual dimension ID is not yet defined and must remain
configurable until it is configured in Partner Center. Submit one unit of that
dimension; Partner Center defines its price.

This models an annual fee using a custom meter, not a native annual-upfront
subscription. Microsoft documents custom meters for one-time, recurring, and
multidimensional charges, with invoicing on the next monthly billing cycle.
See [custom pricing options][container-pricing].

### Customer scope options

All three scopes are application-level entitlement policies. Marketplace does
not provide an annual cross-deployment uniqueness constraint.

* Subscription scope is the simplest starting point. Use a verified Azure
  subscription ID to group deployments, including deployments in different
  clusters and resource groups. Separate subscriptions incur separate annual
  fees under this policy.
* Tenant scope groups deployments across subscriptions using a verified
  Microsoft Entra tenant ID. It needs a shared coordination service accessible
  to the participating subscriptions. A tenant is an identity boundary, not
  necessarily a commercial customer: unrelated business units can share one.
* Organization scope supports customers spanning multiple tenants. It needs a
  publisher-issued customer ID and authorized enrollment mapping subscriptions
  or tenants to that customer. Do not trust a customer ID supplied by an
  installation without verifying its membership. This is the most involved
  option because Azure does not guarantee that an organization maps to one
  tenant or subscription.

Azure billing accounts are another distinct boundary. Under a Microsoft Customer
Agreement, subscriptions in different tenants can share a billing account.
Do not assume the deployed application's identity can discover billing-account
membership; using it would require validating the applicable billing APIs,
permissions, and agreement types.
See [billing accounts and tenants][billing-tenants].

### Per-plan versus per-offer charging

The selected policy is a separate annual fee per customer and plan. A proposed
ledger key is:

```text
customer-scope + verified-customer-id + publisher + offer + plan + annual-period
```

Different plans can therefore create separate annual fees. A plan transition
could create another fee unless an explicit credit or entitlement-transfer
policy is added.

An offer-wide alternative would omit the plan from the entitlement key. This
would share coverage across plans, but would need rules for different plan
prices, upgrades, and which deployment pays. The submitted usage event still
needs the purchased plan ID and a dimension enabled for that plan.

Scope, coverage dates, and plan-sharing policy must be agreed before live
billing. Changing a scope or dimension must not create a new opportunity to
charge an already covered customer. The implemented policy is anniversary-based,
with manual renewal only after coverage expires. A confirmed period starts at
the original event's UTC effective time. Leap-day anniversaries clamp to
February 28. A late manual renewal starts a new year when submitted; it does not
backbill the uncovered gap.

### Cross-deployment duplicate prevention

Use one durable, authoritative ledger shared by all participating deployments,
with an atomic reservation for each customer, offer, plan, and annual period.
A cluster-local database does not coordinate other clusters. The persistent
Redis store is deployment-local and is not sufficient for shared annual records.

1. Authenticate the installation and verify its customer, offer, and plan.
2. Atomically reserve the annual entitlement before submitting any usage.
3. Persist the selected billing deployment's resource URI, quantity, dimension,
   UTC usage timestamp, and request identifiers before making the API call.
4. Submit from that deployment and save the response and usage-event ID.
5. Reconcile uncertain outcomes before allowing another attempt. A timeout,
   missing history entry, or expired reservation must not automatically allow
   a new charge.

   The implementation hashes the normalized subscription, publisher, offer, and
   plan into a Table partition key. Each mode has one current gate and separate
   period audit rows. Same-partition transactions create or conditionally replace
   the gate and audit row together, using the current gate's ETag. Dimension and
   deployment identity are intentionally absent from the gate key.

   `Submitting`, `Unresolved`, and `Rejected` events all block a fresh period.
   An operator may retry the exact original live event from its original deployment
   within 24 hours. An in-flight `Submitting` reservation must first be at least
   two minutes old. This never renews its timestamp or transfers the charge to
   another resource. A successful response or HTTP 409 must identify the matching
   resource, plan, dimension, quantity, effective time, and usage-event ID before
   the ledger records `Accepted`. Response excerpts are truncated to fit the
   durable audit record.

   There is no UI action to erase or override unresolved charges. Expired
   submission windows require investigation and an operator-reviewed recovery
   outside this POC; empty history alone cannot prove it is safe to charge again.

Marketplace deduplicates by resource, dimension, and UTC usage hour, not by
customer and year. Two deployments have different resource URIs, so Marketplace
can accept both charges. Retry an uncertain submission with the original
resource, dimension, timestamp, and quantity within the allowed submission
window. Do not switch to another deployment or advance the timestamp to bypass
a duplicate response. After the 24-hour submission window, unresolved attempts
require reconciliation rather than an automatic fresh submission.

Only the selected installation submits the annual event, so the charge is
associated with its Azure resource and subscription. Sharing entitlement does
not split or move that charge across the customer's subscriptions. Deleting
that installation must not delete shared annual coverage or its audit record.

If coordination is unavailable, block annual submissions and surface the error
instead of charging without duplicate protection. This sacrifices annual-charge
availability to prevent duplicate submissions. A shared ledger coordinates
cooperating installations; it cannot prevent a separate caller from bypassing
the application and directly emitting usage.

### Marketplace constraints and verification gaps

* Kubernetes custom metering must be emitted by the deployed application.
  Microsoft currently documents that an externally hosted service cannot emit
  these events on its behalf. A shared entitlement service should coordinate
  reservations, not become a centralized Marketplace emitter.
* Usage events must represent usage within the preceding 24 hours. Track annual
  coverage dates separately from the event timestamp.
* The usage-history API supports date ranges and filters such as plan,
  dimension, and Azure subscription. It has no documented tenant-wide or
  organization-wide entitlement lookup. Do not assume one installation's
  managed identity can read every other installation's history.
* The documentation does not establish a history visibility or retention
  guarantee sufficient to replace an annual ledger. Cross-deployment history
  authorization and resource-identifier mapping need live validation.
* Submission acceptance and reconciliation status are different. The admin
  panel should distinguish local state from Marketplace `Submitted`, `Accepted`,
  `Rejected`, and `Mismatch` states. None proves customer invoice payment.
* New dimensions are not automatically enabled on published plans. Microsoft
  documents adding dimensions to a new plan and locks published dimension
  attributes and plan enablement. Validate Partner Center setup before testing.
* Use a preview or private plan with zero-priced dimensions for integration
  tests before attempting billable submissions.

The first POC implements subscription-wide, per-plan coverage. Tenant-wide and
organization-wide support require enrollment and authorization work, not only
a different string in the ledger key. Do not change the partition-key scheme
without migrating existing entitlements.

All cooperating deployments must retain the same authoritative ledger.
Pointing a deployment at a new table/account, deleting records, or changing the
publisher/offer/plan identity can bypass application-level deduplication.
Table Data Contributors can edit or delete records, so this is not a
tamper-resistant licensing system. Do not share a writable ledger across
mutually untrusted customers. Protect its lifecycle and access before using it
outside a controlled POC.

[container-pricing]: https://learn.microsoft.com/en-us/partner-center/marketplace-offers/azure-container-metered-billing#sample-custom-pricing-options
[billing-tenants]: https://learn.microsoft.com/en-us/azure/cost-management-billing/microsoft-customer-agreement/manage-tenants

Sources for the constraints above:

* [Kubernetes metering, history, and dimension configuration](https://learn.microsoft.com/en-us/partner-center/marketplace-offers/azure-container-metered-billing)
* [Metering submission and duplicate responses](https://learn.microsoft.com/en-us/partner-center/marketplace-offers/marketplace-metering-service-apis)
* [Managed-identity authentication for Kubernetes offers](https://learn.microsoft.com/en-us/partner-center/marketplace-offers/marketplace-metering-service-authentication)

## How it works

The following Marketplace-populated values are already defined in
[values.yaml](./azure-vote-custom/values.yaml). Leave their `DONOTMODIFY`
placeholders unchanged; Azure supplies the deployment-specific values:

```yaml
global:
  azure:
    identity:
      # Application's Managed Service Identity (MSI) Client ID. ClientID can be used to generate authentication token to communicate to external services like Microsoft Marketplace Metering API
      clientId: "DONOTMODIFY" # Azure populates this value at deployment time
    marketplace:
      # id of the plan purchased for the Azure Marketplace Kubernetes application,to be used in usage event payload to metering api, for more information please refer: https://learn.microsoft.com/en-us/partner-center/marketplace/marketplace-metering-service-apis 
      planId: "DONOTMODIFY" # Azure populates this value at deployment time
    extension:
      # resource id of the Azure Marketplace Kubernetes application,to be used in usage event payload to metering api, for more information please refer: https://learn.microsoft.com/en-us/partner-center/marketplace/marketplace-metering-service-apis 
      resourceId: "DONOTMODIFY" # application's Azure Resource ID, Azure populates this value at deployment time
```


The public [voting application](./apps/vote-app/main.py) only records
votes. The [billing worker](../../billing-container/src/worker.py) submits its
`pervote` meter. Both the worker and the
[annual coordinator](../../billing-container/src/annual_billing.py) use
[marketplace.py](../../billing-container/src/marketplace.py) for managed-identity
authentication, request IDs, UTC event timestamps, and bounded HTTP calls.
The [private admin application](../../billing-container/src/admin.py) does not
register routes on the public voting application.