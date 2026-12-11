#!/bin/bash
# =====================================================================
# Automatic system test (about 1 minute, no typing needed).
# Starts receiver + sender, sends the same commands as the control panel,
# stops everything and prints a PASS/FAIL checklist with the evidence.
# Run:  cd ~/rtp-project && ./scripts/smoke_test.sh
# =====================================================================
set -u
PROJ="$HOME/rtp-project"
S="$PROJ/scripts"
RUN="smoke"
OUT="$PROJ/04_results/$RUN"
PY=/opt/homebrew/bin/python3
FFPROBE=/opt/homebrew/bin/ffprobe
rm -rf "$OUT"; mkdir -p "$OUT"
: > "$OUT/checklist.txt"
check() { printf "%-5s %s\n" "$1" "$2" | tee -a "$OUT/checklist.txt"; }
ctl() { echo "  -> $1 $2"; $PY "$S/control.py" --send "$1" "$2" >>"$OUT/control_replies.txt" 2>&1; }

# ---------- keep the speakers at a comfortable level (max 50 %) ----------
ORIG_VOL=$(osascript -e "output volume of (get volume settings)" 2>/dev/null)
case "$ORIG_VOL" in
  ''|*[!0-9]*) ORIG_VOL="" ;;                      # unknown (e.g. some external outputs)
  *) if [ "$ORIG_VOL" -gt 50 ]; then
       osascript -e "set volume output volume 50"
       echo ">>> speaker volume lowered from ${ORIG_VOL}% to 50% (restored at the end)"
     else ORIG_VOL=""; fi ;;
esac
restore_volume() { [ -n "$ORIG_VOL" ] && osascript -e "set volume output volume $ORIG_VOL"; }
trap restore_volume EXIT                         # also restores after an error or Ctrl+C

docker info >/dev/null 2>&1 || { echo "Docker Desktop is not running"; exit 1; }
[ -f "$PROJ/media/test_long.mp4" ] || /opt/homebrew/bin/ffmpeg -v error -stream_loop 9 \
  -i "$PROJ/media/test_720p30.mp4" -c copy "$PROJ/media/test_long.mp4"

echo ">>> starting capture, receiver and sender"
tcpdump -i lo0 -U -w "$OUT/receiver_side.pcap" "udp and (portrange 5000-5007)" 2>/dev/null &
TD=$!
$PY "$S/receiver.py" --out "$OUT" --buffer 100 >"$OUT/receiver.log" 2>&1 &
RX=$!
sleep 2
docker rm -f rtpsender >/dev/null 2>&1
docker run -d --name rtpsender --cap-add=NET_ADMIN -p 5005:5005/udp -p 5007:5007/udp -p 6000:6000 \
  -v "$PROJ":/work rtp-sender python3 /work/scripts/sender.py --host host.docker.internal \
  --source file --file /work/media/test_long.mp4 --out "/work/04_results/$RUN" >/dev/null
docker logs -f rtpsender >"$OUT/sender.log" 2>&1 &
sleep 8

if [ -z "$(docker ps -q -f name=rtpsender)" ]; then
  echo "!!! sender died. Last lines of sender.log:"; tail -20 "$OUT/sender.log"
  kill -INT $RX $TD 2>/dev/null; exit 1
fi

echo ">>> sending live changes (watch the video window)"
ctl sender   '{"cmd":"set","video_bitrate":2000}';           sleep 5
ctl sender   '{"cmd":"set","width":1280,"height":720}';      sleep 5
ctl sender   '{"cmd":"set","video_codec":"vp8"}';            sleep 6
ctl sender   '{"cmd":"set","audio_codec":"pcmu"}';           sleep 5
ctl sender   '{"cmd":"netem","args":"loss 5%"}';             sleep 5
ctl sender   '{"cmd":"netem","args":"clear"}'
ctl receiver '{"cmd":"set","buffer":300}';                   sleep 4
ctl sender   '{"cmd":"set","video_codec":"h264"}';           sleep 5
ctl sender   '{"cmd":"status"}'
ctl receiver '{"cmd":"status"}'

echo ">>> stopping"
ctl receiver '{"cmd":"quit"}'
sleep 6
docker stop -t 5 rtpsender >/dev/null 2>&1; docker rm -f rtpsender >/dev/null 2>&1
wait $RX 2>/dev/null
kill -INT $TD 2>/dev/null; wait $TD 2>/dev/null

echo ""
echo "================ CHECKLIST ================"
tb=$(grep -c "Traceback\|probe error\|ERROR from" "$OUT/sender.log" "$OUT/receiver.log" | awk -F: '{s+=$2} END{print s}')
[ "$tb" -eq 0 ] && check PASS "no Python/GStreamer errors in the logs" \
                || check FAIL "$tb error lines in logs (see first ones below)"
grep -q "PT=96 (H264)" "$OUT/receiver.log" && check PASS "receiver decoded H.264 (PT 96)" || check FAIL "no H.264 decoder created"
grep -q "PT=97 (VP8)"  "$OUT/receiver.log" && check PASS "live switch to VP8 (PT 97) decoded" || check FAIL "no VP8 decoder after the switch"
grep -q "PT=111 (OPUS)" "$OUT/receiver.log" && check PASS "receiver decoded Opus (PT 111)" || check FAIL "no Opus decoder"
grep -q "PT=0 (PCMU)"  "$OUT/receiver.log" && check PASS "live switch to PCMU (PT 0) decoded" || check FAIL "no PCMU decoder after the switch"

for f in rec_video.mkv rec_audio.wav; do
  d=$($FFPROBE -v error -show_entries format=duration -of csv=p=0 "$OUT/$f" 2>/dev/null)
  if [ -n "$d" ] && awk -v d="$d" 'BEGIN{exit !(d > 20)}'; then check PASS "$f playable, ${d} s"
  else check FAIL "$f not playable (duration '${d}')"; fi
done

$PY "$S/env_helpers.py" rtcp-count "$OUT/receiver_side.pcap" > "$OUT/rtcp_counts.txt" 2>/dev/null
grep -q " SR " "$OUT/rtcp_counts.txt" && check PASS "RTCP Sender Reports seen" || check FAIL "no RTCP SR"
grep -q " RR " "$OUT/rtcp_counts.txt" && check PASS "RTCP Receiver Reports seen" || check FAIL "no RTCP RR"

echo ""
echo "--- receiver decoder events ---"
grep -E "decoder|new_stream|buffer " "$OUT/receiver.log" | head -12
echo "--- last statistics line ---"
grep "\[receiver\] VIDEO" "$OUT/receiver.log" | tail -1
echo "--- RTP on the wire (receiver side) ---"
$PY "$S/analyze_rtp.py" "$OUT/receiver_side.pcap" --port 5000 | head -8
if [ "$tb" -gt 0 ]; then
  echo "--- first errors ---"
  grep -h -A6 "Traceback\|probe error\|ERROR from" "$OUT/sender.log" "$OUT/receiver.log" | head -30
fi
echo ""
echo "PASS: $(grep -c '^PASS' "$OUT/checklist.txt")  FAIL: $(grep -c '^FAIL' "$OUT/checklist.txt")   (all files in $OUT)"
