#!/usr/bin/env bash
# Install the agent-hub daemon as a systemd user service so it survives
# crashes and restarts, and starts again after the machine/VM is replaced
# (re-run this script once on the new machine; it is idempotent).
#
# Usage: deploy/daemon/install-daemon.sh [daemon-config.json]
#   daemon-config.json defaults to ~/.config/agent-hub/daemon.json
# The daemon binary is taken from this repo's .venv if present, else PATH.
set -euo pipefail

repo_root="$(cd "$(dirname "$0")/../.." && pwd)"
config="${1:-$HOME/.config/agent-hub/daemon.json}"

if [ ! -f "$config" ]; then
  echo "daemon config not found: $config" >&2
  echo "create it first (see src/agent_hub/daemon.py for the format)" >&2
  exit 1
fi

if [ -x "$repo_root/.venv/bin/agent-hub-daemon" ]; then
  daemon_bin="$repo_root/.venv/bin/agent-hub-daemon"
elif command -v agent-hub-daemon >/dev/null 2>&1; then
  daemon_bin="$(command -v agent-hub-daemon)"
else
  echo "agent-hub-daemon not found; install the package or create $repo_root/.venv" >&2
  exit 1
fi

unit_dir="$HOME/.config/systemd/user"
mkdir -p "$unit_dir"
sed \
  -e "s|^ExecStart=.*|ExecStart=$daemon_bin|" \
  -e "s|^Environment=AGENT_HUB_DAEMON_CONFIG=.*|Environment=AGENT_HUB_DAEMON_CONFIG=$config|" \
  "$repo_root/deploy/daemon/agent-hub-daemon.service" > "$unit_dir/agent-hub-daemon.service"

systemctl --user daemon-reload
systemctl --user enable --now agent-hub-daemon.service
echo "installed and started agent-hub-daemon.service"
echo "logs: journalctl --user -u agent-hub-daemon -f"
