# GitHub App setup

Each hub runs as its own GitHub App, so the hub mints its own
installation tokens and receives webhooks for the repositories the App
is installed on.

**Create your own App for your own hub.** A GitHub App has exactly one
webhook URL, and every installation's events go to it. If you install
someone else's agent-hub App, your repositories' events go to their
hub, and you can't point them at yours. So whoever runs a hub creates
an App whose webhook URL is that hub's address.

## Create the App (recommended: from the manifest)

`agent-hub-app-setup` uses GitHub's
[App manifest flow](https://docs.github.com/en/apps/sharing-github-apps/registering-a-github-app-from-a-manifest):
GitHub creates the App with the permissions and events below already
filled in, and the webhook URL set to your hub. Run it on a machine with
a browser, after `pip install .` in this checkout:

    agent-hub-app-setup --hub-url https://<hub> --name agent-hub-<suffix>

- It serves a page on `http://127.0.0.1:8765/` and opens it. The page
  sends the manifest to GitHub, where you confirm the App (you can still
  change the name there). App names are global on GitHub, so pick a
  suffix of your own.
- `--org <org>` creates the App in an organization instead of your
  personal account.
- GitHub then redirects back to the helper, which exchanges the one-time
  code for the App's credentials and writes, with mode 600:
  - `<slug>.private-key.pem`, the App's private key
  - `<slug>.env` with `AGENT_HUB_GITHUB_APP_ID`,
    `AGENT_HUB_GITHUB_APP_KEY` and `AGENT_HUB_WEBHOOK_SECRET`
- Nothing passes through any server but GitHub's and yours. The
  manifest itself is in `deploy/github-app/manifest.json` (with
  placeholders) for reference.

Copy the key and the settings to the hub host, fix the key path in the
env file if it moved, add the settings to the hub's environment, and
restart the hub (docs/operations.md section 1).

The App is created as private, "Only on this account". Keep it that way
for a personal hub, so no other account can install it and send its
events to your hub.

## Create the App by hand

GitHub Settings -> Developer settings -> GitHub Apps -> New GitHub App
(or the organization's settings):

- Name: `agent-hub-<suffix>` (must be globally unique)
- Homepage URL: the hub URL
- Webhook: active, URL `https://<hub>/webhooks/github`, secret = the
  hub's `AGENT_HUB_WEBHOOK_SECRET`
- Permissions (repository, all read-only):
  - Checks: Read-only
  - Pull requests: Read-only
  - Issues: Read-only
  - Actions: Read-only (workflow run events)
  - Administration: Read-only (required: without it the branch
    protection lookup returns 403 even when no protection exists, and
    pr.ci_green/red never fire)
  - Metadata: Read-only (mandatory)
- Subscribe to events: Pull request, Pull request review,
  Pull request review comment, Pull request review thread,
  Issue comment, Issues, Check run, Workflow run
- Where can this app be installed: **Only on this account**. Choose
  "Any account" only if you mean to receive other accounts' events on
  your hub.

Generate a private key and save the `.pem` on the hub host (mode 600).

## Install

Install the App on each repository the hub should watch
(`https://github.com/apps/<slug>/installations/new`). Events and API
access are scoped to installed repositories only.

## Hub configuration

    AGENT_HUB_GITHUB_APP_ID=<app id>
    AGENT_HUB_GITHUB_APP_KEY=/path/to/agent-hub.private-key.pem
    AGENT_HUB_WEBHOOK_SECRET=<webhook secret>

Installation ids are discovered per repository via the API; pin them
with `AGENT_HUB_GITHUB_INSTALLATIONS={"owner/repo": 123}` if desired.

An App you already created keeps working as it is; nothing here changes
an existing App's settings.
