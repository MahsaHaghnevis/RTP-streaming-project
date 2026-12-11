#!/bin/bash
# =====================================================================
# Security extension: RTP injection attack, without and with SRTP.
#   ./scripts/run_security.sh                          all three modes (about 4 minutes)
#   ./scripts/run_security.sh plain_spoof srtp_spoof   only these modes
# Asks for the Mac password once.
#
# Three modes:
#   plain        plain RTP, attacker sends from its own UDP port
#   plain_spoof  plain RTP, attacker fakes the real sender's source address (raw socket, sudo)
#   srtp_spoof   SRTP,      same spoofing attacker
# For each mode the script:
#   1. starts the receiver (Mac) and the sender (Docker, test video), same settings as E00
#   2. 20 s normal streaming                      -> screenshot X0?_<mode>_normal.png
#   3. 20 s with attack_rtp.py injecting packets  -> screenshot X0?_<mode>_attack.png
#   4. 10 s after the attack (recovery)
# Each phase starts with a counter reset, so receiver_stats.csv can be split by phase.
# Results: 04_results/security/<mode>/  , summary in 04_results/security/security_results.txt
# Keep the video window and this terminal visible; don't touch anything while it runs.
# =====================================================================
set -u
PROJ="$HOME/rtp-project"
S="$PROJ/scripts"
BASE="$PROJ/04_results/security"
SHOTS="$PROJ/03_screenshots"
PY=/opt/homebrew/bin/python3
RESULTS="$BASE/security_results.txt"
mkdir -p "$BASE" "$SHOTS"

echo ">>> the Mac password is needed once (the spoofing attacker uses a raw socket)"
sudo -v || exit 1
( while true; do sudo -n true 2>/dev/null; sleep 30; done ) &
KEEPALIVE=$!

ctl() { $PY "$S/control.py" --send "$1" "$2"; }

stop_all() {
  ctl receiver '{"cmd": "quit"}' >/dev/null 2>&1
  ctl sender '{"cmd": "quit"}' >/dev/null 2>&1
  sleep 3
  docker stop -t 5 rtpsender >/dev/null 2>&1; docker rm -f rtpsender >/dev/null 2>&1
  [ -n "${RECEIVER:-}" ] && wait "$RECEIVER" 2>/dev/null
  [ -n "${TCPDUMP:-}" ] && { kill -INT "$TCPDUMP" 2>/dev/null; wait "$TCPDUMP" 2>/dev/null; }
}
trap 'stop_all; kill $KEEPALIVE 2>/dev/null' EXIT

phase() {   # $1 = phase name: reset counters and write the time to the event log
  ctl receiver '{"cmd": "reset"}' >/dev/null
  echo "$($PY -c "import time; print(time.time())"),$1" >>"$OUT/phases.csv"
}

status_block() {   # print what should be visible on the screenshot
  clear
  echo "================ $MODE_TITLE : $1 ================"
  ctl receiver '{"cmd": "status"}'
}

MODES="${*:-plain plain_spoof srtp_spoof}"
for MODE in $MODES; do
  OUT="$BASE/$MODE"
  rm -rf "$OUT"; mkdir -p "$OUT"
  RESULTS="$OUT/results.txt"
  echo "wall,phase" >"$OUT/phases.csv"
  case "$MODE" in
    plain) N=1 ;; plain_spoof) N=3 ;; srtp_spoof) N=5 ;;
  esac
  case "$MODE" in
    plain)       FLAG="";       ATTACK_CMD="$PY";         SPOOF="";        MODE_TITLE="plain RTP, simple attacker" ;;
    plain_spoof) FLAG="";       ATTACK_CMD="sudo -n $PY"; SPOOF="--spoof"; MODE_TITLE="plain RTP, SPOOFING attacker" ;;
    srtp_spoof)  FLAG="--srtp"; ATTACK_CMD="sudo -n $PY"; SPOOF="--spoof"; MODE_TITLE="SRTP, SPOOFING attacker" ;;
  esac
  echo; echo ">>> [$MODE_TITLE] starting receiver and sender"

  tcpdump -i lo0 -U -w "$OUT/receiver_side.pcap" "udp and (portrange 5000-5007)" 2>"$OUT/tcpdump.log" &
  TCPDUMP=$!
  $PY "$S/receiver.py" --out "$OUT" --buffer 100 $FLAG >"$OUT/receiver.log" 2>&1 &
  RECEIVER=$!
  sleep 2
  docker rm -f rtpsender >/dev/null 2>&1
  docker run -d --name rtpsender --cap-add=NET_ADMIN -p 5005:5005/udp -p 5007:5007/udp -p 6000:6000 \
    -v "$PROJ":/work rtp-sender python3 /work/scripts/sender.py --host host.docker.internal \
    --source file --file /work/media/test_long.mp4 --out "/work/04_results/security/$MODE" $FLAG >/dev/null
  docker logs -f rtpsender >"$OUT/sender.log" 2>&1 &
  sleep 10                                               # warm-up

  if ! ctl receiver '{"cmd": "status"}' >/dev/null 2>&1; then
    echo "!!! receiver is not running:"; tail -20 "$OUT/receiver.log"; exit 1
  fi

  # ---- normal ----
  phase normal
  echo ">>> [$MODE_TITLE] normal streaming, 20 s"
  sleep 20
  status_block "normal (no attack)"
  sleep 1
  screencapture -x "$SHOTS/X0${N}_${MODE}_normal.png"; N=$((N + 1))
  { echo; echo "== $MODE_TITLE / normal"; ctl receiver '{"cmd": "status"}'; } >>"$RESULTS"

  # ---- attack ----
  phase attack
  echo ">>> [$MODE_TITLE] attack, 20 s"
  $ATTACK_CMD "$S/attack_rtp.py" --seconds 20 $SPOOF >"$OUT/attack.log" 2>&1 &
  ATTACK=$!
  sleep 18
  status_block "UNDER ATTACK (forged RTP packets injected)"
  cat "$OUT/attack.log"
  sleep 1
  screencapture -x "$SHOTS/X0${N}_${MODE}_attack.png"; N=$((N + 1))
  if ! wait "$ATTACK"; then
    echo "!!! the attacker failed - this run is NOT valid:"; cat "$OUT/attack.log"
    echo "ATTACK FAILED - results of this mode are not valid" >>"$RESULTS"
  fi
  { echo; echo "== $MODE_TITLE / attack"; ctl receiver '{"cmd": "status"}'; cat "$OUT/attack.log"; } >>"$RESULTS"

  # ---- after the attack ----
  phase after
  echo ">>> [$MODE_TITLE] after the attack, 10 s"
  sleep 10
  { echo; echo "== $MODE_TITLE / after"; ctl receiver '{"cmd": "status"}'; } >>"$RESULTS"
  phase end

  stop_all
  RECEIVER=""; TCPDUMP=""
  sleep 3
done

# one summary file for all modes that have results
SUMMARY="$BASE/security_results.txt"
echo "RTP injection attack, plain RTP vs SRTP ($(date))" >"$SUMMARY"
for M in plain plain_spoof srtp_spoof; do
  [ -f "$BASE/$M/results.txt" ] && { echo; echo "########## $M"; cat "$BASE/$M/results.txt"; } >>"$SUMMARY"
done
echo
echo ">>> done. Summary: $SUMMARY"
echo ">>> screenshots: X01..X06 in 03_screenshots/"
