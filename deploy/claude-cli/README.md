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
