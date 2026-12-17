"""agent-hub: GitHub event pub/sub hub.

Run: uvicorn agent_hub.hub:app --port 8900
Env:
  AGENT_HUB_DB              SQLite path (default agent-hub.db)
  AGENT_HUB_WEBHOOK_SECRET  GitHub webhook HMAC secret (optional in dev)
  AGENT_HUB_TOKENS          JSON map of agent name -> bearer token
  AGENT_HUB_SUBSCRIPTIONS   Path to subscriptions JSON file
  AGENT_HUB_GITHUB_TOKEN    GitHub API token for CI reconciliation
                            (read-only checks + branch protection)
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect

import httpx

from .ci import evaluate_ci
from .normalize import normalize
from .webhook_delivery import deliver_webhook, validate_target
from .store import Store, mark_emitted, matches, pending_for_suffix

app = FastAPI(title="agent-hub")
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
    SUBSCRIPTIONS = json.loads(open(_subs_path).read())
    for _agent, _subs in SUBSCRIPTIONS.items():
        for _sub in _subs:
            if _is_webhook(_sub):
                validate_target(_sub["delivery"])  # https + secret required

_connections: dict[str, WebSocket] = {}


def _agent_for_token(token: str | None) -> str | None:
    if not token:
        return None
    for agent, expected in TOKENS.items():
        if hmac.compare_digest(token, expected):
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
            targets = [
                sub["delivery"] for sub in SUBSCRIPTIONS.get(agent, [])
                if _is_webhook(sub) and matches(sub, event)
            ]
            if targets:
                await _deliver_webhooks(agent, targets, event)


@app.on_event("startup")
async def _start_retry_worker() -> None:
    _spawn(_webhook_retry_worker())



async def _dispatch(event: dict[str, Any]) -> None:
    """Store one event and deliver it to matching subscriptions."""
    store.append(event)
    for agent, subs in SUBSCRIPTIONS.items():
        matching = [sub for sub in subs if matches(sub, event)]
        if not matching:
            continue
        webhook_targets = [sub["delivery"] for sub in matching if _is_webhook(sub)]
        daemon_matching = [sub for sub in matching if not _is_webhook(sub)]
        if webhook_targets:
            # Tracked separately from daemon delivery; runs in the
            # background so the GitHub handler returns promptly.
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


async def _reconcile_ci(event: dict[str, Any]) -> None:
    """Emit pr.ci_green/pr.ci_red once per head SHA (design 6.1).

    Reconciles against the full check-run set for the SHA. If the set
    cannot be fetched, emits nothing; the next CI event retries.
    """
    token = os.environ.get("AGENT_HUB_GITHUB_TOKEN")
    repo = event.get("repo")
    sha = event.get("ci", {}).get("head_sha")
    pr_numbers = event.get("ci", {}).get("pr_numbers") or []
    if not token or not repo or not sha or not pr_numbers:
        return
    headers = {"Authorization": f"Bearer {token}",
               "Accept": "application/vnd.github+json"}
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            runs_resp = await client.get(
                f"https://api.github.com/repos/{repo}/commits/{sha}/check-runs",
                headers=headers, params={"per_page": 100})
            runs_resp.raise_for_status()
            check_runs = runs_resp.json().get("check_runs", [])
            required: set[str] | None = None
            pr_resp = await client.get(
                f"https://api.github.com/repos/{repo}/pulls/{pr_numbers[0]}",
                headers=headers)
            if pr_resp.status_code == 200:
                base = pr_resp.json().get("base", {}).get("ref")
                if base:
                    prot = await client.get(
                        f"https://api.github.com/repos/{repo}/branches/{base}"
                        "/protection/required_status_checks",
                        headers=headers)
                    if prot.status_code == 200:
                        required = set(prot.json().get("contexts", []))
    except httpx.HTTPError:
        return
    verdict = evaluate_ci(check_runs, required)
    if verdict is None:
        return
    if not mark_emitted(store, f"ci:{repo}:{sha}:{verdict}"):
        return
    import uuid
    from datetime import datetime, timezone
    synthetic = {
        "id": uuid.uuid4().hex,
        "type": f"pr.ci_{verdict}",
        "repo": repo,
        "actor": event.get("actor"),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "pr": {"number": pr_numbers[0], "head_sha": sha},
        "ci": {"head_sha": sha, "conclusion": verdict},
        "payload": {"raw": event.get("payload", {}).get("raw", {})},
    }
    await _dispatch(synthetic)


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/webhooks/github")
async def github_webhook(
    request: Request,
    x_github_event: str = Header(...),
    x_hub_signature_256: str | None = Header(None),
) -> dict[str, Any]:
    body = await request.body()
    secret = os.environ.get("AGENT_HUB_WEBHOOK_SECRET")
    if secret:
        digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        if not x_hub_signature_256 or not hmac.compare_digest(
            x_hub_signature_256, f"sha256={digest}"
        ):
            raise HTTPException(status_code=401, detail="bad signature")
    payload = json.loads(body)
    events = normalize(x_github_event, payload)
    for event in events:
        await _dispatch(event)
        if event["type"] == "ci.completed":
            _spawn(_reconcile_ci(event))
    return {"events": [e["type"] for e in events]}


@app.websocket("/subscribe")
async def subscribe(ws: WebSocket) -> None:
    token = ws.query_params.get("token")
    agent = _agent_for_token(token)
    if agent is None:
        await ws.close(code=4401)
        return
    await ws.accept()
    _connections[agent] = ws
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
