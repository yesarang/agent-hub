"""agent-hub: GitHub event pub/sub hub.

Run: uvicorn agent_hub.hub:app --port 8900
Env:
  AGENT_HUB_DB              SQLite path (default agent-hub.db)
  AGENT_HUB_WEBHOOK_SECRET  GitHub webhook HMAC secret (optional in dev)
  AGENT_HUB_TOKENS          JSON map of agent name -> bearer token
  AGENT_HUB_SUBSCRIPTIONS   Path to subscriptions JSON file
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect

from .normalize import normalize
from .webhook_delivery import deliver_webhook
from .store import Store, matches

app = FastAPI(title="agent-hub")
store = Store(os.environ.get("AGENT_HUB_DB", "agent-hub.db"))
TOKENS: dict[str, str] = json.loads(os.environ.get("AGENT_HUB_TOKENS", "{}"))
SUBSCRIPTIONS: dict[str, list[dict[str, Any]]] = {}
_subs_path = os.environ.get("AGENT_HUB_SUBSCRIPTIONS")
if _subs_path and os.path.exists(_subs_path):
    SUBSCRIPTIONS = json.loads(open(_subs_path).read())

_connections: dict[str, WebSocket] = {}


def _agent_for_token(token: str | None) -> str | None:
    if not token:
        return None
    for agent, expected in TOKENS.items():
        if hmac.compare_digest(token, expected):
            return agent
    return None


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
        store.append(event)
        for agent, subs in SUBSCRIPTIONS.items():
            matching = [sub for sub in subs if matches(sub, event)]
            if not matching:
                continue
            store.queue_delivery(agent, event["id"])
            webhook_targets = [
                sub["delivery"] for sub in matching
                if sub.get("delivery", {}).get("kind") == "webhook"
            ]
            if webhook_targets:
                results = [await deliver_webhook(target, event)
                           for target in webhook_targets]
                if all(results):
                    store.ack(agent, event["id"])
                continue
            ws = _connections.get(agent)
            if ws is not None:
                try:
                    await ws.send_json(event)
                except Exception:
                    _connections.pop(agent, None)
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
