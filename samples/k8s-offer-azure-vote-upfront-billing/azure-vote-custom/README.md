---
description: Helm chart for automatic hourly vote metering and manual annual fees.
---

# azure-vote-custom

This chart deploys the public voting app, persistent Redis, and a required
billing worker. The worker submits completed UTC-hour vote totals automatically.
An optional loopback-only admin UI runs as a sidecar in the billing pod.
The voting and billing containers use independent images. See the
[sample setup instructions](../README.md) to build both images and configure
their separate image values before deploying or enabling live annual fees.

The billing implementation lives in the reusable
[billing container](../../../billing-container/), not inside this chart.
Its separate [local simulator stack](../../../billing-container/README.md#start-the-complete-local-demo)
can exercise both containers before deploying to Azure.

## Installing the Chart

Build and configure both images as described in the sample instructions,
then install this local chart from the sample directory:

```bash
helm upgrade --install upfront-test ./azure-vote-custom
```

Direct Helm installs do not populate the Marketplace identity values and cannot
validate metering. Use the Marketplace deployment flow for billing integration.

## Configuration

The following tables lists the configurable parameters of the azure-vote chart and the default values.

| Parameter | Description | Default |
|---|---|---|
| title | Azure vote app title. | Azure Vote App |
| value1 | Value for first vote control / value | Cats |
| value2 | Value for second vote control / value | Dogs |
| serviceName | Name for Kubernetes service. | aks-helloworld |
| serviceType | Type for Kubernetes service. | ClusterIP |
| admin.enabled | Enable the private UI, not the automatic worker. | false |
| redis.storageSize | Capacity of the retained Redis PVC. | 1Gi |
| redis.storageClassName | Storage class; empty uses the cluster default. | "" |
| global.azure.images.frontend | Voting image registry, image, and tag. | See values.yaml |
| global.azure.images.billing | Billing worker/admin image registry, image, and tag. | See values.yaml |

## Examples

```
helm upgrade --install upfront-test ./azure-vote-custom
```

![azure-vote cats and dogs](../images/vote1.png)

```
helm upgrade --install upfront-test ./azure-vote-custom --set title="Winter Sports" --set value1=Ski --set value2=Snowboard
```

![azure-vote ski and snowboard](../images/vote2.png)


