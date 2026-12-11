#!/bin/bash
# =====================================================================
# P3a: three quick proofs of concept before building the system (about 2 minutes)
#   A) Can Python open a video window on macOS with Gst.macos_main?
#   B) Fallback: Python writes video to shared memory, a gst-launch window shows it
#   C) Re-test live VP8 bitrate change with the real test video (T8 used pure noise)
# Run:  cd ~/rtp-project && ./scripts/poc_p3a.sh
# =====================================================================
set -u
PROJ="$HOME/rtp-project"
S="$PROJ/scripts"
OUT="$PROJ/04_results/poc_p3a"
GST=/opt/homebrew/bin/gst-launch-1.0
INSPECT=/opt/homebrew/bin/gst-inspect-1.0
PY=/opt/homebrew/bin/python3
mkdir -p "$OUT"
: > "$OUT/results.txt"
record() { printf "%-3s %-5s %s\n" "$1" "$2" "$3" | tee -a "$OUT/results.txt"; }
ask() { printf "    %s (y/n) " "$1"; read -r a; [ "$a" = "y" ]; }

# ---------- A) Gst.macos_main ----------
echo ""; echo "=== A) Python window with Gst.macos_main (5 s, a bouncing ball) ==="
$PY "$S/poc_display.py" macos-main 2>&1 | tee "$OUT/a.log" | grep RESULT
if ask "Did a window with a moving ball appear?"; then record A PASS "Python opens windows via Gst.macos_main"
else record A FAIL "macos_main gave no window"; fi

# ---------- B) shared-memory display ----------
echo ""; echo "=== B) Python -> shared memory -> gst-launch window (6 s) ==="
if $INSPECT shmsink >/dev/null 2>&1 && $INSPECT shmsrc >/dev/null 2>&1; then
  rm -f /tmp/rtp_display
  $PY "$S/poc_display.py" shm-writer >"$OUT/b_writer.log" 2>&1 &
  W=$!
  sleep 1
  $GST shmsrc socket-path=/tmp/rtp_display is-live=true do-timestamp=true \
    ! video/x-raw,format=I420,width=640,height=480,framerate=30/1 \
    ! videoconvert ! autovideosink >"$OUT/b_viewer.log" 2>&1 &
  V=$!
  wait $W
  kill -INT $V 2>/dev/null; wait $V 2>/dev/null
  if ask "Did a window with a moving ball appear?"; then record B PASS "shared-memory display works"
  else record B FAIL "shared-memory display failed (see b_*.log)"; fi
else
  record B FAIL "shmsink/shmsrc elements not available"
fi

# ---------- C) VP8 live bitrate with real content ----------
echo ""; echo "=== C) live bitrate change with the real test video (about 30 s) ==="
docker info >/dev/null 2>&1 || { echo "Docker is not running"; exit 1; }
docker run --rm -v "$PROJ":/work rtp-sender python3 /work/scripts/env_helpers.py runtime-props file \
  2>"$OUT/c.err" | while read -r status rest; do record C "$status" "$rest"; done

echo ""; echo "=========== P3a SUMMARY ==========="
cat "$OUT/results.txt"
