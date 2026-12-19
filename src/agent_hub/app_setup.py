"""Create your own agent-hub GitHub App with GitHub's App manifest flow.

Usage:
  agent-hub-app-setup --hub-url https://hub.example.com
                      [--name agent-hub-yourname] [--org your-org]
                      [--port 8765] [--out-dir .]

Run it on a machine with a browser. It serves one page on
http://127.0.0.1:<port>/ that sends GitHub a manifest with the
permissions and events the hub needs and your hub's webhook URL. You
confirm the App on GitHub, GitHub redirects back to this helper, and the
helper exchanges the one-time code for the App's credentials. It writes:

  <out-dir>/<slug>.private-key.pem   the App's private key (mode 600)
  <out-dir>/<slug>.env               AGENT_HUB_GITHUB_APP_ID,
                                     AGENT_HUB_GITHUB_APP_KEY and
                                     AGENT_HUB_WEBHOOK_SECRET (mode 600)

Nothing goes through anyone's server but GitHub's and yours. The App is
private ("Only on this account"): GitHub sends every installation's
events to the one webhook URL an App has, so a personal hub should not
let other accounts install its App. See deploy/github-app/README.md.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import secrets
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, quote, urlsplit

import httpx

# What the hub reads (all read-only) and the webhook events it normalizes
# (see normalize.py). deploy/github-app/manifest.json is the same manifest
# with placeholders, for reference; a test keeps the two in step.
PERMISSIONS = {
    "actions": "read",          # workflow run events
    "administration": "read",   # branch protection lookup for pr.ci_*
    "checks": "read",
    "issues": "read",
    "metadata": "read",
    "pull_requests": "read",
}
EVENTS = [
    "check_run",
    "issue_comment",
    "issues",
    "pull_request",
    "pull_request_review",
    "pull_request_review_comment",
    "pull_request_review_thread",
    "workflow_run",
]

_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,99}")

GITHUB = "https://github.com"
API = "https://api.github.com"


def manifest(hub_url: str, name: str, redirect_url: str) -> dict:
    """The App manifest for a hub at hub_url."""
    hub_url = hub_url.rstrip("/")
    return {
        "name": name,
        "url": hub_url,
        "hook_attributes": {"url": f"{hub_url}/webhooks/github",
                            "active": True},
        "redirect_url": redirect_url,
        "description": "GitHub event pub/sub that wakes coding agents"
                       " (agent-hub).",
        "public": False,
        "default_permissions": dict(PERMISSIONS),
        "default_events": list(EVENTS),
    }


def new_app_url(org: str | None, state: str) -> str:
    """Where the manifest form posts: your account, or an organization."""
    base = (f"{GITHUB}/organizations/{quote(org, safe='')}/settings/apps/new"
            if org else f"{GITHUB}/settings/apps/new")
    return f"{base}?state={quote(state, safe='')}"


def form_page(action: str, manifest_json: str) -> str:
    """A page that posts the manifest to GitHub (button, plus auto-submit)."""
    return (
        "<!doctype html><meta charset=utf-8><title>agent-hub App setup"
        "</title><body style='font-family:sans-serif;max-width:40em;"
        "margin:3em auto'><h1>Create your agent-hub GitHub App</h1>"
        "<p>This sends GitHub the App's permissions, events and webhook"
        " URL. You confirm the name on GitHub, then come back here.</p>"
        f"<form id=f method=post action='{html.escape(action, True)}'>"
        "<input type=hidden name=manifest value='"
        f"{html.escape(manifest_json, True)}'>"
        "<button type=submit>Continue to GitHub</button></form>"
        "<script>document.getElementById('f').submit()</script>"
    )


def convert(code: str, client: httpx.Client | None = None) -> dict:
    """Exchange the one-time manifest code for the App's credentials."""
    own = client is None
    client = client or httpx.Client(timeout=30)
    try:
        r = client.post(f"{API}/app-manifests/{quote(code, safe='')}"
                        "/conversions",
                        headers={"Accept": "application/vnd.github+json"})
        r.raise_for_status()
        return r.json()
    finally:
        if own:
            client.close()


def _write_private(path: str, text: str) -> None:
    """Create path with mode 600; refuse to overwrite an existing file."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def save(app: dict, out_dir: str) -> tuple[str, str]:
    """Write the App's key and env file; return their paths."""
    slug = app["slug"]
    if not isinstance(slug, str) or not _SLUG.fullmatch(slug):
        raise ValueError(f"unexpected App slug from GitHub: {slug!r}")
    key_path = os.path.abspath(os.path.join(out_dir,
                                            f"{slug}.private-key.pem"))
    env_path = os.path.abspath(os.path.join(out_dir, f"{slug}.env"))
    for path in (key_path, env_path):
        if os.path.exists(path):
            raise FileExistsError(path)
    _write_private(key_path, app["pem"])
    _write_private(env_path,
                   f"AGENT_HUB_GITHUB_APP_ID={app['id']}\n"
                   f"AGENT_HUB_GITHUB_APP_KEY={key_path}\n"
                   f"AGENT_HUB_WEBHOOK_SECRET={app['webhook_secret']}\n")
    return key_path, env_path


class _Flow:
    """State shared between the page handler and main()."""

    def __init__(self, action: str, manifest_json: str, state: str,
                 out_dir: str, client: httpx.Client | None = None):
        self.action = action
        self.manifest_json = manifest_json
        self.state = state
        self.out_dir = out_dir
        self.client = client
        self.result: dict | None = None
        self.error: str | None = None
        self.done = threading.Event()


def _handler(flow: _Flow):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # keep the terminal quiet
            pass

        def _send(self, status: int, body: str) -> None:
            data = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802 (http.server API)
            url = urlsplit(self.path)
            if url.path == "/":
                self._send(200, form_page(flow.action, flow.manifest_json))
                return
            if url.path != "/callback":
                self._send(404, "not found")
                return
            query = parse_qs(url.query)
            code = (query.get("code") or [""])[0]
            state = (query.get("state") or [""])[0]
            if not code or not secrets.compare_digest(
                    state.encode(), flow.state.encode()):
                self._send(400, "<p>Unexpected callback: the state did not"
                                " match. Start the setup again.</p>")
                return
            if flow.done.is_set():
                self._send(409, "<p>This setup has already finished.</p>")
                return
            try:
                app = convert(code, flow.client)
                key_path, env_path = save(app, flow.out_dir)
            except Exception as exc:  # report and stop
                flow.error = f"{type(exc).__name__}: {exc}"
                self._send(500, "<p>Setup failed: "
                                f"{html.escape(flow.error)}</p>")
            else:
                flow.result = {"app": app, "key": key_path, "env": env_path}
                self._send(200, "<p>Your App is created. You can close this"
                                " tab and go back to the terminal.</p>")
            flow.done.set()
    return Handler


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="agent-hub-app-setup",
        description="Create your own agent-hub GitHub App from a manifest.")
    p.add_argument("--hub-url", required=True,
                   help="your hub's public https URL, e.g."
                        " https://hub.example.com")
    p.add_argument("--name", default="agent-hub",
                   help="App name; GitHub App names are global, so add a"
                        " suffix if it is taken (you can edit it on"
                        " GitHub before you confirm)")
    p.add_argument("--org", help="create the App in this organization"
                                 " instead of your personal account")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--out-dir", default=".")
    p.add_argument("--no-browser", action="store_true",
                   help="print the URL instead of opening a browser")
    args = p.parse_args(argv)

    hub = urlsplit(args.hub_url)
    if hub.scheme != "https" or not hub.hostname or hub.query \
            or hub.fragment or hub.username or hub.password:
        print("--hub-url must be an https URL with no query or user"
              " name, like https://hub.example.com", file=sys.stderr)
        return 2
    if not os.path.isdir(args.out_dir):
        print(f"--out-dir {args.out_dir} is not a directory",
              file=sys.stderr)
        return 2

    state = secrets.token_urlsafe(24)
    local = f"http://127.0.0.1:{args.port}"
    flow = _Flow(new_app_url(args.org, state),
                 json.dumps(manifest(args.hub_url, args.name,
                                     f"{local}/callback")),
                 state, args.out_dir)
    server = HTTPServer(("127.0.0.1", args.port), _handler(flow))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Open {local}/ in a browser on this machine to create the App.")
    if not args.no_browser:
        webbrowser.open(f"{local}/")
    try:
        flow.done.wait()
    except KeyboardInterrupt:
        print("cancelled", file=sys.stderr)
        return 130
    finally:
        server.shutdown()
    if flow.error:
        print(f"setup failed: {flow.error}", file=sys.stderr)
        return 1
    app = flow.result["app"]
    print(f"Created the GitHub App {app['slug']} (id {app['id']}).")
    print(f"Private key: {flow.result['key']}")
    print(f"Hub settings: {flow.result['env']}")
    print("Copy both to the hub host, add the settings to the hub's"
          " environment, and restart the hub.")
    print(f"Then install the App on your repositories:"
          f" {app.get('html_url', GITHUB + '/apps/' + app['slug'])}"
          "/installations/new")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
