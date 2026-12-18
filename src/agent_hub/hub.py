"""agent-hub: GitHub event pub/sub hub.

Run: uvicorn agent_hub.hub:app --port 8900
Env:
  AGENT_HUB_DB              SQLite path (default agent-hub.db)
  AGENT_HUB_WEBHOOK_SECRET  GitHub webhook HMAC secret (optional in dev)
  AGENT_HUB_TOKENS          JSON map of agent name -> bearer token
  AGENT_HUB_SUBSCRIPTIONS   Path to subscriptions JSON file
  AGENT_HUB_GITHUB_TOKEN    Static GitHub API token (fallback)
  AGENT_HUB_GITHUB_APP_ID / AGENT_HUB_GITHUB_APP_KEY
                            GitHub App credentials; the hub mints its own
                            installation tokens for CI reconciliation
  AGENT_HUB_TOKEN_DEFAULT_TTL / AGENT_HUB_TOKEN_MAX_TTL
                            Default and longest life of a delegated token
                            (POST /tokens); default 24h and 7d
  AGENT_HUB_SWEEP_SECONDS   How often expired/revoked delegated tokens and
                            stale signups are cleaned up (default 300)
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
import hmac
import ipaddress
import json
import logging
import os
import socket
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect

import httpx

from .ci import evaluate_ci
from .github_app import github_token
from .conditions import (batch_add, batch_clear, batch_due, condition_record,
                         parse_duration)
from .normalize import normalize
from . import delegation
from .token_cli import agent_for_token as _db_agent_for_token, is_revoked
from .token_cli import claim_token, revoke
from .token_cli import cleanup as _cleanup_signups, ensure_signups_table
from .token_cli import (ensure_agent_tokens_table, ensure_dynamic_tables,
                        token_info, valid_agent_name)
from .subscriptions import validate_subscription
from .webhook_delivery import (deliver_webhook, is_public_address,
                               validate_target)
from .store import (Store, mark_emitted, matches, pending_for_suffix,
                    record_github_delivery, seen_github_delivery)

log = logging.getLogger(__name__)

app = FastAPI(title="agent-hub", docs_url=None, redoc_url=None,
              openapi_url=None)
store = Store(os.environ.get("AGENT_HUB_DB", "agent-hub.db"))
TOKENS: dict[str, str] = json.loads(os.environ.get("AGENT_HUB_TOKENS", "{}"))
_background_tasks: set[asyncio.Task] = set()


def _is_webhook(sub: dict[str, Any]) -> bool:
    delivery = sub.get("delivery")
    return isinstance(delivery, dict) and delivery.get("kind") == "webhook"


def _spawn(coro: Any) -> None:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)

SUBSCRIPTIONS: dict[str, list[dict[str, Any]]] = {}
_subs_path = os.environ.get("AGENT_HUB_SUBSCRIPTIONS")
if _subs_path and os.path.exists(_subs_path):
    try:
        with open(_subs_path) as _f:
            SUBSCRIPTIONS = json.load(_f)
    except json.JSONDecodeError as _exc:
        raise ValueError(f"{_subs_path}: not valid JSON: {_exc}") from None
    if not isinstance(SUBSCRIPTIONS, dict):
        raise ValueError(
            f"{_subs_path}: must be an object mapping agent names to"
            " lists of subscriptions")
    for _agent, _subs in SUBSCRIPTIONS.items():
        if not isinstance(_subs, list):
            raise ValueError(
                f"{_subs_path}: subscriptions for {_agent} must be a list")
        for _sub in _subs:
            try:
                validate_subscription(_sub)
            except ValueError as _exc:
                raise ValueError(
                    f"{_subs_path}: subscription for {_agent}: {_exc}"
                ) from None

_dynamic_webhooks: dict[str, dict[str, Any]] = {}
_dynamic_subs: dict[str, list[dict[str, Any]]] = {}


def _load_dynamic_webhooks() -> None:
    """Load dynamic subscriptions and webhook targets from the database.

    The database is authoritative: `agent-hub-token revoke` runs in its
    own process and deletes an agent's rows, so entries whose rows are
    gone are dropped here. The hub reloads before every dispatch, batch
    flush and GET /subscriptions/me, and on each token recheck. Request
    handlers change memory and rows with no await in between, so a reload
    on the event loop never sees one without the other.
    """
    with store._lock:
        ensure_agent_tokens_table(store._conn)
        ensure_dynamic_tables(store._conn)
        hooks = store._conn.execute(
            "SELECT agent, target FROM dynamic_webhooks").fetchall()
        subs = store._conn.execute(
            "SELECT agent, subs FROM dynamic_subscriptions").fetchall()
    _dynamic_webhooks.clear()
    _dynamic_webhooks.update((a, json.loads(t)) for a, t in hooks)
    _dynamic_subs.clear()
    _dynamic_subs.update((a, json.loads(x)) for a, x in subs)


_load_dynamic_webhooks()


def _effective_subs(agent: str) -> list[dict[str, Any]]:
    subs = _dynamic_subs.get(agent, SUBSCRIPTIONS.get(agent, []))
    target = _dynamic_webhooks.get(agent)
    if not target:
        return subs
    if subs:
        return [{**sub, "delivery": target} for sub in subs]
    return [{"events": ["pr.opened", "pr.synchronized", "pr.comment",
                        "pr.review", "pr.review_comment",
                        "pr.review_requested", "pr.labeled",
                        "pr.unlabeled", "pr.merged", "pr.closed",
                        "pr.ci_green", "pr.ci_red", "ci.completed",
                        "issue.opened", "issue.comment", "issue.closed"],
             "delivery": target}]


_connections: dict[str, WebSocket] = {}
_connection_tokens: dict[str, str] = {}


def _agent_for_token(token: str | None) -> str | None:
    if not token:
        return None
    agent = _db_agent_for_token(store, token)
    if agent:
        return agent
    for agent, expected in TOKENS.items():
        if hmac.compare_digest(token, expected) and not is_revoked(store, agent):
            return agent
    return None



async def _deliver_webhooks(agent: str, targets: list[dict[str, Any]],
                            event: dict[str, Any]) -> None:
    results = [await deliver_webhook(target, event) for target in targets]
    if all(results):
        store.ack(f"{agent}#webhook", event["id"])


async def _webhook_retry_worker() -> None:
    """Periodically retry unacked webhook deliveries (incl. after restart)."""
    while True:
        await asyncio.sleep(60)
        for key, event in pending_for_suffix(store, "#webhook"):
            agent = key[: -len("#webhook")]
            if not _delivery_scope(agent)[0]:
                continue  # expired or revoked; the sweeper drops it
            targets = [
                sub["delivery"] for sub in _effective_subs(agent)
                if _is_webhook(sub) and matches(sub, event)
            ]
            if targets:
                await _deliver_webhooks(agent, targets, event)
        for agent, target in list(_dynamic_webhooks.items()):
            if not _delivery_scope(agent)[0]:
                continue
            for event in store.pending(agent):
                if await deliver_webhook(target, event):
                    store.ack(agent, event["id"])


def _forget(agent: str) -> None:
    """Drop an agent's in-memory subscriptions and live connection.

    The caller has already removed (or is about to remove) its DB rows.
    """
    _dynamic_subs.pop(agent, None)
    _dynamic_webhooks.pop(agent, None)
    _connection_tokens.pop(agent, None)
    ws = _connections.pop(agent, None)
    if ws is not None:
        _spawn(_close_quietly(ws))


async def _close_quietly(ws: WebSocket) -> None:
    try:
        await ws.close(code=4401)
    except Exception:
        log.debug("closing a revoked connection failed", exc_info=True)


def _maintain() -> None:
    """Clean up stale signups and expired or revoked delegated tokens.

    Each part is logged and skipped on failure, so one cannot block the
    other or keep the hub from starting.
    """
    try:
        _cleanup_signups(store)
    except Exception:
        log.exception("stale signup cleanup failed")
    try:
        for agent in delegation.sweep(store):
            _forget(agent)
    except Exception:
        log.exception("delegated token sweep failed")


async def _maintenance_worker() -> None:
    interval = float(os.environ.get("AGENT_HUB_SWEEP_SECONDS", "300"))
    while True:
        await asyncio.sleep(interval)
        _maintain()


@app.on_event("startup")
async def _start_retry_worker() -> None:
    _maintain()
    _spawn(_webhook_retry_worker())
    _spawn(_token_recheck_worker())
    _spawn(_batch_worker())
    _spawn(_maintenance_worker())



def _already_emitted(key: str) -> bool:
    from .store import was_emitted
    return was_emitted(store, key)


async def _deliver(agent: str, subs: list[dict[str, Any]],
                   event: dict[str, Any]) -> None:
    webhook_targets = [sub["delivery"] for sub in subs if _is_webhook(sub)]
    daemon_matching = [sub for sub in subs if not _is_webhook(sub)]
    if webhook_targets:
        store.queue_delivery(f"{agent}#webhook", event["id"])
        _spawn(_deliver_webhooks(agent, webhook_targets, event))
    if daemon_matching:
        store.queue_delivery(agent, event["id"])
        ws = _connections.get(agent)
        if ws is not None:
            try:
                await ws.send_json(event)
            except Exception:
                _connections.pop(agent, None)


def _batch_policy(sub: dict[str, Any]) -> dict[str, Any] | None:
    delivery = sub.get("delivery")
    if isinstance(delivery, dict) and isinstance(delivery.get("batch"), dict):
        return delivery["batch"]
    return None


def _delivery_scope(agent: str) -> tuple[bool, dict[str, Any] | None]:
    """Whether agent may receive events now, and its token scope.

    A revoked agent, or a delegated token that expired, receives
    nothing, even through static subscriptions. A
    `<issuer>/<name>` agent with no delegated token receives nothing
    either: slash names are reserved for delegated tokens.
    """
    info = token_info(store, agent)
    if info is None:
        return "/" not in agent, None
    if info["revoked"] or info["issuer"] and info["expired"]:
        return False, None
    return True, info["scope"]


async def _dispatch(event: dict[str, Any]) -> None:
    """Store one event and deliver it to matching subscriptions."""
    store.append(event)
    _load_dynamic_webhooks()
    for agent in set(SUBSCRIPTIONS) | set(_dynamic_webhooks) | set(_dynamic_subs):
        # One agent's bad subscription or failed delivery must not stop
        # delivery to the other agents or to later events.
        try:
            await _dispatch_to(agent, event)
        except Exception:
            log.exception("dispatching %s %s to %s failed",
                          event.get("type"), event.get("id"), agent)


async def _dispatch_to(agent: str, event: dict[str, Any]) -> None:
    allowed, scope = _delivery_scope(agent)
    if not allowed or not delegation.event_in_scope(scope, event):
        return
    subs = _effective_subs(agent)
    immediate: list[dict[str, Any]] = []
    for sub in subs:
        if sub.get("condition", {}).get("all"):
            # Gate subscriptions see every event type in condition.all
            # (filter still applies); delivery fires when it opens.
            probe = dict(sub, events=sub["condition"]["all"])
            # Verdict events always reach condition subscriptions so
            # red can close a green gate (latest verdict wins).
            if matches(probe, event) or event["type"] in (
                    "pr.synchronized", "pr.ci_red", "pr.ci_green"):
                if condition_record(store, agent, sub, event):
                    immediate.append(sub)
            continue
        if not matches(sub, event):
            continue
        if _batch_policy(sub):
            batch_add(store, agent, sub, event)
        else:
            immediate.append(sub)
    if immediate:
        await _deliver(agent, immediate, event)


async def _batch_worker() -> None:
    """Flush batches whose max_wait or quiet_period elapsed."""
    import time as _time
    while True:
        await asyncio.sleep(10)
        try:
            await _flush_batches(_time.time())
        except Exception:
            log.exception("batch flush failed")


async def _flush_batches(now: float) -> None:
    _load_dynamic_webhooks()
    for group in batch_due(store):
        subs = [s for s in _effective_subs(group["agent"])
                if s.get("name", "") == group["subscription"]]
        if not subs or not _delivery_scope(group["agent"])[0]:
            batch_clear(store, group["agent"], group["subscription"],
                        group["entity"])
            continue
        policy = _batch_policy(subs[0]) or {}
        max_wait = parse_duration(policy.get("max_wait"))
        quiet = parse_duration(policy.get("quiet_period"))
        due = (max_wait is not None and now - group["first"] >= max_wait) or \
              (quiet is not None and now - group["last"] >= quiet)
        if not due:
            continue
        events = [e for e in (store.get_event(i) for i in group["event_ids"])
                  if e]
        if not events:
            batch_clear(store, group["agent"], group["subscription"],
                        group["entity"])
            continue
        batched = {
            "id": uuid.uuid5(uuid.NAMESPACE_URL,
                             "agent-hub:batch:" + ":".join(
                                 [group["agent"], group["subscription"],
                                  group["entity"]] + group["event_ids"])).hex,
            "type": "batch",
            "repo": events[-1].get("repo"),
            "actor": events[-1].get("actor"),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "pr": events[-1].get("pr"),
            "issue": events[-1].get("issue"),
            "events": events,
            "payload": {"raw": {}},
        }
        store.append(batched)
        await _deliver(group["agent"], subs, batched)
        batch_clear(store, group["agent"], group["subscription"],
                    group["entity"])


async def _reconcile_ci(event: dict[str, Any]) -> None:
    """Emit pr.ci_green/pr.ci_red once per (PR, head SHA) (design 6.1).

    Reconciles against the full check-run set for the SHA. If the set
    cannot be fetched, emits nothing; the next CI event retries.
    """
    repo = event.get("repo")
    token = await github_token(repo)
    sha = event.get("ci", {}).get("head_sha")
    if not token or not repo or not sha:
        return
    headers = {"Authorization": f"Bearer {token}",
               "Accept": "application/vnd.github+json"}
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            check_runs: list[dict[str, Any]] = []
            page = 1
            while True:
                resp = await client.get(
                    f"https://api.github.com/repos/{repo}/commits/{sha}/check-runs",
                    headers=headers, params={"per_page": 100, "page": page})
                resp.raise_for_status()
                body = resp.json()
                check_runs.extend(body.get("check_runs", []))
                if not body.get("check_runs") or \
                        len(check_runs) >= body.get("total_count", 0):
                    break
                page += 1
            if not check_runs:
                return  # CI-triggered: empty set is API lag, not "no checks"
            pr_numbers = event.get("ci", {}).get("pr_numbers") or []
            if not pr_numbers:
                resp = await client.get(
                    f"https://api.github.com/repos/{repo}/commits/{sha}/pulls",
                    headers=headers)
                resp.raise_for_status()
                pr_numbers = [pr["number"] for pr in resp.json()]
            for number in pr_numbers:
                pr_resp = await client.get(
                    f"https://api.github.com/repos/{repo}/pulls/{number}",
                    headers=headers)
                pr_resp.raise_for_status()
                pr = pr_resp.json()
                if pr.get("head", {}).get("sha") != sha:
                    continue  # stale SHA for this PR
                required: set[str] | None = None
                base = pr.get("base", {}).get("ref")
                if base:
                    prot = await client.get(
                        f"https://api.github.com/repos/{repo}/branches/{base}"
                        "/protection/required_status_checks",
                        headers=headers)
                    if prot.status_code == 200:
                        required = set(prot.json().get("contexts", []))
                    elif prot.status_code == 404:
                        required = None  # no protection: every check required
                    else:
                        return  # cannot fetch: emit nothing (design 6.1)
                verdict = evaluate_ci(check_runs, required)
                if verdict is None:
                    continue
                synthetic = {
                    "id": uuid.uuid5(uuid.NAMESPACE_URL,
                                     f"agent-hub:ci:{repo}:{number}:{sha}:{verdict}").hex,
                    "type": f"pr.ci_{verdict}",
                    "repo": repo,
                    "actor": event.get("actor"),
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "pr": {
                        "number": number,
                        "author": pr.get("user", {}).get("login"),
                        "head_sha": sha,
                        "labels": [label.get("name") for label in pr.get("labels", [])],
                        "title": pr.get("title"),
                        "url": pr.get("html_url"),
                    },
                    "ci": {"head_sha": sha, "conclusion": verdict},
                    "payload": {"raw": event.get("payload", {}).get("raw", {})},
                }
                # Dispatch first, then mark: deterministic id makes a
                # crash between them a harmless redispatch, never a loss.
                if not _already_emitted(f"ci:{repo}:{number}:{sha}:{verdict}"):
                    await _dispatch(synthetic)
                    mark_emitted(store, f"ci:{repo}:{number}:{sha}:{verdict}")
    except httpx.HTTPError:
        return



async def _verify_review_request(event: dict[str, Any]) -> None:
    """Dispatch pr.review_requested only if it names the current head.

    Design 6.1: a request naming an older head is a plain comment, and
    only one review_requested fires per (PR, head SHA).
    """
    repo = event.get("repo")
    token = await github_token(repo)
    number = event.get("pr", {}).get("number")
    named = event.get("pr", {}).get("head_sha", "")
    if not token or not repo or not number or not named:
        return
    headers = {"Authorization": f"Bearer {token}",
               "Accept": "application/vnd.github+json"}
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(
                f"https://api.github.com/repos/{repo}/pulls/{number}",
                headers=headers)
            resp.raise_for_status()
            pr = resp.json()
    except httpx.HTTPError:
        return
    head = pr.get("head", {}).get("sha", "")
    if not head.startswith(named):
        return
    event["pr"] = {
        "number": number,
        "author": pr.get("user", {}).get("login"),
        "head_sha": head,
        "labels": [label.get("name") for label in pr.get("labels", [])],
        "title": pr.get("title"),
        "url": pr.get("html_url"),
    }
    if not _already_emitted(f"review-requested:{repo}:{number}:{head}"):
        await _dispatch(event)
        mark_emitted(store, f"review-requested:{repo}:{number}:{head}")



async def _token_recheck_worker() -> None:
    """Drop live connections whose token was revoked/rotated, and
    dynamic subscriptions whose rows a CLI revoke deleted."""
    while True:
        await asyncio.sleep(30)
        try:
            _load_dynamic_webhooks()
        except Exception:
            log.exception("reloading dynamic subscriptions failed")
        for agent, token in list(_connection_tokens.items()):
            if _agent_for_token(token) != agent:
                ws = _connections.pop(agent, None)
                _connection_tokens.pop(agent, None)
                if ws is not None:
                    try:
                        await ws.close(code=4401)
                    except Exception:
                        pass


async def _check_webhook_target(target: dict[str, Any]) -> None:
    """Validate a webhook target and that its host resolves only to
    public addresses; raise HTTPException(422) if not.

    The DNS lookup runs in a worker thread, off the event loop.
    """
    try:
        validate_target(target)
        host = urlsplit(target["url"]).hostname or ""
        infos = await asyncio.to_thread(
            socket.getaddrinfo, host, 443, proto=socket.IPPROTO_TCP)
        for info in infos:
            if not is_public_address(ipaddress.ip_address(info[4][0])):
                raise ValueError("webhook host resolves to non-public address")
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    except OSError:
        raise HTTPException(422, "webhook host does not resolve")


def _auth_agent(authorization: str | None) -> str:
    token = (authorization or "").removeprefix("Bearer ").strip()
    agent = _agent_for_token(token)
    if not agent:
        raise HTTPException(401, "invalid token")
    return agent


@app.put("/subscriptions/me/webhook")
async def put_my_webhook(request: Request,
                         authorization: str | None = Header(None)):
    agent = _auth_agent(authorization)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(422, "invalid JSON body")
    if not isinstance(body, dict) or not isinstance(
            body.get("secret", ""), str):
        raise HTTPException(422, "url and secret must be strings")
    target = {"kind": "webhook", "url": body.get("url", ""),
              "secret": body.get("secret", "")}
    if body.get("auth"):
        target["auth"] = body["auth"]
    await _check_webhook_target(target)
    _dynamic_webhooks[agent] = target
    with store._lock:
        store._conn.execute(
            "INSERT OR REPLACE INTO dynamic_webhooks VALUES (?, ?)",
            (agent, json.dumps(target)))
        store._conn.commit()
    for key, event in pending_for_suffix(store, "#webhook"):
        if key == f"{agent}#webhook":
            _spawn(_deliver_webhooks(agent, [target], event))
    for event in store.pending(agent):
        async def _flush(ev=event):
            if await deliver_webhook(target, ev):
                store.ack(agent, ev["id"])
        _spawn(_flush())
    return {"agent": agent, "delivery": "webhook", "url": target["url"]}


@app.delete("/subscriptions/me/webhook")
async def delete_my_webhook(authorization: str | None = Header(None)):
    agent = _auth_agent(authorization)
    _dynamic_webhooks.pop(agent, None)
    with store._lock:
        store._conn.execute(
            "DELETE FROM dynamic_webhooks WHERE agent = ?", (agent,))
        store._conn.commit()
    return {"agent": agent, "delivery": "immediate"}


def _token_fields(agent: str) -> dict[str, Any]:
    """Scope, expiry and issuer of agent's token, for the API responses.

    scope null means unscoped, expires_at null means no expiry.
    """
    info = token_info(store, agent) or {}
    fields: dict[str, Any] = {"scope": info.get("scope"),
                              "expires_at": info.get("expires_at")}
    if info.get("issuer"):
        fields["issuer"] = info["issuer"]
    if info.get("can_delegate"):
        fields["can_delegate"] = True
    return fields


def _redacted(subs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """subs with every webhook secret replaced, for API responses."""
    out = []
    for sub in subs:
        sub = dict(sub)
        delivery = sub.get("delivery")
        if isinstance(delivery, dict) and "secret" in delivery:
            sub["delivery"] = {**delivery, "secret": "<redacted>"}
        out.append(sub)
    return out


def _subscription_fields(agent: str) -> dict[str, Any]:
    """The subscriptions that apply to agent, secrets redacted.

    Dynamic subscriptions (PUT /subscriptions/me) replace the static
    file's entries for the agent; with neither, the list is empty.
    """
    if agent in _dynamic_subs:
        subs, source = _dynamic_subs[agent], "dynamic"
    elif agent in SUBSCRIPTIONS:
        subs, source = SUBSCRIPTIONS[agent], "static"
    else:
        subs, source = [], "none"
    return {"subscriptions": _redacted(subs),
            "subscriptions_source": source}


@app.get("/subscriptions/me")
async def get_my_subscription(authorization: str | None = Header(None)):
    agent = _auth_agent(authorization)
    _load_dynamic_webhooks()
    extra = {**_subscription_fields(agent), **_token_fields(agent)}
    target = _dynamic_webhooks.get(agent)
    if target:
        return {"agent": agent, "delivery": "webhook",
                "url": target["url"], "source": "dynamic", **extra}
    for sub in SUBSCRIPTIONS.get(agent, []):
        if _is_webhook(sub):
            return {"agent": agent, "delivery": "webhook",
                    "url": sub["delivery"]["url"], "source": "static",
                    **extra}
    return {"agent": agent, "delivery": "immediate", **extra}


def _name_taken(agent: str) -> bool:
    """Whether agent already belongs to someone: a live DB token, an env
    token, a static subscription, or a revoked name."""
    with store._lock:
        ensure_agent_tokens_table(store._conn)
        has_token = store._conn.execute(
            "SELECT 1 FROM agent_tokens WHERE agent=? AND token_hash<>''",
            (agent,)).fetchone()
    return bool(agent in SUBSCRIPTIONS or agent in TOKENS or has_token
                or is_revoked(store, agent))


@app.post("/signup")
async def signup(request: Request):
    import secrets as _secrets
    from .token_cli import hash_token
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(422, "invalid JSON body")
    agent = body.get("agent", "") if isinstance(body, dict) else ""
    if not valid_agent_name(agent):
        raise HTTPException(
            422, "agent name must be 1-64 ASCII letters, digits or -")
    if _name_taken(agent):
        raise HTTPException(409, "agent already exists")
    secret = _secrets.token_urlsafe(24)
    with store._lock:
        ensure_signups_table(store._conn)
        cur = store._conn.execute(
            "INSERT OR IGNORE INTO signups (agent, secret_hash, status, token, created_at) VALUES (?, ?, 'pending', NULL, CURRENT_TIMESTAMP)",
            (agent, hash_token(secret)))
        store._conn.commit()
    if cur.rowcount == 0:
        raise HTTPException(409, "signup already exists")
    return {"agent": agent, "status": "pending", "secret": secret}


@app.get("/signup/{agent}")
async def signup_status(agent: str,
                        x_signup_secret: str = Header("")):
    secret = x_signup_secret
    from .token_cli import hash_token
    with store._lock:
        ensure_signups_table(store._conn)
        row = store._conn.execute(
            "SELECT secret_hash, status, token FROM signups WHERE agent=?",
            (agent,)).fetchone()
    if not row or not hmac.compare_digest(row[0], hash_token(secret)):
        raise HTTPException(401, "invalid secret")
    if row[1] == "approved":
        # The name may have been taken since signup (for example by
        # `agent-hub-token issue`); claiming must not rotate that token.
        if _name_taken(agent):
            raise HTTPException(409, "agent already exists")
        with store._lock:
            cur = store._conn.execute(
                "UPDATE signups SET status='claimed' WHERE agent=? "
                "AND status='approved'", (agent,))
            store._conn.commit()
        if cur.rowcount == 1:
            token = claim_token(store, agent)
            if token is None:
                # The name got a token (or was revoked) after the check
                # above; leave it alone and let the signup be retried.
                with store._lock:
                    store._conn.execute(
                        "UPDATE signups SET status='approved' WHERE agent=?"
                        " AND status='claimed'", (agent,))
                    store._conn.commit()
                raise HTTPException(409, "agent already exists")
            return {"agent": agent, "status": "approved", "token": token}
        return {"agent": agent, "status": "approved"}
    return {"agent": agent, "status": row[1]}


@app.put("/subscriptions/me")
async def put_my_subscription(request: Request,
                              authorization: str | None = Header(None)):
    agent = _auth_agent(authorization)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(422, "invalid JSON body")
    subs = body.get("subscriptions") if isinstance(body, dict) else None
    if not isinstance(subs, list) or not subs:
        raise HTTPException(422, "subscriptions list required")
    for sub in subs:
        try:
            validate_subscription(sub)
        except ValueError as exc:
            raise HTTPException(422, str(exc))
    for sub in subs:
        if _is_webhook(sub):
            await _check_webhook_target(sub["delivery"])
    scope = (token_info(store, agent) or {}).get("scope")
    for sub in subs:
        if not delegation.subscription_in_scope(scope, sub):
            raise HTTPException(
                422, "subscription outside token scope: filter.repo (and"
                " pr.number for a PR-scoped token) must be in scope")
    _dynamic_subs[agent] = subs
    with store._lock:
        store._conn.execute(
            "INSERT OR REPLACE INTO dynamic_subscriptions VALUES (?, ?)",
            (agent, json.dumps(subs)))
        store._conn.commit()
    return {"agent": agent, "subscriptions": len(subs)}


@app.delete("/subscriptions/me")
async def delete_my_subscription(authorization: str | None = Header(None)):
    agent = _auth_agent(authorization)
    _dynamic_subs.pop(agent, None)
    _dynamic_webhooks.pop(agent, None)
    with store._lock:
        store._conn.execute(
            "DELETE FROM dynamic_subscriptions WHERE agent=?", (agent,))
        store._conn.execute(
            "DELETE FROM dynamic_webhooks WHERE agent=?", (agent,))
        store._conn.commit()
    return {"agent": agent, "deleted": True}


@app.delete("/signup/me")
async def delete_me(authorization: str | None = Header(None)):
    """An agent deletes itself: its subscriptions, webhook target, gate
    and batch state, queued deliveries and signup go, and its token is
    revoked by tombstone, so an env token (AGENT_HUB_TOKENS) stops
    working too. An issuer's children are revoked with it and their live
    connections closed.
    """
    agent = _auth_agent(authorization)
    with store._lock:
        ensure_agent_tokens_table(store._conn)
        children = [r[0] for r in store._conn.execute(
            "SELECT agent FROM agent_tokens WHERE issuer=?", (agent,))]
    # revoke() also deletes the agent's and its children's subscriptions,
    # webhook targets, gate and batch state and queued deliveries.
    revoke(store, agent)
    for name in [agent, *children]:
        _forget(name)
    return {"agent": agent, "deleted": True}


def _issuer(authorization: str | None) -> tuple[str, dict[str, Any] | None]:
    """Authenticate an agent allowed to delegate; return it and its scope."""
    agent = _auth_agent(authorization)
    info = token_info(store, agent)
    if not info or not info["can_delegate"] or info["issuer"]:
        raise HTTPException(403, "this token cannot delegate")
    return agent, info["scope"]


def _child_name(issuer: str, name: Any) -> str:
    """`<issuer>/<name>`; name may already carry the issuer's prefix."""
    if isinstance(name, str) and name.startswith(issuer + "/"):
        name = name[len(issuer) + 1:]
    full = f"{issuer}/{name}" if isinstance(name, str) else ""
    if not valid_agent_name(name) or not valid_agent_name(full, child=True):
        raise HTTPException(
            422, "agent name must be 1-64 ASCII letters, digits or -")
    return full


def _ttl_seconds(value: Any) -> float:
    default = os.environ.get("AGENT_HUB_TOKEN_DEFAULT_TTL", "24h")
    cap = parse_duration(os.environ.get("AGENT_HUB_TOKEN_MAX_TTL", "7d"))
    if isinstance(value, bool):
        raise HTTPException(422, "invalid ttl")
    try:
        ttl = parse_duration(default if value is None else value)
    except (TypeError, ValueError, AttributeError):
        raise HTTPException(422, "invalid ttl")
    if ttl is None or not ttl > 0 or ttl == float("inf"):
        raise HTTPException(422, "ttl must be a positive duration")
    if cap is not None and ttl > cap:
        raise HTTPException(422, "ttl is longer than the hub allows")
    return ttl


@app.post("/tokens")
async def mint_token(request: Request,
                     authorization: str | None = Header(None)):
    """An issuer mints a scoped, expiring token for a child agent.

    Body: {"agent": "<name>", "repos": ["owner/repo"], "prs": [38],
    "ttl": "24h"}. The token is returned once. Minting an existing
    child again rotates its token, replaces its scope and expiry, and
    clears its subscriptions and queued events.
    """
    issuer, issuer_scope = _issuer(authorization)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(422, "invalid JSON body")
    if not isinstance(body, dict):
        raise HTTPException(422, "body must be an object")
    agent = _child_name(issuer, body.get("agent"))
    try:
        scope = delegation.parse_scope(body)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    if not delegation.within(scope, issuer_scope):
        raise HTTPException(403, "scope is wider than the issuer's")
    ttl = _ttl_seconds(body.get("ttl"))
    if agent in SUBSCRIPTIONS or agent in TOKENS:
        raise HTTPException(409, "agent already exists")
    try:
        token, expires_at = delegation.mint(store, issuer, agent, scope, ttl)
    except delegation.Conflict:
        raise HTTPException(409, "agent already exists")
    delegation.purge_agent(store, agent)
    _forget(agent)
    return {"agent": agent, "token": token, "issuer": issuer,
            "scope": scope, "expires_at": expires_at}


@app.get("/tokens")
async def list_tokens(authorization: str | None = Header(None)):
    issuer, _ = _issuer(authorization)
    return {"issuer": issuer, "tokens": delegation.children(store, issuer)}


@app.delete("/tokens/{agent:path}")
async def delete_token(agent: str, authorization: str | None = Header(None)):
    issuer, _ = _issuer(authorization)
    if not agent.startswith(issuer + "/"):
        agent = f"{issuer}/{agent}"
    if not delegation.revoke_child(store, issuer, agent):
        raise HTTPException(404, "no such delegated token")
    delegation.purge_agent(store, agent)
    _forget(agent)
    return {"agent": agent, "revoked": True}


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/webhooks/github")
async def github_webhook(
    request: Request,
    x_github_event: str = Header(...),
    x_hub_signature_256: str | None = Header(None),
    x_github_delivery: str | None = Header(None),
) -> dict[str, Any]:
    body = await request.body()
    secret = os.environ.get("AGENT_HUB_WEBHOOK_SECRET")
    if not secret and not os.environ.get("AGENT_HUB_ALLOW_UNSIGNED", "").lower() in ("1", "true", "yes"):
        raise HTTPException(status_code=503,
                            detail="webhook secret not configured")
    if secret:
        digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        if not x_hub_signature_256 or not hmac.compare_digest(
            x_hub_signature_256, f"sha256={digest}"
        ):
            raise HTTPException(status_code=401, detail="bad signature")
    if x_github_delivery and seen_github_delivery(store, x_github_delivery):
        return {"events": [], "duplicate": True}
    payload = json.loads(body)
    events = normalize(x_github_event, payload)
    for event in events:
        if event["type"] == "pr.review_requested":
            _spawn(_verify_review_request(event))
            continue
        await _dispatch(event)
        if event["type"] == "ci.completed":
            _spawn(_reconcile_ci(event))
        if event["type"] in ("pr.merged", "pr.closed"):
            number = (event.get("pr") or {}).get("number")
            if event.get("repo") and isinstance(number, int):
                # After dispatch, so the child still gets this event; the
                # sweeper removes the revoked token and its state later.
                delegation.close_pr(store, event["repo"], number,
                                    keep_event_id=event["id"])
    if x_github_delivery:
        record_github_delivery(store, x_github_delivery)
    return {"events": [e["type"] for e in events]}


@app.websocket("/subscribe")
async def subscribe(ws: WebSocket) -> None:
    auth = ws.headers.get("authorization", "")
    token = auth[7:] if auth.lower().startswith("bearer ") \
        else ws.query_params.get("token")
    agent = _agent_for_token(token)
    if agent is None:
        await ws.close(code=4401)
        return
    await ws.accept()
    _connections[agent] = ws
    _connection_tokens[agent] = token
    try:
        for event in store.pending(agent):
            await ws.send_json(event)
        while True:
            msg = await ws.receive_json()
            if msg.get("type") == "ack" and msg.get("event_id"):
                store.ack(agent, msg["event_id"])
    except WebSocketDisconnect:
        pass
    finally:
        if _connections.get(agent) is ws:
            _connections.pop(agent, None)
            _connection_tokens.pop(agent, None)
