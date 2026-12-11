#!/bin/bash
# =====================================================================
# P4: run the experiment matrix automatically (no typing needed).
#
#   ./scripts/run_experiments.sh              all runs in experiments.txt, 30 s each
#   ./scripts/run_experiments.sh 60           all runs, 60 s each
#   ./scripts/run_experiments.sh 30 E00 E13   only these runs
#   FORCE=1 ./scripts/run_experiments.sh ...  repeat runs that already have results
#   REP=2 ./scripts/run_experiments.sh 30 E15 E16   repetition 2 of these runs: results go to
#                                              <ID>_<name>_r2/ and summary_repeats.csv, the
#                                              first results are not touched, no screenshots
#
# For every run: fresh receiver + fresh sender with the run's settings, netem applied
# inside the container, receiver counters reset after warm-up, measurement for DUR
# seconds, receiver-side pcap, screenshot (if marked), then summarize_run.py writes
# summary.json in the run folder and one row in 04_results/experiments/summary.csv.
# A run that already has summary.json is skipped, so after a crash just start again.
# =====================================================================
set -u
DUR="${1:-30}"; shift 2>/dev/null
ONLY="$*"
PROJ="$HOME/rtp-project"
S="$PROJ/scripts"
BASE="$PROJ/04_results/experiments"
SHOTS="$PROJ/03_screenshots"
PY=/opt/homebrew/bin/python3
WARMUP=6                       # seconds before measuring (decoders start, first keyframe)
mkdir -p "$BASE" "$SHOTS"

# repetitions (REP=2, REP=3 ...) are kept apart from the first run
REP="${REP:-1}"
SUFFIX=""; CSV="$BASE/summary.csv"
if [ "$REP" != "1" ]; then
  SUFFIX="_r$REP"; CSV="$BASE/summary_repeats.csv"
  echo ">>> repetition $REP: folders <ID>_<name>$SUFFIX, rows in summary_repeats.csv"
fi

ctl() { $PY "$S/control.py" --send "$1" "$2" >>"$OUT/control_replies.txt" 2>&1; }

# ---------- clean shutdown also on Ctrl+C ----------
RX=""; TD=""
cleanup() {
  [ -n "$RX" ] && kill -INT "$RX" 2>/dev/null
  docker rm -f rtpsender >/dev/null 2>&1
  [ -n "$TD" ] && kill -INT "$TD" 2>/dev/null
}
trap cleanup EXIT
trap 'echo; echo "!!! stopped by user (finished runs are kept)"; exit 1' INT

docker info >/dev/null 2>&1 || { echo "Docker Desktop is not running"; exit 1; }
[ -f "$PROJ/media/test_long.mp4" ] || /opt/homebrew/bin/ffmpeg -v error -stream_loop 9 \
  -i "$PROJ/media/test_720p30.mp4" -c copy "$PROJ/media/test_long.mp4"

# ---------- which runs ----------
RUNS=$(grep -v '^#' "$S/experiments.txt" | grep -v '^[[:space:]]*$')
if [ -n "$ONLY" ]; then
  RUNS=$(echo "$RUNS" | while IFS='|' read -r id rest; do
           for w in $ONLY; do [ "$w" = "$id" ] && echo "$id|$rest"; done; done)
fi
N=$(echo "$RUNS" | grep -c .)
echo ">>> $N runs x (${DUR} s + ~20 s overhead) = about $(( N * (DUR + 20) / 60 )) minutes"
echo ">>> results: $BASE"
echo ">>> please do not use the Mac heavily while it runs (CPU is measured)"

: > "$BASE/failed${SUFFIX}.txt"
i=0
# fd 3 holds the list, so no command inside the loop can swallow it from stdin
while IFS='|' read -r ID SEC NAME OPTS BUF NETEM SHOT <&3; do
  i=$((i + 1))
  OUT="$BASE/${ID}_${NAME}${SUFFIX}"
  [ -n "$SUFFIX" ] && SHOT="n"               # no screenshots for repetitions
  if [ -f "$OUT/summary.json" ] && [ "${FORCE:-0}" != "1" ]; then
    echo "[$i/$N] $ID $NAME: already done, skipped"; continue
  fi
  rm -rf "$OUT"; mkdir -p "$OUT"
  echo ""
  echo "[$i/$N] $ID  $NAME   sender: ${OPTS:-baseline}   buffer: ${BUF} ms   netem: $NETEM"

  # live-change runs start from the baseline and change things while measuring
  SENDER_OPTS="$OPTS"; case "$OPTS" in LIVE_*) SENDER_OPTS="";; esac

  tcpdump -i lo0 -U -w "$OUT/receiver_side.pcap" "udp and (portrange 5000-5007)" 2>/dev/null &
  TD=$!
  $PY "$S/receiver.py" --out "$OUT" --buffer "$BUF" >"$OUT/receiver.log" 2>&1 &
  RX=$!
  sleep 2
  docker rm -f rtpsender >/dev/null 2>&1
  # shellcheck disable=SC2086   (SENDER_OPTS must split into separate arguments)
  docker run -d --name rtpsender --cap-add=NET_ADMIN -p 5005:5005/udp -p 5007:5007/udp -p 6000:6000 \
    -v "$PROJ":/work rtp-sender python3 /work/scripts/sender.py --host host.docker.internal \
    --source file --file /work/media/test_long.mp4 --out "/work/04_results/experiments/${ID}_${NAME}${SUFFIX}" \
    $SENDER_OPTS >/dev/null
  docker logs -f rtpsender >"$OUT/sender.log" 2>&1 &
  sleep "$WARMUP"

  if [ -z "$(docker ps -q -f name=rtpsender)" ]; then
    echo "    !!! sender died, see $OUT/sender.log"; echo "$ID sender died" >> "$BASE/failed${SUFFIX}.txt"
    kill -INT $RX $TD 2>/dev/null; wait $RX 2>/dev/null; RX=""; TD=""; continue
  fi

  # network condition, then start measuring from zero
  [ "$NETEM" != "clear" ] && ctl sender "{\"cmd\":\"netem\",\"args\":\"$NETEM\"}"
  sleep 2
  ctl receiver '{"cmd":"reset"}'

  shot() {
    [ "$SHOT" = "y" ] || return 0
    screencapture -x -m "$OUT/screen.png" 2>>"$OUT/screencapture.log"
    if [ -s "$OUT/screen.png" ]; then
      cp "$OUT/screen.png" "$SHOTS/${SEC}_${ID}_${NAME}.png"
      echo "    screenshot -> 03_screenshots/${SEC}_${ID}_${NAME}.png"
    else
      echo "    !!! screenshot failed (System Settings > Privacy > Screen Recording: allow Terminal)"
    fi
  }

  case "$OPTS" in
    LIVE_PARAMS)   # every parameter changed live, one after another (Q1, Q2, Q6)
      step=$(( DUR / 8 ))
      for c in '{"cmd":"set","video_bitrate":2000}' '{"cmd":"set","video_bitrate":4000}' \
               '{"cmd":"set","width":1280,"height":720}' '{"cmd":"set","fps":15}' \
               '{"cmd":"set","video_bitrate":500}' '{"cmd":"set","audio_bitrate":32}' \
               '{"cmd":"set","audio_bitrate":128}'; do
        sleep "$step"; ctl sender "$c"; echo "    live: $c"
        [ "$c" = '{"cmd":"set","fps":15}' ] && shot
      done
      sleep $(( DUR - 7 * step )) ;;
    LIVE_CODECS)   # codec switches both ways (Q1-Q6, Payload Type change)
      step=$(( DUR / 5 ))
      for c in '{"cmd":"set","video_codec":"vp8"}' '{"cmd":"set","audio_codec":"pcmu"}' \
               '{"cmd":"set","video_codec":"h264"}' '{"cmd":"set","audio_codec":"opus"}'; do
        sleep "$step"; ctl sender "$c"; echo "    live: $c"
        [ "$c" = '{"cmd":"set","audio_codec":"pcmu"}' ] && { sleep 2; shot; }
      done
      sleep $(( DUR - 4 * step )) ;;
    *)
      sleep $(( DUR / 2 )); shot; sleep $(( DUR - DUR / 2 )) ;;
  esac

  ctl sender '{"cmd":"status"}'
  ctl receiver '{"cmd":"status"}'
  ctl receiver '{"cmd":"quit"}'          # EOS -> MKV and WAV are closed properly
  sleep 5
  docker stop -t 5 rtpsender >/dev/null 2>&1; docker rm -f rtpsender >/dev/null 2>&1
  wait "$RX" 2>/dev/null; RX=""
  kill -INT "$TD" 2>/dev/null; wait "$TD" 2>/dev/null; TD=""

  # repetitions get the id E15_r2, E15_r3 ... (one row each in summary_repeats.csv)
  $PY "$S/summarize_run.py" "$OUT" --id "${ID}${SUFFIX}" --section "$SEC" --name "$NAME" \
      --buffer "$BUF" --netem "$NETEM" --opts "${OPTS:-baseline}" --csv "$CSV" \
      || echo "$ID summary failed" >> "$BASE/failed${SUFFIX}.txt"
  sleep 3                                # let the Mac cool down between runs
done 3<<< "$RUNS"

echo ""
if [ -z "$SUFFIX" ]; then
  echo "================ P4 CHECKLIST ================"
  $PY "$S/summarize_run.py" --check "$BASE" | tee "$BASE/checklist.txt"
else
  echo ">>> repetition $REP done: $(grep -c . "$CSV") rows in $(basename "$CSV"), failures:"
  cat "$BASE/failed${SUFFIX}.txt"
fi
