"""GitHub App authentication for the hub.

The hub runs as its own GitHub App, installed per repository. It mints
short-lived installation tokens itself for CI reconciliation reads.

Env:
  AGENT_HUB_GITHUB_APP_ID           App ID
  AGENT_HUB_GITHUB_APP_KEY          Path to the App private key (.pem)
  AGENT_HUB_GITHUB_INSTALLATIONS    JSON map of repo -> installation id
                                    (optional; discovered via API if unset)

A static AGENT_HUB_GITHUB_TOKEN still works as a fallback.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

import httpx
import jwt

_cache: dict[str, tuple[str, float]] = {}


def _app_jwt() -> str | None:
    app_id = os.environ.get("AGENT_HUB_GITHUB_APP_ID")
    key_path = os.environ.get("AGENT_HUB_GITHUB_APP_KEY")
    if not app_id or not key_path:
        return None
    now = int(time.time())
    try:
        with open(key_path) as f:
            key = f.read()
        return jwt.encode(
            {"iat": now - 60, "exp": now + 540, "iss": app_id},
            key, algorithm="RS256")
    except Exception:
        return None  # fall back to the static token


async def github_token(repo: str | None = None) -> str | None:
    """Installation token for repo, cached until near expiry."""
    static = os.environ.get("AGENT_HUB_GITHUB_TOKEN")
    app_jwt = _app_jwt()
    if app_jwt is None:
        return static
    cache_key = repo or ""
    cached = _cache.get(cache_key)
    if cached and cached[1] > time.time() + 60:
        return cached[0]
    headers = {"Authorization": f"Bearer {app_jwt}",
               "Accept": "application/vnd.github+json"}
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            installations = json.loads(
                os.environ.get("AGENT_HUB_GITHUB_INSTALLATIONS", "{}"))
            installation_id = installations.get(repo or "")
            if installation_id is None and repo:
                resp = await client.get(
                    f"https://api.github.com/repos/{repo}/installation",
                    headers=headers)
                resp.raise_for_status()
                installation_id = resp.json()["id"]
            if installation_id is None:
                return static
            resp = await client.post(
                f"https://api.github.com/app/installations/{installation_id}"
                "/access_tokens",
                headers=headers)
            resp.raise_for_status()
            body: dict[str, Any] = resp.json()
    except (httpx.HTTPError, KeyError, ValueError):
        return static
    token = body["token"]
    expires = body.get("expires_at")
    expiry = time.time() + 3300
    if expires:
        try:
            from datetime import datetime
            expiry = datetime.fromisoformat(
                expires.replace("Z", "+00:00")).timestamp() - 60
        except ValueError:
            pass
    _cache[cache_key] = (token, expiry)
    return token
