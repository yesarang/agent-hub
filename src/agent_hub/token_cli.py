"""Agent token issue/revoke CLI.

Usage:
  agent-hub-token issue <agent>    # prints the token once
  agent-hub-token revoke <agent>
  agent-hub-token list

Tokens are stored hashed (SHA-256) in the hub SQLite DB
(AGENT_HUB_DB, default agent-hub.db). The hub checks the DB on each
connection, so issue/revoke take effect without a restart. Env tokens
(AGENT_HUB_TOKENS) remain as a bootstrap fallback.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import sys

from .store import Store


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _ensure_table(store: Store) -> None:
    with store._lock:
        store._conn.execute(
            "CREATE TABLE IF NOT EXISTS agent_tokens ("
            " agent TEXT PRIMARY KEY, token_hash TEXT NOT NULL)")
        store._conn.commit()


def issue(store: Store, agent: str) -> str:
    _ensure_table(store)
    token = secrets.token_urlsafe(32)
    with store._lock:
        store._conn.execute(
            "INSERT INTO agent_tokens (agent, token_hash) VALUES (?,?)"
            " ON CONFLICT(agent) DO UPDATE SET token_hash=excluded.token_hash",
            (agent, hash_token(token)))
        store._conn.commit()
    return token


def revoke(store: Store, agent: str) -> bool:
    """Revoke by tombstone: DB state is authoritative over env tokens,
    so a revoked agent cannot fall back to AGENT_HUB_TOKENS."""
    _ensure_table(store)
    with store._lock:
        store._conn.execute(
            "INSERT INTO agent_tokens (agent, token_hash) VALUES (?, '')"
            " ON CONFLICT(agent) DO UPDATE SET token_hash = ''",
            (agent,))
        ensure_signups_table(store._conn)
        store._conn.execute(
            "DELETE FROM signups WHERE agent = ?", (agent,))
        store._conn.commit()
    return True


def is_revoked(store: Store, agent: str) -> bool:
    _ensure_table(store)
    with store._lock:
        row = store._conn.execute(
            "SELECT token_hash FROM agent_tokens WHERE agent = ?",
            (agent,)).fetchone()
    return row is not None and row[0] == ""


def agent_for_token(store: Store, token: str) -> str | None:
    _ensure_table(store)
    with store._lock:
        row = store._conn.execute(
            "SELECT agent FROM agent_tokens WHERE token_hash = ?",
            (hash_token(token),)).fetchone()
    return row[0] if row else None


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
    if len(argv) == 2 and argv[0] == "issue":
        print(issue(store, argv[1]))
        return 0
    if len(argv) == 2 and argv[0] == "revoke":
        print("revoked" if revoke(store, argv[1]) else "no such agent")
        return 0
    if argv == ["list"]:
        _ensure_table(store)
        with store._lock:
            rows = store._conn.execute(
                "SELECT agent FROM agent_tokens ORDER BY agent").fetchall()
        for (agent,) in rows:
            print(agent)
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
