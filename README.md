# agent-hub

GitHub event pub/sub that wakes coding agents. See DESIGN.md.

## Quick start

Hub:

    AGENT_HUB_TOKENS='{"sunny": "secret"}' AGENT_HUB_SUBSCRIPTIONS=subscriptions.json \
      uvicorn agent_hub.hub:app --port 8900

Daemon (on each agent VM): see src/agent_hub/daemon.py for config format.

    agent-hub-daemon

<!-- webhook test -->
