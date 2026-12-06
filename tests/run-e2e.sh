#!/usr/bin/env bash
# Starts the fake Aries (port 8899) and Aries Link (port 8642), runs the browser test, then stops both.
# Needs python3, node and Playwright (npm i -g playwright && npx playwright install chromium).
# If cdn.jsdelivr.net is blocked, set THREE_DIR to an unpacked three@0.147.0 package.
set -u
cd "$(dirname "$0")"
OUT="${FAKE_OUT:-$PWD/out}"; rm -rf "$OUT"; mkdir -p "$OUT"
python3 fake_aries.py "$OUT" > "$OUT/fake.log" 2>&1 & FAKE=$!
python3 ../aries_link.py --no-browser > "$OUT/link.log" 2>&1 & LINK=$!
trap 'kill $FAKE $LINK 2>/dev/null' EXIT
sleep 1.5
FAKE_OUT="$OUT" node e2e.js
