"""condition.all and batch delivery state (design section 6).

State lives in SQLite so it survives hub restarts.
"""

from __future__ import annotations

import json
import time
from typing import Any

from .store import Store


def entity_key(event: dict[str, Any]) -> str | None:
    repo = event.get("repo")
    pr = event.get("pr", {})
    issue = event.get("issue", {})
    if pr.get("number"):
        return f"{repo}#pr{pr['number']}"
    if issue.get("number"):
        return f"{repo}#issue{issue['number']}"
    return None


def _ensure_tables(store: Store) -> None:
    with store._lock:
        store._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS condition_state (
                agent TEXT NOT NULL,
                subscription TEXT NOT NULL,
                entity TEXT NOT NULL,
                seen TEXT NOT NULL DEFAULT '[]',
                head_sha TEXT,
                PRIMARY KEY (agent, subscription, entity)
            );
            CREATE TABLE IF NOT EXISTS batch_queue (
                agent TEXT NOT NULL,
                subscription TEXT NOT NULL,
                entity TEXT NOT NULL,
                event_id TEXT NOT NULL,
                queued_at REAL NOT NULL,
                PRIMARY KEY (agent, subscription, entity, event_id)
            );
            """
        )
        store._conn.commit()


def condition_record(store: Store, agent: str, sub: dict[str, Any],
                     event: dict[str, Any]) -> bool:
    """Record an event toward condition.all; True when the gate opens.

    A new head (pr.synchronized, or a different head_sha) resets state.
    The gate opens once per entity+head; later events do not re-fire
    until a reset.
    """
    _ensure_tables(store)
    entity = entity_key(event)
    if entity is None:
        return False
    wanted = sub.get("condition", {}).get("all", [])
    head = event.get("pr", {}).get("head_sha")
    name = sub.get("name", "")
    with store._lock:
        row = store._conn.execute(
            "SELECT seen, head_sha FROM condition_state"
            " WHERE agent=? AND subscription=? AND entity=?",
            (agent, name, entity)).fetchone()
        seen: list[str] = json.loads(row[0]) if row else []
        stored_head = row[1] if row else None
        if event["type"] == "pr.synchronized" or (
                head and stored_head and head != stored_head):
            seen = []
            stored_head = head
        already_open = all(w in seen for w in wanted) and bool(wanted)
        # Latest CI verdict wins (design 6.1): red closes a green gate.
        if event["type"] == "pr.ci_red" and "pr.ci_green" in seen:
            seen.remove("pr.ci_green")
            already_open = False
        if event["type"] == "pr.ci_green" and "pr.ci_red" in seen:
            seen.remove("pr.ci_red")
            already_open = False
        if event["type"] in wanted and event["type"] not in seen:
            seen.append(event["type"])
        store._conn.execute(
            "INSERT INTO condition_state (agent, subscription, entity, seen, head_sha)"
            " VALUES (?,?,?,?,?)"
            " ON CONFLICT(agent, subscription, entity)"
            " DO UPDATE SET seen=excluded.seen, head_sha=excluded.head_sha",
            (agent, name, entity, json.dumps(seen), head or stored_head))
        store._conn.commit()
    return bool(wanted) and all(w in seen for w in wanted) and not already_open


def batch_add(store: Store, agent: str, sub: dict[str, Any],
              event: dict[str, Any]) -> None:
    _ensure_tables(store)
    entity = entity_key(event) or event.get("repo") or ""
    with store._lock:
        store._conn.execute(
            "INSERT OR IGNORE INTO batch_queue"
            " (agent, subscription, entity, event_id, queued_at)"
            " VALUES (?,?,?,?,?)",
            (agent, sub.get("name", ""), entity, event["id"], time.time()))
        store._conn.commit()


def batch_due(store: Store, now: float | None = None) -> list[dict[str, Any]]:
    """Batches whose max_wait or quiet_period elapsed, per subscription config
    supplied by the caller via `policies` in batch_flush."""
    _ensure_tables(store)
    with store._lock:
        rows = store._conn.execute(
            "SELECT agent, subscription, entity, event_id, queued_at"
            " FROM batch_queue ORDER BY queued_at").fetchall()
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    for agent, subscription, entity, event_id, queued_at in rows:
        group = groups.setdefault(
            (agent, subscription, entity),
            {"agent": agent, "subscription": subscription, "entity": entity,
             "event_ids": [], "first": queued_at, "last": queued_at})
        group["event_ids"].append(event_id)
        group["last"] = max(group["last"], queued_at)
    return list(groups.values())


def batch_clear(store: Store, agent: str, subscription: str, entity: str) -> None:
    with store._lock:
        store._conn.execute(
            "DELETE FROM batch_queue WHERE agent=? AND subscription=? AND entity=?",
            (agent, subscription, entity))
        store._conn.commit()


def parse_duration(value: str | int | float | None) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    value = value.strip()
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    if value and value[-1] in units:
        return float(value[:-1]) * units[value[-1]]
    return float(value)
