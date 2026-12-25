# Sign-in and Simplifier access: connecting the real systems

Step 7 is built and tested against a stand-in Simplifier and the sign-in
headers that Azure Container Apps passes after a Microsoft Entra sign-in. The
real hookup needs details from two teams. Once they arrive it is settings,
not code. This page lists what to ask for and where each answer goes.

## Simplifier

The access service calls the company's Simplifier instance (REST Client API)
as a dedicated read-only service user.

| Setting | Environment variable | Default |
| --- | --- | --- |
| Base URL of the REST Client API | `PM_ADVISOR_SIMPLIFIER_URL` | (required) |
| Service user token | `PM_ADVISOR_SIMPLIFIER_TOKEN` (from Key Vault) | |
| API key | `PM_ADVISOR_SIMPLIFIER_API_KEY` (from Key Vault) | |
| Header names | `..._TOKEN_HEADER`, `..._API_KEY_HEADER` | `SimplifierToken`, `SimplifierApiKey` |
| Assigned projects path | `..._ASSIGNED_PROJECTS_PATH` | `assigned-projects-by-PM/{pmId}` |
| Project access path | `..._PROJECT_ACCESS_PATH` | `user-have-access-to-project/{projectId}` |
| Login to pmId lookup path | `..._PM_ID_LOOKUP_PATH` | none (see `--pm-id`) |
| Field names, if answers are objects | `..._PROJECT_FIELD`, `..._PM_FIELD` | tries `projectId`, `pmId` and a few others |
| Timeout | `..._TIMEOUT_S` | 3 seconds |

How a login becomes a pmId is chosen with `--pm-id`: `endpoint` (Simplifier's
lookup endpoint), `table` (a `login,pm_id` CSV they export), or `same` (the
pmId is the login itself).

First check once the details arrive:

```bash
pm-advisor-access check --pm-id endpoint --login a.real.pm@company.com
```

It prints the projects that person gets and whether each project's PDFs
would open.

### Questions to send the Simplifier team

1. How does a person's Entra login or email map to the pmId that
   `assigned-projects-by-PM/{pmId}` expects? Is there an endpoint that takes
   a login or email and returns the pmId, or is the pmId the login itself?
2. Is there an endpoint that lists all projects, with project number and
   name?
3. What exactly do `assigned-projects-by-PM/{pmId}` and
   `user-have-access-to-project/{projectId}` return? A sample response for
   each would settle it (a list of IDs, or objects, and which field holds
   the project number or the pmId).
4. What is the base URL of our instance's REST Client API, and which headers
   carry the token and the API key?
5. Can you create a read-only service user for the PM advisor, with only
   these read endpoints, and give it a token and an API key? We'll keep both
   in Azure Key Vault.
6. Do executives and other non-PM roles appear in the same mapping table?
7. When the mapping table changes, could Simplifier call our refresh
   endpoint (`POST /access/refresh` with a bearer token, body
   `{"login": "..."}`) so removals take effect at once instead of within
   15 minutes?
8. Roughly how often is Simplifier down or slow, and for how long? The
   chatbot keeps answering from each PM's last saved list for up to 8 hours.

## Microsoft Entra sign-in

The chat page runs as a Container App with built-in authentication ("Easy
Auth"). Azure does the Microsoft sign-in, turns away anyone who isn't
signed in, and passes the signed-in user to the app. The app reads the login
from the token's `preferred_username` (or UPN or email) claim and checks the
tenant ID.

What the Microsoft 365 (Entra) admin sets up:

- An app registration, single tenant (this company only), for example
  "PM advisor chat".
- Redirect URI (Web): `https://<chat app address>/.auth/login/aad/callback`.
- ID tokens enabled; delegated `User.Read` (Microsoft Graph) only. No other
  API permissions.
- A client secret (or a certificate), stored in Key Vault.
- Optional: "Assignment required" on the enterprise application, with a group
  of PMs and executives assigned, so only they can sign in at all. Simplifier
  still decides which projects each sees.

Then, on the Container App (or in the portal: Authentication, Add identity
provider, Microsoft):

```bash
az containerapp auth microsoft update -g <rg> -n <chat app> \
    --client-id <application id> --client-secret <secret> --tenant-id <tenant id> --yes
az containerapp auth update -g <rg> -n <chat app> --unauthenticated-client-action RedirectToLoginPage
```

and the app runs with:

```bash
pm-advisor-web serve --host 0.0.0.0 --sign-in easy-auth --tenant-id <tenant id> --pm-id endpoint \
    --chatbot-dsn <chatbot login> --access-dsn <access login> --pdf-root <PDF folder>
```

with `PM_ADVISOR_WEB_SECRET` (32+ random characters, the same on every
replica, from Key Vault) and, for Simplifier's refresh call,
`PM_ADVISOR_ACCESS_REFRESH_TOKEN`.

### Questions to send the Microsoft 365 admin

1. Can you create a single-tenant Entra app registration for the PM advisor
   chat page, with the redirect URI above, ID tokens on and only the
   `User.Read` permission? We need its application (client) ID, the tenant
   ID and a client secret or certificate placed in our Key Vault.
2. Should sign-in be limited to a group (assignment required on the
   enterprise application)? If so, which group holds the PMs and executives?
3. Is the Entra login (UPN) the same as each person's email, and the same
   value Simplifier holds for them? If not, which claim should we match on?
4. Should the chat page be reachable only on the company network (or VPN),
   or from anywhere after sign-in? The Container Apps environment is
   internal-only today.
5. Any Conditional Access rules (managed devices, MFA) that should apply to
   this app?

## Still to do once the details arrive

- Point the page at Blob Storage copies of the PDFs (step 8) and turn the
  5-minute link into a user-delegation SAS URL.
- Add the chat Container App, its image and its auth settings to the Bicep
  templates (left out of step 7 so it doesn't collide with step 8's
  infrastructure changes).
- The done line on the real systems: a real PM signs in, sees only their
  Simplifier projects, and with Simplifier unreachable the chat keeps
  answering from the saved list, then stops after 8 hours.
