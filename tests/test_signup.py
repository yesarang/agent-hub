"""Signup, self-delete and GET /subscriptions/me (issue #37)."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from agent_hub.token_cli import issue, main, revoke  # noqa: E402


def _hub(monkeypatch, tmp_path, tokens=None, subscriptions=None):
    monkeypatch.setenv("AGENT_HUB_DB", str(tmp_path / "hub.db"))
    monkeypatch.setenv("AGENT_HUB_TOKENS", json.dumps(tokens or {}))
    if subscriptions is not None:
        path = tmp_path / "subs.json"
        path.write_text(json.dumps(subscriptions))
        monkeypatch.setenv("AGENT_HUB_SUBSCRIPTIONS", str(path))
    else:
        monkeypatch.delenv("AGENT_HUB_SUBSCRIPTIONS", raising=False)
    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 443))])
    import importlib
    import agent_hub.hub as hub
    importlib.reload(hub)
    from fastapi.testclient import TestClient
    return hub, TestClient(hub.app)


def _signup(c, agent="newbie"):
    r = c.post("/signup", json={"agent": agent})
    assert r.status_code == 200, r.text
    return r.json()["secret"]


def _status(c, secret, agent="newbie"):
    return c.get(f"/signup/{agent}", headers={"X-Signup-Secret": secret})


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


# --- signup ----------------------------------------------------------------

def test_wrong_or_missing_secret(monkeypatch, tmp_path):
    hub, c = _hub(monkeypatch, tmp_path)
    _signup(c)
    assert _status(c, "wrong").status_code == 401
    assert c.get("/signup/newbie").status_code == 401
    assert _status(c, "x", agent="nobody").status_code == 401


def test_duplicate_signup(monkeypatch, tmp_path):
    hub, c = _hub(monkeypatch, tmp_path)
    _signup(c)
    assert c.post("/signup", json={"agent": "newbie"}).status_code == 409


@pytest.mark.parametrize("taken_by", ["db", "env", "static", "revoked"])
def test_signup_takeover_guards(monkeypatch, tmp_path, taken_by):
    hub, c = _hub(
        monkeypatch, tmp_path,
        tokens={"newbie": "env-tok"} if taken_by == "env" else None,
        subscriptions={"newbie": [{"events": ["pr.opened"]}]}
        if taken_by == "static" else None)
    if taken_by == "db":
        issue(hub.store, "newbie")
    if taken_by == "revoked":
        revoke(hub.store, "newbie")
    assert c.post("/signup", json={"agent": "newbie"}).status_code == 409


def test_claim_is_one_time(monkeypatch, tmp_path):
    hub, c = _hub(monkeypatch, tmp_path)
    secret = _signup(c)
    assert _status(c, secret).json() == {"agent": "newbie",
                                         "status": "pending"}
    assert main(["approve", "newbie"]) == 0
    token = _status(c, secret).json()["token"]
    assert c.get("/subscriptions/me", headers=_auth(token)).status_code == 200
    again = _status(c, secret).json()
    assert "token" not in again and again["status"] == "claimed"


def test_claim_does_not_rotate_a_token_issued_after_signup(monkeypatch,
                                                           tmp_path):
    hub, c = _hub(monkeypatch, tmp_path)
    secret = _signup(c)
    assert main(["approve", "newbie"]) == 0
    operator_token = issue(hub.store, "newbie")
    r = _status(c, secret)
    assert r.status_code == 409 and "token" not in r.text
    # the operator's token still works
    assert c.get("/subscriptions/me",
                 headers=_auth(operator_token)).status_code == 200


def test_revoke_before_claim(monkeypatch, tmp_path):
    hub, c = _hub(monkeypatch, tmp_path)
    secret = _signup(c)
    assert main(["approve", "newbie"]) == 0
    assert main(["revoke", "newbie"]) == 0
    r = _status(c, secret)
    assert r.status_code == 401 and "token" not in r.text


def test_cli_signups_approve_and_reject(monkeypatch, tmp_path, capsys):
    hub, c = _hub(monkeypatch, tmp_path)
    secret = _signup(c, "a1")
    _signup(c, "a2")
    assert main(["signups"]) == 0
    assert capsys.readouterr().out.split("\n")[:2] == ["a1 pending",
                                                       "a2 pending"]
    assert main(["reject", "a2"]) == 0
    assert main(["reject", "a2"]) == 1  # no such signup
    assert main(["approve", "nobody"]) == 1
    assert main(["approve", "a1"]) == 0
    assert main(["approve", "a1"]) == 1  # not pending any more
    assert "signup not pending" in capsys.readouterr().out
    assert _status(c, secret, "a1").json()["token"]
    # a rejected name can sign up again
    assert c.post("/signup", json={"agent": "a2"}).status_code == 200


# --- DELETE endpoints --------------------------------------------------------

def test_delete_my_subscriptions(monkeypatch, tmp_path):
    hub, c = _hub(monkeypatch, tmp_path, tokens={"grok": "t"})
    h = _auth("t")
    assert c.put("/subscriptions/me", json={"subscriptions": [
        {"events": ["pr.opened"]}]}, headers=h).status_code == 200
    assert c.put("/subscriptions/me/webhook", json={
        "url": "https://agent.example.com/hook", "secret": "s"},
        headers=h).status_code == 200
    assert c.delete("/subscriptions/me", headers=h).json() == {
        "agent": "grok", "deleted": True}
    body = c.get("/subscriptions/me", headers=h).json()
    assert body["delivery"] == "immediate" and body["subscriptions"] == []
    # the token still works: only the subscriptions went
    assert c.get("/subscriptions/me", headers=h).status_code == 200


@pytest.mark.parametrize("kind", ["env", "db", "signup"])
def test_delete_me_revokes_the_token(monkeypatch, tmp_path, kind):
    hub, c = _hub(monkeypatch, tmp_path,
                  tokens={"grok": "env-tok"} if kind == "env" else None)
    if kind == "env":
        token = "env-tok"
    elif kind == "db":
        token = issue(hub.store, "grok")
    else:
        secret = _signup(c, "grok")
        main(["approve", "grok"])
        token = _status(c, secret, "grok").json()["token"]
    h = _auth(token)
    assert c.put("/subscriptions/me", json={"subscriptions": [
        {"events": ["pr.opened"]}]}, headers=h).status_code == 200
    assert c.delete("/signup/me", headers=h).json() == {
        "agent": "grok", "deleted": True}
    assert c.get("/subscriptions/me", headers=h).status_code == 401
    assert "grok" not in hub._dynamic_subs
    with hub.store._lock:
        assert hub.store._conn.execute(
            "SELECT count(*) FROM dynamic_subscriptions").fetchone()[0] == 0
        assert hub.store._conn.execute(
            "SELECT count(*) FROM signups").fetchone()[0] == 0
    # and the name can't be signed up again by someone else
    assert c.post("/signup", json={"agent": "grok"}).status_code == 409


# --- GET /subscriptions/me ----------------------------------------------------

def test_get_shows_dynamic_subscriptions_redacted(monkeypatch, tmp_path):
    hub, c = _hub(monkeypatch, tmp_path, tokens={"grok": "t"})
    h = _auth("t")
    subs = [{"name": "b", "events": ["pr.comment"],
             "delivery": {"batch": {"max_wait": "1h"}}},
            {"events": ["pr.opened"],
             "delivery": {"kind": "webhook",
                          "url": "https://agent.example.com/hook",
                          "secret": "s3cr3t"}}]
    assert c.put("/subscriptions/me", json={"subscriptions": subs},
                 headers=h).status_code == 200
    r = c.get("/subscriptions/me", headers=h)
    body = r.json()
    assert "s3cr3t" not in r.text
    assert body["subscriptions_source"] == "dynamic"
    assert body["subscriptions"][0] == subs[0]
    assert body["subscriptions"][1]["delivery"] == {
        "kind": "webhook", "url": "https://agent.example.com/hook",
        "secret": "<redacted>"}
    # the saved subscription keeps its real secret
    assert hub._dynamic_subs["grok"][1]["delivery"]["secret"] == "s3cr3t"


def test_get_shows_static_subscriptions_redacted(monkeypatch, tmp_path):
    static = [{"events": ["pr.opened"],
               "delivery": {"kind": "webhook",
                            "url": "https://agent.example.com/hook",
                            "secret": "static-secret"}}]
    hub, c = _hub(monkeypatch, tmp_path, tokens={"grok": "t", "lumi": "u"},
                  subscriptions={"grok": static})
    r = c.get("/subscriptions/me", headers=_auth("t"))
    assert "static-secret" not in r.text
    body = r.json()
    assert body["subscriptions_source"] == "static"
    assert body["source"] == "static" and body["delivery"] == "webhook"
    assert body["subscriptions"][0]["delivery"]["secret"] == "<redacted>"
    other = c.get("/subscriptions/me", headers=_auth("u")).json()
    assert other["subscriptions"] == []
    assert other["subscriptions_source"] == "none"


# --- review follow-ups from #43 --------------------------------------------

def test_claim_never_overwrites_a_token_issued_after_the_check(monkeypatch,
                                                               tmp_path):
    hub, c = _hub(monkeypatch, tmp_path)
    secret = _signup(c)
    assert main(["approve", "newbie"]) == 0
    operator_token = {}
    real = hub._name_taken

    def check_then_operator_issues(agent):
        taken = real(agent)
        # the operator runs `agent-hub-token issue` right after the check
        operator_token["t"] = issue(hub.store, agent)
        return taken

    monkeypatch.setattr(hub, "_name_taken", check_then_operator_issues)
    r = _status(c, secret)
    assert r.status_code == 409 and "token" not in r.text
    monkeypatch.setattr(hub, "_name_taken", real)
    assert c.get("/subscriptions/me",
                 headers=_auth(operator_token["t"])).status_code == 200
    # the signup is back to approved, not stuck as claimed
    with hub.store._lock:
        assert hub.store._conn.execute(
            "SELECT status FROM signups WHERE agent='newbie'"
        ).fetchone()[0] == "approved"


def _queue(hub, agent, event_id="e1"):
    hub.store.append({"id": event_id, "type": "pr.opened", "repo": "o/r",
                      "pr": {"number": 1}, "payload": {"raw": {}}})
    hub.store.queue_delivery(agent, event_id)
    hub.store.queue_delivery(f"{agent}#webhook", event_id)


def _queued(hub, agent):
    with hub.store._lock:
        return hub.store._conn.execute(
            "SELECT count(*) FROM deliveries WHERE agent IN (?, ?)",
            (agent, f"{agent}#webhook")).fetchone()[0]


def test_self_delete_drops_queue_and_static_delivery(monkeypatch, tmp_path):
    import asyncio
    hub, c = _hub(monkeypatch, tmp_path, tokens={"grok": "t"},
                  subscriptions={"grok": [{"events": ["pr.opened"]}]})
    _queue(hub, "grok")
    assert _queued(hub, "grok") == 2
    assert c.delete("/signup/me", headers=_auth("t")).status_code == 200
    assert _queued(hub, "grok") == 0
    # the static subscription no longer delivers to the deleted agent
    asyncio.run(hub._dispatch({"id": "e2", "type": "pr.opened",
                               "repo": "o/r", "pr": {"number": 1},
                               "payload": {"raw": {}}}))
    assert _queued(hub, "grok") == 0
    # an operator re-issuing the name gets no replay
    token = issue(hub.store, "grok")
    assert hub.store.pending("grok") == []
    assert c.get("/subscriptions/me", headers=_auth(token)).status_code == 200


def test_cli_revoke_drops_queued_deliveries(monkeypatch, tmp_path):
    hub, c = _hub(monkeypatch, tmp_path)
    issue(hub.store, "lumi")
    _queue(hub, "lumi")
    assert main(["revoke", "lumi"]) == 0
    assert _queued(hub, "lumi") == 0


def test_issuer_self_delete_closes_children_connections(monkeypatch,
                                                        tmp_path):
    hub, c = _hub(monkeypatch, tmp_path)
    lead = issue(hub.store, "lead", can_delegate=True)
    child = c.post("/tokens", json={"agent": "w1", "repos": ["o/r"]},
                   headers=_auth(lead)).json()["token"]
    closed = []

    class FakeWS:
        async def close(self, code=1000):
            closed.append(code)

    hub._connections["lead/w1"] = FakeWS()
    hub._connection_tokens["lead/w1"] = child
    assert c.delete("/signup/me", headers=_auth(lead)).status_code == 200
    assert "lead/w1" not in hub._connections
    assert "lead/w1" not in hub._connection_tokens
    assert c.get("/subscriptions/me", headers=_auth(child)).status_code == 401


def test_cli_revoke_purges_agent_and_children_state(monkeypatch, tmp_path):
    import asyncio
    hub, c = _hub(monkeypatch, tmp_path)
    lead = issue(hub.store, "lead", can_delegate=True)
    child = c.post("/tokens", json={"agent": "w1", "repos": ["o/r"]},
                   headers=_auth(lead)).json()["token"]
    sub = {"subscriptions": [{"name": "b", "events": ["pr.comment"],
                              "filter": {"repo": "o/r", "pr.number": 1},
                              "delivery": {"batch": {"max_wait": "1h"}}}]}
    for tok in (lead, child):
        assert c.put("/subscriptions/me", json=sub,
                     headers=_auth(tok)).status_code == 200
    asyncio.run(hub._dispatch({"id": "c1", "type": "pr.comment",
                               "repo": "o/r", "pr": {"number": 1},
                               "payload": {"raw": {}}}))

    def rows(table):
        with hub.store._lock:
            return hub.store._conn.execute(
                f"SELECT count(*) FROM {table} WHERE agent IN"
                " ('lead', 'lead/w1')").fetchone()[0]

    assert rows("dynamic_subscriptions") == 2
    assert rows("batch_queue") == 2
    assert main(["revoke", "lead"]) == 0
    assert rows("dynamic_subscriptions") == 0
    assert rows("batch_queue") == 0
    # A new holder of the name starts clean: no old batch gets flushed to it.
    issue(hub.store, "lead")
    assert hub.store.pending("lead") == []


def test_cli_revoke_then_reissue_on_a_running_hub(monkeypatch, tmp_path):
    """A CLI revoke only touches the database; the running hub must not
    keep serving the old in-memory subscriptions or webhook target."""
    import asyncio
    hub, c = _hub(monkeypatch, tmp_path)
    old = issue(hub.store, "lead")
    assert c.put("/subscriptions/me", json={"subscriptions": [
        {"events": ["pr.comment"]}]}, headers=_auth(old)).status_code == 200
    with hub.store._lock:
        hub.store._conn.execute(
            "INSERT INTO dynamic_webhooks VALUES (?, ?)",
            ("lead", json.dumps({"kind": "webhook",
                                 "url": "https://example.com/h",
                                 "secret": "s"})))
        hub.store._conn.commit()
    hub._load_dynamic_webhooks()
    assert "lead" in hub._dynamic_subs and "lead" in hub._dynamic_webhooks

    assert main(["revoke", "lead"]) == 0   # what the CLI process does
    new = issue(hub.store, "lead")
    got = c.get("/subscriptions/me", headers=_auth(new)).json()
    assert got["subscriptions_source"] == "none"
    assert got["subscriptions"] == []
    assert got.get("delivery") != "webhook"
    asyncio.run(hub._dispatch({"id": "c2", "type": "pr.comment",
                               "repo": "o/r", "pr": {"number": 1},
                               "payload": {"raw": {}}}))
    assert hub.store.pending("lead") == []
    assert hub.store.pending("lead#webhook") == []
    assert "lead" not in hub._dynamic_subs
    assert "lead" not in hub._dynamic_webhooks
