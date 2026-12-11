#!/usr/bin/env python3
"""
RTP receiver (runs on the Mac).
- Receives two independent RTP sessions (video 5000, audio 5002) plus RTCP, sends RTCP RR back.
- Jitter buffer (rtpbin latency) can be set at start (--buffer) and changed live (control TCP 6001).
- The decoder is chosen from the RTP Payload Type, so codec switches need no restart (trap X1).
- Shows live statistics on the video and in the terminal; logs them to CSV every 0.5 s.
- Records the received audio (WAV) and video (MKV) so they can be played afterwards.

Pipeline overview:
  udpsrc 5000 -> rtpbin(session 0: jitterbuffer -> pt demux) -> [depay -> decoder -> scale] -> funnel
       -> tee -> stats overlay -> window        (display)
              -> videorate -> x264enc -> MKV    (recording)
  udpsrc 5002 -> rtpbin(session 1) -> [depay -> decoder -> resample] -> funnel -> tee -> speakers / WAV
"""
import argparse
import os
import signal
import sys

import gi
gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rtp_common as rc  # noqa: E402

Gst.init(None)

DISPLAY_W, DISPLAY_H = 1280, 720
VIDEO_CHAIN = {
    96: "rtph264depay ! avdec_h264 name=dec",
    97: "rtpvp8depay ! vp8dec name=dec",
}
AUDIO_CHAIN = {
    111: "rtpopusdepay ! opusdec name=dec",
    0: "rtppcmudepay ! mulawdec name=dec",
}
# A pipeline description may not end with bare caps, so the last step is an explicit capsfilter.
# Every decoder chain ends with the SAME caps, so all chains can feed one funnel.
VIDEO_TAIL = ('! videoconvert ! videoscale add-borders=true '
              '! capsfilter caps="video/x-raw,format=I420,width=%d,height=%d,pixel-aspect-ratio=1/1"'
              % (DISPLAY_W, DISPLAY_H))
AUDIO_TAIL = ('! audioconvert ! audioresample '
              '! capsfilter caps="audio/x-raw,format=S16LE,rate=48000,channels=2"')
UNDERFLOW_GAP = {"video": 0.20, "audio": 0.10}   # seconds without playout = one underflow


class StreamStats:
    """Arrival / playout bookkeeping for one RTP session (video or audio)."""

    def __init__(self, kind):
        self.kind = kind
        self.reset()

    def reset(self):
        self.pt = None
        self.received = 0
        self.first_ext = None
        self.max_ext = None
        self.cycles = 0
        self.last_seq = None
        self.reordered = 0
        self.duplicates = 0
        self.seen = set()            # recent extended sequence numbers (to spot duplicates)
        self.jitter = 0.0           # seconds, RFC 3550 running estimate
        self.prev_transit = None
        self.bytes = 0               # since the last stats tick
        self.last_arrival_ts = None
        self.last_arrival_wall = 0.0
        self.last_playout_ts = None
        self.last_playout_wall = None
        self.underflows = 0
        self.in_gap = False
        self.frames_shown = 0        # since the last stats tick (video)
        self.wait_ms = 0.0           # how long the newest released data waits until playout
        self.arrivals = {}           # rtp ts -> arrival wall time (video, for latency)

    def clock(self):
        return rc.PT_INFO[self.pt]["clock"] if self.pt in rc.PT_INFO else 90000

    def on_arrival(self, hdr, size, now):
        pt, _m, seq, ts, _ssrc = hdr
        if pt != self.pt:
            self.pt = pt
            self.prev_transit = None        # new clock rate: restart the jitter estimate
        self.bytes += size
        # extended sequence number (handles the wrap 65535 -> 0, also for late packets)
        ext = rc.extend_seq(seq, self.max_ext)
        if ext in self.seen:
            self.duplicates += 1                # same packet twice: not a new packet
            return
        self.seen.add(ext)
        if len(self.seen) > 5000:              # keep only recent numbers
            self.seen = {x for x in self.seen if x > ext - 2500}
        self.received += 1
        if self.first_ext is None:
            self.first_ext = self.max_ext = ext
        elif ext > self.max_ext:
            self.max_ext = ext
        else:
            self.reordered += 1
            self.first_ext = min(self.first_ext, ext)
        self.last_seq = seq
        # RFC 3550 interarrival jitter: J += (|D| - J) / 16, with D in seconds
        transit = now - ts / float(self.clock())
        if self.prev_transit is not None:
            d = abs(transit - self.prev_transit)
            if d < 10:                        # ignore timestamp jumps (codec switch)
                self.jitter += (d - self.jitter) / 16.0
        self.prev_transit = transit
        self.last_arrival_ts = ts
        self.last_arrival_wall = now
        if self.kind == "video" and ts not in self.arrivals:
            self.arrivals[ts] = now
            if len(self.arrivals) > 600:
                for key in list(self.arrivals)[:200]:
                    del self.arrivals[key]

    def on_playout(self, ts, now):
        self.last_playout_ts = ts
        self.last_playout_wall = now
        self.in_gap = False

    def check_underflow(self, now):
        """Buffer ran empty: stream is alive (packets arriving) but nothing was played for a while."""
        if self.last_playout_wall is None or now - self.last_arrival_wall > 1.0:
            return
        if now - self.last_playout_wall > UNDERFLOW_GAP[self.kind] and not self.in_gap:
            self.underflows += 1
            self.in_gap = True

    def expected(self):
        return 0 if self.first_ext is None else self.max_ext - self.first_ext + 1

    def lost(self):
        return max(0, self.expected() - self.received)

    def loss_percent(self):
        exp = self.expected()
        return 100.0 * self.lost() / exp if exp else 0.0

    def buffer_ms(self):
        """Playout buffer occupancy: how long the newest data still waits before it is played.
        (rtpjitterbuffer passes in-order packets on at once; the waiting happens at the sink,
        which plays each buffer at PTS + pipeline latency. So: wait = PTS + latency - now.)"""
        return max(0.0, self.wait_ms)


class Receiver:
    def __init__(self, args):
        self.args = args
        self.buffer_ms_setting = args.buffer
        os.makedirs(args.out, exist_ok=True)
        self.stats = {"video": StreamStats("video"), "audio": StreamStats("audio")}
        self.jitterbuffers = {}      # session id -> rtpjitterbuffer element
        self.cpu = rc.CpuMeter()
        self.overlay_text = "waiting for RTP..."
        self.tick = 0
        self.events = rc.CsvLog(os.path.join(args.out, "receiver_events.csv"),
                                ["wall", "event", "detail"])
        self.frames = rc.CsvLog(os.path.join(args.out, "receiver_frames.csv"),
                                ["rtp_ts", "pt", "arrival_wall", "release_wall", "playout_wait_ms"])
        self.latency_ns = args.buffer * 1000000   # pipeline latency, refreshed by the stats timer
        self.csv = rc.CsvLog(os.path.join(args.out, "receiver_stats.csv"), [
            "wall", "buffer_setting_ms",
            "v_pt", "v_codec", "v_width", "v_height", "v_fps", "v_kbps", "v_received", "v_lost",
            "v_loss_pct", "v_jitter_ms", "v_late", "v_reordered", "v_buffer_ms", "v_underflows",
            "a_pt", "a_codec", "a_kbps", "a_received", "a_lost", "a_loss_pct", "a_jitter_ms",
            "a_late", "a_buffer_ms", "a_underflows", "cpu_percent"])
        self.srtp_counts = {}        # (session, "in"/"out") -> packets before/after srtpdec
        self.build_pipeline()

    # ---------- building ----------
    def build_pipeline(self):
        a = self.args
        rec_v = os.path.join(a.out, "rec_video.mkv")
        rec_a = os.path.join(a.out, "rec_audio.wav")
        desc = (
            "rtpbin name=rtpbin latency=%d " % self.buffer_ms_setting
            + self.network_description()
            # video: display + recording
            + "funnel name=vfunnel ! tee name=vtee "
            # The display queue must hold more than the playout delay (~0.3 s of frames wait for
            # their show time). A tiny leaky queue threw most frames away (only ~4 fps were shown).
            + "vtee. ! queue max-size-buffers=0 max-size-bytes=0 max-size-time=2000000000 "
            + '! textoverlay name=stats valignment=top halignment=left line-alignment=left font-desc="Menlo 9" '
            + "shaded-background=true ! videoconvert ! autovideosink name=vsink "
            + "vtee. ! queue max-size-time=3000000000 ! videorate ! video/x-raw,framerate=30/1 "
            + "! videoconvert ! x264enc tune=zerolatency speed-preset=ultrafast bitrate=3000 "
            + "key-int-max=60 ! h264parse ! matroskamux ! filesink location=\"%s\" " % rec_v
            # audio: speakers + recording
            + "funnel name=afunnel ! tee name=atee "
            # osxaudiosink with a smaller device buffer (80 ms instead of the 200 ms default),
            # so the jitter-buffer setting is the main part of the playout delay
            + "atee. ! queue ! osxaudiosink name=asink buffer-time=80000 latency-time=20000 "
            + "atee. ! queue ! wavenc ! filesink location=\"%s\" " % rec_a
        )
        self.pipeline = Gst.parse_launch(desc)
        self.rtpbin = self.pipeline.get_by_name("rtpbin")
        if a.srtp:
            for session, name in ((0, "srtpdec0"), (1, "srtpdec1")):
                dec = self.pipeline.get_by_name(name)
                dec.connect("request-key", self.on_request_key)
                # count packets before and after the SRTP check: the difference = rejected packets
                dec.get_static_pad("rtp_sink").add_probe(
                    Gst.PadProbeType.BUFFER | Gst.PadProbeType.BUFFER_LIST, self.on_srtp_count, (session, "in"))
                dec.get_static_pad("rtp_src").add_probe(
                    Gst.PadProbeType.BUFFER | Gst.PadProbeType.BUFFER_LIST, self.on_srtp_count, (session, "out"))
            self.log_event("srtp", "on (AES-128-ICM + HMAC-SHA1-80)")
        self.rtpbin.connect("request-pt-map", self.on_request_pt_map)
        self.rtpbin.connect("pad-added", self.on_pad_added)
        self.rtpbin.connect("new-jitterbuffer", self.on_new_jitterbuffer)

        overlay = self.pipeline.get_by_name("stats")
        overlay.get_static_pad("video_sink").add_probe(Gst.PadProbeType.BUFFER, self.on_display_frame)
        self.decoders = {}           # (kind) -> latest decoder element (for resolution)

        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self.on_message)

    def network_description(self):
        """UDP into rtpbin. With --srtp an srtpdec checks and decrypts every packet first."""
        a = self.args
        rr_out = "udpsink host=%s port=%d sync=false async=false " 
        if not a.srtp:
            return ('udpsrc port=%d caps="application/x-rtp,media=video" ! rtpbin.recv_rtp_sink_0 ' % rc.VIDEO_RTP
                    + "udpsrc port=%d ! rtpbin.recv_rtcp_sink_0 " % rc.VIDEO_RTCP
                    + "rtpbin.send_rtcp_src_0 ! " + rr_out % (a.sender_host, rc.VIDEO_RR)
                    + 'udpsrc port=%d caps="application/x-rtp,media=audio" ! rtpbin.recv_rtp_sink_1 ' % rc.AUDIO_RTP
                    + "udpsrc port=%d ! rtpbin.recv_rtcp_sink_1 " % rc.AUDIO_RTCP
                    + "rtpbin.send_rtcp_src_1 ! " + rr_out % (a.sender_host, rc.AUDIO_RR))
        # SRTP: the key for each stream comes with the caps (our SSRCs are fixed and known).
        # A packet whose authentication tag does not match is dropped inside srtpdec,
        # so a forged packet never reaches the jitter buffer.
        desc = ""
        for session, kind, ssrc, rtp_port, rtcp_port in (
                (0, "video", rc.VIDEO_SSRC, rc.VIDEO_RTP, rc.VIDEO_RTCP),
                (1, "audio", rc.AUDIO_SSRC, rc.AUDIO_RTP, rc.AUDIO_RTCP)):
            dec = "srtpdec%d" % session
            desc += ('udpsrc port=%d caps="%s,media=%s" ! %s.rtp_sink '
                     % (rtp_port, rc.srtp_key_caps("srtp", ssrc), kind, dec)
                     + "srtpdec name=%s %s.rtp_src ! rtpbin.recv_rtp_sink_%d " % (dec, dec, session)
                     + 'udpsrc port=%d caps="%s" ! %s.rtcp_sink ' % (rtcp_port, rc.srtp_key_caps("srtcp", ssrc), dec)
                     + "%s.rtcp_src ! rtpbin.recv_rtcp_sink_%d " % (dec, session))
        # our own receiver reports are encrypted too
        desc += (rc.srtpenc_description("rrenc")
                 + "rtpbin.send_rtcp_src_0 ! rrenc.rtcp_sink_0 rrenc.rtcp_src_0 ! " + rr_out % (a.sender_host, rc.VIDEO_RR)
                 + "rtpbin.send_rtcp_src_1 ! rrenc.rtcp_sink_1 rrenc.rtcp_src_1 ! " + rr_out % (a.sender_host, rc.AUDIO_RR))
        return desc

    @rc.safe_probe
    def on_srtp_count(self, _pad, info, where):
        n = len(rc.probe_buffers(info))
        self.srtp_counts[where] = self.srtp_counts.get(where, 0) + n
        return Gst.PadProbeReturn.OK

    def security_status(self):
        """Counters for the security experiment (cumulative since start, never reset)."""
        out = {}
        for session, kind in ((0, "video"), (1, "audio")):
            d = {}
            jb = self.jitterbuffers.get(session)
            if jb is not None:
                st = jb.get_property("stats")
                # a duplicate = a second packet with a sequence number the buffer already has
                d["jb_duplicates"] = st.get_value("num-duplicates")
                d["jb_pushed"] = st.get_value("num-pushed")
            if self.args.srtp:
                d["srtp_in"] = self.srtp_counts.get((session, "in"), 0)
                d["srtp_out"] = self.srtp_counts.get((session, "out"), 0)
                d["srtp_rejected"] = d["srtp_in"] - d["srtp_out"]
            out[kind] = d
        return out

    def on_request_key(self, _srtpdec, ssrc):
        """Only called for an SSRC we have no key for: give the same pre-shared key."""
        self.log_event("srtp_key_request", "ssrc=0x%08x" % ssrc)
        return Gst.Caps.from_string(rc.srtp_key_caps("srtp", ssrc))

    # ---------- rtpbin callbacks ----------
    def on_request_pt_map(self, _rtpbin, _session, pt):
        """rtpbin asks what a payload type means (our shared table plays the role of SDP)."""
        if pt in rc.PT_INFO:
            return Gst.Caps.from_string(rc.pt_caps_string(pt))
        self.log_event("unknown_pt", str(pt))
        return None

    def on_new_jitterbuffer(self, _rtpbin, jitterbuffer, session, ssrc):
        kind = "video" if session == 0 else "audio"
        self.jitterbuffers[session] = jitterbuffer
        jitterbuffer.get_static_pad("sink").add_probe(
            Gst.PadProbeType.BUFFER | Gst.PadProbeType.BUFFER_LIST, self.on_jb_in, kind)
        jitterbuffer.get_static_pad("src").add_probe(
            Gst.PadProbeType.BUFFER | Gst.PadProbeType.BUFFER_LIST, self.on_jb_out, kind)
        self.log_event("new_stream", "%s ssrc=0x%08x" % (kind, ssrc))

    def on_pad_added(self, _rtpbin, pad):
        name = pad.get_name()                     # recv_rtp_src_<session>_<ssrc>_<pt>
        if not name.startswith("recv_rtp_src_"):
            return
        session, ssrc, pt = (int(x) for x in name.split("_")[3:6])
        kind = "video" if session == 0 else "audio"
        chains = VIDEO_CHAIN if kind == "video" else AUDIO_CHAIN
        if pt not in chains:
            self.log_event("no_decoder", "pt=%d" % pt)
            return
        tail = VIDEO_TAIL if kind == "video" else AUDIO_TAIL
        chain = Gst.parse_bin_from_description(chains[pt] + " " + tail, True)
        self.pipeline.add(chain)
        chain.sync_state_with_parent()            # running BEFORE data arrives
        funnel = self.pipeline.get_by_name("vfunnel" if kind == "video" else "afunnel")
        chain.get_static_pad("src").link(funnel.request_pad_simple("sink_%u"))
        pad.link(chain.get_static_pad("sink"))
        self.decoders[kind] = chain.get_by_name("dec")
        self.log_event("decoder", "%s PT=%d (%s) ssrc=0x%08x -> new decoder chain"
                       % (kind, pt, rc.PT_INFO[pt]["name"], ssrc))

    # ---------- probes ----------
    @rc.safe_probe
    def on_jb_in(self, _pad, info, kind):
        now = rc.wall()
        for buf in rc.probe_buffers(info):
            hdr = rc.buffer_rtp_header(buf)
            if hdr:
                self.stats[kind].on_arrival(hdr, buf.get_size(), now)
        return Gst.PadProbeReturn.OK

    def playout_wait_ms(self, buf):
        """Time until the sink plays this buffer: PTS + pipeline latency - current running time."""
        clock = self.pipeline.get_clock()
        if clock is None or buf.pts == Gst.CLOCK_TIME_NONE:
            return 0.0
        running_now = clock.get_time() - self.pipeline.get_base_time()
        return (buf.pts + self.latency_ns - running_now) / 1e6

    @rc.safe_probe
    def on_jb_out(self, _pad, info, kind):
        now = rc.wall()
        st = self.stats[kind]
        for buf in rc.probe_buffers(info):
            hdr = rc.buffer_rtp_header(buf)
            if not hdr:
                continue
            ts = hdr[3]
            if ts != st.last_playout_ts:                       # first packet of a frame leaves
                st.wait_ms = self.playout_wait_ms(buf)
                if kind == "video":
                    arrival = st.arrivals.get(ts)
                    self.frames.row([ts, hdr[0], "%.6f" % arrival if arrival else "",
                                     "%.6f" % now, "%.1f" % st.wait_ms])
            st.on_playout(ts, now)
        return Gst.PadProbeReturn.OK

    @rc.safe_probe
    def on_display_frame(self, _pad, _info):
        # Only count here. Re-drawing the text on every frame cost so much time that the
        # display queue dropped frames (only ~5 fps were shown), so the text is updated twice a second.
        self.stats["video"].frames_shown += 1
        return Gst.PadProbeReturn.OK

    # ---------- periodic statistics ----------
    def jb_stat(self, session, field):
        jb = self.jitterbuffers.get(session)
        if jb is None:
            return 0
        try:
            return jb.get_property("stats").get_value(field)
        except Exception:
            return 0

    def resolution(self):
        dec = self.decoders.get("video")
        if dec is None:
            return 0, 0
        caps = dec.get_static_pad("src").get_current_caps()
        if caps is None:
            return 0, 0
        s = caps.get_structure(0)
        return s.get_value("width"), s.get_value("height")

    def on_stats_timer(self):
        period = 0.5
        now = rc.wall()
        query = Gst.Query.new_latency()
        if self.pipeline.query(query):
            self.latency_ns = query.parse_latency()[1]
        v, a = self.stats["video"], self.stats["audio"]
        for st in (v, a):
            st.check_underflow(now)
        w, h = self.resolution()
        fps = v.frames_shown / period
        v_kbps, a_kbps = v.bytes * 8 / period / 1000, a.bytes * 8 / period / 1000
        v.frames_shown = v.bytes = a.bytes = 0
        v_late, a_late = self.jb_stat(0, "num-late"), self.jb_stat(1, "num-late")
        name = lambda st: rc.PT_INFO[st.pt]["name"] if st.pt in rc.PT_INFO else "-"
        cpu = self.cpu.percent()

        self.csv.row(["%.3f" % now, self.buffer_ms_setting,
                      v.pt, name(v), w, h, "%.1f" % fps, "%.1f" % v_kbps, v.received, v.lost(),
                      "%.3f" % v.loss_percent(), "%.2f" % (v.jitter * 1000), v_late, v.reordered,
                      "%.1f" % v.buffer_ms(), v.underflows,
                      a.pt, name(a), "%.1f" % a_kbps, a.received, a.lost(), "%.3f" % a.loss_percent(),
                      "%.2f" % (a.jitter * 1000), a_late, "%.1f" % a.buffer_ms(), a.underflows,
                      "%.1f" % cpu])

        self.overlay_text = (
            "VIDEO %-4s PT%-3s %4dx%-4d %4.1f fps %5.0f kbps\n"
            "      loss %5.2f%% (%d)  jitter %5.1f ms  late %d  reorder %d\n"
            "AUDIO %-4s PT%-3s %5.0f kbps  loss %5.2f%%  jitter %5.1f ms\n"
            "BUFFER %d ms | playout wait: video %4.0f ms audio %4.0f ms | underflow v%d a%d"
            % (name(v), v.pt, w, h, fps, v_kbps, v.loss_percent(), v.lost(), v.jitter * 1000,
               v_late, v.reordered, name(a), a.pt, a_kbps, a.loss_percent(), a.jitter * 1000,
               self.buffer_ms_setting, v.buffer_ms(), a.buffer_ms(), v.underflows, a.underflows))
        # Draw the new text on the video (twice a second is enough and keeps playback smooth)
        self.pipeline.get_by_name("stats").set_property("text", self.overlay_text)
        self.tick += 1
        if self.tick % 4 == 0:   # terminal line every 2 s
            print("[receiver] " + self.overlay_text.replace("\n", " | "), flush=True)
        return True

    # ---------- control commands ----------
    def handle(self, req):
        return rc.run_on_main_loop(GLib, self.apply, req)

    def apply(self, req):
        cmd = req.get("cmd")
        if cmd == "status":
            v, a = self.stats["video"], self.stats["audio"]
            return {"ok": True, "buffer_ms": self.buffer_ms_setting,
                    "video": {"pt": v.pt, "loss_pct": round(v.loss_percent(), 3),
                              "jitter_ms": round(v.jitter * 1000, 2), "underflows": v.underflows},
                    "audio": {"pt": a.pt, "loss_pct": round(a.loss_percent(), 3),
                              "jitter_ms": round(a.jitter * 1000, 2), "underflows": a.underflows},
                    "security": self.security_status()}
        if cmd == "set" and "buffer" in req:
            try:
                ms = int(req["buffer"])
            except (TypeError, ValueError):
                return {"ok": False, "error": "buffer must be a number (ms)"}
            if not 0 <= ms <= 5000:
                return {"ok": False, "error": "buffer must be between 0 and 5000 ms"}
            self.buffer_ms_setting = ms
            self.rtpbin.set_property("latency", ms)          # for streams created later
            for jb in self.jitterbuffers.values():            # for running streams, live
                jb.set_property("latency", ms)
            self.log_event("buffer", "%d ms" % ms)
            return {"ok": True, "buffer_ms": ms}
        if cmd == "reset":
            for st in self.stats.values():
                pt = st.pt
                st.reset()
                st.pt = pt
            self.log_event("reset", "counters cleared")
            return {"ok": True}
        if cmd == "quit":
            GLib.idle_add(self.stop)
            return {"ok": True}
        return {"ok": False, "error": "unknown request %s" % req}

    def log_event(self, event, detail):
        self.events.row(["%.6f" % rc.wall(), event, '"%s"' % detail])
        print("[receiver] %s %s" % (event, detail), flush=True)

    # ---------- bus / run / stop ----------
    def on_message(self, _bus, msg):
        if msg.type == Gst.MessageType.ERROR:
            err, dbg = msg.parse_error()
            print("ERROR from %s: %s\n%s" % (msg.src.get_name(), err.message, dbg), flush=True)
            self.log_event("error", err.message)
        elif msg.type == Gst.MessageType.EOS:
            self.finish()

    def stop(self):
        """Send EOS so the MKV and WAV files are closed properly (playable), then shut down."""
        if getattr(self, "stopping", False):
            return False
        self.stopping = True
        self.log_event("stop", "sending EOS to finish recordings")
        self.pipeline.send_event(Gst.Event.new_eos())
        GLib.timeout_add_seconds(5, self.finish)      # safety net
        return False

    def finish(self):
        self.pipeline.set_state(Gst.State.NULL)
        if self.loop.is_running():
            self.loop.quit()
        return False

    def on_signal(self):
        self.stop()
        return False

    def run(self):
        self.loop = GLib.MainLoop()
        rc.serve_control(self.args.control_port, self.handle)
        rc.add_signal_handler(GLib, signal.SIGINT, self.on_signal)
        rc.add_signal_handler(GLib, signal.SIGTERM, self.on_signal)
        self.pipeline.set_state(Gst.State.PLAYING)
        GLib.timeout_add(500, self.on_stats_timer)
        self.log_event("start", "buffer=%d ms, out=%s" % (self.buffer_ms_setting, self.args.out))
        self.loop.run()
        self.log_event("stopped", "")


def main():
    p = argparse.ArgumentParser(description="RTP audio/video receiver")
    p.add_argument("--sender-host", default="127.0.0.1", help="where RTCP receiver reports go")
    p.add_argument("--buffer", type=int, default=100, help="jitter buffer in ms")
    p.add_argument("--out", default=os.path.expanduser("~/rtp-project/04_results/live"))
    p.add_argument("--control-port", type=int, default=rc.RECEIVER_CONTROL)
    p.add_argument("--srtp", action="store_true", help="expect SRTP (drop packets that fail authentication)")
    args = p.parse_args()
    receiver = Receiver(args)
    rc.start_main(Gst, receiver.run)


if __name__ == "__main__":
    main()
