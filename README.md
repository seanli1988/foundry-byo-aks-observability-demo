# Foundry BYO AKS observability demo

A vacation-planning hosted agent demonstrates OpenTelemetry on Microsoft Foundry with a customer-managed AKS cluster. It sends metrics, logs, and spans to an in-cluster OpenTelemetry Collector over mutual TLS. The collector forwards them to Azure Monitor over authenticated OTLP/HTTP. Azure Managed Grafana displays the results.

```mermaid
flowchart LR
  Agent[Hosted agent on AKS] -- "OTLP/HTTP with mTLS" --> Collector[OpenTelemetry Collector]
  Vault[Key Vault client certificate] --> Agent
  Collector -- "Workload identity + OTLP/HTTP" --> Monitor[Azure Monitor DCR]
  Monitor --> Prometheus[Managed Prometheus]
  Monitor --> Logs[Log Analytics]
  Grafana --> Prometheus
  Grafana --> Logs
```

## What this demonstrates

- The agent instruments model calls in `src/vacation-planner/main.py` and exports telemetry from `telemetry.py`.
- The collector batches OTLP data and authenticates with its own AKS workload identity. Azure Monitor routes metrics to Managed Prometheus and logs and spans to Log Analytics; no Prometheus scrape endpoint is required.
- Grafana queries both destinations. `scripts/build_dashboard.py` generates a 10-panel dashboard with metrics, request/response logs, and correlated model spans.
- `scripts/generate_traffic.py` produces a bounded batch of synthetic two-turn conversations.

## Privacy and costs

Message content capture is **disabled by default**. When enabled, the agent stores the latest user message and the visible model response in Log Analytics. Do not send secrets or real personal information; restrict who can read the workspace and Grafana. Previously uncaptured messages cannot be recovered from telemetry.

The sample monitoring template configures 30-day Log Analytics retention and a 1-GB daily cap. Review the retention, cap, networking, and access policies for your environment. The template creates billable resources, including Azure Managed Grafana; model calls and telemetry ingestion can also incur charges. This is a demo, not a production security configuration.

## Prerequisites

- An existing Foundry project configured for hosted agents on customer-managed AKS, a model deployment, and an Azure Container Registry accessible to that project. The AKS cluster must have OIDC issuer and workload identity enabled.
- Azure CLI, Azure Developer CLI (`azd`) with its Foundry agents extension, and access to provision monitoring resources and assign roles.
- `kubectl` configured for the intended cluster, an Azure Key Vault, and permissions to create secrets and role assignments.
- Python 3.12 or later. On Windows, install the pinned dependencies with `pip install -r .\src\vacation-planner\requirements.txt`.
- An authenticated Azure CLI and azd identity with access to the intended subscription.

The monitoring template provisions only monitoring resources; it does **not** create AKS, Foundry, the model, or ACR. A newly cloned repository has no Azure environment configured. Do not run `azd provision` expecting this sample to create the Foundry stack.

## 1. Create the monitoring resources

Create or select a resource group. In the following PowerShell example, replace the values with your own before running it:

```powershell
$monitoringGroup = 'YOUR_MONITORING_RESOURCE_GROUP'
$location = 'eastus2'
$suffix = 'UNIQUE8' # 1-8 characters; choose an Azure-compatible unique suffix

az deployment group create --resource-group $monitoringGroup `
  --name vacation-observability --template-file .\infra\monitoring.json `
  --parameters location=$location suffix=$suffix
```

Record the deployment outputs: `monitorWorkspaceId`, `logWorkspaceId`, `appInsightsId`, `dcrId`, `dcrImmutableId`, `logsIngestion`, and `metricsIngestion`. The Grafana resource is named `graf-vacation-<suffix>`.

## 2. Set up the collector

The collector uses a Kubernetes service account federated to a user-assigned managed identity. Create that identity and a federated credential for subject `system:serviceaccount:otel-collector:otel-collector` using the cluster's OIDC issuer and audience `api://AzureADTokenExchange`. Grant the identity **Monitoring Metrics Publisher** on the DCR from step 1. Configure the agent's managed identity to read secrets from the Key Vault, for example with **Key Vault Secrets User** on an RBAC-enabled vault.

Create the namespace and bootstrap short-lived client and server certificate bundles. The utility refuses to replace an existing collector TLS secret or either Key Vault secret. It stores the client and server bundles in Key Vault and the server bundle in a Kubernetes secret; it does not retain the CA private key.

```powershell
kubectl create namespace otel-collector
python .\scripts\create_collector_certificates.py --vault-resource-id $vaultResourceId
```

Set `$vaultResourceId` to the vault's ARM resource ID. Ensure the current `kubectl` context targets the intended cluster and the signed-in Azure CLI identity can write vault secrets through the Azure management API. The leaf certificates expire after 90 days. Rotation is not automatic: coordinate replacement of the CA, both leaf certificates, and both Key Vault and Kubernetes secrets before expiry.

Create the collector configuration and apply a **local copy** of `infra\collector-workload.yaml`, replacing `__COLLECTOR_CLIENT_ID__` with the managed identity's client ID and the three `__..._ENDPOINT__` placeholders with the ingestion URLs from the next section. Set `$renderedWorkload` to that local copy's path; do not commit it.

```powershell
kubectl create configmap otel-collector-config -n otel-collector `
  --from-file=collector.yaml=.\infra\collector-config.yaml
kubectl apply -f $renderedWorkload
kubectl rollout status deployment otel-collector -n otel-collector
```

The collector accepts mTLS on the internal service `otel-collector.otel-collector.svc.cluster.local:443`. The default agent configuration uses this service and reads `collector-client-certificate` from Key Vault at startup. Restrict access to both the vault and the collector namespace.

## 3. Configure and deploy the agent

Initialize an azd environment (`azd env new`) and bind it to your **existing** Foundry project and registry with `azd env set`. Configure the following values for your environment. `AZURE_RESOURCE_GROUP` is the group containing the existing Foundry project, not necessarily the new monitoring group.

| Environment value | Meaning |
|---|---|
| `AZURE_SUBSCRIPTION_ID`, `AZURE_TENANT_ID`, `AZURE_LOCATION` | Subscription, tenant, and Foundry region |
| `AZURE_RESOURCE_GROUP`, `AZURE_AI_ACCOUNT_NAME`, `AZURE_AI_PROJECT_NAME` | Existing Foundry resource group, account, and project |
| `AZURE_AI_PROJECT_ID` | Existing Foundry project's ARM resource ID |
| `AZURE_AI_PROJECT_ENDPOINT`, `FOUNDRY_PROJECT_ENDPOINT` | Existing Foundry project endpoint URL |
| `AZURE_CONTAINER_REGISTRY_ENDPOINT` | Registry endpoint for remote container builds |
| `AZURE_AI_MODEL_DEPLOYMENT_NAME` | Existing model deployment name |
| `DEMO_COLLECTOR_VAULT_URL` | Key Vault URL, such as `https://YOUR_VAULT.vault.azure.net` |
| `DEMO_OTLP_METRICS_ENDPOINT`, `DEMO_OTLP_LOGS_ENDPOINT`, `DEMO_OTLP_TRACES_ENDPOINT` | Fully qualified ingestion URLs shown below |

Consult the [hosted agent documentation](https://learn.microsoft.com/azure/ai-foundry/agents/concepts/hosted-agents) for project and BYO AKS prerequisites. Keep the resulting `.azure` environment private; it is ignored by Git.

Use the DCR immutable ID and DCE ingestion endpoint outputs from step 1 to set:

```text
DEMO_OTLP_METRICS_ENDPOINT = <metricsIngestion>/datacollectionRules/<dcrImmutableId>/streams/Custom-Metrics-Otel/otlp/v1/metrics
DEMO_OTLP_LOGS_ENDPOINT   = <logsIngestion>/datacollectionRules/<dcrImmutableId>/streams/Microsoft-OTLP-Logs/otlp/v1/logs
DEMO_OTLP_TRACES_ENDPOINT = <logsIngestion>/datacollectionRules/<dcrImmutableId>/streams/Microsoft-OTLP-Traces/otlp/v1/traces
```

For example, use `azd env set` for each environment value. Set `AZURE_AI_MODEL_DEPLOYMENT_NAME` to your model deployment, and set `AZD_ALPHA_ENABLE_AGENTS_BYO_AKS=true` in the process environment if your azd extension requires it. Then deploy with `azd deploy`.

After deployment, the agent's managed identity needs Key Vault secret read access and model-inference access to the Foundry account. A project-scoped model role alone may not be sufficient for the account endpoint. The collector identity, rather than the agent, needs **Monitoring Metrics Publisher** on the DCR. Grant only the scopes required by your environment.

To use direct Azure Monitor export instead, set `DEMO_OTLP_EXPORT_MODE` to `azure` in `azure.yaml` and grant the agent identity **Monitoring Metrics Publisher** on the DCR. The collector and Key Vault client certificate are not used in this mode. The [direct-export diagram](docs/otlp-interactions.svg) depicts that alternative.

To opt in to message capture, change `DEMO_CAPTURE_MESSAGES` in `azure.yaml` to `'true'` and deploy a new agent version. The original deployed version and older sessions do not automatically change. Use only synthetic prompts and appropriate access controls.

## 4. Connect Grafana

Give Grafana's managed identity monitoring read access to the Azure Monitor workspace and Log Analytics read access to the workspace. Grant intended users access to the Grafana workspace. Role assignments can take time to propagate.

Create these two Grafana data sources using managed identity:

| Data source | UID | Configuration |
|---|---|---|
| Prometheus | `vacation-prometheus` | Azure Monitor workspace Prometheus query endpoint |
| Azure Monitor | `vacation-azure-monitor` | Your Azure subscription |

`infra/prometheus-datasource.json` and `infra/logs-datasource.json` are templates; replace their placeholder values in **local copies**, not the checked-in files. Create the sources using the Grafana UI or `az grafana data-source create`.

Generate and import the dashboard using your Log Analytics **ARM resource ID**, not its workspace/customer ID:

```powershell
python .\scripts\build_dashboard.py --log-analytics-workspace-id $logWorkspaceId
az grafana dashboard create --resource-group $monitoringGroup --name $grafanaName `
  --definition .\infra\dashboard.json --overwrite true
```

Set `$logWorkspaceId` and `$grafanaName` to the values for your deployment. The generated dashboard contains your workspace ID and is ignored by Git.

## 5. Try the demo

Invoke the deployed version in the Foundry Playground or with `azd ai agent invoke`. For an automated, bounded batch of 24 requests, run `python .\scripts\generate_traffic.py --version <deployed-version>` after selecting the azd environment. It creates a new session, saves session and response IDs locally in the ignored `traffic-results.json`, and stops after three consecutive failures. Model usage is billable.

Select a recent time range in Grafana. The request/response table shows message content only for capture-enabled versions and sessions. Metrics are exported about every 10 seconds and logs/spans are batched about every two seconds; ingestion may take longer. `scripts/verify_dashboard.py` can query the generated dashboard against your Grafana endpoint with `--grafana-url` and `--subscription-id`; it expects recent data in every panel.

## Files

| Path | Purpose |
|---|---|
| `azure.yaml` | Hosted-agent deployment and telemetry settings |
| `src/vacation-planner/` | Agent, OpenTelemetry exporter, container, and focused tests |
| `infra/monitoring.json` | ARM template for monitoring resources and OTLP routing |
| `infra/collector-*.yaml` | Collector configuration and Kubernetes workload template |
| `infra/*-datasource.json` | Grafana data source templates |
| `scripts/` | Dashboard generation, verification, and synthetic traffic |

Run the local tests with:

```powershell
python -m unittest discover -s .\src\vacation-planner -p "test_*.py" -v
python -m unittest discover -s .\scripts -p "test_*.py" -v
```
