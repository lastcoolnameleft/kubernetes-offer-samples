---
page_type: sample
languages:
- yaml
- json
products:
- azure-kubernetes-service
- azure-marketplace
---

# Custom Meters for Azure Marketplace Kubernetes Applications Sample

This sample demonstrates how to use custom meters in a Kubernetes application. The application consists of two pods, one running a flask web form, and the second a redis instance for temporary data storage. The application submits usage data to Azure Commerce Metering API for every vote casted per hour.

For more detail about custom meter and how it can be setup in the partner center, please refer to [documentation](https://learn.microsoft.com/en-us/partner-center/marketplace/azure-container-metered-billing#sample-custom-pricing-options)

## Planned annual-fee proof of concept

The current implementation only demonstrates per-vote metering. The annual
dimension, admin panel, shared ledger, and safeguards below are proposed work,
not implemented features.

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
charge an already covered customer. Annual coverage should use explicit dates;
calendar-year versus anniversary-based renewal remains undecided.

### Cross-deployment duplicate prevention

Use one durable, authoritative ledger shared by all participating deployments,
with an atomic reservation for each customer, offer, plan, and annual period.
A cluster-local database does not coordinate other clusters. The current Redis
deployment has no persistent storage and is not sufficient for annual records.

1. Authenticate the installation and verify its customer, offer, and plan.
2. Atomically reserve the annual entitlement before submitting any usage.
3. Persist the selected billing deployment's resource URI, quantity, dimension,
   UTC usage timestamp, and request identifiers before making the API call.
4. Submit from that deployment and save the response and usage-event ID.
5. Reconcile uncertain outcomes before allowing another attempt. A timeout,
   missing history entry, or expired reservation must not automatically allow
   a new charge.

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

For the first POC, a subscription-wide policy is the recommended starting point,
with an explicit customer-scope field in the shared ledger. Tenant-wide and
organization-wide support require enrollment and authorization work, not only
a different string in the ledger key. The admin interface should initially be
non-public and accessible through Kubernetes-authorized port forwarding.

[container-pricing]: https://learn.microsoft.com/en-us/partner-center/marketplace-offers/azure-container-metered-billing#sample-custom-pricing-options
[billing-tenants]: https://learn.microsoft.com/en-us/azure/cost-management-billing/microsoft-customer-agreement/manage-tenants

Sources for the constraints above:

* [Kubernetes metering, history, and dimension configuration](https://learn.microsoft.com/en-us/partner-center/marketplace-offers/azure-container-metered-billing)
* [Metering submission and duplicate responses](https://learn.microsoft.com/en-us/partner-center/marketplace-offers/marketplace-metering-service-apis)
* [Managed-identity authentication for Kubernetes offers](https://learn.microsoft.com/en-us/partner-center/marketplace-offers/marketplace-metering-service-authentication)

## How it works

To submit usage data to Azure Commerce Metering API, you need to add the following information in the [values.yaml](./azure-vote-custom/values.yaml) file:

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


Inside your code, you can follow the difference between [main.py](./azure-vote-custom/src/main.py) and [original-main.py](../k8s-offer-azure-vote/azure-vote/src/main.py)

Here is a snippet on how to generate MSI based authentication token and send usage event to metering API:
```python
# getMsiToken gets the MSI identity based authentication token from IMDS service running on the AKS cluster (endpoint http://169.254.169.254)
def getMsiToken():
    # audience for the token to be generated 
    resource = '20e940b3-4c77-4b0b-9a53-9e16a1b010a7'
    client_id = os.environ['CLIENT_ID']
    url = "http://169.254.169.254/metadata/identity/oauth2/token?api-version=2018-02-01&client_id={0}&resource={1}".format(client_id,resource)
    headers = {'Metadata': 'true'}

    resp = requests.get(url)
    resp = requests.get(url, headers=headers)
    print("getMsiToken got response successfully")

    return resp.json()

# sendCustomUsageToMeteringAPI sends usage event to metering service 
def sendCustomUsageToMeteringAPI(quantity : str):
    # metering service production URL
    url = 'https://marketplaceapi.microsoft.com/api/usageEvent?api-version=2018-08-31'
    # get resourceId (application's Azure resource id) from environment variable
    resourceId = os.environ['EXTENSION_RESOURCE_ID']
    # get plan id from environment variable
    planId = os.environ['PLAN_ID']
    
    # generate a guid to be used as a correlation id which can be used for debugging purposes with metering service
    correlationId = uuid.uuid4()
    # get MSI identity based bearer token
    token = getMsiToken()
    accessToken = "Bearer {0}".format(token["access_token"])

    # add headers
    headers = {'authorization': accessToken, 'x-ms-correlationid': str(correlationId), 'content-type': 'application/json'}

    # create usage payload, or more information please refer: https://learn.microsoft.com/en-us/partner-center/marketplace/marketplace-metering-service-apis
    usage ={ 
                'resourceUri' : resourceId,
                'planId' : planId,
                'dimension' : 'pervote',
                'quantity' : int(quantity),
                'effectiveStartTime' : str(datetime.datetime.now())
            }
    print("sendCustomUsageToMeteringAPI sending usage: {0}".format(usage))
    print("sendCustomUsageToMeteringAPI using corretion id {0}".format(correlationId))
    resp = requests.post(url, data=json.dumps(usage), headers=headers)
    print("sendCustomUsageToMeteringAPI response from metering API, status: {0} resp : {1}".format(resp.status_code, resp.json()))
    return resp

def getCustomUsageFromMeteringAPI():
    # metering service production URL to get usage events already ingested, add appropriate duration
    url = 'https://marketplaceapi.microsoft.com/api/usageEvents?api-version=2018-08-31&usageStartDate={0}'.format(str(datetime.datetime.now() + datetime.timedelta(days=-1)))
    # generate a guid to be used as a correlation id which can be used for debugging purposes with metering service
    correlationId = uuid.uuid4()

    print("getCustomUsageFromMeteringAPI using corretion id {0}".format(correlationId))

    # get MSI identity based bearer token
    token = getMsiToken()
    accessToken = "Bearer {0}".format(token["access_token"])

    # add headers
    headers = {'authorization': accessToken, 'x-ms-correlationid': str(correlationId), 'content-type': 'application/json'}
    print("getCustomUsageFromMeteringAPI getting usage in last 1 days")
    resp = requests.get(url, headers=headers)
    print("getCustomUsageFromMeteringAPI response from metering API, status: {0} resp : {1}".format(resp.status_code, resp.json()))
    return resp
```