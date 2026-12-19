#!/usr/bin/env python3
"""Wake a Claude Duet main channel on agent-hub events.

Use it as the daemon's `command` adapter: the daemon pipes the event JSON
to stdin. Each event becomes one signal line such as:

    agent-hub: pr.ci_red yesarang/taxy#42 https://github.com/yesarang/taxy/pull/42

and a headless `claude -p --model haiku`, whose only allowed tool is SendMessage, sends
the lines to the main channel's current session (read from a file that the
main channel rewrites whenever its session is replaced).

Relay only (see deploy/macos/README.md): a line carries the event type,
repo, number and URL, each checked against a strict pattern, and never
titles, bodies, comments or other text that anyone on GitHub can write.
The main channel reads GitHub itself before it acts.

Delivery (docs/design.md section 7.1, "never record completion before the
effect completes"):

1. The adapter appends the line to a spool file and fsyncs it before it
   returns, so by the time the daemon acks the event to the hub, the
   event is on disk.
2. A single detached sender (one at a time, by file lock) sends what the
   spool holds, up to BATCH_LINES lines per message, and removes lines
   only after SendMessage reports success. Events that arrive meanwhile
   join the next message, so a backlog becomes a few messages, not one
   per event.
3. A failed send leaves the lines in the spool and is retried with
   backoff; if it still fails, the next event retries them. Delivery is
   at least once: a crash between a send and the spool update can repeat
   lines, never drop them.
4. Lines older than --max-age (default one hour) are dropped before a
   send and logged, so a long outage doesn't end in a flood of stale news.

The headless run is slim by default (a one-line system prompt, no MCP
servers, no skills, a turn cap); --full-relay restores the default run.

Usage (daemon.json):

    {"adapter": {"kind": "command", "command": [
        "/usr/bin/python3", "/path/to/wake_claude_duet.py",
        "--session-file", "/path/to/main-session-id"]}}
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

PREFIX = "agent-hub:"
STATE_DIR = Path.home() / ".local" / "state" / "agent-hub"
DEFAULT_LOG = STATE_DIR / "claude-duet-wake.log"
DEFAULT_SPOOL = STATE_DIR / "claude-duet-spool.jsonl"
DEFAULT_TIMEOUT = 180
DEFAULT_MAX_ATTEMPTS = 8
DEFAULT_SKIP_TYPES = ("ci.completed",)  # one per CI job; pr.ci_green/red cover it
DEFAULT_MAX_AGE = 3600  # seconds a line may wait in the spool before it is dropped
RELAY_MAX_TURNS = 3  # one SendMessage call and the final reply, with room for one retry
RELAY_SYSTEM_PROMPT = (
    "You relay messages. Call the SendMessage tool exactly as the user asks, "
    "then print the tool's exact result. Do nothing else."
)
BATCH_LINES = 20
BACKOFF_START, BACKOFF_MAX = 30, 600

# "batch" is what the hub emits for a subscription with delivery.batch.
TYPE_RE = re.compile(r"batch|[a-z]{1,20}(?:\.[a-z_]{1,40}){1,3}")
REPO_RE = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
SESSION_RE = re.compile(r"(?:cse|session)_[A-Za-z0-9_]{1,128}")
SUCCESS_RE = re.compile(r'"success"\s*:\s*true')
URL_TAIL_RE = re.compile(r"[A-Za-z0-9/_.#=-]{1,200}")
EVENT_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,100}")
CLAUDE_FALLBACKS = (
    "/opt/homebrew/bin/claude",
    "/usr/local/bin/claude",
    str(Path.home() / ".local" / "bin" / "claude"),
    str(Path.home() / ".claude" / "local" / "claude"),
)


def log(log_file: Path, text: str) -> None:
    line = f"{datetime.now(timezone.utc).isoformat()} {text}\n"
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass
    sys.stderr.write(line)


# --- building one signal line -------------------------------------------

def _number(value: Any) -> int | None:
    # bool is an int subclass; a number must be a real positive int.
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _url(value: Any, repo: str) -> str | None:
    if not isinstance(value, str):
        return None
    base = f"https://github.com/{repo}/"
    if not value.startswith(base):
        return None
    return value if URL_TAIL_RE.fullmatch(value[len(base):]) else None


def build_message(event: dict[str, Any]) -> str | None:
    """Return the signal line for an event, or None to skip it.

    Only fields with a fixed shape are used, each validated, so nothing an
    outsider typed into GitHub reaches the headless Claude's prompt.
    """
    event_type = event.get("type")
    repo = event.get("repo")
    if not isinstance(event_type, str) or not TYPE_RE.fullmatch(event_type):
        return None
    if not isinstance(repo, str) or not REPO_RE.fullmatch(repo):
        return None

    number: int | None = None
    url: str | None = None
    for key in ("pr", "issue"):
        target = event.get(key)
        if isinstance(target, dict):
            number = _number(target.get("number"))
            url = _url(target.get("url"), repo)
            break
    else:
        ci = event.get("ci")
        if isinstance(ci, dict):
            numbers = ci.get("pr_numbers")
            if isinstance(numbers, list) and numbers:
                number = _number(numbers[0])
            url = _url(ci.get("url"), repo)

    if event_type == "batch":
        batched = event.get("events")
        if isinstance(batched, list) and batched:
            event_type = f"batch({len(batched)})"

    parts = [PREFIX, event_type, f"{repo}#{number}" if number else repo]
    if url:
        parts.append(url)
    return " ".join(parts)


# --- session id -----------------------------------------------------------

def read_session_id(path: Path) -> tuple[str | None, str]:
    """Return (session id, "") or (None, reason it cannot be used)."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, f"session id file not found: {path}"
    except OSError as exc:
        return None, f"session id file unreadable: {path}: {exc}"
    session_id = text.strip()
    if not session_id:
        return None, f"session id file is empty: {path}"
    if not SESSION_RE.fullmatch(session_id):
        return None, f"session id file holds no valid session id: {path}"
    return session_id, ""


# --- spool ----------------------------------------------------------------

@contextmanager
def _locked(path: Path, blocking: bool = True) -> Iterator[bool]:
    """Hold an exclusive flock on `path`; yields False if non-blocking failed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _lock_path(spool: Path, kind: str) -> Path:
    return spool.with_name(spool.name + f".{kind}.lock")


def spool_append(spool: Path, entry: dict[str, Any]) -> None:
    """Append one entry and fsync it, so it survives a crash after we ack."""
    with _locked(_lock_path(spool, "spool")):
        fd = os.open(spool, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            data = (json.dumps(entry) + "\n").encode()
            size = os.fstat(fd).st_size
            if size and os.pread(fd, 1, size - 1) != b"\n":
                data = b"\n" + data  # end a torn line from a crash mid-append
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)


def _read_entries(spool: Path) -> list[dict[str, str]]:
    try:
        text = spool.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    entries = []
    for line in text.splitlines():
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue  # a torn final line from a crash mid-append
        if isinstance(entry, dict) and isinstance(entry.get("line"), str):
            entries.append(entry)
    return entries


def spool_read(spool: Path) -> list[dict[str, str]]:
    with _locked(_lock_path(spool, "spool")):
        return _read_entries(spool)


def _write_entries(spool: Path, entries: list[dict[str, Any]]) -> None:
    """Replace the spool's contents atomically. Hold the spool lock."""
    tmp = spool.with_name(spool.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, "".join(json.dumps(e) + "\n" for e in entries).encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, spool)


def spool_prune(spool: Path, now: float, max_age: float) -> list[dict[str, Any]]:
    """Drop entries spooled more than `max_age` seconds ago; return them.

    A long outage (a plan usage limit, a missing session id) can leave
    hundreds of stale lines; sending them later only floods the channel
    with news that is no longer actionable. Entries without a timestamp
    (spooled before timestamps existed) are kept. `max_age` <= 0 keeps
    everything.
    """
    if max_age <= 0:
        return []
    with _locked(_lock_path(spool, "spool")):
        entries = _read_entries(spool)
        keep, dropped = [], []
        for entry in entries:
            ts = entry.get("ts")
            stale = (isinstance(ts, (int, float)) and not isinstance(ts, bool)
                     and now - ts > max_age)
            (dropped if stale else keep).append(entry)
        if dropped:
            _write_entries(spool, keep)
        return dropped


def spool_remove(spool: Path, sent: list[dict[str, str]]) -> None:
    """Drop exactly the sent entries; keep everything appended since.

    Entries match by their unique key, so an identical line that arrived
    during the send stays. Entries spooled before keys existed match by
    content, one removal per sent copy.
    """
    sent_keys = {e["key"] for e in sent if e.get("key")}
    legacy = Counter(json.dumps(e, sort_keys=True) for e in sent if not e.get("key"))
    with _locked(_lock_path(spool, "spool")):
        keep = []
        for entry in _read_entries(spool):
            if entry.get("key"):
                if entry["key"] in sent_keys:
                    continue
            else:
                content = json.dumps(entry, sort_keys=True)
                if legacy[content] > 0:
                    legacy[content] -= 1
                    continue
            keep.append(entry)
        _write_entries(spool, keep)


# --- sending --------------------------------------------------------------

def find_claude(explicit: str | None) -> str | None:
    if explicit:
        return explicit
    found = shutil.which("claude")
    if found:
        return found
    for candidate in CLAUDE_FALLBACKS:
        if os.access(candidate, os.X_OK):
            return candidate
    return None


def build_claude_command(claude: str, session_id: str, message: str,
                         full: bool = False) -> list[str]:
    prompt = (
        "Use your built-in SendMessage tool to send exactly one message to "
        f"{session_id}. The message is the text between the <<< and >>> "
        "marker lines, unchanged. Send nothing else and use no other tool. "
        "If SendMessage is not available, say so and stop. Then print the tool's exact result.\n"
        f"<<<\n{message}\n>>>"
    )
    # --model haiku keeps each relay cheap: the run only forwards one line.
    # --tools makes SendMessage the only tool the run has at all;
    # --allowedTools lets it run without a permission prompt.
    command = [claude, "-p", "--model", "haiku", "--tools", "SendMessage",
               "--allowedTools", "SendMessage"]
    if not full:
        # A slim run: a one-line system prompt in place of Claude Code's
        # default one, no MCP servers, no skills or slash commands, a turn
        # cap and no session file on disk. Each of these cuts what the run
        # reads (and the plan usage it costs) without touching SendMessage.
        command += ["--system-prompt", RELAY_SYSTEM_PROMPT,
                    "--strict-mcp-config", "--disable-slash-commands",
                    "--max-turns", str(RELAY_MAX_TURNS),
                    "--no-session-persistence"]
    return command + ["--", prompt]


def send_once(args: argparse.Namespace, session_id: str, message: str) -> bool:
    """Run one headless send; True only if SendMessage reported success."""
    log_file = Path(args.log_file)
    claude = find_claude(args.claude)
    if not claude:
        log(log_file, "send failed: claude CLI not found (pass --claude)")
        return False
    command = build_claude_command(claude, session_id, message,
                                   full=args.full_relay)
    try:
        result = subprocess.run(
            command, cwd=args.cwd, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=args.timeout,
        )
    except subprocess.TimeoutExpired:
        log(log_file, f"send timed out after {args.timeout}s")
        return False
    except OSError as exc:
        log(log_file, f"send failed to start: {exc}")
        return False
    output = (result.stdout + result.stderr).strip().replace("\n", " | ")
    ok = result.returncode == 0 and SUCCESS_RE.search(result.stdout) is not None
    log(log_file, f"send {'ok' if ok else 'failed'} (exit {result.returncode}) "
                  f":: {output[:2000]}")
    return ok


def drain(args: argparse.Namespace) -> int:
    """Sender: send the spool in batches until it is empty.

    One sender at a time. After releasing the lock it looks again, so a
    line appended while it was finishing is never left behind.
    """
    spool = Path(args.spool)
    log_file = Path(args.log_file)
    while True:
        with _locked(_lock_path(spool, "sender"), blocking=False) as held:
            if not held:
                return 0  # the running sender will pick our line up
            attempt = 0
            while True:
                dropped = spool_prune(spool, time.time(), args.max_age)
                if dropped:
                    log(log_file, f"dropped {len(dropped)} line(s) older than "
                                  f"{args.max_age}s: "
                                  + ", ".join(e.get("id", "?") for e in dropped))
                entries = spool_read(spool)
                if not entries:
                    break
                batch = entries[:BATCH_LINES]
                session_id, reason = read_session_id(Path(args.session_file))
                if session_id is None:
                    log(log_file, f"cannot send yet: {reason}")
                    ok = False
                else:
                    message = "\n".join(e["line"] for e in batch)
                    log(log_file, f"sending {len(batch)} of {len(entries)} "
                                  f"line(s) to {session_id}")
                    ok = send_once(args, session_id, message)
                if ok:
                    spool_remove(spool, batch)
                    attempt = 0
                    continue
                attempt += 1
                if attempt >= args.max_attempts:
                    log(log_file, f"giving up for now after {attempt} attempts; "
                                  f"{len(entries)} line(s) stay in the spool "
                                  "for the next event")
                    return 1
                delay = min(BACKOFF_START * 2 ** (attempt - 1), BACKOFF_MAX)
                log(log_file, f"retrying in {delay}s")
                time.sleep(delay)
        if not spool_read(spool):
            return 0


# --- adapter entry --------------------------------------------------------

def wake(args: argparse.Namespace, stdin_text: str) -> int:
    """Adapter: spool the event durably, then make sure a sender runs."""
    log_file = Path(args.log_file)
    try:
        event = json.loads(stdin_text)
    except json.JSONDecodeError:
        log(log_file, "skip: stdin is not event JSON")
        return 0
    if not isinstance(event, dict):
        log(log_file, "skip: event is not a JSON object")
        return 0
    raw_id = event.get("id")
    event_id = raw_id if isinstance(raw_id, str) and EVENT_ID_RE.fullmatch(raw_id) else "?"
    if event.get("type") in args.skip_type:
        log(log_file, f"skip {event_id}: type {event.get('type')} is skipped")
        return 0
    line = build_message(event)
    if line is None:
        log(log_file, f"skip {event_id}: event has no valid type or repo")
        return 0
    try:
        spool_append(Path(args.spool),
                     {"key": uuid.uuid4().hex, "id": event_id, "line": line,
                      "ts": time.time()})
    except OSError as exc:
        # Non-zero exit is ignored by the daemon, but the log shows the loss.
        log(log_file, f"LOST {event_id}: could not write spool: {exc}: {line}")
        return 1
    log(log_file, f"spooled {event_id}: {line}")

    sender = [sys.executable, os.path.abspath(__file__), "--drain",
              *forwarded_args(args)]
    try:
        subprocess.Popen(
            sender, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True,
        )
    except OSError as exc:
        log(log_file, f"could not start sender (line stays spooled): {exc}")
    return 0


def forwarded_args(args: argparse.Namespace) -> list[str]:
    out = ["--session-file", args.session_file, "--log-file", args.log_file,
           "--spool", args.spool, "--timeout", str(args.timeout),
           "--max-attempts", str(args.max_attempts), "--cwd", args.cwd,
           "--max-age", str(args.max_age)]
    if args.claude:
        out += ["--claude", args.claude]
    if args.full_relay:
        out.append("--full-relay")
    return out


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--session-file", required=True,
                        help="file holding the main channel's session id")
    parser.add_argument("--log-file", default=str(DEFAULT_LOG))
    parser.add_argument("--spool", default=str(DEFAULT_SPOOL),
                        help="file holding lines not yet sent")
    parser.add_argument("--claude", help="path to the claude CLI")
    parser.add_argument("--cwd", default=str(Path.home()),
                        help="working directory for the headless claude run")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT,
                        help="seconds before one send is abandoned")
    parser.add_argument("--max-attempts", type=int, default=DEFAULT_MAX_ATTEMPTS,
                        help="failed sends before the sender waits for the next event")
    parser.add_argument("--max-age", type=int, default=DEFAULT_MAX_AGE,
                        help="seconds a line may wait in the spool before it is "
                             "dropped unsent (0 keeps lines forever; default 3600)")
    parser.add_argument("--full-relay", action="store_true",
                        help="run the relay with Claude Code's default system "
                             "prompt, MCP servers and skills (the pre-slim run)")
    parser.add_argument("--skip-type", action="append",
                        help="event type to skip (repeatable; default: ci.completed)")
    # Internal: set when this script re-runs itself as the detached sender.
    parser.add_argument("--drain", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.skip_type is None:
        args.skip_type = list(DEFAULT_SKIP_TYPES)
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.drain:
        return drain(args)
    return wake(args, sys.stdin.read())


if __name__ == "__main__":
    sys.exit(main())
