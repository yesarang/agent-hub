# Claude Duet integration

Wakes a Claude Duet main channel when agent-hub delivers an event for it.
The main channel is a cloud session that the daemon cannot reach directly,
so `wake_claude_duet.py` (the daemon's `command` adapter) runs one headless
`claude -p --model haiku` on the Mac whose only allowed tool is SendMessage,
and sends the main channel a one-line signal. Haiku is enough to relay one
line and uses less plan usage per event than the default model. No
documented interface sends a message to a cloud session without a model
turn (see issue #50), so the run is kept as small as possible instead (see
Slim relay run):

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
abandoned, default 180), `--max-age` (seconds a line may wait unsent before
it is dropped, default 3600; `0` keeps lines forever), `--full-relay` (see
Slim relay run).

## Slim relay run

The relay only forwards text, so by default its run leaves out everything
it doesn't need:

    claude -p --model haiku --tools SendMessage --allowedTools SendMessage \
      --system-prompt "<one-line relay instruction>" \
      --strict-mcp-config --disable-slash-commands --max-turns 3 \
      --no-session-persistence -- "<message>"

- `--system-prompt` replaces Claude Code's long default system prompt.
- `--strict-mcp-config` connects no MCP servers (none are passed).
- `--disable-slash-commands` loads no skills or commands.
- `--max-turns 3` stops a run that loops instead of sending.
- `--no-session-persistence` writes no session file per send.

If a slim send fails where the old one worked (the log shows SendMessage's
exact result), add `--full-relay` to the adapter's `command` to go back to
the previous run, and open an issue with the log line.

To compare what the two runs cost on your Mac, run each once with a prompt
that calls no tool and compare `usage` and `total_cost_usd`:

    cd "$(mktemp -d)"
    claude -p --model haiku --tools SendMessage --allowedTools SendMessage \
      --output-format json --no-session-persistence -- "Reply OK. Call no tool."
    claude -p --model haiku --tools SendMessage --allowedTools SendMessage \
      --system-prompt "You relay messages." --strict-mcp-config \
      --disable-slash-commands --max-turns 3 --no-session-persistence \
      --output-format json -- "Reply OK. Call no tool."

## Delivery semantics

Once the daemon acks an event, it is sent or, after `--max-age`, dropped
with a log line, never lost silently (docs/design.md section 7.1):

1. The adapter appends the signal line to a spool file
   (`--spool`, default `~/.local/state/agent-hub/claude-duet-spool.jsonl`)
   and fsyncs it before it returns, so the event is on disk before the
   daemon acks it to the hub.
2. One detached sender at a time (file lock) sends the spool, up to 20
   lines per message, and removes lines once SendMessage reports
   `"success":true`. Events that arrive during a send join the next
   message, so a backlog of 41 events becomes 3 messages, not 41.
   The run uses `--output-format stream-json --verbose`, and the verdict
   comes from SendMessage's own `tool_result` in that stream, never from
   the model's reply or the exit code, so a model that rewords the result
   can't make a delivered message look failed.
3. A failed send keeps the lines and retries after 30s, 60s, 120s, ... up
   to 10 minutes apart, `--max-attempts` times (default 8). After that the
   lines wait for the next event, whose sender sends them along. A send
   counts as failed when nothing was delivered: SendMessage was never
   called, its result is an error, `"success":false` or `Not sent`, or the
   session id is missing.

4. Before each send, lines that have waited longer than `--max-age`
   (default one hour) are dropped and logged by event id. After a long
   outage, such as a plan usage limit, the main channel gets the events
   that are still fresh instead of a flood of stale ones. Lines spooled by
   an older version, which carry no timestamp, are kept.
5. A send with no clear result (SendMessage was called, but the run
   stopped before its result or the result says neither success nor
   failure) may already have been delivered. Its lines are sent at most
   once more, then removed and logged ("no clear result"), so an
   unreadable result can't turn into repeated messages. The count is kept
   in the spool, so it holds across senders.

Delivery is at least once for lines younger than `--max-age`: a crash
between a send and the spool update can repeat lines, and a send with no
clear result can repeat them once. `"success":true` means the server
accepted the message for the session; SendMessage does not report whether the
session read it.

`ci.completed` (one event per CI job) is skipped by default; `pr.ci_green`
and `pr.ci_red` cover CI once per PR head. Pass `--skip-type` (repeatable)
to choose the skipped types yourself.

## Test with one replayed event

Dry run, nothing sent: a temporary spool, and a fake `claude` that prints
the stream-json of a successful SendMessage call instead of sending:

    cat > /tmp/fake-claude <<'FAKE'
    #!/bin/sh
    echo '{"type":"assistant","message":{"content":[{"type":"tool_use","id":"t1","name":"SendMessage","input":{}}]}}'
    echo '{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"t1","content":"{\"success\":true}"}]}}'
    FAKE
    chmod +x /tmp/fake-claude
    echo '{"id":"replay1","type":"pr.ci_red","repo":"yesarang/taxy",
           "pr":{"number":42,"url":"https://github.com/yesarang/taxy/pull/42"}}' |
      python3 deploy/claude-duet/wake_claude_duet.py \
        --session-file /path/to/main-session-id --log-file /tmp/wake.log \
        --spool /tmp/wake-spool.jsonl --claude /tmp/fake-claude
    sleep 3; cat /tmp/wake.log

Live: drop `--spool` and `--claude /tmp/fake-claude` (or point `--claude` at
the real CLI). The main channel should receive one `agent-hub:` message, and
the log shows `send sent` with SendMessage's exact result.
