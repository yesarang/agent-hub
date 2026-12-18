"""Subscription validation shared by the static file and the API.

`AGENT_HUB_SUBSCRIPTIONS` is checked when the hub starts and
`PUT /subscriptions/me` when an agent saves its subscriptions. Both call
`validate_subscription`, so the two paths accept the same shapes.
"""

from __future__ import annotations

import math
from typing import Any

from .conditions import parse_duration
from .webhook_delivery import validate_target


def valid_duration(value: Any) -> bool:
    """A batch duration: seconds as a number, or "<n>[s|m|h|d]".

    Booleans, negative values, nan and inf are rejected.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return False
    try:
        seconds = parse_duration(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return seconds is not None and math.isfinite(seconds) and seconds >= 0


def validate_subscription(sub: Any) -> None:
    """Raise ValueError if sub is not a subscription the hub can run.

    A `condition.all` or batch subscription needs a string `name` that
    is not empty or only whitespace: gate and batch state are keyed by it, so two unnamed ones
    for the same agent would share state.
    """
    if not isinstance(sub, dict):
        raise ValueError("each subscription must be an object")
    events = sub.get("events")
    condition = sub.get("condition")
    if condition is not None and not isinstance(condition, dict):
        raise ValueError("condition must be an object")
    cond_all = (condition or {}).get("all")
    if cond_all is not None and (
            not isinstance(cond_all, list) or not cond_all
            or not all(isinstance(e, str) for e in cond_all)):
        raise ValueError("condition.all must be a non-empty list of events")
    if events is None and cond_all is None or events is not None and (
            not isinstance(events, list)
            or not all(isinstance(e, str) for e in events)):
        raise ValueError("each subscription needs events")
    if "name" in sub and not isinstance(sub["name"], str):
        raise ValueError("name must be a string")
    if "filter" in sub and not isinstance(sub["filter"], dict):
        raise ValueError("filter must be an object")
    delivery = sub.get("delivery")
    if delivery is not None and not isinstance(delivery, (str, dict)):
        raise ValueError("delivery must be a string or an object")
    batch = delivery.get("batch") if isinstance(delivery, dict) else None
    if isinstance(delivery, dict) and "batch" in delivery:
        if not isinstance(batch, dict):
            raise ValueError("batch must be an object")
        for key in ("max_wait", "quiet_period"):
            if key in batch and not valid_duration(batch[key]):
                raise ValueError(
                    f"invalid batch {key}: use a non-negative number of"
                    " seconds or <n>s, <n>m, <n>h or <n>d")
    if (cond_all is not None or batch is not None) and not (
            sub.get("name") or "").strip():
        raise ValueError("condition/batch subscriptions require a name")
    if cond_all is not None and batch is not None:
        raise ValueError("condition.all with delivery.batch is not supported")
    if isinstance(delivery, dict) and delivery.get("kind") == "webhook":
        validate_target(delivery)  # https + secret required
