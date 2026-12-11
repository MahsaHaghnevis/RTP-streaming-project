#!/usr/bin/env python3
"""
Make a pcap readable for Wireshark's RTP Streams / Stream Analysis.

Why: Docker Desktop on macOS forwards UDP from the container through its own user-space
proxy, which sends the packets of one RTP stream from many different source ports
(388 ports for the video stream in E00). Wireshark identifies a stream by
(addresses, ports, SSRC), so one stream is shown as hundreds of tiny "streams".

What it does: sets the UDP SOURCE port of every packet to its destination port
(5000 -> 5000, 5002 -> 5002, ...) and clears the UDP checksum (0 = "not used", valid in
IPv4). Nothing else changes: RTP/RTCP headers, payloads and timestamps are untouched.

It also cuts the capture where the receiver stopped (time from receiver_events.csv in the
same folder). After that moment the sender is still running for a few seconds but nobody
listens on the ports any more, and those packets would show up as fake loss in Wireshark.

    python3 fix_pcap_ports.py receiver_side.pcap      -> writes receiver_side_fixed.pcap
"""
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import analyze_rtp  # noqa: E402  (reuses its link-layer header handling)


def receiver_stop_time(path):
    events = os.path.join(os.path.dirname(os.path.abspath(path)), "receiver_events.csv")
    try:
        for line in open(events):
            parts = line.split(",", 2)
            if len(parts) > 1 and parts[1] == "stop":
                return float(parts[0])
    except FileNotFoundError:
        pass
    return None


def fix(path):
    data = bytearray(open(path, "rb").read())
    stop = receiver_stop_time(path)
    magic = struct.unpack("<I", data[:4])[0]
    if data[:4] == b"\x0a\x0d\x0d\x0a":
        sys.exit("this is pcapng; tcpdump files from run_experiments.sh are pcap")
    endian = "<" if magic in (0xA1B2C3D4, 0xA1B23C4D) else ">"
    linktype = struct.unpack(endian + "I", data[20:24])[0]
    nano = magic in (0xA1B23C4D, 0x4D3CB2A1)
    i, changed = 24, 0
    while i + 16 <= len(data):
        sec, frac, caplen = struct.unpack(endian + "III", data[i:i + 12])
        if stop is not None and sec + frac / (1e9 if nano else 1e6) > stop:
            del data[i:]                                   # drop everything after the receiver stopped
            break
        start = i + 16
        pkt = bytes(data[start:start + caplen])
        ip = analyze_rtp.strip_link_header(pkt, linktype)
        off = start + (len(pkt) - len(ip))                 # where the IP header starts
        if len(ip) >= 28 and (ip[0] >> 4) == 4 and ip[9] == 17:
            udp = off + (ip[0] & 0x0F) * 4
            dport = data[udp + 2:udp + 4]
            if 5000 <= struct.unpack(">H", dport)[0] <= 5007:
                data[udp:udp + 2] = dport                  # source port := destination port
                data[udp + 6:udp + 8] = b"\x00\x00"        # checksum off (valid for IPv4)
                changed += 1
        i = start + caplen
    out = path[:-5] + "_fixed.pcap" if path.endswith(".pcap") else path + "_fixed.pcap"
    open(out, "wb").write(data)
    print("%d packets fixed -> %s" % (changed, out))


if __name__ == "__main__":
    for p in sys.argv[1:]:
        fix(p)
