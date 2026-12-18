"""Delegated, scoped, short-lived agent tokens (issue #39).

An issuer is an operator-approved agent whose token may delegate
(`agent-hub-token issue <agent> --issuer`). It mints child tokens with
POST /tokens. A child is named `<issuer>/<name>`, is limited to a scope
inside the issuer's own scope, and expires.

A scope is stored as JSON: {"repos": ["owner/repo"], "prs": ["owner/repo#38"]}.
An event is in scope when its repo is one of `repos`, or its repo and
PR (or issue) number are one of `prs`. A NULL scope means unscoped,
which is what every operator, signup and env token has unless the
operator gives an issuer `--repos`.
"""

from __future__ import annotations

import json
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from .store import Store
from .token_cli import ensure_agent_tokens_table, ensure_dynamic_tables, hash_token

_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_PR = re.compile(r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([1-9][0-9]*)")

# Tables keyed by agent that hold per-agent delivery state.
_AGENT_TABLES = ("dynamic_subscriptions", "dynamic_webhooks",
                 "condition_state", "batch_queue")


class Conflict(Exception):
    """The child name belongs to another agent."""


def _ts(dt: datetime) -> str:
    """UTC in SQLite's datetime('now') format, so SQL can compare it."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def parse_scope(body: dict[str, Any]) -> dict[str, list[str]]:
    """Turn a POST /tokens body into a canonical scope, or raise ValueError.

    `repos` grants whole repos. `prs` narrows the token to those PRs:
    integers belong to the single repo in `repos`, and strings name a
    PR in full as "owner/repo#38". When `prs` is given, the repos in
    `repos` only qualify the integers and are not granted whole.
    """
    repos = body.get("repos", [])
    prs = body.get("prs", [])
    if not isinstance(repos, list) or not all(
            isinstance(r, str) and _REPO.fullmatch(r) for r in repos):
        raise ValueError("repos must be a list of owner/repo")
    if not isinstance(prs, list):
        raise ValueError("prs must be a list")
    keys: set[str] = set()
    for pr in prs:
        if isinstance(pr, int) and not isinstance(pr, bool):
            if pr <= 0:
                raise ValueError("PR numbers must be positive")
            if len(repos) != 1:
                raise ValueError(
                    "PR numbers need exactly one repo; use owner/repo#N")
            keys.add(f"{repos[0]}#{pr}")
        elif isinstance(pr, str) and _PR.fullmatch(pr):
            keys.add(pr)
        else:
            raise ValueError("each PR must be a number or owner/repo#N")
    if keys:
        return {"repos": [], "prs": sorted(keys)}
    if not repos:
        raise ValueError("scope needs repos or prs")
    return {"repos": sorted(set(repos)), "prs": []}


def _pr_repo(key: str) -> str:
    return key.rsplit("#", 1)[0]


def within(child: dict[str, list[str]],
           parent: dict[str, list[str]] | None) -> bool:
    """True if every repo and PR in child is inside parent."""
    if parent is None:
        return True
    return all(r in parent["repos"] for r in child["repos"]) and all(
        k in parent["prs"] or _pr_repo(k) in parent["repos"]
        for k in child["prs"])


def event_numbers(event: dict[str, Any]) -> set[int]:
    numbers: set[int] = set()
    for field in ("pr", "issue"):
        value = event.get(field)
        if isinstance(value, dict) and isinstance(value.get("number"), int):
            numbers.add(value["number"])
    for n in (event.get("ci") or {}).get("pr_numbers") or []:
        if isinstance(n, int):
            numbers.add(n)
    return numbers


def event_in_scope(scope: dict[str, list[str]] | None,
                   event: dict[str, Any]) -> bool:
    if scope is None:
        return True
    repo = event.get("repo")
    if not isinstance(repo, str):
        return False
    if repo in scope["repos"]:
        return True
    return any(f"{repo}#{n}" in scope["prs"] for n in event_numbers(event))


def subscription_in_scope(scope: dict[str, list[str]] | None,
                          sub: dict[str, Any]) -> bool:
    """A scoped token's subscription must pin a repo (and PR) in scope.

    Dispatch checks every event against the scope as well, so this is
    the early, explicit error; it is not the only guard.
    """
    if scope is None:
        return True
    filt = sub.get("filter") or {}
    repo = filt.get("repo")
    if not isinstance(repo, str):
        return False
    if repo in scope["repos"]:
        return True
    for field in ("pr.number", "issue.number"):
        n = filt.get(field)
        if isinstance(n, int) and not isinstance(n, bool) and \
                f"{repo}#{n}" in scope["prs"]:
            return True
    return False


def mint(store: Store, issuer: str, agent: str,
         scope: dict[str, list[str]], ttl_seconds: float) -> tuple[str, str]:
    """Issue (or re-issue) the child token; return (token, expires_at).

    Raises Conflict if the name already belongs to a token that this
    issuer did not delegate.
    """
    token = secrets.token_urlsafe(32)
    expires_at = _ts(datetime.now(timezone.utc)
                     + timedelta(seconds=ttl_seconds))
    with store._lock:
        ensure_agent_tokens_table(store._conn)
        row = store._conn.execute(
            "SELECT issuer FROM agent_tokens WHERE agent = ?",
            (agent,)).fetchone()
        if row is not None and row[0] != issuer:
            raise Conflict(agent)
        store._conn.execute(
            "INSERT INTO agent_tokens (agent, token_hash, issuer, scope,"
            " expires_at, can_delegate) VALUES (?,?,?,?,?,0)"
            " ON CONFLICT(agent) DO UPDATE SET"
            " token_hash=excluded.token_hash, issuer=excluded.issuer,"
            " scope=excluded.scope, expires_at=excluded.expires_at,"
            " can_delegate=0",
            (agent, hash_token(token), issuer, json.dumps(scope), expires_at))
        store._conn.commit()
    return token, expires_at


def children(store: Store, issuer: str) -> list[dict[str, Any]]:
    with store._lock:
        ensure_agent_tokens_table(store._conn)
        rows = store._conn.execute(
            "SELECT agent, scope, expires_at, token_hash = '',"
            " expires_at <= datetime('now')"
            " FROM agent_tokens WHERE issuer = ? ORDER BY agent",
            (issuer,)).fetchall()
    return [{"agent": a, "scope": json.loads(s) if s else None,
             "expires_at": e, "revoked": bool(r), "expired": bool(x)}
            for a, s, e, r, x in rows]


def revoke_child(store: Store, issuer: str, agent: str) -> bool:
    with store._lock:
        ensure_agent_tokens_table(store._conn)
        cur = store._conn.execute(
            "UPDATE agent_tokens SET token_hash = ''"
            " WHERE agent = ? AND issuer = ?", (agent, issuer))
        store._conn.commit()
    return cur.rowcount == 1


def close_pr(store: Store, repo: str, number: int,
             keep_event_id: str | None = None) -> list[str]:
    """Narrow PR-only child tokens when repo#number merges or closes.

    The PR leaves each such token's scope; a token left with no PR is
    revoked, and the sweeper removes it later. A token that keeps other
    PRs also loses its queued deliveries and batched events that are no
    longer in scope, except keep_event_id (the merge or close event
    itself, which the child should still get). Returns revoked agents.
    Tokens that hold any whole repo are left alone.
    """
    key = f"{repo}#{number}"
    revoked: list[str] = []
    narrowed: list[tuple[str, dict[str, list[str]]]] = []
    with store._lock:
        ensure_agent_tokens_table(store._conn)
        rows = store._conn.execute(
            "SELECT agent, scope FROM agent_tokens WHERE issuer IS NOT NULL"
            " AND token_hash <> '' AND scope IS NOT NULL").fetchall()
        for agent, raw in rows:
            scope = json.loads(raw)
            if scope.get("repos") or key not in scope.get("prs", []):
                continue
            scope["prs"] = [k for k in scope["prs"] if k != key]
            if scope["prs"]:
                store._conn.execute(
                    "UPDATE agent_tokens SET scope = ? WHERE agent = ?",
                    (json.dumps(scope), agent))
                narrowed.append((agent, scope))
            else:
                store._conn.execute(
                    "UPDATE agent_tokens SET token_hash = '' WHERE agent = ?",
                    (agent,))
                revoked.append(agent)
        store._conn.commit()
    for agent, scope in narrowed:
        prune_out_of_scope(store, agent, scope, keep_event_id)
    return revoked


def prune_out_of_scope(store: Store, agent: str,
                       scope: dict[str, list[str]],
                       keep_event_id: str | None = None) -> int:
    """Drop agent's unacked deliveries and batched events outside scope.

    Covers websocket replay and the webhook retry worker (both read
    deliveries) and the batch flush (reads batch_queue). Returns the
    number of rows removed.
    """
    removed = 0
    with store._lock:
        tables = {r[0] for r in store._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        queued = store._conn.execute(
            "SELECT d.agent, d.event_id, e.body FROM deliveries d"
            " JOIN events e ON e.id = d.event_id"
            " WHERE d.agent IN (?, ?) AND d.acked = 0",
            (agent, f"{agent}#webhook")).fetchall()
        batched = store._conn.execute(
            "SELECT b.event_id, e.body FROM batch_queue b"
            " JOIN events e ON e.id = b.event_id WHERE b.agent = ?",
            (agent,)).fetchall() if "batch_queue" in tables else []
        for key, event_id, body in queued:
            if event_id != keep_event_id and \
                    not event_in_scope(scope, json.loads(body)):
                removed += store._conn.execute(
                    "DELETE FROM deliveries WHERE agent = ? AND event_id = ?",
                    (key, event_id)).rowcount
        for event_id, body in batched:
            if event_id != keep_event_id and \
                    not event_in_scope(scope, json.loads(body)):
                removed += store._conn.execute(
                    "DELETE FROM batch_queue WHERE agent = ? AND event_id = ?",
                    (agent, event_id)).rowcount
        store._conn.commit()
    return removed


def purge_agent(store: Store, agent: str) -> None:
    """Delete an agent's subscriptions, webhook, gate/batch state and deliveries."""
    with store._lock:
        ensure_dynamic_tables(store._conn)
        tables = {r[0] for r in store._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        for table in _AGENT_TABLES:
            if table in tables:
                store._conn.execute(
                    f"DELETE FROM {table} WHERE agent = ?", (agent,))
        store._conn.execute(
            "DELETE FROM deliveries WHERE agent IN (?, ?)",
            (agent, f"{agent}#webhook"))
        store._conn.commit()


def sweep(store: Store) -> list[str]:
    """Remove expired or revoked delegated tokens and all their state.

    Returns the agents removed. Operator, signup and env tokens are
    never swept: their revocation tombstones must stay.
    """
    with store._lock:
        ensure_agent_tokens_table(store._conn)
        agents = [r[0] for r in store._conn.execute(
            "SELECT agent FROM agent_tokens WHERE issuer IS NOT NULL AND"
            " (token_hash = '' OR expires_at <= datetime('now'))")]
    for agent in agents:
        purge_agent(store, agent)
        with store._lock:
            store._conn.execute(
                "DELETE FROM agent_tokens WHERE agent = ? AND issuer IS NOT NULL"
                " AND (token_hash = '' OR expires_at <= datetime('now'))",
                (agent,))
            store._conn.commit()
    return agents
