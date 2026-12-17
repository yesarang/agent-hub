"""Normalize GitHub webhook payloads into agent-hub events."""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from typing import Any

REVIEW_REQUESTED_RE = re.compile(r"^Review requested on ([0-9a-f]{7,40})$", re.MULTILINE)


def _base(event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": uuid.uuid4().hex,
        "type": event_type,
        "repo": payload.get("repository", {}).get("full_name"),
        "actor": payload.get("sender", {}).get("login"),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "payload": {"raw": payload},
    }


def _pr_fields(event: dict[str, Any], pr: dict[str, Any]) -> None:
    event["pr"] = {
        "number": pr.get("number"),
        "author": pr.get("user", {}).get("login"),
        "head_sha": pr.get("head", {}).get("sha"),
        "labels": [label.get("name") for label in pr.get("labels", [])],
        "title": pr.get("title"),
        "url": pr.get("html_url"),
    }


def _issue_fields(event: dict[str, Any], issue: dict[str, Any]) -> None:
    event["issue"] = {
        "number": issue.get("number"),
        "author": issue.get("user", {}).get("login"),
        "labels": [label.get("name") for label in issue.get("labels", [])],
        "title": issue.get("title"),
        "url": issue.get("html_url"),
    }


def normalize(github_event: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Return zero or more normalized events for one webhook delivery."""
    action = payload.get("action")
    events: list[dict[str, Any]] = []

    if github_event == "pull_request":
        pr = payload["pull_request"]
        mapping = {
            "opened": "pr.opened",
            "reopened": "pr.reopened",
            "synchronize": "pr.synchronized",
            "labeled": "pr.labeled",
            "unlabeled": "pr.unlabeled",
        }
        if action == "closed":
            event_type = "pr.merged" if pr.get("merged") else "pr.closed"
        elif action in mapping:
            event_type = mapping[action]
        else:
            return []
        event = _base(event_type, payload)
        _pr_fields(event, pr)
        events.append(event)

    elif github_event == "issue_comment":
        comment = payload["comment"]
        is_pr = "pull_request" in payload["issue"]
        event = _base("pr.comment" if is_pr else "issue.comment", payload)
        if is_pr:
            issue = payload["issue"]
            event["pr"] = {
                "number": issue.get("number"),
                "author": issue.get("user", {}).get("login"),
                "labels": [label.get("name") for label in issue.get("labels", [])],
                "title": issue.get("title"),
                "url": issue.get("html_url"),
            }
        else:
            _issue_fields(event, payload["issue"])
        event["comment"] = {
            "author": comment.get("user", {}).get("login"),
            "body": comment.get("body", ""),
            "url": comment.get("html_url"),
        }
        events.append(event)
        match = REVIEW_REQUESTED_RE.search(comment.get("body", ""))
        if is_pr and match:
            req = _base("pr.review_requested", payload)
            req["pr"] = {"number": payload["issue"].get("number"),
                         "head_sha": match.group(1)}
            req["comment"] = event["comment"]
            events.append(req)

    elif github_event == "pull_request_review":
        pr = payload["pull_request"]
        review = payload["review"]
        event = _base("pr.review", payload)
        _pr_fields(event, pr)
        event["review"] = {
            "author": review.get("user", {}).get("login"),
            "state": review.get("state"),
            "body": review.get("body", ""),
            "commit_id": review.get("commit_id"),
        }
        events.append(event)

    elif github_event == "pull_request_review_comment":
        pr = payload["pull_request"]
        comment = payload["comment"]
        event = _base("pr.review_comment", payload)
        _pr_fields(event, pr)
        event["comment"] = {
            "author": comment.get("user", {}).get("login"),
            "body": comment.get("body", ""),
            "url": comment.get("html_url"),
        }
        events.append(event)

    elif github_event == "pull_request_review_thread":
        mapping = {
            "resolved": "pr.review_thread_resolved",
            "unresolved": "pr.review_thread_unresolved",
        }
        if action not in mapping:
            return []
        event = _base(mapping[action], payload)
        _pr_fields(event, payload["pull_request"])
        thread = payload.get("thread", {})
        comments = thread.get("comments") or []
        event["thread"] = {
            "node_id": thread.get("node_id"),
            "comment_count": len(comments),
            "first_comment_url": comments[0].get("html_url") if comments else None,
        }
        events.append(event)

    elif github_event == "issues":
        issue = payload["issue"]
        mapping = {
            "opened": "issue.opened",
            "closed": "issue.closed",
            "reopened": "issue.reopened",
            "labeled": "issue.labeled",
            "unlabeled": "issue.unlabeled",
            "assigned": "issue.assigned",
        }
        if action not in mapping:
            return []
        event = _base(mapping[action], payload)
        _issue_fields(event, issue)
        events.append(event)

    elif github_event in ("workflow_run", "check_run"):
        if action != "completed":
            return []
        run = payload[github_event]
        event = _base("ci.completed", payload)
        event["ci"] = {
            "kind": github_event,
            "name": run.get("name"),
            "conclusion": run.get("conclusion"),
            "head_sha": run.get("head_sha"),
            "url": run.get("html_url"),
            "pr_numbers": [pr.get("number") for pr in run.get("pull_requests", [])],
        }
        events.append(event)

    return events
