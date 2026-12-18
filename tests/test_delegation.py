"""Delegated, scoped, short-lived agent tokens (issue #39)."""

import asyncio
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from agent_hub import delegation  # noqa: E402
from agent_hub.store import Store  # noqa: E402
from agent_hub.token_cli import (agent_for_token, issue, main,  # noqa: E402
                                 revoke, token_info, valid_agent_name)


def _hub(monkeypatch, tmp_path, tokens=None, subscriptions=None):
    monkeypatch.setenv("AGENT_HUB_DB", str(tmp_path / "hub.db"))
    monkeypatch.setenv("AGENT_HUB_TOKENS", json.dumps(tokens or {}))
    monkeypatch.setenv("AGENT_HUB_ALLOW_UNSIGNED", "1")
    monkeypatch.delenv("AGENT_HUB_WEBHOOK_SECRET", raising=False)
    if subscriptions is not None:
        path = tmp_path / "subs.json"
        path.write_text(json.dumps(subscriptions))
        monkeypatch.setenv("AGENT_HUB_SUBSCRIPTIONS", str(path))
    else:
        monkeypatch.delenv("AGENT_HUB_SUBSCRIPTIONS", raising=False)
    import importlib
    import agent_hub.hub as hub
    importlib.reload(hub)
    from fastapi.testclient import TestClient
    return hub, TestClient(hub.app)


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _lead(hub, **kw):
    return issue(hub.store, "lead", can_delegate=True, **kw)


def _mint(c, lead_token, **body):
    body.setdefault("agent", "w1")
    return c.post("/tokens", json=body, headers=_auth(lead_token))


def _event(etype, repo="o/r", number=5, eid=None):
    return {"id": eid or f"{etype}-{repo}-{number}", "type": etype,
            "repo": repo, "pr": {"number": number}, "payload": {"raw": {}}}


def _pr_webhook(c, action, repo="o/r", number=5, merged=False):
    payload = {
        "action": action,
        "repository": {"full_name": repo},
        "sender": {"login": "someone"},
        "pull_request": {"number": number, "user": {"login": "someone"},
                         "head": {"sha": "abc1234"}, "labels": [],
                         "title": "t", "html_url": "https://x/pr",
                         "merged": merged},
    }
    return c.post("/webhooks/github", json=payload,
                  headers={"X-GitHub-Event": "pull_request"})


def _backdate_expiry(store, agent):
    with store._lock:
        store._conn.execute(
            "UPDATE agent_tokens SET expires_at=datetime('now', '-1 minute')"
            " WHERE agent=?", (agent,))
        store._conn.commit()


# --- names, schema and scope helpers -------------------------------------


def _store_subs(hub, agent, subs):
    """Save dynamic subscriptions straight to the database, skipping the
    PUT checks (as if saved before a scope change). The hub reloads them
    from the database before each dispatch."""
    import json as _json
    with hub.store._lock:
        hub.store._conn.execute(
            "INSERT OR REPLACE INTO dynamic_subscriptions VALUES (?, ?)",
            (agent, _json.dumps(subs)))
        hub.store._conn.commit()

def test_agent_names():
    assert valid_agent_name("sunny-taxy")
    assert not valid_agent_name("a/b")
    assert not valid_agent_name("x" * 65)
    assert not valid_agent_name("ｓunny")  # non-ASCII look-alike
    assert not valid_agent_name("")
    assert valid_agent_name("lead/w-1", child=True)
    assert not valid_agent_name("lead", child=True)
    assert not valid_agent_name("a/b/c", child=True)
    assert not valid_agent_name("lead/", child=True)


def test_old_agent_tokens_table_is_migrated(tmp_path):
    db = str(tmp_path / "old.db")
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE agent_tokens ("
                 " agent TEXT PRIMARY KEY, token_hash TEXT NOT NULL)")
    from agent_hub.token_cli import hash_token
    conn.execute("INSERT INTO agent_tokens VALUES ('old', ?)",
                 (hash_token("tok"),))
    conn.commit()
    conn.close()
    store = Store(db)
    assert agent_for_token(store, "tok") == "old"
    info = token_info(store, "old")
    assert info["scope"] is None and info["expires_at"] is None
    assert info["can_delegate"] is False and info["issuer"] is None


def test_parse_scope_and_within():
    assert delegation.parse_scope({"repos": ["o/r", "o/r"]}) == {
        "repos": ["o/r"], "prs": []}
    pr_scope = delegation.parse_scope({"repos": ["o/r"], "prs": [38]})
    assert pr_scope == {"repos": [], "prs": ["o/r#38"]}
    assert delegation.parse_scope({"prs": ["o/a#1", "o/b#2"]})["prs"] == [
        "o/a#1", "o/b#2"]
    for bad in ({}, {"repos": "o/r"}, {"repos": ["nope"]},
                {"repos": ["o/a", "o/b"], "prs": [1]}, {"prs": [0]},
                {"repos": ["o/r"], "prs": [True]}, {"prs": ["o/r#x"]}):
        with pytest.raises(ValueError):
            delegation.parse_scope(bad)
    parent = {"repos": ["o/r"], "prs": ["o/x#3"]}
    assert delegation.within(pr_scope, parent)
    assert delegation.within({"repos": [], "prs": ["o/x#3"]}, parent)
    assert not delegation.within({"repos": [], "prs": ["o/x#4"]}, parent)
    assert not delegation.within({"repos": ["o/x"], "prs": []}, parent)
    assert delegation.within({"repos": ["any/repo"], "prs": []}, None)


def test_event_and_subscription_scope():
    repo_scope = {"repos": ["o/r"], "prs": []}
    pr_scope = {"repos": [], "prs": ["o/r#5"]}
    assert delegation.event_in_scope(None, _event("pr.comment", "x/y"))
    assert delegation.event_in_scope(repo_scope, _event("pr.comment", number=9))
    assert not delegation.event_in_scope(repo_scope, _event("pr.comment", "o/x"))
    assert delegation.event_in_scope(pr_scope, _event("pr.comment"))
    assert not delegation.event_in_scope(pr_scope, _event("pr.comment", number=6))
    ci = {"id": "c", "type": "ci.completed", "repo": "o/r",
          "ci": {"pr_numbers": [5]}}
    assert delegation.event_in_scope(pr_scope, ci)
    assert not delegation.event_in_scope(pr_scope, {"id": "n", "type": "x"})
    assert delegation.subscription_in_scope(
        repo_scope, {"events": ["pr.comment"], "filter": {"repo": "o/r"}})
    assert not delegation.subscription_in_scope(
        repo_scope, {"events": ["pr.comment"]})
    assert not delegation.subscription_in_scope(
        pr_scope, {"events": ["pr.comment"], "filter": {"repo": "o/r"}})
    assert delegation.subscription_in_scope(
        pr_scope, {"events": ["pr.comment"],
                   "filter": {"repo": "o/r", "pr.number": 5}})
    assert not delegation.subscription_in_scope(
        pr_scope, {"events": ["pr.comment"],
                   "filter": {"repo": "o/r", "pr.number": 6}})


# --- issuance ---------------------------------------------------------------

def test_issuer_mints_scoped_expiring_token(monkeypatch, tmp_path):
    hub, c = _hub(monkeypatch, tmp_path)
    lead = _lead(hub)
    r = _mint(c, lead, repos=["o/r"], prs=[5], ttl="2h")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["agent"] == "lead/w1" and body["issuer"] == "lead"
    assert body["scope"] == {"repos": [], "prs": ["o/r#5"]}
    me = c.get("/subscriptions/me", headers=_auth(body["token"])).json()
    assert me["agent"] == "lead/w1"
    assert me["scope"] == body["scope"]
    assert me["expires_at"] == body["expires_at"]
    assert me["issuer"] == "lead"
    # The issuer itself shows as unscoped and able to delegate.
    lead_me = c.get("/subscriptions/me", headers=_auth(lead)).json()
    assert lead_me["scope"] is None and lead_me["can_delegate"] is True
    # A name that already carries the issuer's prefix is accepted.
    r = _mint(c, lead, agent="lead/w2", repos=["o/r"])
    assert r.json()["agent"] == "lead/w2"
    listed = c.get("/tokens", headers=_auth(lead)).json()["tokens"]
    assert [t["agent"] for t in listed] == ["lead/w1", "lead/w2"]


def test_default_and_capped_ttl(monkeypatch, tmp_path):
    from datetime import datetime, timezone
    hub, c = _hub(monkeypatch, tmp_path)
    lead = _lead(hub)
    r = _mint(c, lead, repos=["o/r"])
    expires = datetime.strptime(r.json()["expires_at"], "%Y-%m-%d %H:%M:%S")
    left = expires.replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)
    assert 23.9 * 3600 < left.total_seconds() <= 24 * 3600
    for ttl in ("8d", "0s", "-1h", True, "soon", [1]):
        assert _mint(c, lead, repos=["o/r"], ttl=ttl).status_code == 422, ttl
    monkeypatch.setenv("AGENT_HUB_TOKEN_MAX_TTL", "1h")
    assert _mint(c, lead, repos=["o/r"], ttl="2h").status_code == 422
    assert _mint(c, lead, repos=["o/r"], ttl=1800).status_code == 200


def test_who_may_mint_and_what(monkeypatch, tmp_path):
    hub, c = _hub(monkeypatch, tmp_path, tokens={"envy": "env-token"},
                  subscriptions={"lead/static": [{"events": ["pr.comment"]}]})
    plain = issue(hub.store, "plain")
    assert _mint(c, plain, repos=["o/r"]).status_code == 403
    assert _mint(c, "env-token", repos=["o/r"]).status_code == 403
    assert _mint(c, "nope", repos=["o/r"]).status_code == 401
    lead = _lead(hub)
    child = _mint(c, lead, repos=["o/r"]).json()["token"]
    assert _mint(c, child, agent="x", repos=["o/r"]).status_code == 403
    for name in ("a/b", "ｗ1", "x" * 65, None, ""):
        assert _mint(c, lead, agent=name, repos=["o/r"]).status_code == 422
    assert _mint(c, lead, repos=["o/r"], prs="5").status_code == 422
    assert c.post("/tokens", content=b"{", headers=_auth(lead)).status_code == 422
    assert c.post("/tokens", json=[1], headers=_auth(lead)).status_code == 422
    # A name the static subscriptions already use.
    assert _mint(c, lead, agent="static", repos=["o/r"]).status_code == 409


def test_scope_must_be_inside_issuer_scope(monkeypatch, tmp_path):
    hub, c = _hub(monkeypatch, tmp_path)
    lead = issue(hub.store, "lead", can_delegate=True,
                 scope={"repos": ["o/r"], "prs": []})
    assert _mint(c, lead, repos=["o/r"]).status_code == 200
    assert _mint(c, lead, repos=["o/r"], prs=[7]).status_code == 200
    assert _mint(c, lead, repos=["o/other"]).status_code == 403


def test_mint_conflict_and_reissue(monkeypatch, tmp_path):
    hub, c = _hub(monkeypatch, tmp_path)
    lead = _lead(hub)
    first = _mint(c, lead, repos=["o/r"]).json()["token"]
    h = _auth(first)
    assert c.put("/subscriptions/me", headers=h, json={"subscriptions": [
        {"events": ["pr.comment"], "filter": {"repo": "o/r"}}]}).status_code == 200
    asyncio.run(hub._dispatch(_event("pr.comment")))
    assert hub.store.pending("lead/w1")
    # Minting the same child again rotates and starts it clean.
    second = _mint(c, lead, repos=["o/r"], prs=[5]).json()["token"]
    assert c.get("/subscriptions/me", headers=h).status_code == 401
    assert c.get("/subscriptions/me", headers=_auth(second)).status_code == 200
    assert "lead/w1" not in hub._dynamic_subs
    assert hub.store.pending("lead/w1") == []
    # The name can't be taken over by a token another issuer didn't mint.
    with pytest.raises(delegation.Conflict):
        delegation.mint(hub.store, "other", "lead/w1",
                        {"repos": ["o/r"], "prs": []}, 60)


# --- enforcement ------------------------------------------------------------

def test_subscribe_time_enforcement(monkeypatch, tmp_path):
    hub, c = _hub(monkeypatch, tmp_path)
    lead = _lead(hub)
    repo_tok = _mint(c, lead, agent="r", repos=["o/r"]).json()["token"]
    pr_tok = _mint(c, lead, agent="p", repos=["o/r"], prs=[5]).json()["token"]

    def put(token, sub):
        return c.put("/subscriptions/me", headers=_auth(token),
                     json={"subscriptions": [sub]}).status_code

    assert put(repo_tok, {"events": ["pr.comment"]}) == 422
    assert put(repo_tok, {"events": ["pr.comment"],
                          "filter": {"repo": "o/x"}}) == 422
    assert put(repo_tok, {"events": ["pr.comment"],
                          "filter": {"repo": "o/r"}}) == 200
    assert put(pr_tok, {"events": ["pr.comment"],
                        "filter": {"repo": "o/r"}}) == 422
    assert put(pr_tok, {"events": ["pr.comment"],
                        "filter": {"repo": "o/r", "pr.number": 6}}) == 422
    assert put(pr_tok, {"events": ["pr.comment"],
                        "filter": {"repo": "o/r", "pr.number": 5}}) == 200
    # Unscoped tokens are unaffected.
    plain = issue(hub.store, "plain")
    assert put(plain, {"events": ["pr.comment"]}) == 200


def test_dispatch_time_enforcement(monkeypatch, tmp_path):
    hub, c = _hub(monkeypatch, tmp_path)
    lead = _lead(hub)
    _mint(c, lead, agent="p", repos=["o/r"], prs=[5])
    plain = issue(hub.store, "plain")
    c.put("/subscriptions/me", headers=_auth(plain),
          json={"subscriptions": [{"events": ["pr.comment"]}]})
    # A filter too broad for the scope (say, saved before narrowing)
    # still can't leak events.
    _store_subs(hub, "lead/p", [{"events": ["pr.comment"]}])
    for ev in (_event("pr.comment", number=5, eid="in"),
               _event("pr.comment", number=6, eid="other-pr"),
               _event("pr.comment", repo="o/x", number=5, eid="other-repo")):
        asyncio.run(hub._dispatch(ev))
    assert [e["id"] for e in hub.store.pending("lead/p")] == ["in"]
    assert len(hub.store.pending("plain")) == 3
    # Slash names are reserved for delegated tokens.
    _store_subs(hub, "ghost/x", [{"events": ["pr.comment"]}])
    asyncio.run(hub._dispatch(_event("pr.comment", eid="ghost")))
    assert hub.store.pending("ghost/x") == []


# --- expiry, merge/close, cleanup --------------------------------------------

def test_expired_token_is_rejected_and_swept(monkeypatch, tmp_path):
    hub, c = _hub(monkeypatch, tmp_path)
    lead = _lead(hub)
    tok = _mint(c, lead, repos=["o/r"]).json()["token"]
    c.put("/subscriptions/me", headers=_auth(tok), json={"subscriptions": [
        {"events": ["pr.comment"], "filter": {"repo": "o/r"}}]})
    asyncio.run(hub._dispatch(_event("pr.comment", eid="before")))
    _backdate_expiry(hub.store, "lead/w1")
    assert c.get("/subscriptions/me", headers=_auth(tok)).status_code == 401
    asyncio.run(hub._dispatch(_event("pr.comment", eid="after")))
    assert [e["id"] for e in hub.store.pending("lead/w1")] == ["before"]
    hub._maintain()
    assert token_info(hub.store, "lead/w1") is None
    assert "lead/w1" not in hub._dynamic_subs
    assert hub.store.pending("lead/w1") == []
    with hub.store._lock:
        assert hub.store._conn.execute(
            "SELECT COUNT(*) FROM dynamic_subscriptions").fetchone()[0] == 0
    # The issuer is never swept.
    assert agent_for_token(hub.store, lead) == "lead"


def test_merge_and_close_invalidate_pr_tokens(monkeypatch, tmp_path):
    hub, c = _hub(monkeypatch, tmp_path)
    lead = _lead(hub)
    two = _mint(c, lead, agent="two", prs=["o/r#5", "o/r#6"]).json()["token"]
    one = _mint(c, lead, agent="one", repos=["o/r"], prs=[5]).json()["token"]
    whole = _mint(c, lead, agent="whole", repos=["o/r"]).json()["token"]
    c.put("/subscriptions/me", headers=_auth(one), json={"subscriptions": [
        {"events": ["pr.merged"], "filter": {"repo": "o/r", "pr.number": 5}}]})
    assert _pr_webhook(c, "closed", number=5, merged=True).status_code == 200
    # The child still got the merge event that ended it.
    assert [e["type"] for e in hub.store.pending("lead/one")] == ["pr.merged"]
    assert c.get("/subscriptions/me", headers=_auth(one)).status_code == 401
    me = c.get("/subscriptions/me", headers=_auth(two)).json()
    assert me["scope"] == {"repos": [], "prs": ["o/r#6"]}
    assert c.get("/subscriptions/me", headers=_auth(whole)).status_code == 200
    _pr_webhook(c, "closed", number=6)
    assert c.get("/subscriptions/me", headers=_auth(two)).status_code == 401
    hub._maintain()
    assert token_info(hub.store, "lead/one") is None
    assert hub.store.pending("lead/one") == []
    assert token_info(hub.store, "lead/whole")["revoked"] is False


def test_maintenance_runs_both_cleanups_and_logs_failures(
        monkeypatch, tmp_path, caplog):
    hub, c = _hub(monkeypatch, tmp_path)
    calls = []
    monkeypatch.setattr(hub, "_cleanup_signups", lambda s: calls.append("s"))

    def boom(store):
        raise RuntimeError("boom")
    monkeypatch.setattr(hub.delegation, "sweep", boom)
    with caplog.at_level("ERROR", logger="agent_hub.hub"):
        hub._maintain()
    assert calls == ["s"]
    assert "delegated token sweep failed" in caplog.text


def test_maintenance_worker_runs_periodically(monkeypatch, tmp_path):
    hub, _ = _hub(monkeypatch, tmp_path)
    monkeypatch.setenv("AGENT_HUB_SWEEP_SECONDS", "0.01")
    runs = []
    monkeypatch.setattr(hub, "_maintain", lambda: runs.append(1))

    async def run():
        task = asyncio.create_task(hub._maintenance_worker())
        await asyncio.sleep(0.05)
        task.cancel()
    asyncio.run(run())
    assert len(runs) >= 2


# --- revocation -------------------------------------------------------------

def test_issuer_revokes_child(monkeypatch, tmp_path):
    hub, c = _hub(monkeypatch, tmp_path)
    lead = _lead(hub)
    other = issue(hub.store, "other", can_delegate=True)
    tok = _mint(c, lead, repos=["o/r"]).json()["token"]
    c.put("/subscriptions/me", headers=_auth(tok), json={"subscriptions": [
        {"events": ["pr.comment"], "filter": {"repo": "o/r"}}]})
    assert c.delete("/tokens/w1", headers=_auth(other)).status_code == 404
    assert c.delete("/tokens/lead/w1",
                    headers=_auth(other)).status_code == 404
    r = c.delete("/tokens/w1", headers=_auth(lead))
    assert r.status_code == 200 and r.json()["agent"] == "lead/w1"
    assert c.get("/subscriptions/me", headers=_auth(tok)).status_code == 401
    assert "lead/w1" not in hub._dynamic_subs
    assert c.delete("/tokens/lead/nope", headers=_auth(lead)).status_code == 404


def test_revoking_issuer_revokes_children(monkeypatch, tmp_path):
    hub, c = _hub(monkeypatch, tmp_path)
    lead = _lead(hub)
    tok = _mint(c, lead, repos=["o/r"]).json()["token"]
    revoke(hub.store, "lead")
    assert c.get("/subscriptions/me", headers=_auth(tok)).status_code == 401
    assert token_info(hub.store, "lead")["can_delegate"] is False
    # Re-issuing the issuer does not bring its children back.
    lead2 = issue(hub.store, "lead")
    assert c.get("/subscriptions/me", headers=_auth(tok)).status_code == 401
    assert _mint(c, lead2, repos=["o/r"]).status_code == 403


def test_issuer_self_delete_revokes_children(monkeypatch, tmp_path):
    hub, c = _hub(monkeypatch, tmp_path)
    lead = _lead(hub)
    tok = _mint(c, lead, repos=["o/r"]).json()["token"]
    assert c.delete("/signup/me", headers=_auth(lead)).status_code == 200
    assert c.get("/subscriptions/me", headers=_auth(tok)).status_code == 401
    hub._maintain()
    assert token_info(hub.store, "lead/w1") is None
    assert token_info(hub.store, "lead")["revoked"] is True


# --- CLI and signup names ------------------------------------------------------

def test_cli_issuer_flags(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("AGENT_HUB_DB", str(tmp_path / "cli.db"))
    store = Store(str(tmp_path / "cli.db"))
    assert main(["issue", "lead", "--issuer", "--repos", "o/r,o/s"]) == 0
    info = token_info(store, "lead")
    assert info["can_delegate"] and info["scope"]["repos"] == ["o/r", "o/s"]
    # Plain rotation keeps delegation and scope.
    assert main(["issue", "lead"]) == 0
    info = token_info(store, "lead")
    assert info["can_delegate"] and info["scope"]["repos"] == ["o/r", "o/s"]
    assert main(["issue", "lead/x"]) == 2
    assert main(["issue", "lead", "--repos", "bad"]) == 2
    assert main(["issue", "lead", "--bogus"]) == 2
    delegation.mint(store, "lead", "lead/w1", {"repos": ["o/r"], "prs": []}, 60)
    capsys.readouterr()
    assert main(["list"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "lead (issuer)"
    assert out[1].startswith("lead/w1 (delegated by lead, expires ")


def test_signup_name_rules(monkeypatch, tmp_path):
    hub, c = _hub(monkeypatch, tmp_path)
    for name in ("a/b", "ｓunny", "x" * 65, ""):
        assert c.post("/signup", json={"agent": name}).status_code == 422
    assert c.post("/signup", content=b"{").status_code == 422
    assert c.post("/signup", json=["a"]).status_code == 422
    assert c.post("/signup", json={"agent": "ok-1"}).status_code == 200


def test_closed_pr_queued_events_are_pruned(monkeypatch, tmp_path):
    """A PR that leaves a multi-PR scope takes its queued events with it.

    Websocket replay, the webhook retry worker and the batch flush all
    read what is queued, so none of them can deliver it later. The
    close event itself, and events that still touch an in-scope PR,
    stay queued.
    """
    hub, c = _hub(monkeypatch, tmp_path)
    lead = _lead(hub)
    tok = _mint(c, lead, agent="two", prs=["o/r#5", "o/r#6"]).json()["token"]
    r = c.put("/subscriptions/me", headers=_auth(tok), json={"subscriptions": [
        {"events": ["pr.comment", "pr.closed", "ci.completed"],
         "filter": {"repo": "o/r", "pr.number": 5}},
        {"events": ["pr.comment"], "filter": {"repo": "o/r", "pr.number": 6}},
        {"name": "reviews", "events": ["pr.review"],
         "filter": {"repo": "o/r", "pr.number": 5},
         "delivery": {"batch": {"max_wait": "1h"}}}]})
    assert r.status_code == 200, r.text
    # ci.completed has no pr field; it names its PRs in ci.pr_numbers.
    subs = [dict(s) for s in hub._dynamic_subs["lead/two"]]
    subs[0]["filter"] = {"repo": "o/r"}
    _store_subs(hub, "lead/two", subs)
    ci = {"id": "ci56", "type": "ci.completed", "repo": "o/r",
          "ci": {"pr_numbers": [5, 6]}, "payload": {"raw": {}}}
    for ev in (_event("pr.comment", number=5, eid="c5"),
               _event("pr.comment", number=6, eid="c6"), ci,
               _event("pr.review", number=5, eid="r5")):
        asyncio.run(hub._dispatch(ev))
    hub.store.queue_delivery("lead/two#webhook", "c5")  # a webhook retry
    with hub.store._lock:
        assert hub.store._conn.execute(
            "SELECT COUNT(*) FROM batch_queue WHERE agent='lead/two'"
        ).fetchone()[0] == 1

    assert _pr_webhook(c, "closed", number=5).status_code == 200

    ids = [e["id"] for e in hub.store.pending("lead/two")]
    closed = [e["id"] for e in hub.store.pending("lead/two")
              if e["type"] == "pr.closed"]
    assert len(closed) == 1
    assert ids == ["c6", "ci56", closed[0]]
    assert hub.store.pending("lead/two#webhook") == []
    with hub.store._lock:
        assert hub.store._conn.execute(
            "SELECT COUNT(*) FROM batch_queue WHERE agent='lead/two'"
        ).fetchone()[0] == 0
    # Websocket replay sends only what is left.
    with c.websocket_connect("/subscribe", headers=_auth(tok)) as ws:
        assert [ws.receive_json()["id"] for _ in ids] == ids


def test_prune_leaves_other_agents_alone(monkeypatch, tmp_path):
    hub, c = _hub(monkeypatch, tmp_path)
    lead = _lead(hub)
    _mint(c, lead, agent="two", prs=["o/r#5", "o/r#6"])
    whole = _mint(c, lead, agent="whole", repos=["o/r"]).json()["token"]
    c.put("/subscriptions/me", headers=_auth(whole), json={"subscriptions": [
        {"events": ["pr.comment"], "filter": {"repo": "o/r"}}]})
    _store_subs(hub, "lead/two", [{"events": ["pr.comment"]}])
    asyncio.run(hub._dispatch(_event("pr.comment", number=5, eid="c5")))
    _pr_webhook(c, "closed", number=5)
    assert hub.store.pending("lead/two") == []
    assert [e["id"] for e in hub.store.pending("lead/whole")] == ["c5"]
    assert delegation.prune_out_of_scope(
        hub.store, "lead/whole", {"repos": ["o/r"], "prs": []}) == 0
