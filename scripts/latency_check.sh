#!/bin/bash
# =====================================================================
# Visual check of the end-to-end latency (metric M1), camera mode.
#   bash scripts/latency_check.sh            (about 1 minute)
#
# The sender burns its own clock into every video frame ("sender hh:mm:ss.mmm",
# written when the frame passes the text overlay, right after capture).
# This script shows the Mac's current clock in the terminal, next to the
# receiver window, and takes screenshots. In one screenshot:
#     latency = terminal clock - sender clock shown in the video
# i.e. from capture to the moment the frame is on the screen (including the
# display). The same moment is also measured from the logs (live_delay.py),
# so the two methods can be compared.
#
# Before starting: put the terminal and the video window side by side and
# make the terminal text big (Cmd +), so both clocks are easy to read.
# Screenshots: 03_screenshots/M01_latency_check_1.png ... _4.png
# =====================================================================
set -u
PROJ="$HOME/rtp-project"
S="$PROJ/scripts"
OUT="$PROJ/04_results/latency_check"
SHOTS="$PROJ/03_screenshots"
PY=/opt/homebrew/bin/python3
mkdir -p "$OUT" "$SHOTS"

cleanup() {
  $PY "$S/control.py" --send receiver '{"cmd": "quit"}' >/dev/null 2>&1
  $PY "$S/control.py" --send sender '{"cmd": "quit"}' >/dev/null 2>&1
  sleep 3
  kill -INT "$SENDER" 2>/dev/null
  wait "$RECEIVER" 2>/dev/null
}
trap cleanup EXIT

echo ">>> starting receiver and sender (camera)"
$PY "$S/receiver.py" --out "$OUT" --buffer 100 >"$OUT/receiver.log" 2>&1 &
RECEIVER=$!
sleep 2
$PY "$S/sender.py" --host 127.0.0.1 --source camera --out "$OUT" >"$OUT/sender.log" 2>&1 &
SENDER=$!
echo ">>> warming up 10 s ..."
sleep 10

# Clock in the terminal + 4 screenshots, 4 s apart
$PY - "$SHOTS" <<'PYEOF'
import subprocess, sys, time
from datetime import datetime
shots = sys.argv[1]
start = time.time()
taken = 0
print("\n\n")
while taken < 4:
    now = datetime.now()
    sys.stdout.write("\r   MAC CLOCK  %s   " % now.strftime("%H:%M:%S.%f")[:-3])
    sys.stdout.flush()
    if time.time() - start > 3 + 4 * taken:
        taken += 1
        subprocess.Popen(["screencapture", "-x", "%s/M01_latency_check_%d.png" % (shots, taken)])
    time.sleep(0.004)
print("\n")
PYEOF

echo ">>> 4 screenshots taken: 03_screenshots/M01_latency_check_1..4.png"
echo ">>> the same 16 s measured from the logs:"
$PY "$S/live_delay.py" "$OUT" 16 | tee "$OUT/log_latency.txt"
