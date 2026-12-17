"""SQLite event log + subscription matching for agent-hub."""

from __future__ import annotations

import json
import sqlite3
import threading
from typing import Any


class Store:
    def __init__(self, path: str = "agent-hub.db") -> None:
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT UNIQUE NOT NULL,
                    type TEXT NOT NULL,
                    repo TEXT,
                    body TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS github_deliveries (
                    delivery_id TEXT PRIMARY KEY,
                    received_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                CREATE TABLE IF NOT EXISTS emitted (
                    key TEXT PRIMARY KEY
                );
                CREATE TABLE IF NOT EXISTS deliveries (
                    agent TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    acked INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (agent, event_id)
                );
                """
            )
            self._conn.commit()

    def append(self, event: dict[str, Any]) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO events (id, type, repo, body) VALUES (?,?,?,?)",
                (event["id"], event["type"], event.get("repo"), json.dumps(event)),
            )
            self._conn.commit()
            return cur.lastrowid or 0

    def queue_delivery(self, agent: str, event_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO deliveries (agent, event_id) VALUES (?,?)",
                (agent, event_id),
            )
            self._conn.commit()

    def pending(self, agent: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """SELECT e.body FROM deliveries d JOIN events e ON e.id = d.event_id
                   WHERE d.agent = ? AND d.acked = 0 ORDER BY e.seq""",
                (agent,),
            ).fetchall()
        return [json.loads(row[0]) for row in rows]

    def ack(self, agent: str, event_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE deliveries SET acked = 1 WHERE agent = ? AND event_id = ?",
                (agent, event_id),
            )
            self._conn.commit()


def matches(subscription: dict[str, Any], event: dict[str, Any]) -> bool:
    """Simple subscription match: event type + flat filter fields."""
    if event["type"] not in subscription.get("events", []):
        return False
    for key, expected in subscription.get("filter", {}).items():
        if key.endswith("labels_contains"):
            container: Any = event
            for part in (key[: -len("labels_contains")] + "labels").split("."):
                if not isinstance(container, dict):
                    return False
                container = container.get(part)
            if expected not in (container or []):
                return False
            continue
        actual: Any = event
        for part in key.split("."):
            if not isinstance(actual, dict):
                return False
            actual = actual.get(part)
        if actual != expected:
            return False
    return True


def pending_for_suffix(store: Store, suffix: str) -> list[tuple[str, dict[str, Any]]]:
    """Unacked deliveries whose agent key ends with suffix (e.g. '#webhook')."""
    with store._lock:
        rows = store._conn.execute(
            """SELECT d.agent, e.body FROM deliveries d
               JOIN events e ON e.id = d.event_id
               WHERE d.agent LIKE ? AND d.acked = 0 ORDER BY e.seq""",
            (f"%{suffix}",),
        ).fetchall()
    return [(agent, json.loads(body)) for agent, body in rows]


def mark_emitted(store: Store, key: str) -> bool:
    """True the first time a synthetic-event key is marked, else False."""
    with store._lock:
        cur = store._conn.execute(
            "INSERT OR IGNORE INTO emitted (key) VALUES (?)", (key,))
        store._conn.commit()
        return cur.rowcount == 1


def was_emitted(store: Store, key: str) -> bool:
    with store._lock:
        row = store._conn.execute(
            "SELECT 1 FROM emitted WHERE key = ?", (key,)).fetchone()
    return row is not None


def _get_event(self: Store, event_id: str) -> dict[str, Any] | None:
    with self._lock:
        row = self._conn.execute(
            "SELECT body FROM events WHERE id = ?", (event_id,)).fetchone()
    return json.loads(row[0]) if row else None


Store.get_event = _get_event  # type: ignore[attr-defined]
def seen_github_delivery(store: Store, delivery_id: str) -> bool:
    """True if this GitHub delivery id was already processed."""
    with store._lock:
        row = store._conn.execute(
            "SELECT 1 FROM github_deliveries WHERE delivery_id = ?",
            (delivery_id,)).fetchone()
    return row is not None


def record_github_delivery(store: Store, delivery_id: str) -> None:
    """Record a delivery id after successful dispatch.

    Recording only after dispatch means a crash-then-redeliver still
    processes the events; a rare concurrent double-process is tolerated
    downstream (at-least-once, design section 7).
    """
    with store._lock:
        store._conn.execute(
            "INSERT OR IGNORE INTO github_deliveries (delivery_id) VALUES (?)",
            (delivery_id,))
        store._conn.commit()
