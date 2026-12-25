# Azure foundation

Bicep templates for build-plan component 1. They have not been deployed yet,
and CI compiles and lints them on every pull request (`az bicep build`,
`az bicep lint`).

| Module | What it creates |
|---|---|
| `network.bicep` | VNet with subnets for Container Apps, PostgreSQL and private endpoints; private DNS zones |
| `monitoring.bicep` | Log Analytics workspace, Application Insights (local auth off; the chatbot identity can send traces) |
| `identities.bicep` | Managed identities `id-<prefix>-<env>-pipeline` and `-chatbot` |
| `storage.bicep` | Storage account and `raw-documents` container: versioned, write-once versions, no shared keys, private endpoint |
| `servicebus.bicep` | One queue per pipeline stage (9), 5 deliveries then dead-letter, Entra-only access |
| `keyvault.bicep` | RBAC vault with purge protection and a private endpoint; no secrets created |
| `postgres.bicep` | PostgreSQL 16 Flexible Server, private network, Entra-only sign-in, pgvector allow-listed, database `pm_advisor` |
| `registry.bicep` | Container registry, pulls by managed identity |
| `containerapps.bicep` | Container Apps environment on the VNet (apps come in later steps) |
| `alerts.bicep` | Action group (`alertEmails`), dead-letter metric alert, Log Analytics rules for `pm-advisor-ops check` and for the check going quiet, optional monthly budget |

## Deploy

Needs a resource group and an Entra group to administer the database.

```bash
cp infra/main.parameters.example.json infra/main.parameters.json   # git-ignored; fill in the admin group
az deployment group create -g rg-pmadv-dev -f infra/main.bicep -p infra/main.parameters.json
```

The database has no public endpoint, so the next steps run from inside the
VNet (a jump box, Cloud Shell with VNet integration, or a Container Apps job).

1. Apply the schema as the Entra admin (token from `az account get-access-token --resource-type oss-rdbms`):

   ```bash
   PM_ADVISOR_ADMIN_DSN="host=<postgresHost> dbname=pm_advisor user=<admin group name> sslmode=require password=<token>" \
     pm-advisor-migrate
   ```

2. Create database logins for the two managed identities and give them their roles.
   In the `postgres` database:

   ```sql
   SELECT * FROM pgaadauth_create_principal('id-pmadv-dev-pipeline', false, false);
   SELECT * FROM pgaadauth_create_principal('id-pmadv-dev-chatbot', false, false);
   ```

   Then in `pm_advisor`:

   ```sql
   GRANT CONNECT ON DATABASE pm_advisor TO "id-pmadv-dev-pipeline", "id-pmadv-dev-chatbot";
   GRANT pm_pipeline TO "id-pmadv-dev-pipeline";
   GRANT pm_chatbot  TO "id-pmadv-dev-chatbot";
   GRANT pm_access   TO "id-pmadv-dev-chatbot";   -- until the access service has its own identity
   ```

3. Add secrets to Key Vault when they exist (component 11 and 4): the
   Simplifier service user's token and API key, and the Microsoft Graph app
   certificate. They never go in this repository.

## Connecting the SharePoint library (step 8)

The sync reads one document library, read only. What the Microsoft 365
admin does, with either kind of identity:

1. **Identity.** Either grant the Graph application permission
   `Sites.Selected` to the pipeline's managed identity
   (`id-<prefix>-<env>-pipeline`), which needs no secret or certificate, or
   create an app registration with `Sites.Selected` and admin consent, and
   put its certificate (or a client secret) in Key Vault. The sync reads a
   managed identity from `IDENTITY_ENDPOINT`, `IDENTITY_HEADER` and
   `AZURE_CLIENT_ID`, or an app registration from `GRAPH_TENANT_ID`,
   `GRAPH_CLIENT_ID` and `GRAPH_CLIENT_SECRET`. A certificate credential is
   not written yet; it needs a signing library.
2. **Site grant.** Give that identity `read` on the one site:
   `POST https://graph.microsoft.com/v1.0/sites/{site-id}/permissions` with
   `{"roles": ["read"], "grantedToIdentities": [{"application": {"id": "<client id>"}}]}`.
3. **Settings for the sync:** the site ID and the library's name (or its
   drive ID), and a public HTTPS URL for the notification endpoint
   (`pm-advisor-sync webhook`) with a random `PM_ADVISOR_GRAPH_CLIENT_STATE`
   secret. Without the endpoint the sync polls instead (`--poll-minutes`).

Then: `pm-advisor-sync subscribe`, a backfill of the first 100 files, a look
at the review rate and the review queue, and the rest of the backfill.

## Choices worth knowing

- **Service Bus Standard** has no private endpoint; it is locked to Entra ID
  instead (`disableLocalAuth`). Set `serviceBusSku` to `Premium` for a private
  endpoint, at a much higher monthly cost.
- **Immutability.** The raw container holds write-once versions, but no
  retention period is set or locked yet. Pick one with your records policy.
- **Postgres size.** Burstable B2s is enough for the sample and the first
  1,000 documents. Move to General Purpose before the pilot if the chatbot is
  slow under load.
- **Role IDs** are in `modules/roles.bicep`, taken from Microsoft's built-in
  roles reference.
