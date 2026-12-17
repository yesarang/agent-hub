#!/usr/bin/env bash
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

INBOX="$HOME/workspace/agent-hub-inbox"
STATE_DIR="$HOME/hooks/state"
STATE="$STATE_DIR/agent-hub-inbox-seen.txt"
mkdir -p "$STATE_DIR" "$INBOX"
touch "$STATE"

new_files=()
for f in "$INBOX"/*.json; do
  [ -e "$f" ] || continue
  base="$(basename "$f")"
  if ! grep -qx "$base" "$STATE"; then
    new_files+=("$base")
  fi
done

if [ "${#new_files[@]}" -eq 0 ]; then
  silent "no new agent-hub events" '{}'
  exit 0
fi

if [ "${HATCH_HOOK_DRY_RUN:-0}" != "1" ]; then
  printf '%s\n' "${new_files[@]}" >> "$STATE"
fi

payload="$(printf '%s\n' "${new_files[@]}" | jq -R . | jq -s '{files: .}')"
wake "new agent-hub events" "$payload"