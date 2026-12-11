#!/usr/bin/env python3
"""
P5: graphs and tables for the report, made from 04_results/experiments/summary.csv.

    python3 make_graphs.py [summary.csv] [screenshot folder] [table folder]

Graphs  -> 03_screenshots/G01_... .png   (report sections C, D, E, G)
Tables  -> 04_results/tables/*.md and *.csv (copy-paste into the report)

Every graph has ONE y-axis (two different measures = two small panels side by side).
Dashed gray line = the value the setting asks for (ideal), so the reader sees at once
how close the measurement is to the setting.
"""
import csv
import os
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(HERE)
SUMMARY = sys.argv[1] if len(sys.argv) > 1 else os.path.join(PROJ, "04_results/experiments/summary.csv")
SHOTS = sys.argv[2] if len(sys.argv) > 2 else os.path.join(PROJ, "03_screenshots")
TABLES = sys.argv[3] if len(sys.argv) > 3 else os.path.join(PROJ, "04_results/tables")
os.makedirs(SHOTS, exist_ok=True)
os.makedirs(TABLES, exist_ok=True)

# Validated categorical palette, fixed order (blue, orange, aqua); text stays gray/black
C1, C2, C3 = "#257de0", "#f47230", "#00b894"
IDEAL = "#9c9c9c"
TEXT, TEXT2 = "#191919", "#666666"
plt.rcParams.update({
    "font.size": 10, "axes.edgecolor": "#cccccc", "axes.labelcolor": TEXT,
    "xtick.color": TEXT2, "ytick.color": TEXT2, "axes.grid": True,
    "grid.color": "#eeeeee", "grid.linewidth": 0.8, "axes.spines.top": False,
    "axes.spines.right": False, "legend.frameon": False, "lines.linewidth": 2,
    "lines.markersize": 7, "figure.dpi": 150,
})

rows = {r["id"]: r for r in csv.DictReader(open(SUMMARY))}


def v(rid, key):
    return float(rows[rid][key])


def save(fig, name, title):
    fig.suptitle(title, x=0.02, ha="left", fontsize=12, color=TEXT)
    fig.tight_layout()
    fig.savefig(os.path.join(SHOTS, name), bbox_inches="tight", facecolor="white")
    plt.close(fig)
    print("graph ->", name)


def line(ax, x, y, color, marker, label, labels=True, fmt="{:.0f}"):
    ax.plot(x, y, color=color, marker=marker, label=label,
            markeredgecolor="white", markeredgewidth=1.5)
    if labels:
        for xi, yi in zip(x, y):
            ax.annotate(fmt.format(yi), (xi, yi), textcoords="offset points",
                        xytext=(0, 8), ha="center", fontsize=8, color=TEXT2)


# ---------------------------------------------------------------- G01 bitrate
ids = ["E01", "E00", "E02", "E03"]
setting = [500, 1000, 2000, 4000]
fig, ax = plt.subplots(figsize=(7, 4.2))
ax.plot(setting, setting, ls="--", color=IDEAL, lw=1.2, label="encoder setting (ideal)")
line(ax, setting, [v(i, "tx_video_kbps") for i in ids], C1, "o", "sent by encoder (RTP payload)", False)
line(ax, setting, [v(i, "wire_video_ip_kbps") for i in ids], C2, "s", "on the wire (incl. RTP/UDP/IP headers)")
ax.set_xlabel("video bitrate setting (kbit/s)")
ax.set_ylabel("measured throughput (kbit/s)")
ax.set_xticks(setting)
ax.legend(loc="upper left")
save(fig, "G01_bitrate_setting_vs_measured.png", "Video bitrate: setting vs measured (H.264, 640x480, 30 fps)")

# ---------------------------------------------------------------- G02 packets vs bitrate
fig, (a1, a2) = plt.subplots(1, 2, figsize=(9, 3.8))
line(a1, setting, [v(i, "wire_video_packet_rate_pps") for i in ids], C1, "o", "")
a1.set_xlabel("video bitrate (kbit/s)"); a1.set_ylabel("RTP packets per second")
a1.set_xticks(setting); a1.set_title("packet rate", fontsize=10, color=TEXT2)
line(a2, setting, [v(i, "wire_video_avg_packet_bytes") for i in ids], C1, "o", "")
a2.axhline(1400, ls="--", color=IDEAL, lw=1.2)
a2.annotate("MTU limit 1400 B", (500, 1400), xytext=(0, -12), textcoords="offset points",
            fontsize=8, color=TEXT2)
a2.set_xlabel("video bitrate (kbit/s)"); a2.set_ylabel("average RTP packet size (bytes)")
a2.set_xticks(setting); a2.set_ylim(0, 1550); a2.set_title("packet size", fontsize=10, color=TEXT2)
save(fig, "G02_packets_vs_bitrate.png", "Higher bitrate = more packets AND bigger packets (fragmentation at 1400 B)")

# ---------------------------------------------------------------- G03 delay
ids = ["E00", "E12", "E13", "E14"]
delay = [0, 50, 100, 200]
base = v("E00", "latency_e2e_median_ms")
fig, ax = plt.subplots(figsize=(7, 4.2))
ax.plot(delay, [base + d for d in delay], ls="--", color=IDEAL, lw=1.2, label="baseline + added delay (ideal)")
line(ax, delay, [v(i, "latency_e2e_median_ms") for i in ids], C1, "o", "measured end-to-end latency (median)")
ax.set_xlabel("netem added delay (ms)"); ax.set_ylabel("capture-to-display latency (ms)")
ax.set_xticks(delay); ax.legend(loc="upper left")
save(fig, "G03_latency_vs_network_delay.png", "End-to-end latency vs network delay (buffer 100 ms)")

# ---------------------------------------------------------------- G04 loss
ids = ["E00", "E18", "E19", "E20"]
loss = [0, 1, 2, 5]
fig, ax = plt.subplots(figsize=(7, 4.2))
ax.plot(loss, loss, ls="--", color=IDEAL, lw=1.2, label="netem setting (ideal)")
line(ax, loss, [v(i, "video_loss_pct") for i in ids], C1, "o", "video measured", fmt="{:.2f}")
line(ax, loss, [v(i, "audio_loss_pct") for i in ids], C2, "s", "audio measured", False)
ax.set_xlabel("netem loss setting (%)"); ax.set_ylabel("measured packet loss (%)")
ax.set_xticks(loss); ax.legend(loc="upper left")
save(fig, "G04_loss_setting_vs_measured.png", "Packet loss: setting vs measured (RTP sequence numbers)")

# ---------------------------------------------------------------- G05 jitter
ids = ["E00", "E15", "E16", "E17"]
jit = [0, 10, 30, 50]
fig, (a1, a2) = plt.subplots(1, 2, figsize=(9, 3.8))
line(a1, jit, [v(i, "video_jitter_ms") for i in ids], C1, "o", "video", fmt="{:.1f}")
line(a1, jit, [v(i, "audio_jitter_ms") for i in ids], C2, "s", "audio", False)
a1.set_xlabel("netem jitter (ms, base delay 50 ms)"); a1.set_ylabel("RFC 3550 interarrival jitter (ms)")
a1.set_xticks(jit); a1.legend(loc="upper left"); a1.set_title("measured jitter", fontsize=10, color=TEXT2)
line(a2, jit, [v(i, "video_reordered") for i in ids], C1, "o", "")
a2.set_xlabel("netem jitter (ms)"); a2.set_ylabel("video packets out of order")
a2.set_xticks(jit); a2.set_title("side effect: reordering", fontsize=10, color=TEXT2)
save(fig, "G05_jitter.png", "Network jitter: measured jitter and packet reordering (buffer 100 ms)")

# ---------------------------------------------------------------- G06 bandwidth
ids = ["E21", "E22", "E23", "E00"]
labels = ["1 Mbit/s", "2 Mbit/s", "5 Mbit/s", "no limit"]
fig, axes = plt.subplots(1, 3, figsize=(11, 3.8))
for ax, key, ylab, fmt in ((axes[0], "latency_e2e_median_ms", "latency (ms)", "{:.0f}"),
                           (axes[1], "rx_video_fps_min", "lowest fps in a 0.5 s window", "{:.0f}"),
                           (axes[2], "video_loss_pct", "video loss (%)", "{:.1f}")):
    vals = [v(i, key) for i in ids]
    bars = ax.bar(labels, vals, color=C1, width=0.6, edgecolor="white", linewidth=2)
    for b, val in zip(bars, vals):
        ax.annotate(fmt.format(val), (b.get_x() + b.get_width() / 2, val),
                    xytext=(0, 3), textcoords="offset points", ha="center", fontsize=8, color=TEXT2)
    ax.set_ylabel(ylab); ax.grid(axis="x", visible=False)
save(fig, "G06_bandwidth_limit.png", "Bandwidth limit vs ~1.1 Mbit/s stream (video 1000 + audio 64 + headers)")

# ---------------------------------------------------------------- G07 buffer latency
buf = [20, 50, 100, 200, 500]
groups = [("clean network", ["E25", "E26", "E27", "E28", "E29"], C1, "o"),
          ("jitter 30 ms", ["E30", "E31", "E32", "E33", "E34"], C2, "s"),
          ("loss 2 %", ["E35", "E36", "E37", "E38", "E39"], C3, "^")]
fig, ax = plt.subplots(figsize=(7, 4.2))
for name, ids, col, mk in groups:
    line(ax, buf, [v(i, "latency_e2e_median_ms") for i in ids], col, mk, name, labels=(name == "clean network"))
ax.set_xlabel("jitter buffer size (ms)"); ax.set_ylabel("capture-to-display latency (ms)")
ax.set_xticks(buf); ax.legend(loc="upper left")
save(fig, "G07_buffer_vs_latency.png", "Jitter buffer size vs end-to-end latency: +1 ms buffer = +1 ms delay")

# ---------------------------------------------------------------- G08 buffer stability
ids = ["E30", "E31", "E32", "E33", "E34"]
fig, (a1, a2) = plt.subplots(1, 2, figsize=(9, 3.8))
line(a1, buf, [v(i, "video_late") for i in ids], C2, "s", "")
a1.set_xlabel("jitter buffer size (ms)"); a1.set_ylabel("late packets dropped")
a1.set_xticks(buf); a1.set_title("packets that missed their play time", fontsize=10, color=TEXT2)
line(a2, buf, [v(i, "rx_video_fps_min") for i in ids], C2, "s", "")
a2.set_xlabel("jitter buffer size (ms)"); a2.set_ylabel("lowest fps in a 0.5 s window")
a2.set_xticks(buf); a2.set_ylim(0, 33); a2.set_title("playback smoothness", fontsize=10, color=TEXT2)
save(fig, "G08_buffer_vs_stability_jitter30.png", "Jitter buffer size vs stability under 30 ms jitter")

# ---------------------------------------------------------------- G09 CPU
ids = ["E00", "E01", "E03", "E04", "E05", "E08", "E09"]
names = ["baseline", "500 kbit/s", "4000 kbit/s", "1280x720", "15 fps", "VP8", "PCMU"]
fig, ax = plt.subplots(figsize=(9, 4))
x = range(len(ids))
w = 0.38
tx = [v(i, "tx_cpu_pct") for i in ids]
rx = [v(i, "rx_cpu_pct") for i in ids]
ax.bar([i - w / 2 for i in x], tx, w, color=C1, label="sender (encode)", edgecolor="white", linewidth=2)
ax.bar([i + w / 2 for i in x], rx, w, color=C2, label="receiver (decode + display + record)", edgecolor="white", linewidth=2)
for i, val in zip(x, tx):
    ax.annotate("%.0f" % val, (i - w / 2, val), xytext=(0, 3), textcoords="offset points", ha="center", fontsize=8, color=TEXT2)
ax.set_xticks(list(x)); ax.set_xticklabels(names)
ax.set_ylabel("CPU (% of one core)"); ax.set_ylim(0, 100)
ax.legend(loc="upper left", ncol=2, bbox_to_anchor=(0, 1.12)); ax.grid(axis="x", visible=False)
save(fig, "G09_cpu_by_configuration.png", "CPU utilisation per encoding configuration")

# ---------------------------------------------------------------- G10 codecs
fig, axes = plt.subplots(1, 3, figsize=(11, 3.6))
pairs = [("packets / s", "wire_video_packet_rate_pps"), ("avg packet size (B)", "wire_video_avg_packet_bytes"),
         ("sender CPU (%)", "tx_cpu_pct")]
for ax, (ylab, key) in zip(axes, pairs):
    vals = [v("E00", key), v("E08", key)]
    bars = ax.bar(["H.264 (PT 96)", "VP8 (PT 97)"], vals, color=[C1, C2], width=0.55, edgecolor="white", linewidth=2)
    for b, val in zip(bars, vals):
        ax.annotate("%.0f" % val, (b.get_x() + b.get_width() / 2, val), xytext=(0, 3),
                    textcoords="offset points", ha="center", fontsize=8, color=TEXT2)
    ax.set_ylabel(ylab); ax.grid(axis="x", visible=False)
save(fig, "G10_h264_vs_vp8.png", "H.264 vs VP8 at the same 1000 kbit/s: packet structure and cost")


# ---------------------------------------------------------------- tables
def table(name, ids, cols):
    head = [c[0] for c in cols]
    body = [[c[1](rows[i]) for c in cols] for i in ids if i in rows]
    with open(os.path.join(TABLES, name + ".csv"), "w", newline="") as f:
        w = csv.writer(f); w.writerow(head); w.writerows(body)
    with open(os.path.join(TABLES, name + ".md"), "w") as f:
        f.write("| " + " | ".join(head) + " |\n|" + "---|" * len(head) + "\n")
        for r in body:
            f.write("| " + " | ".join(str(x) for x in r) + " |\n")
    print("table ->", name)


r0 = lambda k: (lambda r: "%.0f" % float(r[k]))      # noqa: E731
r1 = lambda k: (lambda r: "%.1f" % float(r[k]))      # noqa: E731
r2 = lambda k: (lambda r: "%.2f" % float(r[k]))      # noqa: E731
common = [("fps", r1("rx_video_fps")), ("video kbit/s rx", r0("rx_video_kbps")),
          ("audio kbit/s rx", r0("rx_audio_kbps")), ("pkt/s", r0("wire_video_packet_rate_pps")),
          ("avg pkt B", r0("wire_video_avg_packet_bytes")), ("loss %", r2("video_loss_pct")),
          ("jitter ms", r1("video_jitter_ms")), ("late", r0("video_late")),
          ("reordered", r0("video_reordered")), ("latency ms", r0("latency_e2e_median_ms")),
          ("buffer wait ms", r0("video_playout_wait_ms")), ("stalled frames", r0("video_frames_too_late_for_display")),
          ("CPU tx %", r0("tx_cpu_pct")), ("CPU rx %", r0("rx_cpu_pct"))]
table("T1_encoding", ["E00", "E01", "E02", "E03", "E04", "E05", "E06", "E07", "E08", "E09", "E10", "E11"],
      [("run", lambda r: r["id"]), ("setting", lambda r: r["name"])] + common)
table("T2_network", ["E00"] + ["E%02d" % i for i in range(12, 25)],
      [("run", lambda r: r["id"]), ("netem", lambda r: r["netem"])] + common)
table("T3_buffer", ["E%02d" % i for i in range(25, 40)],
      [("run", lambda r: r["id"]), ("buffer ms", lambda r: r["buffer_ms"]),
       ("network", lambda r: r["netem"])] + common)
