#!/bin/bash
# =====================================================================
# Camera mode: run all network scenarios automatically, in ONE run.
#   ./scripts/run_live_net.sh            (about 9 minutes)
#   ./scripts/run_live_net.sh 30         shorter: 30 s per scenario
#
# What it does:
#   1. starts receiver + sender (webcam + mic) once, like start_system.sh camera
#   2. for every scenario: applies it with mac_net.sh (dummynet), waits a few
#      seconds, resets the receiver counters, measures for DUR seconds,
#      prints status + measured delay, takes a screenshot into 03_screenshots/
#   3. clears the network and stops sender + receiver cleanly
# Everything goes to 04_results/live_all/ ; a summary is written to
# 04_results/live_all/live_results.txt
#
# Asks for the Mac password ONCE at the start (dummynet needs root).
# Don't touch the windows while it runs; keep the video window visible.
# =====================================================================
set -u
DUR="${1:-60}"
PROJ="$HOME/rtp-project"
S="$PROJ/scripts"
RUN=live_all
OUT="$PROJ/04_results/$RUN"
SHOTS="$PROJ/03_screenshots"
PY=/opt/homebrew/bin/python3
RESULTS="$OUT/live_results.txt"

#      name             mac_net.sh arguments   screenshot
SCENARIOS=(
  "baseline|clear|D30_live_baseline.png"
  "delay 100 ms|delay 100|D31_live_delay100.png"
  "delay 200 ms|delay 200|D32_live_delay200.png"
  "loss 2 %|loss 2|D33_live_loss2.png"
  "loss 5 %|loss 5|D34_live_loss5.png"
  "bandwidth 1 Mbit/s|rate 1|D35_live_rate1.png"
  "jitter 50 +- 30 ms|jitter 50 30|D36_live_jitter30.png"
)

ctl() { $PY "$S/control.py" --send "$1" "$2"; }

# ---------- password once, then keep sudo alive for the whole run ----------
echo ">>> the Mac password is needed once (for dummynet)"
sudo -v || exit 1
( while true; do sudo -n true 2>/dev/null; sleep 30; done ) &
KEEPALIVE=$!

cleanup() {
  echo ">>> cleaning up"
  "$S/mac_net.sh" clear >/dev/null 2>&1
  ctl receiver '{"cmd": "quit"}' >/dev/null 2>&1
  ctl sender '{"cmd": "quit"}' >/dev/null 2>&1
  sleep 3
  kill -INT "$SENDER" 2>/dev/null
  wait "$RECEIVER" 2>/dev/null
  kill -INT "$TCPDUMP" 2>/dev/null; wait "$TCPDUMP" 2>/dev/null
  kill "$KEEPALIVE" 2>/dev/null
}
trap cleanup EXIT

mkdir -p "$OUT" "$SHOTS"
"$S/mac_net.sh" clear >/dev/null 2>&1          # leftovers of earlier tests

# ---------- start the system (same as start_system.sh camera) ----------
tcpdump -i lo0 -U -w "$OUT/receiver_side.pcap" "udp and (portrange 5000-5007)" \
  2>"$OUT/tcpdump.log" &
TCPDUMP=$!
$PY "$S/receiver.py" --out "$OUT" --buffer 100 >"$OUT/receiver.log" 2>&1 &
RECEIVER=$!
sleep 2
$PY "$S/sender.py" --host 127.0.0.1 --source camera --out "$OUT" >"$OUT/sender.log" 2>&1 &
SENDER=$!
echo ">>> warming up (10 s)..."
sleep 10

echo "live network scenarios, camera mode, $(date)" >"$RESULTS"

alive() {
  if ! ctl receiver '{"cmd": "status"}' >/dev/null 2>&1; then
    echo "!!! receiver stopped. Last lines of receiver.log:"; tail -20 "$OUT/receiver.log"; exit 1
  fi
  if ! ctl sender '{"cmd": "status"}' >/dev/null 2>&1; then
    echo "!!! sender stopped. Last lines of sender.log:"; tail -20 "$OUT/sender.log"; exit 1
  fi
}

N=0
for entry in "${SCENARIOS[@]}"; do
  IFS="|" read -r NAME ARGS SHOT <<<"$entry"
  N=$((N + 1))
  alive
  echo
  echo "================ [$N/${#SCENARIOS[@]}] $NAME ================"
  "$S/mac_net.sh" $ARGS
  sleep 5                                        # let the new condition settle
  ctl receiver '{"cmd": "reset"}' >/dev/null
  echo ">>> measuring for $DUR s ..."
  sleep "$DUR"
  alive

  # Print everything that should be visible on the screenshot
  clear
  echo "================ [$N/${#SCENARIOS[@]}] $NAME   (dummynet: $ARGS) ================"
  echo "--- status (sender, receiver) ---"
  ctl sender '{"cmd": "status"}'
  ctl receiver '{"cmd": "status"}'
  echo "--- measured delay (last $((DUR - 5)) s) ---"
  DELAY=$($PY "$S/live_delay.py" "$OUT" "$((DUR - 5))")
  echo "$DELAY"
  if [ "$ARGS" = "loss 5" ]; then
    echo "--- dummynet counters (Drp = packets dropped by the kernel) ---"
    sudo dnctl list | tail -4
  fi
  sleep 1
  screencapture -x "$SHOTS/$SHOT" && echo ">>> screenshot: 03_screenshots/$SHOT"

  {
    echo; echo "== $NAME ($ARGS)"
    ctl receiver '{"cmd": "status"}'
    echo "$DELAY"
  } >>"$RESULTS"
done

echo
echo ">>> all scenarios done. Results: $RESULTS"
echo ">>> screenshots: D30 ... D36 in 03_screenshots/"
# cleanup() runs now (network cleared, sender + receiver stopped, recordings closed)
