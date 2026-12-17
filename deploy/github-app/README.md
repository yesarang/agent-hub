# GitHub App setup

Register agent-hub as its own GitHub App so the hub mints its own
installation tokens and receives webhooks per installed repository.

## Create the app

GitHub Settings -> Developer settings -> GitHub Apps -> New GitHub App:

- Name: `agent-hub` (must be globally unique; add a suffix if taken)
- Homepage URL: the hub URL
- Webhook: active, URL `https://<hub>/webhooks/github`, secret = the
  hub's `AGENT_HUB_WEBHOOK_SECRET`
- Permissions (repository, all read-only):
  - Checks: Read-only
  - Pull requests: Read-only
  - Issues: Read-only
  - Actions: Read-only (workflow run events)
  - Administration: Read-only (optional; only needed when the base
    branch has branch protection with required checks. Without it,
    every reported check counts as required.)
  - Metadata: Read-only (mandatory)
- Subscribe to events: Pull request, Pull request review,
  Pull request review comment, Pull request review thread,
  Issue comment, Issues, Check run, Workflow run
- Where can this app be installed: Any account

Generate a private key and save the `.pem` on the hub host (mode 600).

## Install

Install the app on each repository the hub should watch. Events and
API access are scoped to installed repositories only.

## Hub configuration

    AGENT_HUB_GITHUB_APP_ID=<app id>
    AGENT_HUB_GITHUB_APP_KEY=/path/to/agent-hub.private-key.pem

Installation ids are discovered per repository via the API; pin them
with `AGENT_HUB_GITHUB_INSTALLATIONS={"owner/repo": 123}` if desired.
