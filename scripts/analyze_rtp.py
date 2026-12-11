#!/usr/bin/env python3
"""
Analyze a capture file (pcap or pcapng) and extract RTP metrics.
Uses only the Python standard library (nothing to install).

Usage:
    python3 analyze_rtp.py capture.pcap --port 5000 --clock 90000 --out summary.json
"""
import argparse
import json
import os
import struct
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from rtp_common import extend_seq  # noqa: E402


# ---------- Reading the capture file ----------

def read_packets(path):
    """Return a list of (time_in_seconds, packet_bytes, link_type)."""
    data = open(path, "rb").read()
    magic = data[:4]
    if magic == b"\x0a\x0d\x0d\x0a":
        return _read_pcapng(data)
    return _read_pcap(data)


def _read_pcap(data):
    # Classic tcpdump format
    magic = struct.unpack("<I", data[:4])[0]
    endian = "<" if magic in (0xA1B2C3D4, 0xA1B23C4D) else ">"
    nano = struct.unpack(endian + "I", data[:4])[0] == 0xA1B23C4D
    linktype = struct.unpack(endian + "I", data[20:24])[0]
    packets = []
    i = 24
    while i + 16 <= len(data):
        sec, frac, caplen, _ = struct.unpack(endian + "IIII", data[i:i + 16])
        t = sec + frac / (1e9 if nano else 1e6)
        packets.append((t, data[i + 16:i + 16 + caplen], linktype))
        i += 16 + caplen
    return packets


def _read_pcapng(data):
    # Newer Wireshark format
    packets = []
    linktypes = []
    i = 0
    while i + 8 <= len(data):
        block_type, block_len = struct.unpack("<II", data[i:i + 8])
        if block_len < 12 or i + block_len > len(data):
            break                                # broken or cut-off block: stop instead of looping
        body = data[i + 8:i + block_len - 4]
        if block_type == 1:  # Interface Description
            linktypes.append(struct.unpack("<H", body[:2])[0])
        elif block_type == 6 and len(body) >= 20:  # Enhanced Packet
            iface, ts_hi, ts_lo, caplen, _ = struct.unpack("<IIIII", body[:20])
            t = ((ts_hi << 32) | ts_lo) / 1e6
            packets.append((t, body[20:20 + caplen], linktypes[iface]))
        i += block_len
    return packets


def strip_link_header(pkt, linktype):
    """Remove the link-layer header and return the IP packet."""
    if linktype == 0:      # macOS loopback (lo0)
        return pkt[4:]
    if linktype == 1:      # Ethernet
        return pkt[14:]
    if linktype == 113:    # Linux cooked
        return pkt[16:]
    if linktype == 276:    # Linux cooked v2
        return pkt[20:]
    return pkt


# ---------- Extracting the RTP header ----------

def parse_rtp(packets, port):
    rows = []
    for t, pkt, lt in packets:
        ip = strip_link_header(pkt, lt)
        if len(ip) < 20 or (ip[0] >> 4) != 4 or ip[9] != 17:
            continue  # IPv4 + UDP only
        ihl = (ip[0] & 0x0F) * 4
        udp = ip[ihl:]
        dst_port = struct.unpack(">H", udp[2:4])[0]
        if dst_port != port:
            continue
        rtp = udp[8:]
        if len(rtp) < 12 or (rtp[0] >> 6) != 2:
            continue  # RTP version must be 2
        seq, ts, ssrc = struct.unpack(">HII", rtp[2:12])
        rows.append({
            "time": t,
            "pt": rtp[1] & 0x7F,
            "marker": rtp[1] >> 7,
            "seq": seq,
            "ts": ts,
            "ssrc": ssrc,
            "rtp_bytes": len(rtp),
            "ip_bytes": len(ip),
        })
    return rows


# ---------- Computing the metrics ----------

def compute_metrics(rows, clock_rate):
    if len(rows) < 2:
        return {"error": "too few RTP packets", "packets": len(rows)}

    duration = rows[-1]["time"] - rows[0]["time"]

    # Loss and reordering from the Sequence Number (handles wrap-around 65535 -> 0)
    ext = []
    max_ext = None
    for r in rows:
        e = extend_seq(r["seq"], max_ext)
        ext.append(e)
        max_ext = e if max_ext is None else max(max_ext, e)
    expected = max(ext) - min(ext) + 1
    received = len(set(ext))                 # duplicates count once
    lost = expected - received
    reordered = sum(1 for a, b in zip(ext, ext[1:]) if b < a)

    # Interarrival jitter per RFC 3550 (the same formula RTCP reports)
    jitter = 0.0
    for a, b in zip(rows, rows[1:]):
        # RFC 3550 updates the estimate for EVERY packet, the packets of one frame
        # included: for those the timestamp difference is 0, so D is simply their arrival
        # gap. Skipping them measured frame-to-frame spacing only and roughly doubled
        # the result (E16: 30.8 ms instead of 17.5 ms), which no longer matched either
        # the receiver's own estimate or Wireshark.
        # signed timestamp difference: with reordering the next packet can carry an OLDER
        # timestamp, and an unsigned difference would wrap to ~2^32 (a huge fake jitter)
        dts = ((b["ts"] - a["ts"] + 2**31) % 2**32) - 2**31
        d = (b["time"] - a["time"]) - dts / clock_rate
        jitter += (abs(d) - jitter) / 16

    frames = len(set(r["ts"] for r in rows))
    return {
        "packets": len(rows),
        "duration_s": round(duration, 2),
        "payload_types": sorted(Counter(r["pt"] for r in rows)),
        "ssrc": sorted(hex(s) for s in set(r["ssrc"] for r in rows)),
        "expected": expected,
        "lost": lost,
        "loss_percent": round(100 * lost / expected, 3),
        "reordered": reordered,
        "packet_rate_pps": round(len(rows) / duration, 1),
        "rtp_kbps": round(sum(r["rtp_bytes"] for r in rows) * 8 / duration / 1000, 1),
        "ip_kbps": round(sum(r["ip_bytes"] for r in rows) * 8 / duration / 1000, 1),
        "frames": frames,
        "frame_rate_fps": round(frames / duration, 2),
        "avg_packet_bytes": round(sum(r["rtp_bytes"] for r in rows) / len(rows), 1),
        "max_packet_bytes": max(r["rtp_bytes"] for r in rows),
        "interarrival_jitter_ms": round(jitter * 1000, 3),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("capture")
    ap.add_argument("--port", type=int, default=5000)
    ap.add_argument("--clock", type=int, default=90000, help="90000 for video, 48000 for Opus")
    ap.add_argument("--out")
    args = ap.parse_args()

    rows = parse_rtp(read_packets(args.capture), args.port)
    metrics = compute_metrics(rows, args.clock)

    for k, v in metrics.items():
        print(f"  {k:24s} {v}")
    if args.out:
        with open(args.out, "w") as f:
            json.dump(metrics, f, indent=2)


if __name__ == "__main__":
    main()
