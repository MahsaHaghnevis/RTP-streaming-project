"""
Show the measured delay of the last N seconds of a run that is still going.

Sender and receiver run on the same Mac (camera mode), so both use the same
clock and the times can be subtracted directly:
  network delay = arrival at the receiver - send time at the sender
  end-to-end    = display time at the receiver - capture time at the sender
Frames are matched by (payload type, RTP timestamp), like summarize_run.py.

Usage:  python3 scripts/live_delay.py 04_results/live_net [seconds, default 20]
"""
import csv
import os
import statistics
import sys
import time


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


run = sys.argv[1]
window = float(sys.argv[2]) if len(sys.argv) > 2 else 20.0
since = time.time() - window

captured, sent = {}, {}
with open(os.path.join(run, "sender_frames.csv")) as f:
    for r in csv.DictReader(f):
        key = (r["pt"], r["rtp_ts"])
        captured[key] = num(r["capture_wall"])
        sent[key] = num(r["send_wall"])

net, e2e = [], []
with open(os.path.join(run, "receiver_frames.csv")) as f:
    for r in csv.DictReader(f):
        arrival, release, wait = num(r["arrival_wall"]), num(r["release_wall"]), num(r["playout_wait_ms"])
        if arrival is None or arrival < since:
            continue
        key = (r["pt"], r["rtp_ts"])
        if sent.get(key):
            net.append((arrival - sent[key]) * 1000)
        if captured.get(key) and release is not None and wait is not None:
            e2e.append((release + wait / 1000 - captured[key]) * 1000)

if not net:
    print("no matched frames in the last %.0f s (is the run still going?)" % window)
    sys.exit(1)
print("last %.0f s, %d frames" % (window, len(net)))
print("  network delay (send -> arrival)      median %6.1f ms" % statistics.median(net))
if e2e:
    print("  end-to-end latency (capture -> show) median %6.1f ms" % statistics.median(e2e))
