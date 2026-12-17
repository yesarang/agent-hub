# Daemon deployment

Shared files for running the agent-hub daemon on an agent VM:

- `agent-hub-daemon.service` — systemd user unit
- `install-daemon.sh` — install/refresh the unit (idempotent)
- `ensure-daemon.sh` — restart the daemon if it is not running
  (for platforms where the VM is replaced periodically; run it from a
  scheduler that survives replacement)

    deploy/daemon/install-daemon.sh ~/.config/agent-hub/daemon.json
