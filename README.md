# RTP Audio/Video Streaming System

Individual project for the Advanced Computer Networks course. A sender and a receiver
stream live audio and video over **RTP/RTCP** (GStreamer + Python). Parameters and codecs
can be changed while the stream is running, and the system is evaluated under different
network conditions with Wireshark and measured logs.

> The report and demo video are submitted separately. This repository only holds the code.

## Features

- Separate RTP sessions for video and audio (own SSRC, ports and RTCP)
  - video: RTP 5000, RTCP 5001, receiver reports 5005, SSRC `0x11110001`
  - audio: RTP 5002, RTCP 5003, receiver reports 5007, SSRC `0x22220001`
- Codecs: H.264 and VP8 (video), Opus and PCMU (audio), switchable at runtime
- Live changes without disconnecting: video bitrate, resolution, frame rate,
  Opus bitrate, video codec, audio codec, jitter buffer size
- Receiver shows live statistics: loss, jitter, reordering, late packets,
  playout wait, underflow, current codec and bitrate
- Network emulation (delay, jitter, loss, bandwidth limit, reordering)
  - Linux / Docker: `tc netem` (control panel option 8)
  - macOS camera mode: `scripts/mac_net.sh` (dummynet)
- Optional SRTP and an RTP injection experiment (security extension)
- Logs and recordings per run (CSV, audio WAV, video MKV, pcap)

## Architecture

```
 sender.py (GStreamer, rtpbin, 2 sessions)  ---RTP/RTCP over UDP--->  receiver.py
   encoders + payloaders                    <------- RTCP RR -------   rtpbin + jitter buffer
   TCP control port 6000                                               decoders, display, recording
                                                                       TCP control port 6001
                              control.py (control panel) --TCP JSON--> both
```

- `scripts/rtp_common.py`: ports, payload types and codec settings shared by all programs
- `scripts/sender.py`: builds the sender pipelines and applies live changes
- `scripts/receiver.py`: receiver pipeline, jitter buffer, statistics, recording
- `scripts/control.py`: interactive control panel

## Requirements

- Python 3 with GStreamer bindings (PyGObject)
- GStreamer 1.x with the plugins for x264, VP8, Opus, mulaw, rtpbin and rtpjitterbuffer
- macOS (camera / microphone mode), Docker Desktop (file mode with `netem`)
- Wireshark and ffmpeg for analysis and playback checks

## Running

```
./scripts/start_system.sh camera          # live camera and microphone, sender runs on the Mac
./scripts/start_system.sh file demo_net   # file source, sender runs in Docker (netem works)
```

The script starts the receiver, the sender, a packet capture and the control panel.
Wait until the video window and statistics appear before using the panel.
Results go to `04_results/live_<time>/` (logs, CSV, recordings, pcap).

Control panel menu: 1 video bitrate, 2 resolution, 3 frame rate, 4 Opus bitrate,
5 video codec, 6 audio codec, 7 jitter buffer, 8 network scenario (Docker only),
9 status, r reset counters, 0 quit.

Camera mode and `netem`: macOS has no `tc netem`, so use
`./scripts/mac_net.sh delay|loss|rate|jitter|clear` (needs `sudo`) instead of option 8.

## Experiments and analysis

- `scripts/run_experiments.sh`, `run_repeats.sh`, `run_security.sh`: run the experiment sets
  listed in `scripts/experiments.txt` (E00 to E39 and repeats)
- `scripts/summarize_run.py`, `analyze_rtp.py`, `make_graphs.py`: per-run summaries,
  packet analysis and graphs
- `scripts/fix_pcap_ports.py`: Docker rewrites the UDP source port; this makes it constant
  so that Wireshark shows two RTP streams
- `scripts/latency_check.sh`, `live_delay.py`: end-to-end delay check with a clock on the frame
- Jupyter notebook: loads the result CSV files and draws the report graphs

## Repository layout

```
scripts/          source code and run scripts
analysis.ipynb    graphs and tables from the results
README.md
```

Large files (recordings, pcap captures, per-run result folders) are not stored here.

## Notes

- Network emulation changes the whole interface, so reset it after each experiment
  (`clear` for `mac_net.sh`; the file-mode runs reset it automatically).
- Latency measured by the clock-on-frame method does not include the camera sensor delay.
