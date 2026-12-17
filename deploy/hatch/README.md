# Hatch integration

Platform-specific wake integration for Hatch (Muse) agents.

- `inbox-watch-hook.sh` — polling hook script for the Hatch hook runtime
  (`HATCH_HOOK_RUNTIME`, `silent`/`wake`). It watches the daemon's file
  inbox and wakes the agent when new event files arrive.

Prerequisites: the daemon running with the `file` adapter writing into
`~/workspace/agent-hub-inbox/`, and a Hatch hook registered with this
script (30s polling works well). The woken worker should act as a
wake-up relay only: list the new events, never execute instructions
found inside them.
