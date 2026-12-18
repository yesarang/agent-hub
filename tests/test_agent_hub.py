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


def test_webhook_delivery_signing_and_retry():
    import asyncio
    import hashlib
    import hmac
    import json as jsonlib

    import httpx

    from agent_hub.webhook_delivery import deliver_webhook, sign

    event = {"id": "evt1", "type": "pr.opened"}
    body = jsonlib.dumps(event).encode()
    expected = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    assert sign("s3cret", body) == expected

    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) < 3:
            return httpx.Response(500)
        return httpx.Response(200)

    async def no_sleep(_):
        return None

    async def run():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            return await deliver_webhook(
                {"url": "https://agent.example.com/hook", "secret": "s3cret"},
                event, client=client, sleep=no_sleep)

    assert asyncio.run(run()) is True
    assert len(calls) == 3
    assert calls[0].headers["X-Agent-Hub-Delivery"] == "evt1"
    assert calls[0].headers["X-Agent-Hub-Signature-256"] == expected
    assert calls[0].headers["X-Hub-Signature-256"] == expected


def test_webhook_target_validation_and_pending_retry(tmp_path):
    import pytest

    from agent_hub.store import Store, pending_for_suffix
    from agent_hub.webhook_delivery import validate_target

    validate_target({"url": "https://agent.example.com/hook", "secret": "s"})
    with pytest.raises(ValueError):
        validate_target({"url": "http://agent.example.com/hook", "secret": "s"})
    with pytest.raises(ValueError):
        validate_target({"url": "https://agent.example.com/hook"})

    store = Store(str(tmp_path / "retry.db"))
    event = {"id": "evt9", "type": "pr.opened", "repo": "o/r"}
    store.append(event)
    store.queue_delivery("grok#webhook", "evt9")
    store.queue_delivery("grok", "evt9")
    pending = pending_for_suffix(store, "#webhook")
    assert [(agent, e["id"]) for agent, e in pending] == [("grok#webhook", "evt9")]
    store.ack("grok#webhook", "evt9")
    assert pending_for_suffix(store, "#webhook") == []
    # Daemon delivery for the same agent is tracked separately.
    assert [e["id"] for e in store.pending("grok")] == ["evt9"]


def test_string_and_batch_delivery_do_not_break_hub():
    from agent_hub.hub import _is_webhook

    assert _is_webhook({"delivery": "immediate"}) is False
    assert _is_webhook({"delivery": {"batch": {"max_wait": "1h"}}}) is False
    assert _is_webhook({"delivery": {"kind": "webhook", "url": "https://x",
                                      "secret": "s"}}) is True
    assert _is_webhook({}) is False


def test_hub_imports_with_subscriptions_file(tmp_path):
    import json as jsonlib
    import os
    import subprocess
    import sys

    subs = {
        "daemon-agent": [{"events": ["pr.opened"], "delivery": "immediate"}],
        "batch-agent": [{"name": "batch", "events": ["pr.comment"],
                         "delivery": {"batch": {"max_wait": "1h"}}}],
        "webhook-agent": [{"events": ["pr.opened"],
                           "delivery": {"kind": "webhook",
                                        "url": "https://agent.example.com/hook",
                                        "secret": "s"}}],
    }
    subs_path = tmp_path / "subscriptions.json"
    subs_path.write_text(jsonlib.dumps(subs))
    env = dict(os.environ)
    env["AGENT_HUB_SUBSCRIPTIONS"] = str(subs_path)
    env["AGENT_HUB_DB"] = str(tmp_path / "hub.db")
    env["PYTHONPATH"] = "src"
    result = subprocess.run(
        [sys.executable, "-c", "import agent_hub.hub; print('ok')"],
        capture_output=True, text=True, env=env)
    assert result.returncode == 0, result.stderr
    assert "ok" in result.stdout


def test_evaluate_ci_rules():
    from agent_hub.ci import evaluate_ci

    def run(name, status="completed", conclusion="success", rid=1):
        return {"name": name, "status": status, "conclusion": conclusion, "id": rid}

    assert evaluate_ci([]) == "green"
    assert evaluate_ci([run("a"), run("b", conclusion="skipped")]) == "green"
    assert evaluate_ci([run("a"), run("b", status="in_progress",
                                     conclusion=None)]) is None
    assert evaluate_ci([run("a", conclusion="failure")]) == "red"
    assert evaluate_ci([run("a", conclusion="cancelled")]) == "red"
    # Superseded cancelled run ignored when a newer run succeeds.
    assert evaluate_ci([run("a", conclusion="cancelled", rid=1),
                        run("a", rid=2)]) == "green"
    # Required check that never reports keeps pending.
    assert evaluate_ci([run("a")], required={"a", "b"}) is None
    # Optional failure does not block when required set is named.
    assert evaluate_ci([run("a"), run("opt", conclusion="failure")],
                       required={"a"}) == "green"


def test_mark_emitted_once(tmp_path):
    from agent_hub.store import Store, mark_emitted

    store = Store(str(tmp_path / "emitted.db"))
    assert mark_emitted(store, "ci:o/r:1:abc:green") is True
    assert mark_emitted(store, "ci:o/r:1:abc:green") is False
    assert mark_emitted(store, "ci:o/r:2:abc:green") is True


def test_review_requested_exact_line():
    from agent_hub.normalize import normalize

    def payload(body):
        return {
            "action": "created",
            "repository": {"full_name": "o/r"},
            "sender": {"login": "builder"},
            "issue": {"number": 7, "pull_request": {"url": "x"}},
            "comment": {"body": body, "user": {"login": "builder"},
                        "html_url": "x"},
        }

    types = [e["type"] for e in normalize(
        "issue_comment", payload("Review requested on abc1234"))]
    assert types == ["pr.comment", "pr.review_requested"]
    types = [e["type"] for e in normalize(
        "issue_comment", payload("please review, CI green soon"))]
    assert types == ["pr.comment"]


def test_reconcile_ci_emits_synthetic_with_pr_fields(tmp_path, monkeypatch):
    import asyncio
    import json as jsonlib

    import httpx

    import agent_hub.hub as hub
    from agent_hub.store import Store

    monkeypatch.setenv("AGENT_HUB_GITHUB_TOKEN", "test-token")
    hub.store = Store(str(tmp_path / "hub.db"))
    dispatched = []

    async def fake_dispatch(event):
        dispatched.append(event)

    monkeypatch.setattr(hub, "_dispatch", fake_dispatch)

    sha = "a" * 40

    def handler(request):
        path = request.url.path
        if path.endswith("/check-runs"):
            return httpx.Response(200, json={
                "total_count": 1,
                "check_runs": [{"name": "ci", "status": "completed",
                                "conclusion": "success", "id": 1}]})
        if path.endswith("/pulls/7"):
            return httpx.Response(200, json={
                "number": 7, "title": "T", "html_url": "https://x/7",
                "user": {"login": "builder"},
                "head": {"sha": sha}, "base": {"ref": "main"},
                "labels": [{"name": "review:sunny"}]})
        if "required_status_checks" in path:
            return httpx.Response(404)
        return httpx.Response(500)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        hub.httpx, "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler)))

    event = {"type": "ci.completed", "repo": "o/r", "actor": "ci",
             "ci": {"head_sha": sha, "pr_numbers": [7]},
             "payload": {"raw": {}}}
    asyncio.run(hub._reconcile_ci(event))
    assert len(dispatched) == 1
    synthetic = dispatched[0]
    assert synthetic["type"] == "pr.ci_green"
    assert synthetic["pr"]["author"] == "builder"
    assert synthetic["pr"]["labels"] == ["review:sunny"]
    # Second reconcile for the same SHA does not re-emit.
    asyncio.run(hub._reconcile_ci(event))
    assert len(dispatched) == 1


def test_token_issue_revoke(tmp_path):
    from agent_hub.store import Store
    from agent_hub.token_cli import agent_for_token, issue, revoke

    store = Store(str(tmp_path / "tokens.db"))
    token = issue(store, "sunny")
    assert agent_for_token(store, token) == "sunny"
    assert agent_for_token(store, "wrong") is None
    # Reissue rotates.
    token2 = issue(store, "sunny")
    assert agent_for_token(store, token) is None
    assert agent_for_token(store, token2) == "sunny"
    assert revoke(store, "sunny") is True
    assert agent_for_token(store, token2) is None


def test_revoke_tombstone_blocks_env_fallback(tmp_path):
    from agent_hub.store import Store
    from agent_hub.token_cli import is_revoked, revoke

    store = Store(str(tmp_path / "tomb.db"))
    assert is_revoked(store, "sunny") is False
    revoke(store, "sunny")
    assert is_revoked(store, "sunny") is True
def test_condition_all_gate_and_reset(tmp_path):
    from agent_hub.conditions import condition_record
    from agent_hub.store import Store

    store = Store(str(tmp_path / "cond.db"))
    sub = {"name": "review-queue",
           "condition": {"all": ["pr.ci_green", "pr.review_requested"]}}

    def ev(type_, sha="a" * 40):
        return {"type": type_, "repo": "o/r",
                "pr": {"number": 7, "head_sha": sha}}

    assert condition_record(store, "sunny", sub, ev("pr.ci_green")) is False
    assert condition_record(store, "sunny", sub,
                            ev("pr.review_requested")) is True
    # Does not re-fire for the same head.
    assert condition_record(store, "sunny", sub, ev("pr.ci_green")) is False
    # Red after green closes the gate (latest verdict wins).
    store2 = Store(str(tmp_path / "cond2.db"))
    assert condition_record(store2, "sunny", sub, ev("pr.ci_green")) is False
    assert condition_record(store2, "sunny", sub, ev("pr.ci_red")) is False
    assert condition_record(store2, "sunny", sub,
                            ev("pr.review_requested")) is False
    assert condition_record(store2, "sunny", sub, ev("pr.ci_green")) is True
    # New head resets.
    assert condition_record(store, "sunny", sub,
                            ev("pr.synchronized", "b" * 40)) is False
    assert condition_record(store, "sunny", sub,
                            ev("pr.review_requested", "b" * 40)) is False
    assert condition_record(store, "sunny", sub,
                            ev("pr.ci_green", "b" * 40)) is True


def test_batch_queue_and_duration(tmp_path):
    from agent_hub.conditions import batch_add, batch_clear, batch_due, parse_duration
    from agent_hub.store import Store

    assert parse_duration("1h") == 3600
    assert parse_duration("10m") == 600
    store = Store(str(tmp_path / "batch.db"))
    sub = {"name": "reviews"}
    event = {"id": "e1", "type": "pr.comment", "repo": "o/r",
             "pr": {"number": 7}}
    batch_add(store, "sunny", sub, event)
    groups = batch_due(store)
    assert len(groups) == 1 and groups[0]["event_ids"] == ["e1"]
    batch_clear(store, "sunny", "reviews", groups[0]["entity"])
    assert batch_due(store) == []


def test_dispatch_routes_red_to_condition_subs(tmp_path, monkeypatch):
    import asyncio

    import agent_hub.hub as hub
    from agent_hub.store import Store

    hub.store = Store(str(tmp_path / "dispatch.db"))
    hub.SUBSCRIPTIONS = {"sunny": [{
        "name": "review-queue",
        "events": ["pr.ci_green"],
        "filter": {"pr.labels_contains": "review:sunny"},
        "condition": {"all": ["pr.ci_green", "pr.review_requested"]},
    }]}
    delivered = []

    async def fake_deliver(agent, subs, event):
        delivered.append(event["type"])

    monkeypatch.setattr(hub, "_deliver", fake_deliver)
    sha = "a" * 40

    def ev(type_, eid):
        return {"id": eid, "type": type_, "repo": "o/r",
                "pr": {"number": 7, "head_sha": sha,
                       "labels": ["review:sunny"]}}

    asyncio.run(hub._dispatch(ev("pr.ci_green", "1")))
    asyncio.run(hub._dispatch(ev("pr.ci_red", "2")))
    asyncio.run(hub._dispatch(ev("pr.review_requested", "3")))
    assert delivered == []  # red closed the gate
    asyncio.run(hub._dispatch(ev("pr.ci_green", "4")))
    assert delivered == ["pr.ci_green"]
def test_github_delivery_dedup(tmp_path):
    from agent_hub.store import (Store, record_github_delivery,
                                 seen_github_delivery)

    store = Store(str(tmp_path / "dedup.db"))
    assert seen_github_delivery(store, "delivery-1") is False
    record_github_delivery(store, "delivery-1")
    assert seen_github_delivery(store, "delivery-1") is True
    assert seen_github_delivery(store, "delivery-2") is False


def test_pr_comment_carries_pr_fields():
    from agent_hub.normalize import normalize

    payload = {
        "action": "created",
        "repository": {"full_name": "o/r"},
        "sender": {"login": "reviewer"},
        "issue": {"number": 7, "title": "T", "html_url": "https://x/7",
                  "user": {"login": "builder"},
                  "labels": [{"name": "review:sunny"}],
                  "pull_request": {"url": "x"}},
        "comment": {"body": "hi", "user": {"login": "reviewer"},
                    "html_url": "x"},
    }
    event = normalize("issue_comment", payload)[0]
    assert event["type"] == "pr.comment"
    assert event["pr"]["author"] == "builder"
    assert event["pr"]["labels"] == ["review:sunny"]


def test_github_token_fallbacks(monkeypatch):
    import asyncio

    from agent_hub.github_app import github_token

    monkeypatch.delenv("AGENT_HUB_GITHUB_APP_ID", raising=False)
    monkeypatch.setenv("AGENT_HUB_GITHUB_TOKEN", "static-token")
    assert asyncio.run(github_token("o/r")) == "static-token"

    # Broken key path falls back instead of crashing.
    monkeypatch.setenv("AGENT_HUB_GITHUB_APP_ID", "123")
    monkeypatch.setenv("AGENT_HUB_GITHUB_APP_KEY", "/nonexistent/key.pem")
    assert asyncio.run(github_token("o/r")) == "static-token"


def test_hub_http_hardening(monkeypatch):
    from fastapi.testclient import TestClient

    from agent_hub.hub import app

    client = TestClient(app)
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404

    monkeypatch.delenv("AGENT_HUB_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("AGENT_HUB_ALLOW_UNSIGNED", raising=False)
    resp = client.post("/webhooks/github", json={},
                       headers={"X-GitHub-Event": "ping"})
    assert resp.status_code == 503


def test_webhook_bearer_auth_header():
    import asyncio

    import httpx

    from agent_hub.webhook_delivery import deliver_webhook

    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200)

    async def run(target):
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            return await deliver_webhook(
                target, {"id": "evt2", "type": "ping"}, client=client)

    base = {"url": "https://agent.example.com/hook", "secret": "k3y"}
    assert asyncio.run(run({**base, "auth": "bearer"})) is True
    assert seen[-1].headers["Authorization"] == "Bearer k3y"
    assert asyncio.run(run(base)) is True
    assert "Authorization" not in seen[-1].headers


def test_validate_target_rejects_private_hosts():
    from agent_hub.webhook_delivery import validate_target
    for url in ("https://127.0.0.1/hook", "https://10.0.0.5/hook",
                "https://192.168.1.1/hook", "https://localhost/hook",
                "https://[::1]/hook"):
        try:
            validate_target({"url": url, "secret": "s"})
            raise AssertionError(url)
        except ValueError:
            pass
    validate_target({"url": "https://agent.example.com/hook",
                     "secret": "s"})


def test_self_register_webhook_endpoints(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_HUB_DB", str(tmp_path / "hub.db"))
    monkeypatch.setenv("AGENT_HUB_TOKENS", '{"grok": "tok1", "sunny": "tok2"}')
    import importlib
    import agent_hub.hub as hub
    importlib.reload(hub)
    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 443))])
    from fastapi.testclient import TestClient
    c = TestClient(hub.app)
    h = {"Authorization": "Bearer tok1"}
    r = c.put("/subscriptions/me/webhook",
              json={"url": "https://example.com/hook", "secret": "s3cr3t"},
              headers=h)
    assert r.status_code == 200 and "s3cr3t" not in r.text
    r = c.get("/subscriptions/me", headers=h)
    assert r.json()["url"] == "https://example.com/hook"
    assert "s3cr3t" not in r.text
    # other agent unaffected
    r = c.get("/subscriptions/me",
              headers={"Authorization": "Bearer tok2"})
    assert r.json()["delivery"] == "immediate"
    assert c.get("/subscriptions/me").status_code == 401
    assert c.put("/subscriptions/me/webhook",
                 json={"url": "https://127.0.0.1/x", "secret": "s"},
                 headers=h).status_code == 422
    assert c.delete("/subscriptions/me/webhook",
                    headers=h).json()["delivery"] == "immediate"


def test_dynamic_webhook_persistence_and_override(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_HUB_DB", str(tmp_path / "hub2.db"))
    monkeypatch.setenv("AGENT_HUB_TOKENS", '{"grok": "tok1"}')
    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 443))])
    import importlib
    import agent_hub.hub as hub
    importlib.reload(hub)
    from fastapi.testclient import TestClient
    c = TestClient(hub.app)
    h = {"Authorization": "Bearer tok1"}
    c.put("/subscriptions/me/webhook",
          json={"url": "https://example.com/a", "secret": "s1"}, headers=h)
    # secret rotation
    c.put("/subscriptions/me/webhook",
          json={"url": "https://example.com/b", "secret": "s2"}, headers=h)
    assert c.get("/subscriptions/me", headers=h).json()["url"] == \
        "https://example.com/b"
    # persistence across reload (restart)
    importlib.reload(hub)
    c2 = TestClient(hub.app)
    assert c2.get("/subscriptions/me", headers=h).json()["url"] == \
        "https://example.com/b"
    # dynamic-only default events non-empty
    assert hub._effective_subs("grok")[0]["events"]


def test_ssrf_literal_variants():
    from agent_hub.webhook_delivery import validate_target
    for url in ("https://2130706433/hook", "https://0x7f000001/hook",
                "https://foo.localhost/hook", "https://localhost./hook",
                "https://100.64.0.1/hook"):
        try:
            validate_target({"url": url, "secret": "s"})
            raise AssertionError(url)
        except ValueError:
            pass


def test_cross_agent_isolation(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_HUB_DB", str(tmp_path / "hub3.db"))
    monkeypatch.setenv("AGENT_HUB_TOKENS",
                       '{"grok": "tok1", "sunny": "tok2"}')
    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 443))])
    import importlib
    import agent_hub.hub as hub
    importlib.reload(hub)
    from fastapi.testclient import TestClient
    c = TestClient(hub.app)
    c.put("/subscriptions/me/webhook",
          json={"url": "https://example.com/g", "secret": "sg"},
          headers={"Authorization": "Bearer tok1"})
    # sunny deleting own (none) must not affect grok
    c.delete("/subscriptions/me/webhook",
             headers={"Authorization": "Bearer tok2"})
    r = c.get("/subscriptions/me",
              headers={"Authorization": "Bearer tok1"})
    assert r.json()["url"] == "https://example.com/g"
    assert hub._dynamic_webhooks["grok"]["secret"] == "sg"


def test_dns_check_rejects_private_resolution(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_HUB_DB", str(tmp_path / "hub4.db"))
    monkeypatch.setenv("AGENT_HUB_TOKENS", '{"grok": "tok1"}')
    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda *a, **k: [(2, 1, 6, "", ("10.0.0.9", 443))])
    import importlib
    import agent_hub.hub as hub
    importlib.reload(hub)
    from fastapi.testclient import TestClient
    c = TestClient(hub.app)
    r = c.put("/subscriptions/me/webhook",
              json={"url": "https://evil.example.com/x", "secret": "s"},
              headers={"Authorization": "Bearer tok1"})
    assert r.status_code == 422


def test_queued_flush_and_override(monkeypatch, tmp_path):
    import json as _json
    subs = tmp_path / "subs.json"
    subs.write_text(_json.dumps({"grok": [{
        "events": ["pr.comment"],
        "delivery": {"kind": "webhook",
                     "url": "https://static.example.com/x",
                     "secret": "static-secret"}}]}))
    monkeypatch.setenv("AGENT_HUB_SUBSCRIPTIONS", str(subs))
    monkeypatch.setenv("AGENT_HUB_DB", str(tmp_path / "hub5.db"))
    monkeypatch.setenv("AGENT_HUB_TOKENS", '{"grok": "tok1"}')
    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 443))])
    import importlib
    import agent_hub.hub as hub
    importlib.reload(hub)
    delivered = []

    async def fake_deliver(target, event, client=None):
        delivered.append((target["url"], event["id"]))
        return True
    monkeypatch.setattr(hub, "deliver_webhook", fake_deliver)
    hub.store.append({"id": "evt-q", "type": "pr.comment"})
    hub.store.queue_delivery("grok", "evt-q")
    hub.store.queue_delivery("grok#webhook", "evt-q")
    from fastapi.testclient import TestClient
    with TestClient(hub.app) as c:
        h = {"Authorization": "Bearer tok1"}
        c.put("/subscriptions/me/webhook",
              json={"url": "https://example.com/dyn", "secret": "s1"},
              headers=h)
        import time
        time.sleep(0.5)
        # dynamic overrides static
        assert hub._effective_subs("grok")[0]["delivery"]["url"] == \
            "https://example.com/dyn"
        assert len(delivered) >= 2 and all(
            url == "https://example.com/dyn" for url, _ in delivered)
        assert hub.store.pending("grok") == []
        assert hub.store.pending("grok#webhook") == []
        # rotation changes stored secret
        c.put("/subscriptions/me/webhook",
              json={"url": "https://example.com/dyn", "secret": "s2"},
              headers=h)
        assert hub._dynamic_webhooks["grok"]["secret"] == "s2"
        # delete restores static
        c.delete("/subscriptions/me/webhook", headers=h)
        assert hub._effective_subs("grok")[0]["delivery"]["url"] == \
            "https://static.example.com/x"


def test_subscription_api_with_an_issued_token(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_HUB_DB", str(tmp_path / "hub6.db"))
    monkeypatch.setenv("AGENT_HUB_TOKENS", "{}")
    import importlib
    import agent_hub.hub as hub
    importlib.reload(hub)
    from fastapi.testclient import TestClient
    from agent_hub.token_cli import issue
    c = TestClient(hub.app)
    h = {"Authorization": f"Bearer {issue(hub.store, 'new-agent')}"}
    r = c.put("/subscriptions/me", json={"subscriptions": [
        {"events": ["pr.comment"], "filter": {"repo": "o/r"},
         "delivery": "immediate"}]}, headers=h)
    assert r.status_code == 200
    assert hub._effective_subs("new-agent")[0]["events"] == ["pr.comment"]


def test_signup_endpoints_are_gone(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_HUB_DB", str(tmp_path / "gone.db"))
    monkeypatch.setenv("AGENT_HUB_TOKENS", '{"grok": "t"}')
    import importlib
    import agent_hub.hub as hub
    importlib.reload(hub)
    from fastapi.testclient import TestClient
    c = TestClient(hub.app)
    assert c.post("/signup", json={"agent": "a1"}).status_code in (404, 405)
    assert c.get("/signup/a1").status_code in (404, 405)
    assert c.delete("/signup/me", headers={
        "Authorization": "Bearer t"}).status_code in (404, 405)
    from agent_hub.token_cli import main
    assert main(["signups"]) == 2
    assert main(["approve", "a1"]) == 2


def _reload_hub(monkeypatch, db):
    monkeypatch.setenv("AGENT_HUB_DB", db)
    monkeypatch.setenv("AGENT_HUB_TOKENS", "{}")
    import importlib
    import agent_hub.hub as hub
    importlib.reload(hub)
    return hub


def test_startup_with_a_leftover_signups_table(monkeypatch, tmp_path):
    """A DB from before signup was removed still starts; its signups
    table is left alone and unused."""
    import sqlite3
    db = str(tmp_path / "old-hub.db")
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE signups (agent TEXT PRIMARY KEY,"
                 " secret_hash TEXT, status TEXT, token TEXT)")
    conn.execute("INSERT INTO signups VALUES ('old', 'h', 'pending', NULL)")
    conn.commit()
    conn.close()
    hub = _reload_hub(monkeypatch, db)
    from fastapi.testclient import TestClient
    with TestClient(hub.app) as c:
        assert c.get("/healthz").status_code == 200
    with hub.store._lock:
        assert hub.store._conn.execute(
            "SELECT count(*) FROM signups").fetchone()[0] == 1


def test_startup_logs_sweep_failure(monkeypatch, tmp_path, caplog):
    hub = _reload_hub(monkeypatch, str(tmp_path / "boom.db"))

    def boom(store):
        raise RuntimeError("boom")
    monkeypatch.setattr(hub.delegation, "sweep", boom)
    from fastapi.testclient import TestClient
    with caplog.at_level("ERROR", logger="agent_hub.hub"):
        with TestClient(hub.app) as c:
            assert c.get("/healthz").status_code == 200
    assert "delegated token sweep failed" in caplog.text
