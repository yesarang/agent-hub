"""Subscription validation, dispatch isolation and the webhook DNS check
(issue #37)."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from agent_hub.subscriptions import (valid_duration,  # noqa: E402
                                     validate_subscription)

PUBLIC = [(2, 1, 6, "", ("93.184.216.34", 443))]
WEBHOOK = {"kind": "webhook", "url": "https://agent.example.com/hook",
           "secret": "s"}


def _hub(monkeypatch, tmp_path, tokens=None, resolve=PUBLIC):
    monkeypatch.setenv("AGENT_HUB_DB", str(tmp_path / "hub.db"))
    monkeypatch.setenv("AGENT_HUB_TOKENS", json.dumps(tokens or {}))
    monkeypatch.delenv("AGENT_HUB_SUBSCRIPTIONS", raising=False)
    monkeypatch.setattr("socket.getaddrinfo", lambda *a, **k: resolve)
    import importlib
    import agent_hub.hub as hub
    importlib.reload(hub)
    from fastapi.testclient import TestClient
    return hub, TestClient(hub.app)


# --- durations ------------------------------------------------------------

@pytest.mark.parametrize("value", [0, 5, 2.5, "30", "10s", "5m", "1h", "7d"])
def test_valid_durations(value):
    assert valid_duration(value)


@pytest.mark.parametrize("value", [
    True, False, -1, -0.5, "-5m", float("nan"), float("inf"), "nan", "inf",
    "-inf", "1e400", "", "5x", "m", None, [], {}])
def test_invalid_durations(value):
    assert not valid_duration(value)


# --- the shared validator -------------------------------------------------

@pytest.mark.parametrize("sub", [
    {"events": ["pr.opened"]},
    {"events": ["pr.opened"], "delivery": "immediate"},
    {"events": ["pr.opened"], "delivery": WEBHOOK},
    {"name": "b", "events": ["pr.comment"],
     "delivery": {"batch": {"max_wait": "1h", "quiet_period": 600}}},
    {"name": "g", "events": ["pr.ci_green"],
     "condition": {"all": ["pr.ci_green", "pr.review_requested"]}},
    # condition.all alone is enough to say which events the gate sees
    {"name": "g", "condition": {"all": ["pr.ci_green"]}},
])
def test_validator_accepts(sub):
    validate_subscription(sub)


@pytest.mark.parametrize("sub, message", [
    ("x", "must be an object"),
    ({}, "needs events"),
    ({"events": "pr.opened"}, "needs events"),
    ({"events": [1]}, "needs events"),
    ({"events": ["pr.opened"], "name": 3}, "name must be a string"),
    ({"events": ["pr.opened"], "filter": []}, "filter must be an object"),
    ({"events": ["pr.opened"], "condition": []}, "condition must be"),
    ({"name": "g", "events": ["a"], "condition": {"all": "a"}},
     "condition.all"),
    ({"name": "g", "events": ["a"], "condition": {"all": []}},
     "condition.all"),
    ({"events": ["a"], "condition": {"all": ["a"]}}, "require a name"),
    ({"name": "", "events": ["a"], "condition": {"all": ["a"]}},
     "require a name"),
    ({"events": ["a"], "delivery": {"batch": {"max_wait": "1h"}}},
     "require a name"),
    ({"name": "b", "events": ["a"], "delivery": {"batch": "1h"}},
     "batch must be an object"),
    ({"name": "b", "events": ["a"], "delivery": {"batch": {"max_wait": True}}},
     "invalid batch max_wait"),
    ({"name": "b", "events": ["a"],
      "delivery": {"batch": {"quiet_period": "-5m"}}},
     "invalid batch quiet_period"),
    ({"name": "b", "events": ["a"],
      "delivery": {"batch": {"max_wait": float("nan")}}},
     "invalid batch max_wait"),
    ({"name": "x", "events": ["a"], "condition": {"all": ["a"]},
      "delivery": {"batch": {"max_wait": "1h"}}}, "not supported"),
    ({"events": ["a"], "delivery": 5}, "delivery must be"),
    ({"events": ["a"], "delivery": {"kind": "webhook",
                                    "url": "http://x.example.com",
                                    "secret": "s"}}, "must be https"),
])
def test_validator_rejects(sub, message):
    with pytest.raises(ValueError, match=message):
        validate_subscription(sub)


def _import_hub_with(tmp_path, subs):
    path = tmp_path / "subscriptions.json"
    path.write_text(json.dumps(subs))
    env = dict(os.environ, AGENT_HUB_SUBSCRIPTIONS=str(path),
               AGENT_HUB_DB=str(tmp_path / "hub.db"), PYTHONPATH="src")
    return subprocess.run(
        [sys.executable, "-c", "import agent_hub.hub"],
        capture_output=True, text=True, env=env,
        cwd=Path(__file__).parent.parent)


def test_static_file_uses_the_same_validator(tmp_path):
    bad = _import_hub_with(tmp_path, {"lead": [
        {"name": "b", "events": ["pr.comment"],
         "delivery": {"batch": {"max_wait": "-1h"}}}]})
    assert bad.returncode != 0
    assert "lead" in bad.stderr and "invalid batch max_wait" in bad.stderr
    ok = _import_hub_with(tmp_path, {"lead": [
        {"name": "b", "events": ["pr.comment"],
         "delivery": {"batch": {"max_wait": "1h"}}}]})
    assert ok.returncode == 0, ok.stderr


# --- PUT /subscriptions/me -------------------------------------------------

@pytest.mark.parametrize("body", [
    {"subscriptions": [{"events": ["pr.opened"], "filter": "x"}]},
    {"subscriptions": [{"events": ["pr.opened"], "condition": "x"}]},
    {"subscriptions": [{"name": "g", "events": ["pr.opened"],
                        "condition": {"all": "pr.opened"}}]},
    {"subscriptions": [{"events": ["pr.opened"],
                        "condition": {"all": ["pr.opened"]}}]},
    {"subscriptions": [{"name": "b", "events": ["pr.comment"],
                        "delivery": {"batch": {"max_wait": False}}}]},
    {"subscriptions": [{"name": "b", "events": ["pr.comment"],
                        "delivery": {"batch": {"quiet_period": -1}}}]},
    {"subscriptions": [{"events": ["pr.opened"], "name": 1}]},
    {"subscriptions": []},
    {"subscriptions": "x"},
    ["x"],
])
def test_put_subscriptions_rejects(monkeypatch, tmp_path, body):
    hub, c = _hub(monkeypatch, tmp_path, tokens={"grok": "t"})
    r = c.put("/subscriptions/me", json=body,
              headers={"Authorization": "Bearer t"})
    assert r.status_code == 422, r.text
    assert "grok" not in hub._dynamic_subs


def test_put_subscriptions_rejects_invalid_json(monkeypatch, tmp_path):
    hub, c = _hub(monkeypatch, tmp_path, tokens={"grok": "t"})
    r = c.put("/subscriptions/me", content=b"{",
              headers={"Authorization": "Bearer t"})
    assert r.status_code == 422


def test_put_subscriptions_rejects_private_webhook_host(monkeypatch,
                                                        tmp_path):
    hub, c = _hub(monkeypatch, tmp_path, tokens={"grok": "t"},
                  resolve=[(2, 1, 6, "", ("10.0.0.9", 443))])
    r = c.put("/subscriptions/me", json={"subscriptions": [
        {"events": ["pr.opened"], "delivery": WEBHOOK}]},
        headers={"Authorization": "Bearer t"})
    assert r.status_code == 422 and "non-public" in r.text


def test_put_subscriptions_accepts_and_saves(monkeypatch, tmp_path):
    hub, c = _hub(monkeypatch, tmp_path, tokens={"grok": "t"})
    subs = [{"name": "b", "events": ["pr.comment"],
             "delivery": {"batch": {"max_wait": "1h"}}},
            {"events": ["pr.opened"], "delivery": WEBHOOK}]
    r = c.put("/subscriptions/me", json={"subscriptions": subs},
              headers={"Authorization": "Bearer t"})
    assert r.status_code == 200, r.text
    assert hub._dynamic_subs["grok"] == subs


def test_webhook_dns_lookup_runs_off_the_event_loop(monkeypatch, tmp_path):
    hub, c = _hub(monkeypatch, tmp_path, tokens={"grok": "t"})
    calls = []

    def fake_getaddrinfo(*args, **kwargs):
        try:
            asyncio.get_running_loop()
            calls.append("on the event loop")
        except RuntimeError:
            calls.append("in a worker thread")
        return PUBLIC

    monkeypatch.setattr("socket.getaddrinfo", fake_getaddrinfo)
    h = {"Authorization": "Bearer t"}
    assert c.put("/subscriptions/me/webhook",
                 json={"url": WEBHOOK["url"], "secret": "s"},
                 headers=h).status_code == 200
    assert c.put("/subscriptions/me", json={"subscriptions": [
        {"events": ["pr.opened"], "delivery": WEBHOOK}]},
        headers=h).status_code == 200
    assert calls == ["in a worker thread"] * 2


# --- dispatch isolation -----------------------------------------------------

def test_one_agent_failing_does_not_stop_the_others(monkeypatch, tmp_path,
                                                    caplog):
    hub, _ = _hub(monkeypatch, tmp_path)
    hub.SUBSCRIPTIONS = {"bad": [{"events": ["pr.opened"]}],
                         "good": [{"events": ["pr.opened"]}]}
    real = hub._effective_subs

    def effective(agent):
        if agent == "bad":
            raise RuntimeError("malformed subscription")
        return real(agent)

    monkeypatch.setattr(hub, "_effective_subs", effective)
    event = {"id": "e1", "type": "pr.opened", "repo": "o/r",
             "pr": {"number": 1}, "payload": {"raw": {}}}
    with caplog.at_level("ERROR"):
        asyncio.run(hub._dispatch(event))
        asyncio.run(hub._dispatch(dict(event, id="e2")))
    assert [e["id"] for e in hub.store.pending("good")] == ["e1", "e2"]
    assert hub.store.pending("bad") == []
    assert "to bad failed" in caplog.text


# --- review follow-ups from #42 --------------------------------------------

def test_huge_integer_duration_is_rejected_not_500(monkeypatch, tmp_path):
    assert not valid_duration(10 ** 400)
    hub, c = _hub(monkeypatch, tmp_path, tokens={"grok": "t"})
    r = c.put("/subscriptions/me", content=(
        b'{"subscriptions": [{"name": "b", "events": ["pr.comment"],'
        b' "delivery": {"batch": {"max_wait": 1' + b"0" * 400 + b'}}}]}'),
        headers={"Authorization": "Bearer t",
                 "Content-Type": "application/json"})
    assert r.status_code == 422, r.text


@pytest.mark.parametrize("name", ["   ", "\t", "\n"])
def test_whitespace_name_is_rejected(name):
    with pytest.raises(ValueError, match="require a name"):
        validate_subscription({"name": name, "events": ["a"],
                               "delivery": {"batch": {"max_wait": "1h"}}})
    with pytest.raises(ValueError, match="require a name"):
        validate_subscription({"name": name, "condition": {"all": ["a"]}})


@pytest.mark.parametrize("address", ["224.0.0.1", "233.252.0.1",
                                     "239.255.255.250", "ff0e::1"])
def test_multicast_webhook_hosts_are_rejected(monkeypatch, tmp_path,
                                              address):
    from agent_hub.webhook_delivery import validate_target
    family = 10 if ":" in address else 2
    hub, c = _hub(monkeypatch, tmp_path, tokens={"grok": "t"},
                  resolve=[(family, 1, 6, "", (address, 443))])
    r = c.put("/subscriptions/me/webhook",
              json={"url": WEBHOOK["url"], "secret": "s"},
              headers={"Authorization": "Bearer t"})
    assert r.status_code == 422 and "non-public" in r.text
    literal = f"[{address}]" if ":" in address else address
    with pytest.raises(ValueError, match="public address"):
        validate_target({"url": f"https://{literal}/hook", "secret": "s"})


def _import_hub_with_text(tmp_path, text):
    path = tmp_path / "subscriptions.json"
    path.write_text(text)
    env = dict(os.environ, AGENT_HUB_SUBSCRIPTIONS=str(path),
               AGENT_HUB_DB=str(tmp_path / "hub.db"), PYTHONPATH="src")
    return subprocess.run(
        [sys.executable, "-c", "import agent_hub.hub"],
        capture_output=True, text=True, env=env,
        cwd=Path(__file__).parent.parent)


@pytest.mark.parametrize("text, message", [
    ("{", "not valid JSON"),
    ("[]", "must be an object mapping agent names"),
    ('{"lead": {"events": ["pr.opened"]}}', "subscriptions for lead must be"),
])
def test_static_file_shape_errors_are_clear(tmp_path, text, message):
    result = _import_hub_with_text(tmp_path, text)
    assert result.returncode != 0
    assert "ValueError" in result.stderr and message in result.stderr
