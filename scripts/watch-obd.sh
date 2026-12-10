#!/bin/bash
# Live view of what the obdlink-cx MCP server sends to (TX) and receives from (RX)
# the OBDLink CX adapter. Read-only: it only tails the server's transcript file.
#
# Usage: bash scripts/watch-obd.sh [transcript.jsonl]
# Needs jq (preinstalled on recent macOS).
# With no argument it follows the newest transcript in the log folder. The server
# starts a new transcript each time it starts, so rerun this after a reconnect.
set -u

LOG_DIR="${OBDCX_LOG_DIR:-$HOME/.obdlink-cx-mcp/logs}"
file="${1:-$(ls -t "$LOG_DIR"/transcript-*.jsonl 2>/dev/null | head -1)}"

if [ -z "$file" ] || [ ! -f "$file" ]; then
    echo "No transcript found (looked in $LOG_DIR)." >&2
    exit 1
fi

echo "Following $file"
echo "Times are UTC. TX = sent to the adapter, RX = received. Ctrl-C to stop."
echo

tail -n 40 -F "$file" | jq --unbuffered -r '
    # Adapter replies are untrusted text: replace every control character (ESC, BEL,
    # CR, LF...) so a reply can never send escape sequences to the terminal.
    def clean: tostring | gsub("[[:cntrl:]]+"; " ");
    (.ts // "" | clean)[11:23] as $t
    | (.op // "-" | clean) as $op
    | if .dir == "tx" then
        "\($t)  \u001b[36mTX >\u001b[0m  \(.text // "" | clean)   \u001b[2m\($op)\u001b[0m"
      elif .dir == "rx" then
        "\($t)  \u001b[32mRX <\u001b[0m  \(.text // "" | clean | sub(" +$"; ""))"
      elif .dir != null then
        "\($t)  \u001b[33m-- \($op) \(.dir | clean): \(.text // "" | clean)\u001b[0m"
      else
        "\($t)  \u001b[33m-- \($op): \(.event // "event" | clean)\u001b[0m"
        + (del(.ts, .op, .event, .dir, .text) | if length > 0 then "  " + tojson else "" end)
      end
'
