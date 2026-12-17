import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from agent_hub.normalize import normalize
from agent_hub.store import Store, matches


def pr_payload(action="opened", merged=False):
    return {
        "action": action,
        "repository": {"full_name": "yesarang/taxy"},
        "sender": {"login": "sunny-taxy[bot]"},
        "pull_request": {
            "number": 42,
            "user": {"login": "sunny-taxy[bot]"},
            "head": {"sha": "abc1234"},
            "labels": [{"name": "review:sunny"}],
            "title": "Test PR",
            "html_url": "https://github.com/yesarang/taxy/pull/42",
            "merged": merged,
        },
    }


def test_pr_opened_and_merged():
    assert normalize("pull_request", pr_payload())[0]["type"] == "pr.opened"
    closed = pr_payload(action="closed", merged=True)
    assert normalize("pull_request", closed)[0]["type"] == "pr.merged"


def test_review_requested_comment():
    payload = {
        "action": "created",
        "repository": {"full_name": "yesarang/taxy"},
        "sender": {"login": "sunny-taxy[bot]"},
        "issue": {"number": 42, "pull_request": {"url": "x"}},
        "comment": {
            "user": {"login": "sunny-taxy[bot]"},
            "body": "Review requested on abc1234",
            "html_url": "https://example.com/c1",
        },
    }
    types = [e["type"] for e in normalize("issue_comment", payload)]
    assert types == ["pr.comment", "pr.review_requested"]


def test_review_thread_resolved_and_unresolved():
    payload = pr_payload()
    payload["thread"] = {
        "node_id": "PRRT_1",
        "comments": [{"html_url": "https://example.com/c9"}],
    }
    payload["action"] = "resolved"
    event = normalize("pull_request_review_thread", payload)[0]
    assert event["type"] == "pr.review_thread_resolved"
    assert event["pr"]["number"] == 42
    assert event["thread"]["node_id"] == "PRRT_1"
    assert event["thread"]["first_comment_url"] == "https://example.com/c9"

    payload["action"] = "unresolved"
    event = normalize("pull_request_review_thread", payload)[0]
    assert event["type"] == "pr.review_thread_unresolved"


def test_issue_labeled():
    payload = {
        "action": "labeled",
        "repository": {"full_name": "yesarang/taxy"},
        "sender": {"login": "yesarang"},
        "issue": {
            "number": 7,
            "user": {"login": "yesarang"},
            "labels": [{"name": "ready"}],
            "title": "Do thing",
            "html_url": "https://example.com/i7",
        },
    }
    event = normalize("issues", payload)[0]
    assert event["type"] == "issue.labeled"
    assert event["issue"]["labels"] == ["ready"]


def test_subscription_match_and_store(tmp_path):
    event = normalize("pull_request", pr_payload())[0]
    sub = {"events": ["pr.opened"], "filter": {"pr.author": "sunny-taxy[bot]"}}
    assert matches(sub, event)
    assert not matches({"events": ["pr.closed"]}, event)

    store = Store(str(tmp_path / "test.db"))
    store.append(event)
    store.queue_delivery("sunny", event["id"])
    assert [e["id"] for e in store.pending("sunny")] == [event["id"]]
    store.ack("sunny", event["id"])
    assert store.pending("sunny") == []
