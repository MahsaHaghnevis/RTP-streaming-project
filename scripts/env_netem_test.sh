#!/bin/bash
# Runs INSIDE the container. Applies each netem setting, measures it with ping, then clears it.
# Output lines look like:  T3a PASS delay: +101.2 ms (expected about +100)
H=host.docker.internal
DEV=eth0

clear_netem() { tc qdisc del dev $DEV root 2>/dev/null; }

# ping summary line:  rtt min/avg/max/mdev = 1.1/2.2/4.0/1.3 ms   -> field 5 = avg, field 7 = mdev
ping_avg()  { ping -q -c "$1" -i 0.2 ${2:+-s $2} $H | awk -F'/' '/rtt/{print $5}'; }
ping_mdev() { ping -q -c "$1" -i 0.2 $H | awk -F'/' '/rtt/{gsub(/ ms/,"",$7); print $7}'; }
ping_loss() { ping -q -c "$1" -i 0.1 $H | grep -o '[0-9.]*% packet loss' | cut -d% -f1; }

# check VALUE LOW HIGH  -> PASS if LOW <= VALUE <= HIGH
check() { awk -v v="$1" -v lo="$2" -v hi="$3" 'BEGIN{print (v>=lo && v<=hi) ? "PASS" : "FAIL"}'; }

clear_netem
base=$(ping_avg 10)
echo "info baseline ping avg = ${base} ms"

# T3a: fixed delay
tc qdisc add dev $DEV root netem delay 100ms
v=$(ping_avg 10); clear_netem
d=$(awk -v a="$v" -v b="$base" 'BEGIN{printf "%.1f", a-b}')
echo "T3a $(check "$d" 80 140) delay: +$d ms (expected about +100)"

# T3b: jitter (base delay 50 ms +/- 30 ms) -> ping deviation (mdev) must grow
tc qdisc add dev $DEV root netem delay 50ms 30ms
m=$(ping_mdev 25); clear_netem
echo "T3b $(check "$m" 8 60) jitter: ping mdev = $m ms (expected clearly above 0)"

# T3c: packet loss 30 %
tc qdisc add dev $DEV root netem loss 30%
l=$(ping_loss 80); clear_netem
echo "T3c $(check "$l" 12 50) loss: $l % lost (expected about 30)"

# T3d: bandwidth limit 1 Mbit/s -> big pings take longer (1400 bytes at 1 Mbit/s = about 11 ms)
big_base=$(ping_avg 10 1400)
tc qdisc add dev $DEV root netem rate 1mbit
big=$(ping_avg 10 1400); clear_netem
r=$(awk -v a="$big" -v b="$big_base" 'BEGIN{printf "%.1f", a-b}')
echo "T3d $(check "$r" 5 60) rate: 1400-byte ping +$r ms (expected about +11)"

# T3e: reordering (command must be accepted; RTP-level effect is measured later)
if tc qdisc add dev $DEV root netem delay 10ms reorder 25% 50% 2>/tmp/reorder.err; then
  echo "T3e PASS reorder: netem accepted 'delay 10ms reorder 25% 50%'"
else
  echo "T3e FAIL reorder: $(cat /tmp/reorder.err)"
fi
clear_netem
