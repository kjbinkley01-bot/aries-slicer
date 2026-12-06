#!/usr/bin/env bash
# Fake Aries at 20x speed + Aries Link with a throwaway data folder, then the Printer-sheet browser test.
set -u
cd "$(dirname "$0")"
OUT="${FAKE_OUT:-$PWD/out}"; rm -rf "$OUT"; mkdir -p "$OUT"
python3 fake_aries.py "$OUT/printer" --speed 20 "$@" > "$OUT/fake.log" 2>&1 & FAKE=$!
ARIES_LINK_DATA="$OUT/data" ARIES_LINK_TIME_SCALE=20 python3 ../aries_link.py --no-browser > "$OUT/link.log" 2>&1 & LINK=$!
trap 'kill $FAKE $LINK 2>/dev/null' EXIT
sleep 1.5
FAKE_OUT="$OUT" node diag-e2e.js
