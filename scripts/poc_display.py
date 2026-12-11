#!/usr/bin/env python3
"""
P3a proof of concept: how can a Python receiver show video on macOS?
(T9 showed that a plain GLib main loop opens no window on macOS.)

  python3 poc_display.py macos-main   -> try Gst.macos_main (Cocoa app on the main thread)
  python3 poc_display.py shm-writer   -> Python writes raw video into shared memory (shmsink);
                                         a separate gst-launch window reads it (shmsrc)
"""
import sys

import gi
gi.require_version("Gst", "1.0")
from gi.repository import Gst, GLib

Gst.init(None)


def run_pipeline(description, seconds):
    """Run a pipeline until EOS, error or timeout; return a short status string."""
    pipe = Gst.parse_launch(description)
    loop = GLib.MainLoop()
    status = {"msg": "timeout"}

    def on_message(_bus, msg):
        if msg.type == Gst.MessageType.EOS:
            status["msg"] = "EOS"
            loop.quit()
        elif msg.type == Gst.MessageType.ERROR:
            status["msg"] = "ERROR " + msg.parse_error()[0].message
            loop.quit()

    bus = pipe.get_bus()
    bus.add_signal_watch()
    bus.connect("message", on_message)
    GLib.timeout_add_seconds(seconds, loop.quit)
    pipe.set_state(Gst.State.PLAYING)
    loop.run()
    pipe.set_state(Gst.State.NULL)
    return status["msg"]


def try_macos_main():
    if not hasattr(Gst, "macos_main"):
        print("RESULT macos_main: NOT AVAILABLE in this PyGObject/GStreamer")
        return

    def app_main(*_args):
        msg = run_pipeline(
            "videotestsrc num-buffers=150 pattern=ball "
            "! video/x-raw,width=320,height=240,framerate=30/1 ! autovideosink", 10)
        print("RESULT macos_main pipeline:", msg)
        return 0

    # The binding signature can differ between versions, so try the common forms.
    for call in (lambda: Gst.macos_main(app_main, sys.argv),
                 lambda: Gst.macos_main(app_main, sys.argv, None),
                 lambda: Gst.macos_main(app_main, len(sys.argv), sys.argv, None)):
        try:
            call()
            return
        except TypeError as err:
            last = err
    print("RESULT macos_main: could not call it:", last)


def shm_writer():
    msg = run_pipeline(
        "videotestsrc is-live=true num-buffers=180 pattern=ball "
        "! video/x-raw,format=I420,width=640,height=480,framerate=30/1 "
        "! shmsink socket-path=/tmp/rtp_display shm-size=20000000 "
        "wait-for-connection=false sync=true", 12)
    print("RESULT shm writer:", msg)


if __name__ == "__main__":
    if sys.argv[1] == "macos-main":
        try_macos_main()
    elif sys.argv[1] == "shm-writer":
        shm_writer()
