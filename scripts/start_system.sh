#!/bin/bash
# =====================================================================
# Start the whole system: receiver (Mac) + sender + control panel.
#   ./scripts/start_system.sh                  sender in Docker, test video file (default)
#   ./scripts/start_system.sh camera           sender on the Mac with webcam + microphone (live demo)
#   ./scripts/start_system.sh test             sender in Docker with synthetic test signals
# Optional 2nd argument: a run name, e.g.  ./scripts/start_system.sh file demo1
# All logs, CSVs, recordings and the receiver-side capture go to 04_results/<run name>/
# =====================================================================
set -u
SOURCE="${1:-file}"
RUN="${2:-live_$(date +%H%M%S)}"
PROJ="$HOME/rtp-project"
S="$PROJ/scripts"
OUT="$PROJ/04_results/$RUN"
PY=/opt/homebrew/bin/python3
mkdir -p "$OUT"

# A 10-minute version of the test video (the 60 s file looped 10x, no re-encoding)
if [ ! -f "$PROJ/media/test_long.mp4" ]; then
  echo ">>> creating media/test_long.mp4 (one time only)"
  /opt/homebrew/bin/ffmpeg -v error -stream_loop 9 -i "$PROJ/media/test_720p30.mp4" \
    -c copy "$PROJ/media/test_long.mp4"
fi


echo ">>> run: $RUN   source: $SOURCE   output: $OUT"

# ---------- packet capture on the receiver side (open later in Wireshark) ----------
tcpdump -i lo0 -U -w "$OUT/receiver_side.pcap" \
  "udp and (portrange 5000-5007)" 2>"$OUT/tcpdump.log" &
TCPDUMP=$!

# ---------- receiver on the Mac ----------
$PY "$S/receiver.py" --out "$OUT" --buffer 100 >"$OUT/receiver.log" 2>&1 &
RECEIVER=$!
sleep 2

# ---------- sender ----------
if [ "$SOURCE" = "camera" ]; then
  # Live demo: sender on the Mac itself (webcam + mic). netem is not available here.
  $PY "$S/sender.py" --host 127.0.0.1 --source camera --out "$OUT" >"$OUT/sender.log" 2>&1 &
  SENDER_PID=$!
else
  docker rm -f rtpsender >/dev/null 2>&1
  # -p publishes the RTCP-RR ports and the control port so the Mac can reach the sender
  docker run -d --name rtpsender --cap-add=NET_ADMIN \
    -p 5005:5005/udp -p 5007:5007/udp -p 6000:6000 \
    -v "$PROJ":/work rtp-sender \
    python3 /work/scripts/sender.py --host host.docker.internal --source "$SOURCE" \
      --file /work/media/test_long.mp4 --out "/work/04_results/$RUN" >/dev/null
  docker logs -f rtpsender >"$OUT/sender.log" 2>&1 &
  SENDER_PID=""
fi
sleep 3

echo ">>> receiver log: tail -f $OUT/receiver.log"
echo ">>> sender log:   tail -f $OUT/sender.log"

# ---------- control panel (foreground) ----------
$PY "$S/control.py"

# ---------- shutdown ----------
echo ">>> stopping..."
sleep 3
[ -n "$SENDER_PID" ] && kill -INT "$SENDER_PID" 2>/dev/null
docker stop -t 5 rtpsender >/dev/null 2>&1
docker rm -f rtpsender >/dev/null 2>&1
wait "$RECEIVER" 2>/dev/null
kill -INT $TCPDUMP 2>/dev/null; wait $TCPDUMP 2>/dev/null
echo ">>> done. Files in $OUT:"
ls -lh "$OUT"
