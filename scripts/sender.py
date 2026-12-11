#!/usr/bin/env python3
"""
RTP sender: captures (or reads) audio + video, encodes, packetizes into RTP and sends over UDP.
Every setting can be changed WHILE streaming through the control channel (TCP 6000):
video bitrate / resolution / frame rate / codec, audio bitrate / codec, and netem scenarios.

Pipeline overview (one rtpbin, two RTP sessions):
  video source -> scale/rate -> [clock overlay] -> queue vq -> [ENCODER -> PAYLOADER] -> rtpbin session 0 -> UDP 5000
  audio source -> convert     -> queue aq                  -> [ENCODER -> PAYLOADER] -> rtpbin session 1 -> UDP 5002
  RTCP: SR out on 5001/5003, RR in on 5005/5007
The [ENCODER -> PAYLOADER] parts are small bins that can be swapped live (codec change).

Examples:
  python3 sender.py --host host.docker.internal --source file      (inside Docker)
  python3 sender.py --host 127.0.0.1 --source camera               (on the Mac, live demo)
"""
import argparse
import collections
import os
import signal
import subprocess
import sys

import gi
gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rtp_common as rc  # noqa: E402

Gst.init(None)


# Allowed ranges for values changed through the control channel
LIMITS = {
    "video_bitrate": (100, 8000),      # kbit/s
    "width": (160, 1920),
    "height": (120, 1080),
    "fps": (1, 60),
    "audio_bitrate": (6, 510),         # kbit/s, the Opus range
}


# ---------------------------------------------------------------- codec bins

def video_bin_description(codec, kbps):
    if codec == "h264":
        enc = ("x264enc name=enc tune=zerolatency speed-preset=ultrafast "
               "key-int-max=30 bitrate=%d" % kbps)                         # x264enc: kbit/s
        pay = "rtph264pay name=pay config-interval=-1 pt=96 mtu=1400"
    else:
        enc = ("vp8enc name=enc deadline=1 cpu-used=8 end-usage=cbr "
               "keyframe-max-dist=30 target-bitrate=%d" % (kbps * 1000))  # vp8enc: bit/s
        pay = "rtpvp8pay name=pay pt=97 mtu=1400"
    return "%s ! %s" % (enc, pay)


def audio_bin_description(codec, kbps):
    if codec == "opus":
        return ("audioconvert ! audioresample ! audio/x-raw,rate=48000,channels=2 "
                "! opusenc name=enc bitrate=%d frame-size=20 "             # opusenc: bit/s
                "! rtpopuspay name=pay pt=111 mtu=1400" % (kbps * 1000))
    # PCMU (G.711 mu-law): always 8 kHz mono = fixed 64 kbit/s, no bitrate setting
    return ("audioconvert ! audioresample ! audio/x-raw,rate=8000,channels=1 "
            "! mulawenc name=enc ! rtppcmupay name=pay pt=0 mtu=1400")


def source_descriptions(args):
    """Return (video source, audio source) pipeline text for the chosen input."""
    if args.source == "file":
        demux = "filesrc location=%s ! qtdemux name=demux " % args.file
        video = demux + "demux.video_0 ! queue ! h264parse ! avdec_h264 "
        audio = "demux.audio_0 ! queue ! aacparse ! avdec_aac "
    elif args.source == "camera":
        # A live camera/microphone cannot change its format while running (a codec switch
        # asked avfvideosrc to renegotiate and it stopped with "not-negotiated"). The queue
        # right after each device is where the sender blocks renegotiation requests
        # (see block_reconfigure); everything after it is converted in software.
        video = "avfvideosrc ! queue name=devq_video "
        audio = "osxaudiosrc ! queue name=devq_audio "
    else:  # synthetic test signals
        video = "videotestsrc is-live=true pattern=ball "
        audio = "audiotestsrc is-live=true wave=sine freq=440 "
    return video, audio


# ---------------------------------------------------------------- sender

class Sender:
    def __init__(self, args):
        self.args = args
        self.state = {
            "video_codec": args.video_codec, "video_bitrate": args.video_bitrate,
            "width": args.width, "height": args.height, "fps": args.fps,
            "audio_codec": args.audio_codec, "audio_bitrate": args.audio_bitrate,
            "netem": "none",
        }
        os.makedirs(args.out, exist_ok=True)
        self.events = rc.CsvLog(os.path.join(args.out, "sender_events.csv"),
                                ["wall", "event", "detail"])
        self.frames = rc.CsvLog(os.path.join(args.out, "sender_frames.csv"),
                                ["rtp_ts", "pt", "first_seq", "capture_wall", "send_wall"])
        self.stats = rc.CsvLog(os.path.join(args.out, "sender_stats.csv"),
                               ["wall", "cpu_percent", "video_kbps_sent", "audio_kbps_sent",
                                "video_codec", "video_bitrate", "width", "height", "fps",
                                "audio_codec", "audio_bitrate", "netem"])
        self.cpu = rc.CpuMeter()
        self.sent_bytes = {"video": 0, "audio": 0}
        self.capture_times = {}       # buffer PTS -> wall time when the raw frame entered the encoder
        self.pts_shift = None         # encoder output PTS - input PTS (see on_encoded_frame)
        self.encoded_fifo = collections.deque(maxlen=120)  # capture times of encoded frames, in order
        self.last_frame_ts = None
        self.last_sent_seq = {"video": 0, "audio": 0}
        self.build_pipeline()

    # ---------- building ----------
    def build_pipeline(self):
        a = self.args
        video_src, audio_src = source_descriptions(a)
        overlay = ""
        if not a.no_overlay and Gst.ElementFactory.find("textoverlay") is None:
            print("[sender] textoverlay not available: sender clock overlay disabled", flush=True)
            a.no_overlay = True
        if not a.no_overlay:
            # The sender's wall clock is burned into the picture (used for the latency screenshot)
            overlay = ('! textoverlay name=clock valignment=bottom halignment=right '
                       'font-desc="Sans 24" shaded-background=true ')
        desc = (
            "rtpbin name=rtpbin "
            + video_src + "! videoconvert ! videorate ! videoscale "
            + '! capsfilter name=vcaps caps="%s" ' % self.video_caps()
            + overlay + "! queue name=vq max-size-buffers=5 "
            # fixed raw format in front of the exchangeable encoders: a codec switch then only
            # changes what happens AFTER this point, never the source
            + audio_src + "! audioconvert ! audioresample "
            + "! audio/x-raw,format=S16LE,rate=48000,channels=2 ! queue name=aq "
            # RTP and RTCP out, RTCP receiver reports in
            + self.network_description()
        )
        self.pipeline = Gst.parse_launch(desc)
        if a.srtp:
            for name in ("rrdec0", "rrdec1"):
                self.pipeline.get_by_name(name).connect("request-key", self.on_request_key)
            print("[sender] SRTP on: RTP and RTCP are encrypted and authenticated", flush=True)
            self.log_event("srtp", "on (AES-128-ICM + HMAC-SHA1-80)")
        for name in ("devq_video", "devq_audio"):
            q = self.pipeline.get_by_name(name)
            if q is not None:
                q.get_static_pad("src").add_probe(Gst.PadProbeType.EVENT_UPSTREAM,
                                                  self.block_reconfigure)
        self.rtpbin = self.pipeline.get_by_name("rtpbin")
        self.rtp_sinks = {
            "video": self.rtpbin.request_pad_simple("send_rtp_sink_0"),
            "audio": self.rtpbin.request_pad_simple("send_rtp_sink_1"),
        }
        self.queues = {"video": self.pipeline.get_by_name("vq"),
                       "audio": self.pipeline.get_by_name("aq")}
        self.branches = {}
        self.attach_branch("video", self.make_branch("video", seq_offset=None))
        self.attach_branch("audio", self.make_branch("audio", seq_offset=None))

        # Remember when each raw frame enters the encoder (capture time for latency)
        self.queues["video"].get_static_pad("src").add_probe(
            Gst.PadProbeType.BUFFER, self.on_raw_frame)
        clock = self.pipeline.get_by_name("clock")
        if clock:
            clock.get_static_pad("video_sink").add_probe(Gst.PadProbeType.BUFFER, self.on_overlay)

        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self.on_message)

    def network_description(self):
        """UDP in/out of rtpbin. With --srtp an srtpenc/srtpdec sits between rtpbin and the network."""
        a = self.args
        udp_out = "udpsink host=%s port=%d sync=false async=false " 
        if not a.srtp:
            return ("rtpbin.send_rtp_src_0 ! udpsink name=vudp host=%s port=%d " % (a.host, rc.VIDEO_RTP)
                    + "rtpbin.send_rtcp_src_0 ! " + udp_out % (a.host, rc.VIDEO_RTCP)
                    + "udpsrc port=%d ! rtpbin.recv_rtcp_sink_0 " % rc.VIDEO_RR
                    + "rtpbin.send_rtp_src_1 ! udpsink name=audp host=%s port=%d " % (a.host, rc.AUDIO_RTP)
                    + "rtpbin.send_rtcp_src_1 ! " + udp_out % (a.host, rc.AUDIO_RTCP)
                    + "udpsrc port=%d ! rtpbin.recv_rtcp_sink_1 " % rc.AUDIO_RR)
        # SRTP: encrypt RTP + RTCP sender reports, decrypt the receiver reports coming back
        return (rc.srtpenc_description("srtpenc")
                + "rtpbin.send_rtp_src_0 ! srtpenc.rtp_sink_0 "
                + "srtpenc.rtp_src_0 ! udpsink name=vudp host=%s port=%d " % (a.host, rc.VIDEO_RTP)
                + "rtpbin.send_rtcp_src_0 ! srtpenc.rtcp_sink_0 "
                + "srtpenc.rtcp_src_0 ! " + udp_out % (a.host, rc.VIDEO_RTCP)
                + "rtpbin.send_rtp_src_1 ! srtpenc.rtp_sink_1 "
                + "srtpenc.rtp_src_1 ! udpsink name=audp host=%s port=%d " % (a.host, rc.AUDIO_RTP)
                + "rtpbin.send_rtcp_src_1 ! srtpenc.rtcp_sink_1 "
                + "srtpenc.rtcp_src_1 ! " + udp_out % (a.host, rc.AUDIO_RTCP)
                + 'udpsrc port=%d caps="application/x-srtcp" ! rrdec0.rtcp_sink ' % rc.VIDEO_RR
                + "srtpdec name=rrdec0 rrdec0.rtcp_src ! rtpbin.recv_rtcp_sink_0 "
                + 'udpsrc port=%d caps="application/x-srtcp" ! rrdec1.rtcp_sink ' % rc.AUDIO_RR
                + "srtpdec name=rrdec1 rrdec1.rtcp_src ! rtpbin.recv_rtcp_sink_1 ")

    def on_request_key(self, _srtpdec, ssrc):
        """srtpdec asks for the key of a new SSRC (here: the receiver's RTCP reports)."""
        return Gst.Caps.from_string(rc.srtp_key_caps("srtp", ssrc))

    def video_caps(self):
        s = self.state
        return ("video/x-raw,format=I420,width=%d,height=%d,framerate=%d/1,pixel-aspect-ratio=1/1"
                % (s["width"], s["height"], s["fps"]))

    def make_branch(self, kind, seq_offset):
        s = self.state
        if kind == "video":
            desc = video_bin_description(s["video_codec"], s["video_bitrate"])
            ssrc = rc.VIDEO_SSRC
        else:
            desc = audio_bin_description(s["audio_codec"], s["audio_bitrate"])
            ssrc = rc.AUDIO_SSRC
        branch = Gst.parse_bin_from_description(desc, True)
        pay = branch.get_by_name("pay")
        pay.set_property("ssrc", ssrc)                 # same stream identity after a codec change
        pay.set_property("timestamp-offset", 0)        # continuous RTP timestamps
        if seq_offset is not None:
            pay.set_property("seqnum-offset", seq_offset)  # continuous sequence numbers
        if kind == "video":
            # Encoded frames leave the encoder one by one, in order, still carrying their PTS
            branch.get_by_name("enc").get_static_pad("src").add_probe(
                Gst.PadProbeType.BUFFER, self.on_encoded_frame)
        # Payloaders may push single buffers or buffer lists: watch both
        branch.get_static_pad("src").add_probe(
            Gst.PadProbeType.BUFFER | Gst.PadProbeType.BUFFER_LIST, self.on_rtp_out, kind)
        return branch

    def attach_branch(self, kind, branch):
        self.pipeline.add(branch)
        self.queues[kind].get_static_pad("src").link(branch.get_static_pad("sink"))
        branch.get_static_pad("src").link(self.rtp_sinks[kind])
        branch.sync_state_with_parent()
        self.branches[kind] = branch

    # ---------- live codec / encoder swap ----------
    def swap_branch(self, kind, reason):
        """Replace encoder+payloader while streaming. The rest of the pipeline keeps running."""
        old = self.branches[kind]
        new = self.make_branch(kind, seq_offset=None)
        srcpad = self.queues[kind].get_static_pad("src")

        def on_blocked(pad, _info):
            # Data flow is paused here for a moment: unlink old, link new.
            # The new payloader continues right after the LAST packet the old one really sent.
            # (Reading the old payloader's seqnum when the swap is requested was too early: it
            # still sent a few packets after that, and their numbers were reused by the new codec.)
            new.get_by_name("pay").set_property("seqnum-offset", (self.last_sent_seq[kind] + 1) & 0xFFFF)
            pad.unlink(old.get_static_pad("sink"))
            old.get_static_pad("src").unlink(self.rtp_sinks[kind])
            self.pipeline.add(new)
            pad.link(new.get_static_pad("sink"))
            new.get_static_pad("src").link(self.rtp_sinks[kind])
            new.sync_state_with_parent()
            self.branches[kind] = new
            GLib.idle_add(self.dispose_branch, old)   # stop the old one outside this thread
            return Gst.PadProbeReturn.REMOVE

        srcpad.add_probe(Gst.PadProbeType.BLOCK_DOWNSTREAM, on_blocked)
        self.log_event("swap_" + kind, reason)

    def dispose_branch(self, branch):
        branch.set_state(Gst.State.NULL)
        self.pipeline.remove(branch)
        return False

    # ---------- probes ----------
    @rc.safe_probe
    def block_reconfigure(self, _pad, info):
        # A RECONFIGURE event travels upstream when something downstream wants new caps
        # (new codec, new resolution). Stopping it here keeps the device format as it was
        # negotiated at start; videoconvert/videoscale/audioconvert adapt instead.
        if info.get_event().type == Gst.EventType.RECONFIGURE:
            return Gst.PadProbeReturn.DROP
        return Gst.PadProbeReturn.OK

    @rc.safe_probe
    def on_raw_frame(self, _pad, info):
        self.capture_times[info.get_buffer().pts] = rc.wall()
        if len(self.capture_times) > 300:  # keep memory small
            for key in list(self.capture_times)[:100]:
                del self.capture_times[key]
        return Gst.PadProbeReturn.OK

    @rc.safe_probe
    def on_encoded_frame(self, _pad, info):
        # x264enc shifts every output PTS by a constant (GstVideoEncoder "min-pts", so that
        # DTS never becomes negative); vp8enc does not. So: try the PTS as it is, then with
        # the known shift, and if both miss, learn the shift from the oldest frame still
        # waiting (frames leave the encoder in the same order they entered).
        pts = info.get_buffer().pts
        cap = self.capture_times.pop(pts, None)
        if cap is None and self.capture_times:
            if self.pts_shift is not None:
                cap = self.capture_times.pop(pts - self.pts_shift, None)
            if cap is None:
                self.pts_shift = pts - min(self.capture_times)
                cap = self.capture_times.pop(pts - self.pts_shift, None)
        self.encoded_fifo.append(cap)
        return Gst.PadProbeReturn.OK

    @rc.safe_probe
    def on_overlay(self, _pad, _info):
        self.pipeline.get_by_name("clock").set_property("text", "sender " + rc.clock_text())
        return Gst.PadProbeReturn.OK

    @rc.safe_probe
    def on_rtp_out(self, pad, info, kind):
        if pad.get_parent() is not self.branches.get(kind):
            return Gst.PadProbeReturn.OK              # leftovers of a branch that was just swapped out
        for buf in rc.probe_buffers(info):
            self.sent_bytes[kind] += buf.get_size()
            hdr = rc.buffer_rtp_header(buf)
            if hdr:
                self.last_sent_seq[kind] = hdr[2]     # the new branch continues after this number
            if kind != "video":
                continue
            if hdr and hdr[3] != self.last_frame_ts:   # first packet of a new frame
                pt, _m, seq, ts, _ssrc = hdr
                self.last_frame_ts = ts
                cap = self.encoded_fifo.popleft() if self.encoded_fifo else None
                self.frames.row([ts, pt, seq, "%.6f" % cap if cap else "", "%.6f" % rc.wall()])
        return Gst.PadProbeReturn.OK

    # ---------- bus ----------
    def on_message(self, _bus, msg):
        t = msg.type
        if t == Gst.MessageType.ERROR:
            err, dbg = msg.parse_error()
            print("ERROR from %s: %s\n%s" % (msg.src.get_name(), err.message, dbg), flush=True)
            self.log_event("error", err.message)
            self.loop.quit()
        elif t == Gst.MessageType.SEGMENT_DONE:
            # End of the test file: jump back to the start without stopping (endless loop)
            self.pipeline.seek(1.0, Gst.Format.TIME, Gst.SeekFlags.SEGMENT,
                               Gst.SeekType.SET, 0, Gst.SeekType.NONE, 0)
            self.log_event("file_loop", "restart from 0")
        elif t == Gst.MessageType.EOS:
            self.loop.quit()

    # ---------- control commands ----------
    def handle(self, req):
        return rc.run_on_main_loop(GLib, self.apply, req)

    def apply(self, req):
        cmd = req.get("cmd")
        if cmd == "status":
            return {"ok": True, "state": self.state}
        if cmd == "netem":
            return self.apply_netem(req.get("args", ""))
        if cmd == "netlabel":
            # Camera mode on macOS: mac_net.sh applies dummynet itself and only
            # reports the active scenario here, so it ends up in the logs/CSVs.
            self.state["netem"] = req.get("args", "none") or "none"
            self.log_event("netem", self.state["netem"])
            return {"ok": True, "state": self.state}
        if cmd == "quit":
            GLib.timeout_add(200, self.stop)
            return {"ok": True}
        if cmd != "set":
            return {"ok": False, "error": "unknown cmd " + str(cmd)}

        # 1. check EVERYTHING first; the state is only changed when the whole request is valid
        new = {}
        for key, (low, high) in LIMITS.items():
            if key in req:
                try:
                    value = int(req[key])
                except (TypeError, ValueError):
                    return {"ok": False, "error": "%s must be a number" % key, "state": self.state}
                if not low <= value <= high:
                    return {"ok": False, "error": "%s must be between %d and %d" % (key, low, high),
                            "state": self.state}
                new[key] = value
        for key, allowed in (("video_codec", rc.VIDEO_CODECS), ("audio_codec", rc.AUDIO_CODECS)):
            if key in req:
                if req[key] not in allowed:
                    return {"ok": False, "error": "%s must be one of %s" % (key, list(allowed)),
                            "state": self.state}
                new[key] = req[key]
        audio_codec_after = new.get("audio_codec", self.state["audio_codec"])
        if "audio_bitrate" in new and audio_codec_after != "opus":
            return {"ok": False, "error": "PCMU has a fixed 64 kbit/s bitrate", "state": self.state}

        # 2. apply
        changed = list(new)
        s = self.state
        s.update(new)

        if {"width", "height", "fps"} & set(changed):
            # New caps -> videoscale/videorate renegotiate, encoder restarts with new SPS/PPS
            self.pipeline.get_by_name("vcaps").set_property(
                "caps", Gst.Caps.from_string(self.video_caps()))
        if "video_codec" in changed:
            self.swap_branch("video", "codec -> %s" % s["video_codec"])
        elif "video_bitrate" in changed:
            if s["video_codec"] == "h264":
                self.branches["video"].get_by_name("enc").set_property("bitrate", s["video_bitrate"])
            else:
                self.swap_branch("video", "vp8 bitrate -> %d (vp8enc needs a new instance)"
                                 % s["video_bitrate"])
        if "audio_codec" in changed:
            self.swap_branch("audio", "codec -> %s" % s["audio_codec"])
        elif "audio_bitrate" in changed:
            self.branches["audio"].get_by_name("enc").set_property(
                "bitrate", s["audio_bitrate"] * 1000)          # Opus (checked above)
        self.log_event("set", " ".join("%s=%s" % (k, s[k]) for k in changed))
        return {"ok": True, "state": s}

    def apply_netem(self, args):
        """Network emulation on the sender's outgoing interface (needs Linux + NET_ADMIN)."""
        if args in ("", "none", "clear"):
            cmd = ["tc", "qdisc", "del", "dev", "eth0", "root"]
        else:
            cmd = ["tc", "qdisc", "replace", "dev", "eth0", "root", "netem"] + args.split()
        try:
            res = subprocess.run(cmd, capture_output=True, text=True)
        except FileNotFoundError:
            return {"ok": False, "error": ("tc/netem does not exist on macOS. In camera mode use a second terminal: "
                                      "./scripts/mac_net.sh loss 5   (or delay / rate / jitter / clear)")}
        if res.returncode != 0 and "del" not in cmd:
            return {"ok": False, "error": res.stderr.strip()}
        self.state["netem"] = args or "none"
        self.log_event("netem", self.state["netem"])
        return {"ok": True, "state": self.state}

    # ---------- periodic stats ----------
    def on_stats_timer(self):
        s = self.state
        v = self.sent_bytes["video"] * 8 / 1000.0
        a = self.sent_bytes["audio"] * 8 / 1000.0
        self.sent_bytes = {"video": 0, "audio": 0}
        self.stats.row(["%.3f" % rc.wall(), "%.1f" % self.cpu.percent(), "%.1f" % v, "%.1f" % a,
                        s["video_codec"], s["video_bitrate"], s["width"], s["height"], s["fps"],
                        s["audio_codec"], s["audio_bitrate"], '"%s"' % s["netem"]])
        return True

    def log_event(self, event, detail):
        self.events.row(["%.6f" % rc.wall(), event, '"%s"' % detail])
        print("[sender] %s %s" % (event, detail), flush=True)

    # ---------- run ----------
    def run(self):
        self.loop = GLib.MainLoop()
        rc.serve_control(self.args.control_port, self.handle)
        if self.args.source == "file":
            # Pause first, then a SEGMENT seek, so the file can loop forever
            self.pipeline.set_state(Gst.State.PAUSED)
            self.pipeline.get_state(10 * Gst.SECOND)
            self.pipeline.seek(1.0, Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.SEGMENT,
                               Gst.SeekType.SET, 0, Gst.SeekType.NONE, 0)
        self.pipeline.set_state(Gst.State.PLAYING)
        GLib.timeout_add(1000, self.on_stats_timer)
        rc.add_signal_handler(GLib, signal.SIGTERM, self.stop)
        rc.add_signal_handler(GLib, signal.SIGINT, self.stop)
        self.log_event("start", " ".join("%s=%s" % kv for kv in self.state.items()))
        try:
            self.loop.run()
        except KeyboardInterrupt:
            pass
        self.stop()

    def stop(self):
        if getattr(self, "stopped", False):
            return False
        self.stopped = True
        if self.state["netem"] != "none":
            self.apply_netem("clear")
        self.pipeline.set_state(Gst.State.NULL)
        self.log_event("stop", "")
        if self.loop.is_running():
            self.loop.quit()
        return False


def main():
    p = argparse.ArgumentParser(description="RTP audio/video sender")
    p.add_argument("--host", default="host.docker.internal", help="receiver address")
    p.add_argument("--source", choices=["file", "camera", "test"], default="file")
    p.add_argument("--file", default="/work/media/test_720p30.mp4")
    p.add_argument("--out", default="/work/04_results/live", help="folder for CSV logs")
    p.add_argument("--control-port", type=int, default=rc.SENDER_CONTROL)
    p.add_argument("--video-codec", choices=list(rc.VIDEO_CODECS), default="h264")
    p.add_argument("--video-bitrate", type=int, default=1000, help="kbit/s")
    p.add_argument("--width", type=int, default=640)
    p.add_argument("--height", type=int, default=480)
    p.add_argument("--fps", type=int, default=30)
    p.add_argument("--audio-codec", choices=list(rc.AUDIO_CODECS), default="opus")
    p.add_argument("--audio-bitrate", type=int, default=64, help="kbit/s (Opus only)")
    p.add_argument("--no-overlay", action="store_true", help="do not draw the sender clock")
    p.add_argument("--srtp", action="store_true", help="encrypt and authenticate with SRTP")
    args = p.parse_args()
    sender = Sender(args)
    rc.start_main(Gst, sender.run)


if __name__ == "__main__":
    main()
