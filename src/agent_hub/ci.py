"""pr.ci_green / pr.ci_red determination (design section 6.1).

Pure evaluation over the full check-run set for a head SHA; the hub
fetches that set from the GitHub API on each CI completion webhook.
"""

from __future__ import annotations

from typing import Any

GREEN_CONCLUSIONS = {"success", "skipped", "neutral"}
RED_CONCLUSIONS = {"failure", "timed_out", "action_required"}


def latest_per_check(check_runs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Latest run per check name; superseded runs are ignored."""
    latest: dict[str, dict[str, Any]] = {}
    for run in check_runs:
        name = run.get("name")
        if not name:
            continue
        current = latest.get(name)
        if current is None or (run.get("id") or 0) > (current.get("id") or 0):
            latest[name] = run
    return latest


def evaluate_ci(check_runs: list[dict[str, Any]],
                required: set[str] | None = None) -> str | None:
    """Return "green", "red", or None (pending) for one head SHA.

    required: branch-protection required check names. None or empty means
    every reported check counts as required. A required check that never
    reports keeps the SHA pending. No checks and no required set is green.
    """
    latest = latest_per_check(check_runs)
    if required:
        names = required
    else:
        names = set(latest)
        if not names:
            return "green"

    pending = False
    for name in names:
        run = latest.get(name)
        if run is None:
            pending = True  # required check never reported
            continue
        if run.get("status") != "completed":
            pending = True  # queued / in_progress
            continue
        conclusion = run.get("conclusion")
        if conclusion in RED_CONCLUSIONS or conclusion == "cancelled":
            return "red"
        if conclusion not in GREEN_CONCLUSIONS:
            pending = True
    return None if pending else "green"
