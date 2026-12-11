#!/usr/bin/env python3
"""
P4: turn the raw files of ONE experiment run into one row of numbers.

    summarize_run.py RUN_DIR --id E13 --section D --name delay100 --buffer 100 \
                     --netem "delay 100ms" --opts baseline --csv .../summary.csv
    summarize_run.py --check EXPERIMENTS_DIR      (checklist over all runs)

Only the measurement window is used: from the receiver "reset" event (after warm-up
and after netem was applied) until the receiver stopped.

Where each metric comes from (spec metric IDs in brackets):
  receiver_stats.csv  -> real playback fps [M8], received kbit/s [M4], loss [M2], RFC 3550
                         jitter [M3], late/reordered packets, playout wait = buffer
                         occupancy [M6], underflows [M7], receiver CPU [M10]
  sender_stats.csv    -> sent kbit/s vs encoder setting [M9], sender CPU [M10]
  sender_frames.csv + receiver_frames.csv
                      -> end-to-end latency per video frame [M1]:
                         (time the frame is shown) - (time it was captured at the sender)
                         = release_wall + playout_wait - capture_wall
                         (container and Mac clocks differ by ~0.03 ms, test T15)
  receiver_side.pcap  -> independent cross-check from the wire: packet rate [M5],
                         packet sizes, loss, reordering, jitter, payload types
  rec_video.mkv / rec_audio.wav -> duration with ffprobe (recordings must play)
"""
import argparse
import csv
import json
import os
import shutil
import statistics
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import analyze_rtp  # noqa: E402

CLOCK = {96: 90000, 97: 90000, 111: 48000, 0: 8000}


# ---------- small helpers ----------
def read_csv(path):
    try:
        with open(path) as f:
            return list(csv.DictReader(f))
    except FileNotFoundError:
        return []


def num(x, default=None):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def mean(values):
    values = [v for v in values if v is not None]
    return round(statistics.mean(values), 2) if values else None


def percentile(values, p):
    if not values:
        return None
    values = sorted(values)
    k = min(len(values) - 1, int(round(p / 100 * (len(values) - 1))))
    return round(values[k], 1)


def duration_s(path):
    probe = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
    try:
        out = subprocess.run([probe, "-v", "error", "-show_entries", "format=duration",
                              "-of", "csv=p=0", path], capture_output=True, text=True, timeout=30)
        return round(float(out.stdout.strip()), 1)
    except Exception:
        return None


# ---------- one run ----------
def measurement_window(run):
    events = read_csv(os.path.join(run, "receiver_events.csv"))
    t0 = max([num(e["wall"]) for e in events if e["event"] == "reset"], default=None)
    t1 = min([num(e["wall"]) for e in events if e["event"] == "stop"], default=None)
    stats = read_csv(os.path.join(run, "receiver_stats.csv"))
    if t0 is None and stats:
        t0 = num(stats[0]["wall"]) + 8           # no reset event: skip the first 8 s
    if t1 is None and stats:
        t1 = num(stats[-1]["wall"])
    return t0, t1


def receiver_metrics(run, t0, t1):
    rows = [r for r in read_csv(os.path.join(run, "receiver_stats.csv"))
            if t0 < num(r["wall"], 0) <= t1]
    if not rows:
        return {}
    # the first row after the reset is partly before it -> skip it for the averages
    body = rows[1:] or rows
    last = rows[-1]
    col = lambda k: [num(r[k]) for r in body]   # noqa: E731
    return {
        "rx_video_fps": mean(col("v_fps")),
        "rx_video_fps_min": min(v for v in col("v_fps") if v is not None),
        "rx_video_kbps": mean(col("v_kbps")),
        "rx_audio_kbps": mean(col("a_kbps")),
        "video_pts": sorted(set(r["v_pt"] for r in rows)),
        "audio_pts": sorted(set(r["a_pt"] for r in rows)),
        "video_packets": int(num(last["v_received"], 0)),
        "video_lost": int(num(last["v_lost"], 0)),
        "video_loss_pct": num(last["v_loss_pct"]),
        "audio_loss_pct": num(last["a_loss_pct"]),
        "video_jitter_ms": mean(col("v_jitter_ms")),
        "audio_jitter_ms": mean(col("a_jitter_ms")),
        "video_late": int(num(last["v_late"], 0)),
        "video_reordered": int(num(last["v_reordered"], 0)),
        "video_playout_wait_ms": mean(col("v_buffer_ms")),
        "audio_playout_wait_ms": mean(col("a_buffer_ms")),
        "video_underflows": int(num(last["v_underflows"], 0)),
        "audio_underflows": int(num(last["a_underflows"], 0)),
        "rx_cpu_pct": mean(col("cpu_percent")),
    }


def sender_metrics(run, t0, t1):
    rows = [r for r in read_csv(os.path.join(run, "sender_stats.csv"))
            if t0 < num(r["wall"], 0) <= t1]
    if not rows:
        return {}
    return {
        "tx_video_kbps": mean([num(r["video_kbps_sent"]) for r in rows]),
        "tx_audio_kbps": mean([num(r["audio_kbps_sent"]) for r in rows]),
        "tx_cpu_pct": mean([num(r["cpu_percent"]) for r in rows]),
    }


def latency_metrics(run, t0, t1):
    captured, sent = {}, {}
    for r in read_csv(os.path.join(run, "sender_frames.csv")):
        key = (r["pt"], r["rtp_ts"])
        if num(r["capture_wall"]):
            captured[key] = num(r["capture_wall"])
        if num(r["send_wall"]):
            sent[key] = num(r["send_wall"])
    e2e, net = [], []
    stalled = 0     # frames that left the jitter buffer AFTER their display time (visible stall)
    for r in read_csv(os.path.join(run, "receiver_frames.csv")):
        release, wait = num(r["release_wall"]), num(r["playout_wait_ms"])
        if release is None or not (t0 < release <= t1):
            continue
        if wait is not None and wait < 0:
            stalled += 1
        key = (r["pt"], r["rtp_ts"])
        if key in captured and wait is not None:
            e2e.append((release + wait / 1000 - captured[key]) * 1000)
        if key in sent and num(r["arrival_wall"]):
            net.append((num(r["arrival_wall"]) - sent[key]) * 1000)
    return {
        "latency_frames": len(e2e),
        "latency_e2e_median_ms": percentile(e2e, 50),
        "latency_e2e_p95_ms": percentile(e2e, 95),
        "network_delay_median_ms": percentile(net, 50),
        "video_frames_too_late_for_display": stalled,
    }


def wire_metrics(run, t0, t1):
    path = os.path.join(run, "receiver_side.pcap")
    if not os.path.exists(path):
        return {}
    packets = [p for p in analyze_rtp.read_packets(path) if t0 < p[0] <= t1]
    out = {}
    for kind, port in (("video", 5000), ("audio", 5002)):
        rows = analyze_rtp.parse_rtp(packets, port)
        if len(rows) < 2:
            continue
        main_pt = max(set(r["pt"] for r in rows), key=[r["pt"] for r in rows].count)
        m = analyze_rtp.compute_metrics(rows, CLOCK.get(main_pt, 90000))
        for k in ("packet_rate_pps", "ip_kbps", "avg_packet_bytes", "max_packet_bytes",
                  "loss_percent", "reordered", "interarrival_jitter_ms", "payload_types"):
            out["wire_%s_%s" % (kind, k)] = m.get(k)
    return out


def error_lines(run):
    n = 0
    for name in ("sender.log", "receiver.log"):
        try:
            with open(os.path.join(run, name), errors="replace") as f:
                n += sum(1 for line in f
                         if "Traceback" in line or "probe error" in line or "ERROR from" in line)
        except FileNotFoundError:
            pass
    return n


def control_failures(run):
    """Control commands that the sender rejected. A run whose commands failed did not
    actually test what it was supposed to test, so it must not be reported as OK."""
    n = 0
    try:
        with open(os.path.join(run, "control_replies.txt"), errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    if not json.loads(line).get("ok", False):
                        n += 1
                except ValueError:
                    n += 1
    except FileNotFoundError:
        pass
    return n


def summarize(args):
    run = args.run_dir
    t0, t1 = measurement_window(run)
    s = {"id": args.id, "section": args.section, "name": args.name, "sender_opts": args.opts,
         "buffer_ms": args.buffer, "netem": args.netem}
    if t0 is None:
        s["status"] = "FAIL: no receiver statistics"
    else:
        s["measured_s"] = round(t1 - t0, 1)
        s.update(receiver_metrics(run, t0, t1))
        s.update(sender_metrics(run, t0, t1))
        s.update(latency_metrics(run, t0, t1))
        s.update(wire_metrics(run, t0, t1))
        s["rec_video_s"] = duration_s(os.path.join(run, "rec_video.mkv"))
        s["rec_audio_s"] = duration_s(os.path.join(run, "rec_audio.wav"))
        s["log_errors"] = error_lines(run)
        problems = []
        if s["log_errors"]:
            problems.append("%d error lines in logs" % s["log_errors"])
        if not s.get("video_packets"):
            problems.append("no video received")
        if not s.get("rx_audio_kbps"):
            problems.append("no audio received")
        if not s.get("wire_video_packet_rate_pps"):
            problems.append("no network capture")
        failed = control_failures(run)
        if failed:
            problems.append("%d control command(s) rejected" % failed)
        if not s["rec_video_s"] or not s["rec_audio_s"]:
            problems.append("recording not playable")
        s["status"] = "OK" if not problems else "FAIL: " + "; ".join(problems)

    with open(os.path.join(run, "summary.json"), "w") as f:
        json.dump(s, f, indent=2)
    if args.csv:
        append_row(args.csv, s)
    print("    %s  fps %s  rx %s kbit/s  loss %s %%  jitter %s ms  wait %s ms  "
          "latency %s ms  underflows %s  cpu tx/rx %s/%s %%" % (
              s["status"], s.get("rx_video_fps"), s.get("rx_video_kbps"), s.get("video_loss_pct"),
              s.get("video_jitter_ms"), s.get("video_playout_wait_ms"),
              s.get("latency_e2e_median_ms"), s.get("video_underflows"),
              s.get("tx_cpu_pct"), s.get("rx_cpu_pct")))
    return 0 if s["status"] == "OK" else 1


def append_row(path, s):
    """One row per run; running the same ID again replaces its old row."""
    rows = [r for r in read_csv(path) if r.get("id") != s["id"]]
    flat = {k: (" ".join(map(str, v)) if isinstance(v, list) else v) for k, v in s.items()}
    rows.append(flat)
    fields = []
    for r in rows:
        fields += [k for k in r if k not in fields]
    rows.sort(key=lambda r: r["id"])
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


# ---------- checklist over all runs ----------
def check(base):
    here = os.path.dirname(os.path.abspath(__file__))
    planned = []
    with open(os.path.join(here, "experiments.txt")) as f:
        for line in f:
            if line.strip() and not line.startswith("#"):
                planned.append(line.split("|")[0])
    rows = {r["id"]: r for r in read_csv(os.path.join(base, "summary.csv"))}
    g = lambda i, k: num(rows.get(i, {}).get(k))   # noqa: E731
    lines = []

    def line(ok, text):
        lines.append("%-5s %s" % ("PASS" if ok else ("WARN" if ok is None else "FAIL"), text))

    done = [i for i in planned if rows.get(i, {}).get("status") == "OK"]
    missing = [i for i in planned if i not in rows]
    failed = [i for i in planned if i in rows and rows[i]["status"] != "OK"]
    line(not missing and not failed, "%d/%d runs OK" % (len(done), len(planned)))
    if missing:
        line(False, "not run yet: " + " ".join(missing))
    for i in failed:
        line(False, "%s: %s" % (i, rows[i]["status"]))

    # plausibility checks: does each factor move the metric it should move?
    def trend(ids, key, text):
        vals = [g(i, key) for i in ids]
        if None in vals:
            line(None, text + " (missing data)")
            return
        line(all(a < b for a, b in zip(vals, vals[1:])), "%s: %s" % (text, " < ".join(
            "%s=%g" % (i, v) for i, v in zip(ids, vals))))

    trend(["E01", "E00", "E02", "E03"], "tx_video_kbps", "video bitrate 500<1000<2000<4000 sent")
    trend(["E06", "E00", "E07"], "tx_audio_kbps", "audio bitrate 32<64<128 sent")
    trend(["E00", "E12", "E13", "E14"], "latency_e2e_median_ms", "latency grows with netem delay")
    trend(["E15", "E16", "E17"], "video_jitter_ms", "measured jitter grows 10<30<50")
    trend(["E18", "E19", "E20"], "video_loss_pct", "measured loss grows 1<2<5 %")
    trend(["E25", "E26", "E27", "E28", "E29"], "video_playout_wait_ms",
          "playout wait grows with buffer size")
    if g("E05", "rx_video_fps") is not None:
        line(abs(g("E05", "rx_video_fps") - 15) < 3,
             "fps 15 run shows %.1f fps at the receiver" % g("E05", "rx_video_fps"))
    for i, need in (("E11", ["96", "97"]), ("E11", ["111", "0"])):
        got = (rows.get(i, {}).get("video_pts", "") + " " + rows.get(i, {}).get("audio_pts", "")).split()
        line(all(p in got for p in need) if i in rows else None,
             "%s live codec switch: PT %s seen" % (i, " and ".join(need)))
    print("\n".join(lines))
    print("\nPASS: %d  WARN: %d  FAIL: %d   (table: %s)" % (
        sum(x.startswith("PASS") for x in lines), sum(x.startswith("WARN") for x in lines),
        sum(x.startswith("FAIL") for x in lines), os.path.join(base, "summary.csv")))


def redo(base):
    """Recompute every finished run from its raw files, e.g. after an analysis fix."""
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "experiments.txt")) as f:
        lines = [l.rstrip("\n") for l in f if l.strip() and not l.startswith("#")]
    for line in lines:
        rid, sec, name, opts, buf, netem, _shot = line.split("|")
        run = os.path.join(base, "%s_%s" % (rid, name))
        if not os.path.exists(os.path.join(run, "receiver_stats.csv")):
            continue
        print(rid, name)
        summarize(argparse.Namespace(run_dir=run, id=rid, section=sec, name=name,
                                     buffer=int(buf), netem=netem, opts=opts or "baseline",
                                     csv=os.path.join(base, "summary.csv")))
    check(base)
    return 0


def main():
    p = argparse.ArgumentParser()
    p.add_argument("run_dir", nargs="?")
    p.add_argument("--check", metavar="EXPERIMENTS_DIR")
    p.add_argument("--redo", metavar="EXPERIMENTS_DIR",
                   help="recompute summary.json + summary.csv of all finished runs (no new runs)")
    p.add_argument("--id", default="")
    p.add_argument("--section", default="")
    p.add_argument("--name", default="")
    p.add_argument("--buffer", type=int, default=100)
    p.add_argument("--netem", default="clear")
    p.add_argument("--opts", default="baseline")
    p.add_argument("--csv")
    args = p.parse_args()
    if args.check:
        check(args.check)
        return 0
    if args.redo:
        return redo(args.redo)
    return summarize(args)


if __name__ == "__main__":
    sys.exit(main())
