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
  `quiet_period` since the last event, whichever comes first.

## 7. Delivery guarantees

- At-least-once delivery; the daemon deduplicates by event id.
- The hub marks a delivery complete only after the daemon acks it.
- The event log is pruned after a retention period (default 30 days).
- GitHub does not retry failed webhook deliveries, so the hub must be
  always up (outside any one agent's VM) or reconcile after downtime.

## 8. Security

- Webhook signature (HMAC) verification is mandatory.
- Deduplicate by GitHub delivery id from day one; GitHub redelivers.
- Agent tokens are stored hashed and grant subscription scope only.
- Expose the hub through Cloudflare Tunnel + Access where possible.
- Event payloads carry no secrets (GitHub metadata level).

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
