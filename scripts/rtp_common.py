"""
Shared definitions for sender.py, receiver.py and control.py.
One place for ports, payload types and codec settings, so both sides always agree
(this file plays the role an SDP description plays in real systems).
"""
import json
import socket
import struct
import threading
import time

# ---------------------------------------------------------------- ports
VIDEO_RTP, VIDEO_RTCP = 5000, 5001        # sender -> receiver
AUDIO_RTP, AUDIO_RTCP = 5002, 5003        # sender -> receiver
VIDEO_RR, AUDIO_RR = 5005, 5007           # receiver -> sender (RTCP receiver reports)
SENDER_CONTROL, RECEIVER_CONTROL = 6000, 6001

# Fixed SSRCs: the stream keeps its identity when the codec changes
VIDEO_SSRC = 0x11110001
AUDIO_SSRC = 0x22220001

# ---------------------------------------------------------------- SRTP (security extension)
# SRTP (RFC 3711) encrypts the RTP payload with AES and adds an authentication tag
# (HMAC-SHA1, 80 bits = 10 bytes) to every packet. A packet without the right tag
# (a forged or changed packet) is thrown away by the receiver.
# Both sides use the same pre-shared master key: 30 bytes = 16-byte AES key + 14-byte salt.
# In a real system the key is exchanged securely (for example DTLS-SRTP in WebRTC);
# here it is fixed, because key exchange is not part of this experiment.
SRTP_KEY_HEX = "4142434445464748494a4b4c4d4e4f505152535455565758595a31323334"
SRTP_PARAMS = ("srtp-cipher=(string)aes-128-icm,srtp-auth=(string)hmac-sha1-80,"
               "srtcp-cipher=(string)aes-128-icm,srtcp-auth=(string)hmac-sha1-80")


def srtp_key_caps(kind, ssrc):
    """Caps that give srtpdec the key for one stream. kind: 'srtp' (RTP) or 'srtcp' (RTCP)."""
    return "application/x-%s,ssrc=(uint)%d,srtp-key=(buffer)%s,%s" % (
        kind, ssrc, SRTP_KEY_HEX, SRTP_PARAMS)


def srtpenc_description(name):
    """One srtpenc element; it gets one rtp/rtcp pad pair per session."""
    return ("srtpenc name=%s key=%s rtp-cipher=aes-128-icm rtp-auth=hmac-sha1-80 "
            "rtcp-cipher=aes-128-icm rtcp-auth=hmac-sha1-80 " % (name, SRTP_KEY_HEX))


# sequence numbers
def extend_seq(seq, max_ext):
    """Turn a 16-bit sequence number into an extended (never wrapping) one, as in RFC 3550 A.1.
    The new number is placed next to the highest one seen so far (max_ext), so a packet that
    arrives late across the 65535 -> 0 wrap is recognised as old, not as a whole new cycle."""
    if max_ext is None:
        return seq
    delta = (seq - max_ext) & 0xFFFF        # forward distance, 0..65535
    if delta < 0x8000:
        return max_ext + delta               # newer packet (or the same one again)
    return max_ext - (0x10000 - delta)       # older packet (reordered)


# codecs
# Payload type -> what the receiver needs to know about it
PT_INFO = {
    96: {"media": "video", "name": "H264", "clock": 90000},
    97: {"media": "video", "name": "VP8", "clock": 90000},
    111: {"media": "audio", "name": "OPUS", "clock": 48000},
    0: {"media": "audio", "name": "PCMU", "clock": 8000},
}

VIDEO_CODECS = {"h264": 96, "vp8": 97}
AUDIO_CODECS = {"opus": 111, "pcmu": 0}


def pt_caps_string(pt):
    """RTP caps for a payload type, as rtpbin asks for them in 'request-pt-map'."""
    info = PT_INFO[pt]
    caps = ("application/x-rtp,media=%s,clock-rate=%d,encoding-name=%s,payload=%d"
            % (info["media"], info["clock"], info["name"], pt))
    if info["name"] == "OPUS":
        caps += ",encoding-params=(string)2"
    return caps


# ---------------------------------------------------------------- RTP header

def parse_rtp_header(data):
    """Return (pt, marker, seq, timestamp, ssrc) from the first 12 bytes, or None."""
    if len(data) < 12 or (data[0] >> 6) != 2:
        return None
    seq, ts, ssrc = struct.unpack(">HII", data[2:12])
    return data[1] & 0x7F, data[1] >> 7, seq, ts, ssrc


def buffer_rtp_header(buf):
    """Read the RTP header of a Gst.Buffer that carries one RTP packet."""
    # extract_dup copies the first 12 bytes into a Python bytes object (simple and safe)
    return parse_rtp_header(bytes(buf.extract_dup(0, 12)))


def safe_probe(func):
    """Decorator for pad probes: an exception must never block or drop media.
    Python errors are printed once and the buffer always continues (PadProbeReturn.OK = 1)."""
    reported = set()

    def wrapper(*args):
        try:
            return func(*args)
        except Exception as err:  # keep streaming, report the bug once
            key = (func.__name__, type(err).__name__)
            if key not in reported:
                reported.add(key)
                import traceback
                print("[probe error] %s: %r" % (func.__name__, err), flush=True)
                traceback.print_exc()
            return 1
    return wrapper


def add_signal_handler(GLib, signum, callback):
    """Call callback on a Unix signal (Ctrl+C, docker stop) inside the GLib main loop.
    GLib.unix_signal_add works on every PyGObject version; newer ones only print a
    deprecation warning, which we silence."""
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signum, callback)


def probe_buffers(info):
    """All Gst.Buffers carried by a pad-probe info (a single buffer or a buffer list)."""
    probe_type = int(info.type)
    if probe_type & 16:            # GST_PAD_PROBE_TYPE_BUFFER
        buf = info.get_buffer()
        return [buf] if buf is not None else []
    if not probe_type & 32:        # not GST_PAD_PROBE_TYPE_BUFFER_LIST either
        return []
    blist = info.get_buffer_list()
    if blist is None:
        return []
    return [blist.get(i) for i in range(blist.length())]


# ---------------------------------------------------------------- helpers

def wall():
    """Wall-clock time in seconds (same clock on Mac and container, offset measured in T15)."""
    return time.time()


def clock_text(t=None):
    t = wall() if t is None else t
    return time.strftime("%H:%M:%S", time.localtime(t)) + ".%03d" % int((t % 1) * 1000)


class CpuMeter:
    """CPU use of this process in percent of one core, measured between calls."""

    def __init__(self):
        self.last_wall = time.time()
        self.last_cpu = time.process_time()

    def percent(self):
        now_wall, now_cpu = time.time(), time.process_time()
        dt = now_wall - self.last_wall
        value = 100.0 * (now_cpu - self.last_cpu) / dt if dt > 0 else 0.0
        self.last_wall, self.last_cpu = now_wall, now_cpu
        return value


class CsvLog:
    """Tiny CSV writer that flushes every line (so data survives a crash)."""

    def __init__(self, path, header):
        self.f = open(path, "w")
        self.f.write(",".join(header) + "\n")
        self.f.flush()
        self.lock = threading.Lock()

    def row(self, values):
        with self.lock:
            self.f.write(",".join(str(v) for v in values) + "\n")
            self.f.flush()

    def close(self):
        self.f.close()


# ---------------------------------------------------------------- control channel
# Protocol: one JSON object per line, e.g. {"cmd": "set", "video_bitrate": 2000}
# The reply is one JSON line, e.g. {"ok": true, "state": {...}}

def serve_control(port, handler):
    """Start a background TCP server; handler(dict) -> dict runs for every request."""

    def client_thread(conn):
        with conn:
            buf = b""
            while True:
                data = conn.recv(4096)
                if not data:
                    return
                buf += data
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    try:
                        reply = handler(json.loads(line.decode()))
                    except Exception as err:  # report errors to the client instead of dying
                        reply = {"ok": False, "error": str(err)}
                    conn.sendall((json.dumps(reply) + "\n").encode())

    def accept_loop():
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("0.0.0.0", port))
        srv.listen(4)
        while True:
            conn, _ = srv.accept()
            threading.Thread(target=client_thread, args=(conn,), daemon=True).start()

    threading.Thread(target=accept_loop, daemon=True).start()


def send_control(host, port, request, timeout=5.0):
    """Send one JSON request and return the JSON reply (or an error dict)."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as conn:
            conn.sendall((json.dumps(request) + "\n").encode())
            data = b""
            while not data.endswith(b"\n"):
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
        return json.loads(data.decode())
    except Exception as err:
        return {"ok": False, "error": "cannot reach %s:%d (%s)" % (host, port, err)}


def run_on_main_loop(GLib, func, *args):
    """Run func on the GLib main loop thread and wait for its result (thread-safe changes)."""
    done = threading.Event()
    result = {}

    def wrapper():
        try:
            result["value"] = func(*args)
        except Exception as err:
            result["value"] = {"ok": False, "error": str(err)}
        done.set()
        return False

    GLib.idle_add(wrapper)
    done.wait(10)
    return result.get("value", {"ok": False, "error": "timeout on main loop"})


def start_main(Gst, main_func):
    """On macOS, video windows need a Cocoa main loop: use Gst.macos_main (proved in P3a)."""
    import sys
    if sys.platform == "darwin" and hasattr(Gst, "macos_main"):
        def wrapped(*_args):
            main_func()
            return 0
        for call in (lambda: Gst.macos_main(wrapped, sys.argv),
                     lambda: Gst.macos_main(wrapped, sys.argv, None),
                     lambda: Gst.macos_main(wrapped, len(sys.argv), sys.argv, None)):
            try:
                call()
                return
            except TypeError:
                continue
    main_func()
