"""agent-hub daemon: runs on an agent's VM, wakes the agent on events.

Config (JSON file, path from AGENT_HUB_DAEMON_CONFIG or ./daemon.json):
{
  "hub_url": "wss://hub.example.com/subscribe",
  "token": "agent-token",
  // or "token_file": "~/.config/agent-hub/agent-token.txt" (mode 600),
  // so the token stays out of the config file
  "adapter": {"kind": "command", "command": ["my-agent", "wake"]}
  // or {"kind": "file", "dir": "/path/to/inbox"}
  // or {"kind": "http", "url": "http://127.0.0.1:9000/wake"}
}
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import websockets


def deliver(adapter: dict[str, Any], event: dict[str, Any]) -> None:
    kind = adapter["kind"]
    if kind == "command":
        subprocess.run(
            adapter["command"],
            input=json.dumps(event).encode(),
            check=False,
        )
    elif kind == "file":
        inbox = Path(adapter["dir"])
        inbox.mkdir(parents=True, exist_ok=True)
        (inbox / f"{event['id']}.json").write_text(json.dumps(event, indent=2))
    elif kind == "http":
        httpx.post(adapter["url"], json=event, timeout=10)
    else:
        raise ValueError(f"unknown adapter kind: {kind}")


async def run(config: dict[str, Any]) -> None:
    seen: set[str] = set()
    url = config['hub_url']
    backoff = 5
    while True:
        try:
            # open_timeout: the hub behind a tunnel can take a while to
            # complete the handshake; the 10s default timed out in practice.
            # ping_timeout makes a silently dead connection fail fast so the
            # reconnect (and the hub's backlog replay) kicks in.
            async with websockets.connect(
                url, open_timeout=30, ping_interval=20, ping_timeout=20,
                additional_headers={
                    "Authorization": f"Bearer {config['token']}"},
            ) as ws:
                print("agent-hub daemon: connected", file=sys.stderr)
                backoff = 5
                async for raw in ws:
                    event = json.loads(raw)
                    if event["id"] not in seen:
                        seen.add(event["id"])
                        deliver(config["adapter"], event)
                    await ws.send(json.dumps(
                        {"type": "ack", "event_id": event["id"]}))
        except Exception as exc:  # reconnect with backoff; hub replays backlog
            print(f"agent-hub daemon: {exc}; retrying in {backoff}s",
                  file=sys.stderr)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)


def load_config(path: str) -> dict[str, Any]:
    config = json.loads(Path(path).read_text())
    if not config.get("token") and config.get("token_file"):
        token_file = Path(config["token_file"]).expanduser()
        if not token_file.is_absolute():
            # Relative to the config, not the CWD (launchd starts in /).
            token_file = Path(path).parent / token_file
        if token_file.stat().st_mode & 0o077:
            print(f"agent-hub daemon: warning: {token_file} is readable by "
                  "other users; chmod 600 it", file=sys.stderr)
        config["token"] = token_file.read_text().strip()
    if not config.get("token"):
        raise ValueError(f"{path}: set token or token_file")
    return config


def main() -> None:
    path = os.environ.get("AGENT_HUB_DAEMON_CONFIG", "daemon.json")
    asyncio.run(run(load_config(path)))


if __name__ == "__main__":
    main()
