"""agent-hub-app-setup: create a GitHub App from a manifest."""

import json
import os
import stat
import sys
import threading
from http.server import HTTPServer
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_hub import app_setup  # noqa: E402

APP = {"id": 4242, "slug": "agent-hub-test", "pem": "-----KEY-----\n",
       "webhook_secret": "whsec", "html_url":
       "https://github.com/apps/agent-hub-test"}


def test_manifest_matches_the_reference_file():
    ref = json.loads((ROOT / "deploy/github-app/manifest.json").read_text())
    m = app_setup.manifest("https://<hub>", "agent-hub",
                           "http://127.0.0.1:8765/callback")
    assert m == ref


def test_manifest_points_the_webhook_at_the_hub():
    m = app_setup.manifest("https://hub.example.com/", "agent-hub-x",
                           "http://127.0.0.1:1/callback")
    assert m["url"] == "https://hub.example.com"
    assert m["hook_attributes"] == {
        "url": "https://hub.example.com/webhooks/github", "active": True}
    assert m["public"] is False
    assert set(m["default_permissions"].values()) == {"read"}
    assert "pull_request" in m["default_events"]


def test_new_app_url():
    assert app_setup.new_app_url(None, "s1") == \
        "https://github.com/settings/apps/new?state=s1"
    assert app_setup.new_app_url("my-org", "s/2") == \
        "https://github.com/organizations/my-org/settings/apps/new?state=s%2F2"


def test_form_page_escapes_the_manifest():
    page = app_setup.form_page("https://github.com/settings/apps/new?state=x",
                               json.dumps({"name": "a'b<c>"}))
    assert "a'b<c>" not in page
    assert "&#x27;" in page and "&lt;c&gt;" in page
    assert "action='https://github.com/settings/apps/new?state=x'" in page


def _client(calls):
    def handle(request):
        calls.append(str(request.url))
        assert request.method == "POST"
        return httpx.Response(201, json=APP)
    return httpx.Client(transport=httpx.MockTransport(handle))


@pytest.fixture
def flow_server(tmp_path):
    calls = []
    flow = app_setup._Flow("https://github.com/settings/apps/new?state=good",
                           json.dumps({"name": "agent-hub-test"}), "good",
                           str(tmp_path), client=_client(calls))
    server = HTTPServer(("127.0.0.1", 0), app_setup._handler(flow))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    yield flow, base, calls
    server.shutdown()


def test_callback_exchanges_the_code_and_writes_private_files(
        flow_server, tmp_path):
    flow, base, calls = flow_server
    def get(path):
        return httpx.get(f"{base}{path}", timeout=5)
    page = get("/")
    assert page.status_code == 200 and "name=manifest" in page.text
    assert get("/callback?code=c1&state=bad").status_code == 400
    assert get("/callback?code=c1&state=%C3%A9").status_code == 400
    assert calls == [] and not flow.done.is_set()
    r = get("/callback?code=c1&state=good")
    assert r.status_code == 200
    assert calls == ["https://api.github.com/app-manifests/c1/conversions"]
    assert flow.done.is_set() and flow.error is None
    key = tmp_path / "agent-hub-test.private-key.pem"
    env = tmp_path / "agent-hub-test.env"
    assert key.read_text() == APP["pem"]
    assert env.read_text() == (
        "AGENT_HUB_GITHUB_APP_ID=4242\n"
        f"AGENT_HUB_GITHUB_APP_KEY={key}\n"
        "AGENT_HUB_WEBHOOK_SECRET=whsec\n")
    for path in (key, env):
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    # a second callback does nothing
    assert get("/callback?code=c2&state=good").status_code == 409
    assert len(calls) == 1


def test_save_never_overwrites(tmp_path):
    (tmp_path / "agent-hub-test.env").write_text("keep")
    with pytest.raises(FileExistsError):
        app_setup.save(APP, str(tmp_path))
    assert (tmp_path / "agent-hub-test.env").read_text() == "keep"
    assert not (tmp_path / "agent-hub-test.private-key.pem").exists()


@pytest.mark.parametrize("slug", ["../escape", "a/b", "", None, "UPPER"])
def test_save_rejects_an_odd_slug(tmp_path, slug):
    with pytest.raises(ValueError):
        app_setup.save(dict(APP, slug=slug), str(tmp_path / "out"))
    assert list(tmp_path.iterdir()) == []


def test_failed_exchange_is_reported(tmp_path):
    def handle(request):
        return httpx.Response(404, json={"message": "Not Found"})
    flow = app_setup._Flow("x", "{}", "good", str(tmp_path),
                           client=httpx.Client(
                               transport=httpx.MockTransport(handle)))
    server = HTTPServer(("127.0.0.1", 0), app_setup._handler(flow))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        r = httpx.get(f"http://127.0.0.1:{server.server_address[1]}"
                      "/callback?code=old&state=good")
    finally:
        server.shutdown()
    assert r.status_code == 500 and flow.done.is_set()
    assert "HTTPStatusError" in flow.error
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("url", ["http://hub.example.com", "hub.example.com",
                                 "https://", "https://h.example.com/?a=1",
                                 "https://user:pw@h.example.com"])
def test_main_rejects_a_bad_hub_url(url, capsys):
    assert app_setup.main(["--hub-url", url, "--no-browser"]) == 2
    assert "https URL" in capsys.readouterr().err
