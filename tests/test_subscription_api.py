"""GET/PUT/DELETE /subscriptions/me and the token CLI (issue #37)."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from agent_hub.token_cli import grant, issue, main, token_info  # noqa: E402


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


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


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


def test_revoke_drops_queue_and_static_delivery(monkeypatch, tmp_path):
    import asyncio
    hub, c = _hub(monkeypatch, tmp_path, tokens={"grok": "t"},
                  subscriptions={"grok": [{"events": ["pr.opened"]}]})
    _queue(hub, "grok")
    assert _queued(hub, "grok") == 2
    assert main(["revoke", "grok"]) == 0   # an env token is revoked too
    assert c.get("/subscriptions/me", headers=_auth("t")).status_code == 401
    assert _queued(hub, "grok") == 0
    # the static subscription no longer delivers to the revoked agent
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


# --- agent-hub-token grant -------------------------------------------------

def test_grant_lets_an_agent_delegate_without_changing_its_token(
        monkeypatch, tmp_path, capsys):
    hub, c = _hub(monkeypatch, tmp_path)
    token = issue(hub.store, "lead")
    body = {"agent": "w1", "repos": ["o/r"]}
    assert c.post("/tokens", json=body,
                  headers=_auth(token)).status_code == 403
    assert main(["grant", "lead"]) == 0
    assert capsys.readouterr().out.strip() == "granted lead"
    # the same token now mints a child
    r = c.post("/tokens", json=body, headers=_auth(token))
    assert r.status_code == 200, r.text
    assert r.json()["agent"] == "lead/w1"
    assert token_info(hub.store, "lead")["can_delegate"] is True


def test_grant_with_repos_sets_the_scope(monkeypatch, tmp_path):
    hub, c = _hub(monkeypatch, tmp_path)
    token = issue(hub.store, "lead")
    assert main(["grant", "lead", "--repos", "o/r,o/s"]) == 0
    assert token_info(hub.store, "lead")["scope"] == {
        "repos": ["o/r", "o/s"], "prs": []}
    assert c.post("/tokens", json={"agent": "w1", "repos": ["x/y"]},
                  headers=_auth(token)).status_code == 403
    # granting again without --repos keeps the scope
    assert main(["grant", "lead"]) == 0
    assert token_info(hub.store, "lead")["scope"]["repos"] == ["o/r", "o/s"]


def test_grant_refuses_what_it_cannot_grant(monkeypatch, tmp_path, capsys):
    hub, c = _hub(monkeypatch, tmp_path, tokens={"envy": "e"})
    assert main(["grant", "nobody"]) == 1          # no token at all
    assert main(["grant", "envy"]) == 1            # env token, no DB row
    issue(hub.store, "gone")
    assert main(["revoke", "gone"]) == 0
    assert main(["grant", "gone"]) == 1            # revoked
    lead = issue(hub.store, "lead", can_delegate=True)
    assert c.post("/tokens", json={"agent": "w1", "repos": ["o/r"]},
                  headers=_auth(lead)).status_code == 200
    assert grant(hub.store, "lead/w1") == "delegated"
    assert main(["grant", "lead/w1"]) == 2         # child names aren't allowed
    assert main(["grant", "lead", "--issuer"]) == 2
    err = capsys.readouterr().err
    assert "issue one first" in err and "is revoked" in err
    assert token_info(hub.store, "envy") is None
    assert token_info(hub.store, "gone")["revoked"] is True
