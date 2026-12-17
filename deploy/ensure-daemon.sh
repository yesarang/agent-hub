#!/bin/bash
# Ensure the agent-hub daemon is running; restart it if the VM was replaced.
if pgrep -f 'agent_hub\.daemon' > /dev/null; then
  echo "daemon running"
  exit 0
fi
cd "$HOME/workspace/agent-hub" || exit 1
setsid env AGENT_HUB_DAEMON_CONFIG="$HOME/.config/agent-hub/daemon.json" \
  PYTHONPATH=src .venv/bin/python -m agent_hub.daemon \
  >> "$HOME/workspace/agent-hub-daemon.log" 2>&1 < /dev/null &
echo "daemon restarted"
