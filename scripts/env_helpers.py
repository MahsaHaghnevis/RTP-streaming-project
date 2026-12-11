#!/usr/bin/env python3
"""
Small helper tools used by env_check.sh.
The same file runs on the Mac (/opt/homebrew/bin/python3) and inside the container (python3).

Sub-commands:
  udp-send HOST PORT COUNT        send COUNT small UDP packets
  udp-recv PORT SECONDS           count UDP packets received for SECONDS
  tcp-server PORT SECONDS         answer "PONG <time>" (control-channel + clock test)
  tcp-ping HOST PORT              measure round-trip time and clock offset
  rtcp-count PCAP                 count RTCP packets per destination port and type
  runtime-props                   change encoder bitrate while PLAYING and measure the effect
  pt-switch-recv PORT SECONDS     receiver that picks the decoder from the RTP Payload Type
  py-window SECONDS               open a test video window from Python (macOS check)
"""
import os
import socket
import struct
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


# ---------------------------------------------------------------- UDP / TCP

def udp_send(host, port, count):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    for i in range(count):
        sock.sendto(b"ping-%d" % i, (host, port))
        time.sleep(0.02)
    print(count)


def udp_recv(port, seconds):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", port))
    sock.settimeout(0.5)
    received = 0
    end = time.time() + seconds
    while time.time() < end:
        try:
            sock.recvfrom(2048)
            received += 1
        except socket.timeout:
            pass
    print(received)


def tcp_server(port, seconds):
    """Reply to every connection with this machine's clock; stop on QUIT or timeout."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", port))
    srv.listen(1)
    srv.settimeout(seconds)
    try:
        while True:
            conn, _ = srv.accept()
            data = conn.recv(64)
            conn.sendall(("PONG %.6f" % time.time()).encode())
            conn.close()
            if data.strip() == b"QUIT":
                break
    except socket.timeout:
        pass


def tcp_ping(host, port, tries=7):
    """Offset = remote_clock - midpoint(local send, local receive). Keep the fastest try."""
    best = None
    for _ in range(tries):
        t0 = time.time()
        conn = socket.create_connection((host, port), timeout=3)
        conn.sendall(b"PING")
        reply = conn.recv(64).decode()
        t1 = time.time()
        conn.close()
        remote = float(reply.split()[1])
        rtt = t1 - t0
        offset = remote - (t0 + t1) / 2
        if best is None or rtt < best[0]:
            best = (rtt, offset)
        time.sleep(0.1)
    conn = socket.create_connection((host, port), timeout=3)
    conn.sendall(b"QUIT")
    conn.recv(64)
    conn.close()
    print("rtt_ms=%.2f offset_ms=%.2f" % (best[0] * 1000, best[1] * 1000))


# ---------------------------------------------------------------- RTCP counting

RTCP_NAMES = {200: "SR", 201: "RR", 202: "SDES", 203: "BYE", 204: "APP"}


def rtcp_count(pcap_path):
    """Print 'dst_port type count' for every RTCP packet type found."""
    from analyze_rtp import read_packets, strip_link_header
    counts = {}
    for _, pkt, linktype in read_packets(pcap_path):
        ip = strip_link_header(pkt, linktype)
        if len(ip) < 20 or (ip[0] >> 4) != 4 or ip[9] != 17:
            continue
        udp = ip[(ip[0] & 0x0F) * 4:]
        dst_port = struct.unpack(">H", udp[2:4])[0]
        payload = udp[8:]
        if len(payload) < 4 or (payload[0] >> 6) != 2:
            continue
        pt = payload[1]
        if pt in RTCP_NAMES:  # first packet of a compound RTCP packet
            key = (dst_port, RTCP_NAMES[pt])
            counts[key] = counts.get(key, 0) + 1
    for (port, name), n in sorted(counts.items()):
        print(port, name, n)


# ---------------------------------------------------------------- GStreamer tests

def _gst():
    import gi
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst, GLib
    Gst.init(None)
    return Gst, GLib


def runtime_props(source="snow"):
    """Change each encoder's bitrate while PLAYING; the output byte rate must follow.
    source='snow' uses pure noise; source='file' uses the real test video (realistic content)."""
    Gst, _ = _gst()
    if source == "file":
        video_src = ("filesrc location=/work/media/test_720p30.mp4 ! qtdemux name=d d.video_0 "
                     "! h264parse ! avdec_h264 ! videoconvert ! videoscale "
                     "! video/x-raw,width=640,height=480")
    else:
        video_src = ("videotestsrc is-live=true pattern=snow "
                     "! video/x-raw,width=640,height=480,framerate=30/1 ! videoconvert")
    audio_src = ("audiotestsrc is-live=true wave=pink-noise "
                 "! audioconvert ! audioresample ! audio/x-raw,rate=48000")
    # (encoder, source, property, low value, high value, extra settings)  -- note the units
    tests = [
        ("x264enc", video_src, "bitrate", 300, 2000,
         "tune=zerolatency speed-preset=ultrafast"),            # kbit/s
        ("vp8enc", video_src, "target-bitrate", 300000, 2000000,
         "deadline=1 end-usage=cbr"),                            # bit/s
        ("opusenc", audio_src, "bitrate", 16000, 128000, ""),   # bit/s
    ]
    for enc, src, prop, low, high, extra in tests:
        pipe = Gst.parse_launch(
            f"{src} ! {enc} name=enc {prop}={low} {extra} ! fakesink name=sink sync=true")
        counter = {"bytes": 0}

        def on_buffer(pad, info, c=counter):
            c["bytes"] += info.get_buffer().get_size()
            return Gst.PadProbeReturn.OK

        pipe.get_by_name("sink").get_static_pad("sink").add_probe(
            Gst.PadProbeType.BUFFER, on_buffer)
        pipe.set_state(Gst.State.PLAYING)

        time.sleep(1.5)
        counter["bytes"] = 0
        time.sleep(3)
        before_kbps = counter["bytes"] * 8 / 3 / 1000

        pipe.get_by_name("enc").set_property(prop, high)  # the live change
        time.sleep(1.5)
        counter["bytes"] = 0
        time.sleep(3)
        after_kbps = counter["bytes"] * 8 / 3 / 1000

        playing = pipe.get_state(0)[1] == Gst.State.PLAYING
        pipe.set_state(Gst.State.NULL)
        ok = playing and after_kbps > 1.8 * before_kbps
        print("%s %s %s: %.0f -> %.0f kbps, still PLAYING=%s"
              % ("PASS" if ok else "FAIL", enc, prop, before_kbps, after_kbps, playing))


PT_CAPS = {
    96: "application/x-rtp,media=video,clock-rate=90000,encoding-name=H264",
    97: "application/x-rtp,media=video,clock-rate=90000,encoding-name=VP8",
}
PT_CHAIN = {
    96: "rtph264depay ! avdec_h264 ! fakesink name=sink96 sync=false",
    97: "rtpvp8depay ! vp8dec ! fakesink name=sink97 sync=false",
}


def pt_switch_recv(port, seconds):
    """One receiver, two codecs: the decoder is chosen from the Payload Type (spec trap X1)."""
    Gst, GLib = _gst()
    pipe = Gst.parse_launch(
        f'rtpbin name=rtpbin latency=100 '
        f'udpsrc port={port} caps="application/x-rtp,media=video,clock-rate=90000" '
        f'! rtpbin.recv_rtp_sink_0')
    rtpbin = pipe.get_by_name("rtpbin")
    frames = {96: 0, 97: 0}

    def request_pt_map(_bin, _session, pt):
        # rtpbin asks: "what is inside payload type <pt>?"  (like an SDP agreement)
        return Gst.Caps.from_string(PT_CAPS[pt]) if pt in PT_CAPS else None

    def pad_added(_bin, pad):
        name = pad.get_name()  # recv_rtp_src_<session>_<ssrc>_<pt>
        if not name.startswith("recv_rtp_src"):
            return
        pt = int(name.split("_")[-1])
        if pt not in PT_CHAIN:
            print("unknown PT", pt)
            return
        chain = Gst.parse_bin_from_description(PT_CHAIN[pt], True)
        pipe.add(chain)
        chain.sync_state_with_parent()
        pad.link(chain.get_static_pad("sink"))
        sink = chain.get_by_name("sink%d" % pt)

        def count(_pad, _info, p=pt):
            frames[p] += 1
            return Gst.PadProbeReturn.OK

        sink.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, count)
        print("new stream PT=%d -> decoder chain created" % pt)

    rtpbin.connect("request-pt-map", request_pt_map)
    rtpbin.connect("pad-added", pad_added)

    loop = GLib.MainLoop()
    GLib.timeout_add_seconds(seconds, loop.quit)
    pipe.set_state(Gst.State.PLAYING)
    loop.run()
    pipe.set_state(Gst.State.NULL)
    print("decoded_frames H264(96)=%d VP8(97)=%d" % (frames[96], frames[97]))


def py_window(seconds):
    """Open a video window from Python. On macOS this may fail without a Cocoa main loop."""
    Gst, GLib = _gst()
    pipe = Gst.parse_launch(
        "videotestsrc num-buffers=%d ! video/x-raw,width=320,height=240,framerate=30/1 "
        "! autovideosink" % (seconds * 30))
    loop = GLib.MainLoop()
    result = {"msg": "timeout"}

    def on_message(_bus, msg):
        if msg.type == Gst.MessageType.EOS:
            result["msg"] = "EOS"
            loop.quit()
        elif msg.type == Gst.MessageType.ERROR:
            result["msg"] = "ERROR " + msg.parse_error()[0].message
            loop.quit()

    bus = pipe.get_bus()
    bus.add_signal_watch()
    bus.connect("message", on_message)
    GLib.timeout_add_seconds(seconds + 5, loop.quit)
    pipe.set_state(Gst.State.PLAYING)
    loop.run()
    pipe.set_state(Gst.State.NULL)
    print(result["msg"])


# ---------------------------------------------------------------- main

def main():
    cmd, args = sys.argv[1], sys.argv[2:]
    if cmd == "udp-send":
        udp_send(args[0], int(args[1]), int(args[2]))
    elif cmd == "udp-recv":
        udp_recv(int(args[0]), float(args[1]))
    elif cmd == "tcp-server":
        tcp_server(int(args[0]), float(args[1]))
    elif cmd == "tcp-ping":
        tcp_ping(args[0], int(args[1]))
    elif cmd == "rtcp-count":
        rtcp_count(args[0])
    elif cmd == "runtime-props":
        runtime_props(args[0] if args else "snow")
    elif cmd == "pt-switch-recv":
        pt_switch_recv(int(args[0]), int(args[1]))
    elif cmd == "py-window":
        py_window(int(args[0]))
    else:
        sys.exit("unknown command: " + cmd)


if __name__ == "__main__":
    main()
