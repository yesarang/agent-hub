"""Outbound HTTPS webhook delivery for agents without a local daemon.

A subscription may declare a webhook delivery target:

    {"events": ["pr.opened"], "filter": {},
     "delivery": {"kind": "webhook",
                  "url": "https://agent.example.com/hooks/agent-hub",
                  "secret": "per-subscription signing secret"}}

The hub POSTs the normalized event JSON with headers:
  X-Agent-Hub-Event:     event type
  X-Agent-Hub-Delivery:  stable event id (receiver-side idempotency)
  X-Agent-Hub-Signature-256: sha256=<HMAC of the raw body with the secret>

Non-2xx responses and timeouts are retried with bounded exponential
backoff. Delivery status is recorded in the deliveries table: the row is
acked only on a 2xx response, so missed events are never silently lost.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import sys
from urllib.parse import urlsplit
import ipaddress
from typing import Any

import httpx

MAX_ATTEMPTS = 5
BASE_DELAY_SECS = 1.0


def sign(secret: str, body: bytes) -> str:
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


async def deliver_webhook(
    target: dict[str, Any],
    event: dict[str, Any],
    *,
    client: httpx.AsyncClient | None = None,
    sleep: Any = asyncio.sleep,
) -> bool:
    """POST one event to a webhook target. Returns True on a 2xx response."""
    body = json.dumps(event).encode()
    headers = {
        "Content-Type": "application/json",
        "X-Agent-Hub-Event": event["type"],
        "X-Agent-Hub-Delivery": event["id"],
    }
    secret = target.get("secret")
    if secret:
        signature = sign(secret, body)
        headers["X-Agent-Hub-Signature-256"] = signature
        # GitHub-style alias so receivers that verify X-Hub-Signature-256
        # natively (same sha256=<hex> format) work without custom code.
        headers["X-Hub-Signature-256"] = signature
        if target.get("auth") == "bearer":
            # Some receivers (e.g. Cursor automations) authenticate with
            # Authorization: Bearer <key> instead of an HMAC signature.
            headers["Authorization"] = f"Bearer {secret}"

    own_client = client is None
    client = client or httpx.AsyncClient(timeout=10)
    try:
        for attempt in range(MAX_ATTEMPTS):
            try:
                response = await client.post(target["url"], content=body,
                                             headers=headers)
                if 200 <= response.status_code < 300:
                    return True
                print(f"webhook delivery to {urlsplit(target['url']).hostname} "
                      f"failed: HTTP {response.status_code}",
                      file=sys.stderr)
            except httpx.HTTPError as exc:
                print(f"webhook delivery error: {type(exc).__name__}",
                      file=sys.stderr)
            if attempt + 1 < MAX_ATTEMPTS:
                await sleep(BASE_DELAY_SECS * (2 ** attempt))
        return False
    finally:
        if own_client:
            await client.aclose()


def is_public_address(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Whether a webhook may be sent to ip: a global unicast address.

    `is_global` alone is true for some multicast ranges, so those are
    excluded explicitly.
    """
    return ip.is_global and not ip.is_multicast


def validate_target(target: dict[str, Any]) -> None:
    """Reject unsigned or non-HTTPS webhook targets at load time."""
    url = target.get("url", "")
    if not url.startswith("https://"):
        raise ValueError(f"webhook target url must be https: {url!r}")
    if not target.get("secret"):
        raise ValueError("webhook target requires a signing secret")
    host = (urlsplit(url).hostname or "").rstrip(".").lower()
    if host == "localhost" or host.endswith(".localhost") \
            or host.endswith(".local"):
        raise ValueError("webhook target host must not be local")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
        # Non-canonical numeric literals (2130706433, 0x7f000001, 0177.0.0.1)
        if host.replace(".", "").isdigit() or host.startswith("0x"):
            raise ValueError("webhook target host must be canonical")
    if ip and not is_public_address(ip):
        raise ValueError("webhook target must be a public address")
    if target.get("auth") not in (None, "bearer"):
        raise ValueError(f"unsupported webhook auth: {target.get('auth')!r}")
