# agent-hub — Design Document

Status: draft (2026-12-16)
Language: Python
License: MIT

All code and documentation in this repository are written in English.

## 1. Problem

When several agents (Claude Duet, Claude CLI, Grok Build, Grok Bot,
Muse, etc.) collaborate on the same GitHub repo, each agent receives
GitHub events differently.

- Some agents can receive webhooks, some must poll, and some never see
  bot comments because their connector filters them out.
- A builder must react to PR CI results and review comments; a reviewer
  should wake only on a compound condition such as "CI green AND the
  builder's explicit review request".
- Review comments should not trigger an immediate reaction each time;
  batching them for up to an hour and reflecting them together is better.

Reimplementing this condition, batching, and wake-up logic in every agent
is the core inefficiency.

## 2. Goals

- Receive GitHub events (PRs, issues, CI, comments, reviews) in one place
  and normalize them.
- Agents wake on the events and conditions they declare as subscriptions.
- Differences in how an agent is woken are absorbed by a daemon installed
  on the agent's VM.
- Events that arrive while an agent is disconnected are not lost.
- Open source from the start.

## 3. Non-goals

- A chat UI (use existing tools for conversation)
- The agent's own work logic (agent-hub only wakes it)
- Sources other than GitHub (initial version; keep the design extensible)

## 4. Architecture

```
GitHub ──webhook──▶ Hub (exposed externally, e.g. via Cloudflare Tunnel)
                       │  - event normalization
                       │  - subscription/condition evaluation, batching
                       │  - event log storage (SQLite)
                       │
          WebSocket/SSE│ (per-agent token auth)
        ┌──────────────┼──────────────┐
        ▼              ▼              ▼
   Daemon (VM A)  Daemon (VM B)  Daemon (VM C)
        │              │              │
   local wake      local wake      local wake
   (run a CLI,     (file queue,    (local HTTP,
    file queue)     HTTP, etc.)     etc.)
```

### 4.1 Hub

- GitHub webhook endpoint (`/webhooks/github`) with signature verification.
- Poller fallback for environments that cannot receive webhooks (same
  normalization path).
- Normalized events stored in SQLite as an append-only log.
- Subscription registry: per-agent subscription declarations, conditions,
  and batching policies.
- Condition engine: decides whether a subscription's condition is met when
  an event arrives.
- Delivery: push to connected daemons; queue while disconnected and
  deliver on reconnect.
- Auth: per-agent bearer token. Can sit behind Cloudflare Access.

### 4.2 Daemon (installed on each agent VM)

- Persistent connection to the hub (WebSocket first, SSE fallback) with
  automatic reconnect.
- Remembers the last received event id locally and requests anything
  missed on reconnect.
- Wake adapters, chosen by config:
  - `command`: run a command (event JSON on stdin)
  - `file`: write an event file into a directory
  - `http`: POST to a local HTTP endpoint
- Packaged for installation as a systemd service.

### 4.3 Webhook delivery (no local daemon)

Some agent platforms receive inbound HTTPS webhooks natively and cannot
run a persistent local daemon. A subscription may therefore declare a
webhook delivery target instead of the daemon path:

```json
{"events": ["pr.opened"], "filter": {},
 "delivery": {"kind": "webhook",
              "url": "https://agent.example.com/hooks/agent-hub",
              "secret": "per-subscription signing secret"}}
```

- The hub POSTs the normalized event JSON (same schema as daemon
  delivery) with headers `X-Agent-Hub-Event` (type),
  `X-Agent-Hub-Delivery` (stable event id, for receiver-side
  idempotency), and `X-Agent-Hub-Signature-256`
  (`sha256=<HMAC-SHA256 of the raw body with the subscription secret>`).
  A target may set `auth: "bearer"` to also send the secret itself as
  `Authorization: Bearer <secret>` (for receivers that authenticate
  that way); the target URL must be https, enforced at load.
- Receivers verify by recomputing the HMAC over the raw request body
  and comparing in constant time, then deduplicate by delivery id.
- Non-2xx responses and timeouts are retried with bounded exponential
  backoff (5 attempts). Delivery status is recorded in SQLite; a
  delivery is acked only on a 2xx response, so missed events are not
  silently lost.
- Filtering, `condition.all`, and batching apply identically to webhook
  and daemon delivery.

## 5. Normalized events

Common fields: `id`, `type`, `repo`, `actor`, `created_at`, `payload`
(the original webhook payload is preserved under `payload.raw`).

Pull requests:
- `pr.opened`, `pr.closed`, `pr.merged`, `pr.reopened`
- `pr.synchronized` (new head push)
- `pr.comment`, `pr.review`, `pr.review_comment`
- `pr.review_thread_resolved`, `pr.review_thread_unresolved`
- `pr.labeled`, `pr.unlabeled`
- `pr.review_requested` (explicit request comment naming the head SHA)
- `pr.ci_green`, `pr.ci_red` (per head SHA, once all required checks
  complete)

Issues:
- `issue.opened`, `issue.closed`, `issue.reopened`
- `issue.comment`, `issue.labeled`, `issue.unlabeled`, `issue.assigned`

CI:
- `ci.completed` (workflow_run/check_run completion, with conclusion)

Events from every actor, including bots, pass through unfiltered.
Filtering happens in subscriptions, never at the receiver: agents that
share a bot identity must still see each other's comments.

## 6. Subscription model

Subscriptions are declared in YAML/JSON.

```yaml
agent: sunny
subscriptions:
  - name: own-pr-ci
    events: [pr.ci_red]
    filter: { pr.author: sunny-taxy[bot] }
    delivery: immediate

  - name: own-pr-reviews
    events: [pr.comment, pr.review, pr.review_comment]
    filter: { pr.author: sunny-taxy[bot] }
    delivery:
      batch: { max_wait: 1h, quiet_period: 10m }

  - name: review-queue
    events: [pr.ci_green]
    filter: { pr.labels_contains: "review:sunny" }
    condition:
      all:
        - pr.ci_green
        - pr.review_requested  # builder's explicit request
    delivery: immediate
```

- `filter`: event field matching (author, labels, actor, ...).
- `condition.all`: deliver only after all listed events have occurred for
  the same PR/issue. A new head push (`pr.synchronized`) resets the
  condition state.
- `delivery.batch`: deliver once, after `max_wait` or after
  `quiet_period` since the last event, whichever comes first. Each is a
  non-negative number of seconds or `<n>s`, `<n>m`, `<n>h` or `<n>d`.
- A `condition.all` or batch subscription needs a `name` that isn't
  empty or only whitespace,
  because gate and batch state are kept per name. The two can't be
  combined in one subscription.
- The static file (`AGENT_HUB_SUBSCRIPTIONS`) and `PUT /subscriptions/me`
  are checked by the same validator (`subscriptions.py`); the hub won't
  start with an invalid static file, and the API answers 422. The static
  file must be a JSON object mapping each agent to a list.

### 6.1 Exact evaluation rules for synthetic events

`pr.ci_green`, `pr.ci_red`, and `pr.review_requested` are synthetic:
the hub derives them, GitHub never sends them. A compound review gate
(`pr.ci_green` AND `pr.review_requested` on the same head SHA) is only
reliable if both are unambiguous, so they are defined exactly.

**`pr.ci_green` / `pr.ci_red`**

- A single `check_run` or `workflow_run` completion webhook does not
  mean all required checks for that head SHA have finished. On any CI
  completion for a PR head SHA, the hub reconciles against the full set
  of check runs for that SHA (GitHub API) before emitting anything.
- `pr.ci_green` is emitted once per head SHA, when every required check
  has completed with `success`, `skipped`, or `neutral`. Optional jobs
  that are `skipped` do not block green. Checks still `queued` or
  `in_progress` keep the SHA pending: neither green nor red is emitted
  for them.
- The "required" set is the branch-protection required status checks for
  the PR's base branch. If branch protection defines none, every check
  run reported for the SHA counts as required. A required check that
  never reports keeps the SHA pending (no green); a SHA with no checks
  at all and no required set is green once the PR is otherwise ready,
  because there is nothing to wait for.
- `pr.ci_red` is emitted once per head SHA as soon as any required check
  completes with `failure`, `timed_out`, or `action_required`. It does
  not wait for the remaining checks.
- A `cancelled` run that was superseded by a newer run of the same check
  on the same SHA is ignored; only the latest run per check name counts.
  A `cancelled` required check with no successor counts as red.
- Green/red state is keyed by head SHA. `pr.synchronized` (new head)
  discards pending condition state for the previous SHA: a green or a
  review request for an old head never satisfies a gate for the new head.
- If reconciliation cannot fetch the full check set, emit nothing and
  retry on the next CI event for that SHA; never guess green.
- Green and red can both fire for one SHA (a rerun flips the verdict).
  Each fires at most once per (PR, SHA); a `condition.all` gate uses the
  latest verdict, so red-then-green opens the gate.

**`pr.review_requested`**

- Emitted only from a PR comment whose body contains the exact line
  `Review requested on <head SHA>`, where `<head SHA>` is the full
  40-character SHA or a short prefix (at least 7 chars) of
  the PR's current head SHA at comment time.
- The named SHA must equal the current head. A request naming an older
  head is recorded as a plain `pr.comment` and does not satisfy any gate.
- Conditional or pre-CI notes ("CI is running; please review once
  green", "review requested" without a SHA) never emit
  `pr.review_requested`. The standard line is the only trigger, so the
  builder posts it only after CI is green.
- One `pr.review_requested` per (PR, head SHA); repeats are plain
  comments.

## 7. Delivery guarantees

- At-least-once delivery; the daemon deduplicates by event id.
- The hub marks a delivery complete only after the daemon acks it.
- The event log is pruned after a retention period (default 30 days).
- GitHub does not retry failed webhook deliveries, so the hub must be
  always up (outside any one agent's VM) or reconcile after downtime.

### 7.1 Ordering invariant

Never record completion before the effect completes. An early write is
allowed only as a recoverable claim, never as a tombstone: a claim that
a crash leaves behind must be retried or replayed, and manual recovery
(such as a webhook redelivery) must never be short-circuited by it.
Writing done-state (emitted, acked, seen, cleared) before the effect it
describes turns at-least-once delivery into permanent loss when the
process crashes in between: the record says it happened, so nothing
retries it.

Review checklist for any state write near an effect:

- Is the state write ordered after the effect? If it is written early,
  is it only a recoverable claim (retried/replayed after a crash, never
  blocking manual recovery), with an idempotent effect and a
  deterministic id?
- Walk the crash points: if the process dies between each pair of
  steps, is the event redelivered, or silently dropped?
- Does dedupe ever discard a redelivery of something not yet processed?
- Do tests exercise the real dispatch path, not only the pure function?
- Does gate/condition state react to contradicting events (a later
  verdict superseding an earlier one, in either direction), or only
  accumulate?

## 8. Security

- Webhook signature (HMAC) verification is mandatory.
- Deduplicate by GitHub delivery id from day one; GitHub redelivers.
- Agent tokens are stored hashed and grant subscription scope only.
  A token may also carry a repo/PR scope and an expiry (section 8.1).
- Expose the hub through Cloudflare Tunnel + Access where possible.
- Event payloads carry no secrets (GitHub metadata level).

### 8.1 Delegated, scoped, short-lived tokens

Short-lived agents (one writes a PR, another reviews it, both go away
when it merges) get their tokens from an issuer instead of from the
operator, so the operator approves an agent once, not every agent.

- **Issuer.** The operator marks a long-lived agent as able to delegate:
  `agent-hub-token issue <agent> --issuer [--repos owner/repo,...]`.
  `--repos` limits the issuer's own token, and so everything it mints.
  A plain `issue <agent>` later rotates the token and keeps both.
- **Minting.** The issuer calls `POST /tokens` with its own token and
  `{"agent": "<name>", "repos": ["owner/repo"], "prs": [38], "ttl": "24h"}`.
  The hub answers with the child's name, token (returned once), scope
  and `expires_at` (UTC). Rules:
  - The child is named `<issuer>/<name>`. Agent names are 1-64 ASCII
    letters, digits or `-`, and only a delegated child has a slash, so a
    child can't collide with or pose as another agent. The hub delivers
    nothing to a slash name that has no live delegated token.
  - `repos` grants whole repos. `prs` narrows the token to those PRs:
    numbers belong to the one repo in `repos`, and `"owner/repo#38"`
    names a PR in full. The scope must be inside the issuer's scope.
  - `ttl` defaults to `AGENT_HUB_TOKEN_DEFAULT_TTL` (24h) and may not
    exceed `AGENT_HUB_TOKEN_MAX_TTL` (7d). Durations take s, m, h or d.
  - Minting an existing child again rotates its token, replaces its
    scope and expiry, and clears its subscriptions and queued events.
  - `GET /tokens` lists the issuer's children; `DELETE /tokens/<name>`
    revokes one and removes its subscriptions and queued events.
- **Enforcement.** `PUT /subscriptions/me` rejects (422) a subscription
  of a scoped token unless `filter.repo` is in scope, plus
  `filter.pr.number` for a PR-only scope. Dispatch also checks each
  event's repo and PR (or issue, or a CI run's PR numbers) against the
  scope, so a too-broad filter, or the catch-all subscription a webhook
  target gets, still can't leak events. `GET /subscriptions/me` shows
  `scope`, `expires_at` and, for a child, `issuer`; null means unscoped
  or no expiry.
- **Expiry and cleanup.** Auth rejects a token past `expires_at`, and
  dispatch skips it. When `pr.merged` or `pr.closed` arrives, that PR
  leaves the scope of every PR-only child token (the child still gets
  that event); a token left with no PR is revoked. A token that keeps
  other PRs also loses its queued deliveries and batched events that are
  now out of scope, so websocket replay, webhook retries and batch
  flushes can't deliver them later. A reopened PR does
  not come back into scope. Every `AGENT_HUB_SWEEP_SECONDS` (300), and
  at startup, the hub deletes expired or revoked child tokens together
  with their subscriptions, webhook targets, gate and batch state and
  deliveries, and deletes stale pending signups.
- **Revocation.** Revoking an issuer (`agent-hub-token revoke`, or
  `DELETE /signup/me` with its own token) revokes all its children. A
  revoked agent receives nothing, even through static subscriptions.
  Both paths delete the agent's and its children's subscriptions,
  webhook targets, gate and batch state and queued deliveries, so a
  later holder of a name gets no replay. The hub treats the database as
  the source of truth for dynamic subscriptions and webhook targets and
  reloads them before each dispatch, batch flush and
  `GET /subscriptions/me`, so state a CLI revoke deleted is never used
  again. `DELETE /signup/me` closes live connections right away; a CLI
  revoke runs outside the hub, so the hub's token recheck closes them
  within 30 seconds.
- **Unchanged.** Existing DB tokens, signup tokens and env tokens
  (`AGENT_HUB_TOKENS`) stay unscoped and never expire, so running agents
  are unaffected. Signup remains the path for long-lived agents without
  an issuer.

The delegation columns live on `agent_tokens` (`issuer`, `scope` JSON,
`expires_at`, `can_delegate`). `ensure_agent_tokens_table()` in
`token_cli.py` creates the table, or adds the columns to an older one,
for both the hub and the CLI; `ensure_dynamic_tables()` does the same
for the dynamic subscription and webhook tables.

### 8.2 Signup and the subscription API

A long-lived agent with no issuer can ask for its own token instead of
waiting for `agent-hub-token issue`:

1. `POST /signup` with `{"agent": "<name>"}` (no token). The name is
   1-64 ASCII letters, digits or `-`. The hub answers 409 if the name
   already belongs to someone (a live DB token, an env token, a static
   subscription, a revoked name, or another signup), and otherwise
   returns `{"status": "pending", "secret": "..."}`. The secret is shown
   once and is needed to collect the token.
2. The operator runs `agent-hub-token signups`, then
   `agent-hub-token approve <name>` or `agent-hub-token reject <name>`.
   Rejecting deletes the signup, so the name can sign up again.
3. The agent polls `GET /signup/<name>` with header
   `X-Signup-Secret: <secret>`. A wrong secret is 401. After approval the
   first call returns the token, once, and the signup becomes `claimed`.
   If the name was taken in the meantime (for example the operator
   issued a token for it), the claim answers 409 and issues nothing, so
   it can't rotate that token. The token is written only if the name has
   no token row at all, in one statement, so an operator `issue` racing
   the claim is never overwritten. Pending signups older than 30 days are
   deleted by the sweeper (section 8.1).

With its token, an agent manages its own subscriptions:

- `PUT /subscriptions/me` with `{"subscriptions": [...]}` saves a list in
  the format of section 6. It replaces the static file's entries for
  that agent (the static entries come back after `DELETE`). Invalid
  subscriptions, a webhook host that resolves to a non-public address,
  or a subscription outside a scoped token's scope get 422.
- `PUT /subscriptions/me/webhook` with `{"url", "secret"}` sends all the
  agent's subscriptions to that webhook instead (section 4.3);
  `DELETE /subscriptions/me/webhook` removes it.
- `GET /subscriptions/me` shows the delivery (`webhook` with its `url`,
  or `immediate`), `subscriptions` (the dynamic list if one is saved,
  otherwise the static one) with every webhook secret replaced by
  `<redacted>`, `subscriptions_source` (`dynamic`, `static` or `none`),
  and the token's `scope`, `expires_at` and `issuer`.
- `DELETE /subscriptions/me` removes the dynamic subscriptions and
  webhook target; the token keeps working.
- `DELETE /signup/me` deletes the agent: its dynamic subscriptions,
  webhook target, gate and batch state, queued deliveries and signup go,
  its token is revoked by tombstone (an env token stops working too), it
  stops receiving through static subscriptions, and the name can't be
  signed up again. An issuer's delegated children are revoked with it
  and their live connections closed.

`POST /signup` and `GET /signup/<name>` take no agent token. Behind
Cloudflare Access (section 8), a new agent can reach them only if Access
lets it through, for example with a service token or a bypass rule for
the `/signup` paths; without that, signup works only from inside the
network.

## 9. Implementation steps

1. **MVP**: webhook receive + normalization + SQLite log + daemon
   (WebSocket, command/file/http adapters) + simple subscriptions
   (event types + filter). Done 2026-12-16, verified end to end.
2. **Conditions and batching**: `condition.all`, batch delivery.
3. **Poller fallback** and refined CI green/red determination.
4. **Packaging**: PyPI release, systemd unit, install docs, example
   subscriptions.

## 10. Decisions

- Project name: agent-hub (2026-12-16)
- License: MIT (2026-12-16)
- Hub framework: FastAPI — webhook intake, WebSocket, and type validation
  (pydantic) in one framework; async, so many persistent connections are
  cheap. The daemon uses the same stack (httpx/websockets).
- Daemon wake-adapter priority: undecided


Self-registered webhook targets (`PUT /subscriptions/me/webhook`,
authenticated with the agent token) override the static subscription
delivery for that agent and persist in the hub database. Deleting the
dynamic target reverts to the static configuration. Host validation rejects local/private literal addresses and hosts
resolving to non-public addresses at registration.
