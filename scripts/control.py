#!/usr/bin/env python3
"""
Control panel: the user picks settings from a menu; each choice is sent as one JSON
command to the running sender (TCP 6000) or receiver (TCP 6001). Nothing is restarted.

Usage:  python3 control.py            (menu)
        python3 control.py --send sender '{"cmd":"set","video_bitrate":2000}'   (one command, for scripts)
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rtp_common as rc  # noqa: E402

HOST = "127.0.0.1"
PORTS = {"sender": rc.SENDER_CONTROL, "receiver": rc.RECEIVER_CONTROL}

# The values the project asks for (Persian spec p3-p6, English report C-E)
NETWORK_SCENARIOS = [
    ("normal network (clear)", "clear"),
    ("delay 50 ms", "delay 50ms"),
    ("delay 100 ms", "delay 100ms"),
    ("delay 200 ms", "delay 200ms"),
    ("jitter 10 ms (base delay 50 ms)", "delay 50ms 10ms"),
    ("jitter 30 ms (base delay 50 ms)", "delay 50ms 30ms"),
    ("jitter 50 ms (base delay 50 ms)", "delay 50ms 50ms"),
    ("loss 1 %", "loss 1%"),
    ("loss 2 %", "loss 2%"),
    ("loss 5 %", "loss 5%"),
    ("bandwidth 1 Mbit/s", "rate 1mbit"),
    ("bandwidth 2 Mbit/s", "rate 2mbit"),
    ("bandwidth 5 Mbit/s", "rate 5mbit"),
    ("reordering 25 %", "delay 10ms reorder 25% 50%"),
]

MENU = [
    ("Video bitrate", "sender", "video_bitrate", [500, 1000, 2000, 4000], "kbit/s"),
    ("Resolution", "sender", "resolution", ["640x480", "1280x720"], ""),
    ("Frame rate", "sender", "fps", [15, 30], "fps"),
    ("Audio bitrate (Opus)", "sender", "audio_bitrate", [32, 64, 128], "kbit/s"),
    ("Video codec", "sender", "video_codec", ["h264", "vp8"], ""),
    ("Audio codec", "sender", "audio_codec", ["opus", "pcmu"], ""),
    ("Jitter buffer", "receiver", "buffer", [20, 50, 100, 200, 500], "ms"),
]


def send(target, request):
    reply = rc.send_control(HOST, PORTS[target], request)
    return reply


def show(reply):
    if reply.get("ok"):
        print("  OK", json.dumps(reply.get("state", reply), ensure_ascii=False))
    else:
        print("  FAILED:", reply.get("error"))


def choose(title, options, unit=""):
    print("\n  %s:" % title)
    for i, opt in enumerate(options, 1):
        print("    %d) %s %s" % (i, opt, unit))
    pick = input("  choice (Enter = cancel): ").strip()
    if not pick.isdigit() or not 1 <= int(pick) <= len(options):
        return None
    return options[int(pick) - 1]


def menu():
    while True:
        print("\n================ RTP control panel ================")
        for i, (title, target, _k, _o, _u) in enumerate(MENU, 1):
            print("  %d) %-22s (%s)" % (i, title, target))
        print("  8) Network scenario      (netem on the sender)")
        print("  9) Status of sender and receiver")
        print("  r) Reset receiver counters")
        print("  0) Quit (stops sender and receiver, closes recordings)")
        try:
            pick = input("> ").strip().lower()
        except (KeyboardInterrupt, EOFError):
            # Ctrl+C / Ctrl+D behaves like "0": stop sender and receiver cleanly,
            # so the recordings are closed properly instead of being left half-written.
            print("\n  Ctrl+C -> quitting cleanly")
            pick = "0"

        if pick == "0":
            show(send("receiver", {"cmd": "quit"}))
            show(send("sender", {"cmd": "quit"}))
            return
        if pick == "9":
            show(send("sender", {"cmd": "status"}))
            show(send("receiver", {"cmd": "status"}))
            continue
        if pick == "r":
            show(send("receiver", {"cmd": "reset"}))
            continue
        if pick == "8":
            names = [n for n, _ in NETWORK_SCENARIOS]
            name = choose("Network scenario", names)
            if name:
                args = dict(NETWORK_SCENARIOS)[name]
                show(send("sender", {"cmd": "netem", "args": args}))
            continue
        if pick.isdigit() and 1 <= int(pick) <= len(MENU):
            title, target, key, options, unit = MENU[int(pick) - 1]
            value = choose(title, options, unit)
            if value is None:
                continue
            if key == "resolution":
                w, h = (int(x) for x in value.split("x"))
                request = {"cmd": "set", "width": w, "height": h}
            else:
                request = {"cmd": "set", key: value}
            print("  sending to %s: %s" % (target, json.dumps(request)))
            show(send(target, request))


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--send", nargs=2, metavar=("TARGET", "JSON"))
    args = p.parse_args()
    if args.send:
        reply = send(args.send[0], json.loads(args.send[1]))
        print(json.dumps(reply))
        sys.exit(0 if reply.get("ok") else 1)
    menu()


if __name__ == "__main__":
    main()
