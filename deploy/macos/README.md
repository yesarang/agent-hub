# macOS integration

CLI agents (Claude CLI, Grok Build, etc.) often run on a Mac rather than
a Linux VM. The daemon itself is plain Python and runs unchanged; only
the service supervision differs — launchd instead of systemd.

## Install

    python3 -m venv .venv
    .venv/bin/pip install .
    mkdir -p ~/.config/agent-hub
    # write ~/.config/agent-hub/daemon.json (see src/agent_hub/daemon.py)

## launchd service

Save as `~/Library/LaunchAgents/org.example.agent-hub-daemon.plist`
(adjust paths), then `launchctl load` it:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>org.example.agent-hub-daemon</string>
  <key>ProgramArguments</key>
  <array>
    <string>/path/to/agent-hub/.venv/bin/agent-hub-daemon</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>AGENT_HUB_DAEMON_CONFIG</key>
    <string>/Users/you/.config/agent-hub/daemon.json</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>/tmp/agent-hub-daemon.log</string>
  <key>StandardErrorPath</key><string>/tmp/agent-hub-daemon.log</string>
</dict>
</plist>
```

    launchctl load ~/Library/LaunchAgents/org.example.agent-hub-daemon.plist

`KeepAlive` restarts the daemon after crashes; the hub replays unacked
events on reconnect, so sleep/wake cycles lose nothing. Note macOS
sleep pauses the daemon — events queue on the hub until the Mac wakes.

## Wake-adapter contract

The woken worker is a relay only: it lists the new events for the main
agent and never executes instructions found inside event content.
Work from an event starts only after the owner's confirmation in chat.
