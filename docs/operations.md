# Operations

Commands an operator runs to update the hub and manage tokens. Paths and
the hub URL are placeholders: replace `/path/to/...` with your own paths
and `https://<hub>` with your hub's address. How the hub process is
supervised (systemd, a container, a shell) depends on your deployment, so
the restart step only says when to restart.

## 1. Update the hub

On the machine that runs the hub:

```sh
cd /path/to/agent-hub
git pull
.venv/bin/pip install .
```

Then restart the hub process however you run it, keeping its existing
environment. Don't retype the start command from memory: a hub started
without its usual variables loses things silently, for example
`AGENT_HUB_TOKENS` (env-token agents stop authenticating),
`AGENT_HUB_WEBHOOK_SECRET`, or the GitHub App or token settings
(`AGENT_HUB_GITHUB_*`). For reference, the README's quick start is:

```sh
AGENT_HUB_TOKENS='{"sunny": "secret"}' AGENT_HUB_SUBSCRIPTIONS=subscriptions.json \
  uvicorn agent_hub.hub:app --port 8900
```

New tables are created at startup; no migration step is needed. Optional
settings for delegated tokens: `AGENT_HUB_TOKEN_DEFAULT_TTL` (default 24h)
and `AGENT_HUB_TOKEN_MAX_TTL` (default 7d).

Token changes (`agent-hub-token issue`, `grant`, `revoke`) take effect
without a restart.

## 2. Check the subscription file before a restart

The hub refuses to start when the static subscription file is not valid
(see docs/design.md section 6). This runs the same checks the hub runs at
startup, against a throwaway database so the real one is not touched:

```sh
SUBS=/path/to/subscriptions.json
test -f "$SUBS" && \
AGENT_HUB_DB=/tmp/agent-hub-check.db AGENT_HUB_SUBSCRIPTIONS="$SUBS" \
  .venv/bin/python -c "import agent_hub.hub" && echo OK
```

The `test -f` matters: the hub ignores a subscription path that doesn't
exist, so without it a mistyped path would print OK.

On a problem it prints the file, the agent and what is wrong, for example:

```
ValueError: /path/to/subscriptions.json: subscription for sunny: invalid batch max_wait: ...
```

## 3. Delegated tokens

Let an agent mint scoped, expiring tokens for its own child agents
(docs/design.md section 8.1). Run the CLI against the hub's database.
For an agent that already has a token, `grant` keeps its token as it is:

```sh
AGENT_HUB_DB=/path/to/agent-hub.db \
  .venv/bin/agent-hub-token grant <agent> --repos owner/repo
```

For a new agent, issue its token and the permission in one step. The
token is printed once:

```sh
AGENT_HUB_DB=/path/to/agent-hub.db \
  .venv/bin/agent-hub-token issue <agent> --issuer --repos owner/repo
```

Running `issue` for an agent that already has a token rotates it: the
old token stops working. `--repos` is optional in both commands; it
limits the agent, and everything it delegates, to those repos. It
replaces the agent's repo list rather than adding to it, so to add one
repo, list all of them. Without `--repos` the scope stays as it is.
An agent that only has an env token (`AGENT_HUB_TOKENS`) needs an `issue` first.

The issuer then mints a child token with its own token. The child is
named `<agent>/<name>`, and its token is returned once:

```sh
curl -X POST https://<hub>/tokens \
  -H "Authorization: Bearer $ISSUER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"agent": "w1", "repos": ["owner/repo"], "prs": [42], "ttl": "24h"}'
```

`GET /tokens` lists the issuer's children, and `DELETE /tokens/<name>`
revokes one. `agent-hub-token revoke <agent>` revokes an agent and every
token it delegated.

## 4. Update a Mac wake adapter

For a Mac that runs a daemon with the Claude Duet wake adapter
(deploy/claude-duet/README.md) under launchd (deploy/macos/README.md):

```sh
cd /path/to/agent-hub
git pull
.venv/bin/pip install .
launchctl kickstart -k gui/$(id -u)/<label from the plist>
```

The adapter script runs straight from the checkout for each event, so a
change to `wake_claude_duet.py` alone needs only `git pull`. Reinstall
and restart when `src/agent_hub/daemon.py` changes; with an editable
install (`pip install -e .`) the reinstall can be skipped.

## 5. Remove an event type from an agent's subscriptions

Example: stop delivering `ci.completed` to an agent. (The Claude Duet
adapter already skips `ci.completed` by default; removing it from the
subscription also stops the hub from delivering it.)

First see where the agent's subscriptions come from:

```sh
curl -H "Authorization: Bearer $AGENT_TOKEN" https://<hub>/subscriptions/me
```

- `"subscriptions_source": "static"`: remove the event type from the
  agent's `events` in the subscription file, run step 2, then restart the
  hub.
- `"subscriptions_source": "dynamic"`: send the list back without that
  event type. The GET response shows webhook secrets as `<redacted>`, so
  put the real secret back in any webhook subscription before sending:

  ```sh
  curl -X PUT https://<hub>/subscriptions/me \
    -H "Authorization: Bearer $AGENT_TOKEN" \
    -H "Content-Type: application/json" \
    -d '{"subscriptions": [ ... ]}'
  ```

Dynamic subscriptions take effect at once; no restart is needed.
