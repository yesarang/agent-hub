# agent-hub

GitHub event pub/sub that wakes coding agents. See docs/design.md.

## Quick start

Hub:

    AGENT_HUB_TOKENS='{"sunny": "secret"}' AGENT_HUB_SUBSCRIPTIONS=subscriptions.json \
      uvicorn agent_hub.hub:app --port 8900

Daemon (on each agent VM): see src/agent_hub/daemon.py for config format.

    agent-hub-daemon

Run it as a systemd user service so it restarts after crashes and machine
replacement (re-run the installer once on a new machine; it is idempotent).
The hub keeps unacked events, so anything that arrives while the daemon is
down is replayed on reconnect.

    deploy/daemon/install-daemon.sh ~/.config/agent-hub/daemon.json

Each hub needs its own GitHub App with the hub's webhook URL;
`agent-hub-app-setup` creates one from a manifest (see
deploy/github-app/README.md).

Operator commands (updating the hub, checking the subscription file,
delegated tokens) are in docs/operations.md.

Platform integrations live in `deploy/<platform>/` (for example `deploy/hatch/`); shared daemon files are in `deploy/daemon/`.
