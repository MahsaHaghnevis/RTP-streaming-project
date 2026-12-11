#!/bin/bash
# =====================================================================
# Network emulation for CAMERA mode on macOS (dummynet = pf + dnctl).
#
# Why: in camera mode the sender runs natively on macOS (Docker cannot
# reach the Mac's camera/microphone), and Linux "tc netem" does not exist
# on macOS. macOS has its own kernel traffic shaper, dummynet, which can
# add delay, packet loss and a bandwidth limit to real packets.
#
# What is affected: only UDP packets going to ports 5000-5003 on lo0,
# i.e. the sender's RTP (5000/5002) and RTCP SR (5001/5003) towards the
# receiver. Receiver reports (5005/5007) and all other traffic are not touched.
#
# How it touches the Mac's firewall (pf):
#   - our dummynet rule is loaded as the pf ruleset while a scenario runs
#     (an own anchor was tried, but macOS did not apply dummynet rules from it)
#   - "clear" loads the macOS default rules again (/etc/pf.conf), deletes only
#     our own dummynet pipe (4242), and releases our pf reference (pfctl -E/-X),
#     so pf is switched off again only if nothing else is using it
#   - rules that other programs added at runtime are not restored; run this
#     only on a machine where that does not matter (our lab Mac)
#
# Usage (run in a second terminal while start_system.sh camera ... runs):
#   ./scripts/mac_net.sh delay 100          fixed delay 100 ms
#   ./scripts/mac_net.sh loss 5             5 % random packet loss
#   ./scripts/mac_net.sh rate 2             bandwidth limit 2 Mbit/s
#   ./scripts/mac_net.sh jitter 50 30       delay 50 ms +/- 30 ms (see note)
#   ./scripts/mac_net.sh clear              back to the normal network
#   ./scripts/mac_net.sh show               our pipe and rule
#   ./scripts/mac_net.sh selftest           check that loss and delay really work (system NOT running)
#
# Note on jitter: dummynet has no per-packet jitter option (only delay,
# loss, bandwidth, queue size). As an approximation the script picks a
# new random delay in [base-J, base+J] every second. Packets in one pipe
# leave in FIFO order, so, unlike netem jitter, there is no reordering.
# =====================================================================
set -u
PROJ="$HOME/rtp-project"
PY=/opt/homebrew/bin/python3
PIPE=4242
PIDFILE=/tmp/rtp_mac_net_jitter.pid
TOKENFILE=/tmp/rtp_mac_net_pf.token
RULE="dummynet out on lo0 proto udp from any to any port 5000:5003 pipe $PIPE"

usage() { sed -n '/^# Usage/,/^# *$/p' "$0"; exit 1; }

# Tell the sender which scenario is active, so it is written to
# sender_events.csv and to the "netem" column of sender_stats.csv.
label() {
  $PY "$PROJ/scripts/control.py" --send sender \
    "{\"cmd\": \"netlabel\", \"args\": \"$1\"}" >/dev/null 2>&1 \
    || echo "    (sender not reachable: scenario not written to its log)"
}

stop_jitter() {
  if [ -f "$PIDFILE" ]; then
    sudo kill "$(cat "$PIDFILE")" 2>/dev/null
    sudo rm -f "$PIDFILE"
  fi
}

# Always set ALL pipe parameters, so a new scenario never keeps a value
# from the previous one (e.g. loss after delay must have delay 0).
#   $1 = delay in ms, $2 = packet loss rate 0..1, $3 = bandwidth (0 = unlimited)
pipe_config() {
  sudo dnctl -q pipe $PIPE config delay "$1" plr "$2" bw "$3"
}

apply_rule() {
  echo "$RULE" | sudo pfctl -q -f - 2>/dev/null
  if [ ! -s "$TOKENFILE" ]; then          # enable pf once, keep the reference token
    sudo pfctl -E 2>&1 | sed -n 's/.*Token : \([0-9]*\).*/\1/p' >"$TOKENFILE"
  fi
}

clear_all() {
  sudo pfctl -q -f /etc/pf.conf 2>/dev/null              # macOS default rules again
  sudo dnctl -q pipe $PIPE delete 2>/dev/null              # only our pipe
  if [ -s "$TOKENFILE" ]; then
    sudo pfctl -X "$(cat "$TOKENFILE")" >/dev/null 2>&1    # release our pf reference
  fi
  rm -f "$TOKENFILE"
}

selftest() {
  # Sends 300 UDP packets to 127.0.0.1:5003 (one of the shaped ports), 5 ms apart, and
  # measures how many arrive and how long each one takes. The receiver runs in its own
  # thread, so the delay is measured when the packet arrives. Needs the RTP system stopped.
  $PY - <<'PYEOF'
import socket, statistics, threading, time
rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
rx.bind(("127.0.0.1", 5003))
rx.settimeout(1.5)
sent, delays = {}, []

def receive():
    try:
        while True:
            data, _ = rx.recvfrom(100)
            delays.append((time.time() - sent[int(data)]) * 1000)
    except socket.timeout:
        pass

t = threading.Thread(target=receive)
t.start()
tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
for i in range(300):
    sent[i] = time.time()
    tx.sendto(str(i).encode(), ("127.0.0.1", 5003))
    time.sleep(0.005)
t.join()
print("    received %d of 300 (loss %.1f %%), median delay %.1f ms"
      % (len(delays), 100 * (1 - len(delays) / 300), statistics.median(delays) if delays else -1))
PYEOF
}

[ $# -ge 1 ] || usage
sudo -v || exit 1                       # ask for the password once
stop_jitter                             # any new scenario replaces the jitter loop

case "$1" in
  delay)
    [ $# -eq 2 ] || usage
    pipe_config "$2" 0 0; apply_rule; label "delay $2ms (dummynet)"
    echo ">>> delay $2 ms" ;;
  loss)
    [ $# -eq 2 ] || usage
    PLR=$(awk "BEGIN{printf \"%.4f\", $2/100}")     # 5 -> 0.0500
    pipe_config 0 "$PLR" 0; apply_rule; label "loss $2% (dummynet)"
    echo ">>> loss $2 % (plr $PLR)" ;;
  rate)
    [ $# -eq 2 ] || usage
    pipe_config 0 0 "$2Mbit/s"; apply_rule; label "rate $2mbit (dummynet)"
    echo ">>> bandwidth $2 Mbit/s" ;;
  jitter)
    [ $# -eq 3 ] || usage
    BASE=$2; J=$3
    LO=$(( BASE - J )); [ $LO -lt 0 ] && LO=0
    HI=$(( BASE + J ))
    pipe_config "$BASE" 0 0; apply_rule
    # Background loop (as root, so sudo never asks again): new random delay every second.
    sudo sh -c "echo \$\$ > $PIDFILE; while true; do
                  dnctl -q pipe $PIPE config delay \$(jot -r 1 $LO $HI); sleep 1;
                done" >/dev/null 2>&1 &
    label "delay ${BASE}ms +-${J}ms per second (dummynet)"
    echo ">>> delay $BASE ms +/- $J ms (new random value every second)" ;;
  clear)
    clear_all; label "none"
    echo ">>> normal network again (default pf rules, our pipe removed, pf reference released)" ;;
  show)
    sudo dnctl pipe $PIPE list 2>/dev/null || echo "no pipe $PIPE" ;;
  selftest)
    echo ">>> normal network:";  clear_all;                       selftest
    echo ">>> loss 30 %:";       pipe_config 0 0.3 0; apply_rule; selftest
    echo ">>> delay 100 ms:";    pipe_config 100 0 0; apply_rule; selftest
    clear_all
    echo ">>> after clear:";                                       selftest ;;
  *) usage ;;
esac
