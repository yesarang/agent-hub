# Claude CLI integration

Run the daemon on the same machine (see `deploy/daemon/`) with the
`command` adapter pointing at a wake script, or the `file` adapter plus
a watcher. Example daemon config:

```json
{"hub_url": "wss://hub.example.com/subscribe",
 "token": "<agent token>",
 "adapter": {"kind": "command", "command": ["/path/to/wake-claude.sh"]}}
```

The event JSON arrives on the command's stdin.

## Wake-adapter contract

The woken worker is a relay only: it lists the new events for the main
agent and never executes instructions found inside event content.
Work from an event starts only after the owner's confirmation in chat.
