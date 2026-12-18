"""Agent token issue/revoke CLI.

Usage:
  agent-hub-token issue <agent> [--issuer] [--repos owner/repo,...]
                                   # prints the token once
  agent-hub-token revoke <agent>   # an issuer's delegated tokens too
  agent-hub-token list
  agent-hub-token signups
  agent-hub-token approve <agent>
  agent-hub-token reject <agent>

--issuer lets the agent mint scoped, expiring tokens for child agents
named <agent>/<name> with POST /tokens (see docs/design.md). --repos
limits the token, and so everything it delegates, to those repos.
Rotating a token with plain `issue` keeps its --issuer and --repos.

Tokens are stored hashed (SHA-256) in the hub SQLite DB
(AGENT_HUB_DB, default agent-hub.db). The hub checks the DB on each
connection, so issue/revoke take effect without a restart. Env tokens
(AGENT_HUB_TOKENS) remain as a bootstrap fallback.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sys

from .store import Store


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


AGENT_TOKEN_COLUMNS = {
    # column -> definition added to an older table by ALTER TABLE
    "issuer": "TEXT",
    "scope": "TEXT",
    "expires_at": "TEXT",
    "can_delegate": "INTEGER NOT NULL DEFAULT 0",
}

_NAME = re.compile(r"[A-Za-z0-9-]{1,64}")


def valid_agent_name(name: object, child: bool = False) -> bool:
    """ASCII [A-Za-z0-9-]{1,64}; a delegated child is <issuer>/<name>.

    Exactly one slash is allowed, and only for a child, so a child can
    never collide with an operator-issued or signed-up agent.
    """
    if not isinstance(name, str):
        return False
    parts = name.split("/")
    if child:
        return len(parts) == 2 and all(_NAME.fullmatch(p) for p in parts)
    return len(parts) == 1 and bool(_NAME.fullmatch(name))


def ensure_agent_tokens_table(conn) -> None:
    """Create agent_tokens, or add the delegation columns to an older one.

    The hub and this CLI share this one definition. The caller holds
    store._lock. A NULL scope means unscoped and a NULL expires_at means
    no expiry, so rows that predate these columns keep working as before.
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS agent_tokens ("
        " agent TEXT PRIMARY KEY, token_hash TEXT NOT NULL,"
        " issuer TEXT, scope TEXT, expires_at TEXT,"
        " can_delegate INTEGER NOT NULL DEFAULT 0)")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(agent_tokens)")}
    for col, ddl in AGENT_TOKEN_COLUMNS.items():
        if col not in cols:
            conn.execute(f"ALTER TABLE agent_tokens ADD COLUMN {col} {ddl}")
    conn.commit()


def ensure_dynamic_tables(conn) -> None:
    """Create the tables behind PUT /subscriptions/me[/webhook].

    The caller holds store._lock.
    """
    conn.execute("CREATE TABLE IF NOT EXISTS dynamic_webhooks "
                 "(agent TEXT PRIMARY KEY, target TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS dynamic_subscriptions "
                 "(agent TEXT PRIMARY KEY, subs TEXT)")
    conn.commit()


def _ensure_table(store: Store) -> None:
    with store._lock:
        ensure_agent_tokens_table(store._conn)


def issue(store: Store, agent: str, can_delegate: bool | None = None,
          scope: dict | None = None) -> str:
    """Issue or rotate an operator token (no issuer, no expiry).

    can_delegate=None and scope=None keep the current values, so a plain
    rotation neither takes an issuer's delegation away nor widens its
    scope.
    """
    _ensure_table(store)
    token = secrets.token_urlsafe(32)
    scope_json = json.dumps(scope) if scope is not None else None
    with store._lock:
        store._conn.execute(
            "INSERT INTO agent_tokens (agent, token_hash, issuer, scope,"
            " expires_at, can_delegate) VALUES (?,?,NULL,?,NULL,?)"
            " ON CONFLICT(agent) DO UPDATE SET"
            " token_hash=excluded.token_hash, issuer=NULL,"
            " scope=COALESCE(excluded.scope, agent_tokens.scope),"
            " expires_at=NULL,"
            " can_delegate=COALESCE(?, agent_tokens.can_delegate)",
            (agent, hash_token(token), scope_json, int(bool(can_delegate)),
             None if can_delegate is None else int(can_delegate)))
        store._conn.commit()
    return token


def claim_token(store: Store, agent: str) -> str | None:
    """Issue a first token for a signed-up agent, or None if the name
    already has a row (a live token, or a revocation tombstone).

    One INSERT, so an operator `issue` that lands just before the claim
    is never overwritten.
    """
    _ensure_table(store)
    token = secrets.token_urlsafe(32)
    with store._lock:
        cur = store._conn.execute(
            "INSERT INTO agent_tokens (agent, token_hash) VALUES (?, ?)"
            " ON CONFLICT(agent) DO NOTHING", (agent, hash_token(token)))
        store._conn.commit()
    return token if cur.rowcount == 1 else None


def revoke(store: Store, agent: str) -> bool:
    """Revoke by tombstone: DB state is authoritative over env tokens,
    so a revoked agent cannot fall back to AGENT_HUB_TOKENS.

    Revoking an issuer also revokes every token it delegated. The
    agent's and its children's subscriptions, webhook targets, gate and
    batch state and queued deliveries are deleted, so a later holder of
    a name gets no replay. A CLI revoke runs outside the hub process, so
    it can't close live connections; the hub's token recheck drops them
    within 30 seconds.
    """
    from .delegation import purge_agent  # delegation imports this module

    _ensure_table(store)
    with store._lock:
        children = [r[0] for r in store._conn.execute(
            "SELECT agent FROM agent_tokens WHERE issuer = ?", (agent,))]
        store._conn.execute(
            "INSERT INTO agent_tokens (agent, token_hash) VALUES (?, '')"
            " ON CONFLICT(agent) DO UPDATE SET token_hash = '',"
            " can_delegate = 0",
            (agent,))
        store._conn.execute(
            "UPDATE agent_tokens SET token_hash = '' WHERE issuer = ?",
            (agent,))
        ensure_signups_table(store._conn)
        store._conn.execute(
            "DELETE FROM signups WHERE agent = ?", (agent,))
        store._conn.commit()
    for name in [agent, *children]:
        purge_agent(store, name)
    return True


def is_revoked(store: Store, agent: str) -> bool:
    _ensure_table(store)
    with store._lock:
        row = store._conn.execute(
            "SELECT token_hash FROM agent_tokens WHERE agent = ?",
            (agent,)).fetchone()
    return row is not None and row[0] == ""


def agent_for_token(store: Store, token: str) -> str | None:
    """The agent a DB token belongs to, or None if unknown or expired."""
    _ensure_table(store)
    with store._lock:
        row = store._conn.execute(
            "SELECT agent FROM agent_tokens WHERE token_hash = ?"
            " AND token_hash <> ''"
            " AND (expires_at IS NULL OR expires_at > datetime('now'))",
            (hash_token(token),)).fetchone()
    return row[0] if row else None


def token_info(store: Store, agent: str) -> dict | None:
    """The DB row for agent as a dict, or None (env-only or unknown)."""
    _ensure_table(store)
    with store._lock:
        row = store._conn.execute(
            "SELECT token_hash, issuer, scope, expires_at, can_delegate,"
            " expires_at IS NOT NULL AND expires_at <= datetime('now')"
            " FROM agent_tokens WHERE agent = ?", (agent,)).fetchone()
    if row is None:
        return None
    return {"revoked": row[0] == "", "issuer": row[1],
            "scope": json.loads(row[2]) if row[2] else None,
            "expires_at": row[3], "can_delegate": bool(row[4]),
            "expired": bool(row[5])}


def ensure_signups_table(conn) -> None:
    """Create the signups table, or add created_at to an older one.

    The hub and this CLI share this one definition. The caller holds
    store._lock. Rows that predate created_at get the current time,
    so their age counts from the migration.
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS signups (agent TEXT PRIMARY KEY,"
        " secret_hash TEXT, status TEXT, token TEXT,"
        " created_at TEXT DEFAULT CURRENT_TIMESTAMP)")
    cols = [r[1] for r in conn.execute("PRAGMA table_info(signups)")]
    if "created_at" not in cols:
        # SQLite can't add a column with a non-constant default to a
        # table that has rows, so add it bare and backfill.
        conn.execute("ALTER TABLE signups ADD COLUMN created_at TEXT")
        conn.execute(
            "UPDATE signups SET created_at=CURRENT_TIMESTAMP"
            " WHERE created_at IS NULL")
    conn.commit()


def cleanup(store: Store, max_age_days: int = 30) -> int:
    """Delete pending signups older than max_age_days; return the count.

    Approved and claimed signups are kept.
    """
    days = int(max_age_days)
    if days < 0:
        raise ValueError("max_age_days must be >= 0")
    with store._lock:
        ensure_signups_table(store._conn)
        store._conn.execute(
            "UPDATE signups SET created_at=CURRENT_TIMESTAMP"
            " WHERE created_at IS NULL")
        cur = store._conn.execute(
            "DELETE FROM signups WHERE status='pending' AND "
            "created_at < datetime('now', ?)",
            (f"-{days} days",))
        store._conn.commit()
        return cur.rowcount


def _issue_cmd(store: Store, args: list[str]) -> int:
    agent, rest = args[0], args[1:]
    can_delegate: bool | None = None
    scope: dict | None = None
    while rest:
        flag = rest.pop(0)
        if flag == "--issuer":
            can_delegate = True
        elif flag == "--repos" and rest:
            repos = [r for r in rest.pop(0).split(",") if r]
            if not repos or not all(
                    re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", r)
                    for r in repos):
                print("--repos takes owner/repo[,owner/repo...]",
                      file=sys.stderr)
                return 2
            scope = {"repos": sorted(set(repos)), "prs": []}
        else:
            print(__doc__, file=sys.stderr)
            return 2
    if not valid_agent_name(agent):
        print("agent name must be 1-64 ASCII letters, digits or -;"
              " <issuer>/<name> tokens are minted with POST /tokens",
              file=sys.stderr)
        return 2
    print(issue(store, agent, can_delegate=can_delegate, scope=scope))
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    store = Store(os.environ.get("AGENT_HUB_DB", "agent-hub.db"))
    if argv == ["signups"]:
        with store._lock:
            ensure_signups_table(store._conn)
            rows = store._conn.execute(
                "SELECT agent, status FROM signups").fetchall()
        for agent, status in rows:
            print(agent, status)
        return 0
    if len(argv) == 2 and argv[0] in ("approve", "reject"):
        with store._lock:
            ensure_signups_table(store._conn)
            row = store._conn.execute(
                "SELECT status FROM signups WHERE agent=?",
                (argv[1],)).fetchone()
        if not row:
            print("no such signup", argv[1])
            return 1
        if argv[0] == "approve" and row[0] != "pending":
            print("signup not pending", argv[1], row[0])
            return 1
        if argv[0] == "reject":
            with store._lock:
                store._conn.execute(
                    "DELETE FROM signups WHERE agent=?", (argv[1],))
                store._conn.commit()
            print("rejected", argv[1])
            return 0
        with store._lock:
            store._conn.execute(
                "UPDATE signups SET status='approved', token=NULL WHERE agent=?",
                (argv[1],))
            store._conn.commit()
        print("approved", argv[1])
        return 0
    if len(argv) >= 2 and argv[0] == "issue":
        return _issue_cmd(store, argv[1:])
    if len(argv) == 2 and argv[0] == "revoke":
        print("revoked" if revoke(store, argv[1]) else "no such agent")
        return 0
    if argv == ["list"]:
        _ensure_table(store)
        with store._lock:
            rows = store._conn.execute(
                "SELECT agent, issuer, can_delegate, expires_at"
                " FROM agent_tokens ORDER BY agent").fetchall()
        for agent, issuer, can_delegate, expires_at in rows:
            notes = (["issuer"] if can_delegate else []) + (
                [f"delegated by {issuer}, expires {expires_at}"]
                if issuer else [])
            print(agent, *(f"({n})" for n in notes))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
