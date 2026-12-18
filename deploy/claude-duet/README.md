# Claude Duet integration

Wakes a Claude Duet main channel when agent-hub delivers an event for it.
The main channel is a cloud session that the daemon cannot reach directly,
so `wake_claude_duet.py` (the daemon's `command` adapter) runs one headless
`claude -p --model haiku` on the Mac whose only allowed tool is SendMessage,
and sends the main channel a one-line signal. Haiku is enough to relay one
line and uses less plan usage per event than the default model:

    agent-hub: pr.ci_red yesarang/taxy#42 https://github.com/yesarang/taxy/pull/42

The signal is relay-only (see `deploy/macos/README.md`). It carries the
event type, repo, number and URL, each checked against a strict pattern, and
never titles, bodies or comments. The main channel reads GitHub itself before
it acts. Headless senders show up as "unknown" in the main channel, so the
`agent-hub:` prefix is what identifies these messages.

## Session id file

The main channel's session id changes whenever its session is replaced. The
main channel writes the current id (one line, for example
`cse_01ABC...`) to a file on the Mac. The script reads that file for every
event when it sends. If the file is missing, empty or holds no valid id,
the event stays in the spool and is sent once a valid id appears (see
Delivery semantics).

## Setup

1. **Hub:** issue a token for a new agent and give it subscriptions. For
   example, the agent `claude-duet` in the hub's subscriptions file:

       agent-hub-token issue claude-duet

   ```json
   "claude-duet": [
     {"name": "issues", "events": ["issue.opened", "issue.comment"],
      "filter": {}, "delivery": "immediate"},
     {"name": "prs", "events": ["pr.ci_green", "pr.ci_red", "pr.review",
                                "pr.comment", "pr.merged"],
      "filter": {}, "delivery": "immediate"}
   ]
   ```

2. **Mac:** install the daemon (see `deploy/macos/README.md`) and give this
   agent its own config, for example `~/.config/agent-hub/claude-duet.json`.
   Use absolute paths: launchd starts with a minimal `PATH`.

   ```json
   {"hub_url": "wss://hub.example.com/subscribe",
    "token_file": "/Users/you/.config/agent-hub/claude-duet-token.txt",
    "adapter": {"kind": "command", "command": [
      "/usr/bin/python3",
      "/path/to/agent-hub/deploy/claude-duet/wake_claude_duet.py",
      "--session-file", "/path/to/main-session-id",
      "--claude", "/opt/homebrew/bin/claude"]}}
   ```

   `token_file` keeps the token out of the config: put the token alone in
   that file and `chmod 600` it (the daemon warns if others can read it).
   A relative `token_file` is resolved against the config file's folder.
   `"token": "<token>"` inline still works.

   Run it as its own launchd job (a second plist with its own `Label` and
   `AGENT_HUB_DAEMON_CONFIG`), separate from any other agent's daemon on the
   same Mac, so a restart of one never touches the other.

Options: `--log-file` (default
`~/.local/state/agent-hub/claude-duet-wake.log`), `--cwd` (working directory
for the headless run, default `$HOME`), `--timeout` (seconds before a send is
abandoned, default 180).

## Delivery semantics

No event is dropped once the daemon acks it (docs/design.md section 7.1):

1. The adapter appends the signal line to a spool file
   (`--spool`, default `~/.local/state/agent-hub/claude-duet-spool.jsonl`)
   and fsyncs it before it returns, so the event is on disk before the
   daemon acks it to the hub.
2. One detached sender at a time (file lock) sends the spool, up to 20
   lines per message, and removes lines only after SendMessage reports
   `"success":true`. Events that arrive during a send join the next
   message, so a backlog of 41 events becomes 3 messages, not 41.
3. A failed send (non-zero exit, no `"success":true`, timeout, missing
   session id) keeps the lines and retries after 30s, 60s, 120s, ... up to
   10 minutes apart, `--max-attempts` times (default 8). After that the
   lines wait for the next event, whose sender sends them along.

Delivery is at least once: a crash between a send and the spool update can
repeat lines, never drop them. `"success":true` means the server accepted
the message for the session; SendMessage does not report whether the
session read it.

`ci.completed` (one event per CI job) is skipped by default; `pr.ci_green`
and `pr.ci_red` cover CI once per PR head. Pass `--skip-type` (repeatable)
to choose the skipped types yourself.

## Test with one replayed event

Dry run, nothing sent: a temporary spool, and a fake `claude` that reports
success instead of sending:

    printf '#!/bin/sh\necho %s\n' "'{\"success\":true}'" > /tmp/fake-claude
    chmod +x /tmp/fake-claude
    echo '{"id":"replay1","type":"pr.ci_red","repo":"yesarang/taxy",
           "pr":{"number":42,"url":"https://github.com/yesarang/taxy/pull/42"}}' |
      python3 deploy/claude-duet/wake_claude_duet.py \
        --session-file /path/to/main-session-id --log-file /tmp/wake.log \
        --spool /tmp/wake-spool.jsonl --claude /tmp/fake-claude
    sleep 3; cat /tmp/wake.log

Live: drop `--spool` and `--claude /tmp/fake-claude` (or point `--claude` at
the real CLI). The main channel should receive one `agent-hub:` message, and
the log shows SendMessage's exact result.
