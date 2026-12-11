#!/bin/bash
# =====================================================================
# P2: Environment test suite (Mac + Docker) for the RTP project.
# Prints PASS / WARN / FAIL for every capability the project needs.
# Run:  cd ~/rtp-project && ./scripts/env_check.sh
# Total time: about 5 minutes. Keep Docker Desktop open, close Wireshark.
# =====================================================================
set -u

PROJ="$HOME/rtp-project"
S="$PROJ/scripts"
OUT="$PROJ/04_results/env_check"
GST=/opt/homebrew/bin/gst-launch-1.0
INSPECT=/opt/homebrew/bin/gst-inspect-1.0
PY=/opt/homebrew/bin/python3
CNT=envtest                                  # name of the test container
RESULTS="$OUT/results.txt"

mkdir -p "$OUT"
: > "$RESULTS"

# ---------- helpers ----------
say()    { echo ""; echo "=== $* ==="; }
record() { printf "%-5s %-5s %s\n" "$1" "$2" "$3" | tee -a "$RESULTS"; }   # ID STATUS DETAIL
dexec()  { docker exec "$CNT" "$@"; }                                      # run inside container
stop_bg() { kill -INT "$1" 2>/dev/null; sleep 1; kill -9 "$1" 2>/dev/null; wait "$1" 2>/dev/null; }

cleanup() { docker rm -f "$CNT" >/dev/null 2>&1; }
trap cleanup EXIT

# =====================================================================
say "T0 basic checks"
docker info >/dev/null 2>&1 || { echo "FAIL: Docker Desktop is not running."; exit 1; }
[ -f "$PROJ/media/test_720p30.mp4" ] || { echo "FAIL: media/test_720p30.mp4 missing."; exit 1; }
for f in env_helpers.py env_netem_test.sh analyze_rtp.py; do
  [ -f "$S/$f" ] || { echo "FAIL: scripts/$f missing."; exit 1; }
done
echo "OK"

# =====================================================================
say "T1 GStreamer elements on the Mac"
missing=""
for e in x264enc avdec_h264 vp8enc vp8dec opusenc opusdec mulawenc mulawdec \
         rtph264pay rtph264depay rtpvp8pay rtpvp8depay rtpopuspay rtpopusdepay \
         rtppcmupay rtppcmudepay rtpbin rtpjitterbuffer rtpptdemux \
         avfvideosrc osxaudiosrc autovideosink autoaudiosink fakesink \
         matroskamux wavenc audioresample videoscale tee queue; do
  $INSPECT "$e" >/dev/null 2>&1 || missing="$missing $e"
done
if [ -z "$missing" ]; then record T1 PASS "all Mac elements present"
else record T1 FAIL "missing on Mac:$missing (run: conda deactivate)"; fi

# =====================================================================
say "Starting test container '$CNT'"
docker rm -f "$CNT" >/dev/null 2>&1
# -d: run in background | -p: let the Mac reach the container (RTCP RR on 5005, control on 6000)
docker run -d --name "$CNT" --cap-add=NET_ADMIN \
  -p 5005:5005/udp -p 6000:6000 \
  -v "$PROJ":/work rtp-sender sleep infinity >/dev/null || { echo "FAIL: container did not start"; exit 1; }
sleep 1

say "T1b GStreamer elements in the container"
missing=""
for e in x264enc vp8enc opusenc mulawenc rtph264pay rtpvp8pay rtpopuspay rtppcmupay \
         rtpbin qtdemux h264parse avdec_h264 avdec_aac audioresample videoscale \
         videotestsrc audiotestsrc; do
  dexec gst-inspect-1.0 "$e" >/dev/null 2>&1 || missing="$missing $e"
done
if [ -z "$missing" ]; then record T1b PASS "all container elements present"
else record T1b FAIL "missing in container:$missing"; fi

# =====================================================================
say "T2 Docker resources"
mem_gb=$(docker info --format '{{.MemTotal}}' | awk '{printf "%.1f", $1/1024/1024/1024}')
cpus=$(docker info --format '{{.NCPU}}')
if awk -v m="$mem_gb" 'BEGIN{exit !(m <= 3.5)}'; then
  record T2 PASS "Docker memory ${mem_gb} GB, ${cpus} CPUs"
else
  record T2 WARN "Docker memory ${mem_gb} GB (set 2 GB in Docker Desktop > Settings > Resources)"
fi

# =====================================================================
say "T3 netem inside the container (about 1 minute)"
dexec bash /work/scripts/env_netem_test.sh | while read -r id status rest; do
  if [ "$id" = "info" ]; then echo "    $status $rest"; else record "$id" "$status" "$rest"; fi
done

# =====================================================================
say "T6 Mac -> container UDP (needed for RTCP receiver reports)"
dexec python3 /work/scripts/env_helpers.py udp-recv 5005 4 > "$OUT/t6_count.txt" &
P=$!
sleep 1
$PY "$S/env_helpers.py" udp-send 127.0.0.1 5005 50 >/dev/null
wait $P
n=$(cat "$OUT/t6_count.txt")
if [ "${n:-0}" -ge 45 ]; then record T6 PASS "container received $n/50 UDP packets from the Mac"
else record T6 FAIL "container received ${n:-0}/50 (port publishing 5005/udp problem)"; fi

# =====================================================================
say "T10 + T15 control channel (TCP 6000) and clock offset"
docker exec -d "$CNT" python3 /work/scripts/env_helpers.py tcp-server 6000 20
sleep 1
res=$($PY "$S/env_helpers.py" tcp-ping 127.0.0.1 6000 2>&1)
if echo "$res" | grep -q rtt_ms; then
  record T10 PASS "control channel works ($res)"
  off=$(echo "$res" | sed 's/.*offset_ms=//')
  if awk -v o="$off" 'BEGIN{o=(o<0)?-o:o; exit !(o < 20)}'; then
    record T15 PASS "container clock offset ${off} ms (good enough for latency)"
  else
    record T15 WARN "container clock offset ${off} ms (latency will use the on-screen method)"
  fi
else
  record T10 FAIL "no reply on TCP 6000: $res"
  record T15 WARN "not measured"
fi

# =====================================================================
say "T4 + T7 + T11 video RTP + RTCP (SR and RR) through rtpbin, 12 s"
# Mac-side capture (needs ChmodBPF, no sudo) = T11
tcpdump -i lo0 -U -w "$OUT/t4_mac.pcap" "udp and (port 5000 or port 5001 or port 5005)" \
  2>"$OUT/t4_tcpdump.log" &
TD=$!
sleep 1
if kill -0 $TD 2>/dev/null; then record T11 PASS "tcpdump captures on lo0 without sudo"
else record T11 FAIL "tcpdump failed: $(cat "$OUT/t4_tcpdump.log")"; fi

# Container-side capture of the receiver reports arriving on 5005
docker exec -d "$CNT" timeout 20 tcpdump -i eth0 -U -w /work/04_results/env_check/t7_container.pcap udp port 5005

# Receiver on the Mac: RTP in on 5000, RTCP SR in on 5001, RTCP RR out to the container (5005)
$GST rtpbin name=rb latency=100 \
  udpsrc port=5000 caps="application/x-rtp,media=video,clock-rate=90000,encoding-name=H264,payload=96" \
    ! rb.recv_rtp_sink_0 \
  rb. ! rtph264depay ! avdec_h264 ! fakesink \
  udpsrc port=5001 ! rb.recv_rtcp_sink_0 \
  rb.send_rtcp_src_0 ! udpsink host=127.0.0.1 port=5005 sync=false async=false \
  >"$OUT/t4_receiver.log" 2>&1 &
RX=$!
sleep 2

# Sender in the container: RTP out to 5000, RTCP SR out to 5001, RTCP RR in on 5005
dexec gst-launch-1.0 rtpbin name=rb \
  videotestsrc is-live=true num-buffers=360 ! video/x-raw,width=320,height=240,framerate=30/1 \
    ! x264enc tune=zerolatency speed-preset=ultrafast bitrate=300 key-int-max=30 \
    ! rtph264pay pt=96 config-interval=-1 ! rb.send_rtp_sink_0 \
  rb.send_rtp_src_0 ! udpsink host=host.docker.internal port=5000 \
  rb.send_rtcp_src_0 ! udpsink host=host.docker.internal port=5001 sync=false async=false \
  udpsrc port=5005 ! rb.recv_rtcp_sink_0 \
  >"$OUT/t4_sender.log" 2>&1
sleep 2
stop_bg $RX
stop_bg $TD

$PY "$S/analyze_rtp.py" "$OUT/t4_mac.pcap" --port 5000 --out "$OUT/t4_summary.json" >/dev/null
pk=$($PY -c "import json;d=json.load(open('$OUT/t4_summary.json'));print(d.get('packets',0), d.get('lost',-1))" 2>/dev/null)
set -- ${pk:-0 -1}
if [ "$1" -gt 0 ] && [ "$2" -eq 0 ]; then record T4 PASS "video RTP container->Mac: $1 packets, 0 lost"
else record T4 FAIL "video RTP: packets=$1 lost=$2 (see t4_*.log)"; fi

$PY "$S/env_helpers.py" rtcp-count "$OUT/t4_mac.pcap" > "$OUT/t7_mac_rtcp.txt"
sleep 1
$PY "$S/env_helpers.py" rtcp-count "$OUT/t7_container.pcap" > "$OUT/t7_cnt_rtcp.txt" 2>/dev/null
sr=$(awk '$1==5001 && $2=="SR"{print $3}' "$OUT/t7_mac_rtcp.txt")
rr_sent=$(awk '$1==5005 && $2=="RR"{print $3}' "$OUT/t7_mac_rtcp.txt")
rr_got=$(awk '$2=="RR"{s+=$3} END{print s+0}' "$OUT/t7_cnt_rtcp.txt")
if [ "${sr:-0}" -gt 0 ]; then record T7a PASS "RTCP Sender Reports container->Mac: $sr"
else record T7a FAIL "no RTCP SR seen on port 5001"; fi
if [ "${rr_sent:-0}" -gt 0 ] && [ "${rr_got:-0}" -gt 0 ]; then
  record T7b PASS "RTCP Receiver Reports Mac->container: sent $rr_sent, arrived $rr_got"
else
  record T7b FAIL "RTCP RR sent=${rr_sent:-0} arrived=${rr_got:-0}"
fi

# =====================================================================
say "T5 audio RTP (Opus) container -> Mac, 3 s -- you should HEAR a tone"
tcpdump -i lo0 -U -w "$OUT/t5_mac.pcap" "udp port 5002" 2>/dev/null &
TD=$!
sleep 1
$GST udpsrc port=5002 caps="application/x-rtp,media=audio,clock-rate=48000,encoding-name=OPUS,payload=111" \
  ! rtpjitterbuffer latency=100 ! rtpopusdepay ! opusdec ! audioconvert ! autoaudiosink \
  >"$OUT/t5_receiver.log" 2>&1 &
RX=$!
sleep 2
dexec gst-launch-1.0 audiotestsrc is-live=true freq=660 num-buffers=150 \
  ! audioconvert ! audioresample ! opusenc bitrate=64000 ! rtpopuspay pt=111 \
  ! udpsink host=host.docker.internal port=5002 >"$OUT/t5_sender.log" 2>&1
sleep 1
stop_bg $RX
stop_bg $TD
$PY "$S/analyze_rtp.py" "$OUT/t5_mac.pcap" --port 5002 --clock 48000 --out "$OUT/t5_summary.json" >/dev/null
pk=$($PY -c "import json;d=json.load(open('$OUT/t5_summary.json'));print(d.get('packets',0), d.get('lost',-1))" 2>/dev/null)
set -- ${pk:-0 -1}
if [ "$1" -gt 0 ] && [ "$2" -eq 0 ]; then record T5 PASS "audio RTP: $1 packets, 0 lost"
else record T5 FAIL "audio RTP: packets=$1 lost=$2"; fi

# =====================================================================
say "T16 one receiver, two codecs: decoder chosen from Payload Type (trap X1)"
$PY "$S/env_helpers.py" pt-switch-recv 5000 18 > "$OUT/t16_receiver.log" 2>&1 &
RX=$!
sleep 3
dexec gst-launch-1.0 videotestsrc is-live=true num-buffers=120 ! video/x-raw,width=320,height=240,framerate=30/1 \
  ! x264enc tune=zerolatency speed-preset=ultrafast bitrate=300 ! rtph264pay pt=96 config-interval=-1 \
  ! udpsink host=host.docker.internal port=5000 >/dev/null 2>&1
dexec gst-launch-1.0 videotestsrc is-live=true num-buffers=120 ! video/x-raw,width=320,height=240,framerate=30/1 \
  ! vp8enc deadline=1 target-bitrate=300000 ! rtpvp8pay pt=97 \
  ! udpsink host=host.docker.internal port=5000 >/dev/null 2>&1
wait $RX
line=$(grep decoded_frames "$OUT/t16_receiver.log")
h=$(echo "$line" | sed 's/.*H264(96)=\([0-9]*\).*/\1/')
v=$(echo "$line" | sed 's/.*VP8(97)=\([0-9]*\).*/\1/')
if [ "${h:-0}" -gt 50 ] && [ "${v:-0}" -gt 50 ]; then record T16 PASS "$line"
else record T16 FAIL "${line:-no result} (see t16_receiver.log)"; fi

# =====================================================================
say "T8 live encoder changes while PLAYING (about 30 s)"
dexec python3 /work/scripts/env_helpers.py runtime-props 2>"$OUT/t8.err" | while read -r status rest; do
  record T8 "$status" "$rest"
done

# =====================================================================
say "T9 video window opened from Python on macOS (4 s)"
$PY "$S/env_helpers.py" py-window 4 > "$OUT/t9.log" 2>&1
echo "    Python said: $(tail -1 "$OUT/t9.log")"
printf "    Did a small test-pattern window appear? (y/n) "
read -r ans
if [ "$ans" = "y" ]; then record T9 PASS "Python can open a video window"
else record T9 WARN "no window from Python -> receiver will use the gst-launch fallback"; fi

# =====================================================================
say "T12 screenshot permission"
screencapture -x "$OUT/t12_screen.png" 2>/dev/null
sz=$(stat -f%z "$OUT/t12_screen.png" 2>/dev/null || echo 0)
if [ "$sz" -gt 20000 ]; then record T12 PASS "screencapture works (open 04_results/env_check/t12_screen.png to confirm windows are visible)"
else record T12 FAIL "screencapture failed (System Settings > Privacy > Screen Recording > Terminal)"; fi

# =====================================================================
say "T13 camera and microphone (macOS may ask for permission: click Allow)"
$GST avfvideosrc num-buffers=30 ! fakesink >"$OUT/t13_cam.log" 2>&1 &
P=$!; sleep 10; if kill -0 $P 2>/dev/null; then stop_bg $P; cam=1; else wait $P; cam=$?; fi
if [ "$cam" -eq 0 ]; then record T13a PASS "webcam works"
else record T13a FAIL "webcam (allow Camera for Terminal, then rerun)"; fi
$GST osxaudiosrc num-buffers=50 ! fakesink >"$OUT/t13_mic.log" 2>&1 &
P=$!; sleep 10; if kill -0 $P 2>/dev/null; then stop_bg $P; mic=1; else wait $P; mic=$?; fi
if [ "$mic" -eq 0 ]; then record T13b PASS "microphone works"
else record T13b FAIL "microphone (allow Microphone for Terminal, then rerun)"; fi

# =====================================================================
say "T14 heaviest load: 720p, 4000 kbps for 20 s (close other apps now, press Enter)"
read -r _
free_before=$(memory_pressure | awk -F': ' '/free percentage/{print $2}' | tr -d '%')
tcpdump -i lo0 -U -w "$OUT/t14_mac.pcap" "udp port 5000" 2>/dev/null &
TD=$!
$GST udpsrc port=5000 caps="application/x-rtp,media=video,clock-rate=90000,encoding-name=H264,payload=96" \
  ! rtpjitterbuffer latency=100 ! rtph264depay ! avdec_h264 ! fakesink >"$OUT/t14_receiver.log" 2>&1 &
RX=$!
sleep 2
docker exec -d "$CNT" timeout 20 gst-launch-1.0 filesrc location=/work/media/test_720p30.mp4 ! qtdemux name=d \
  d.video_0 ! h264parse ! avdec_h264 ! videoconvert \
  ! x264enc tune=zerolatency speed-preset=ultrafast bitrate=4000 key-int-max=30 \
  ! rtph264pay pt=96 config-interval=-1 ! udpsink host=host.docker.internal port=5000
sleep 10
free_during=$(memory_pressure | awk -F': ' '/free percentage/{print $2}' | tr -d '%')
sleep 12
stop_bg $RX
stop_bg $TD
$PY "$S/analyze_rtp.py" "$OUT/t14_mac.pcap" --port 5000 --out "$OUT/t14_summary.json" >/dev/null
pk=$($PY -c "import json;d=json.load(open('$OUT/t14_summary.json'));print(d.get('lost',-1), d.get('rtp_kbps',0))" 2>/dev/null)
set -- ${pk:-"-1 0"}
if [ "${free_during:-0}" -ge 15 ] && [ "$1" -eq 0 ]; then
  record T14 PASS "memory free ${free_before}% -> ${free_during}%, ${2} kbps, 0 lost"
else
  record T14 WARN "memory free ${free_before}% -> ${free_during}%, lost=$1, ${2} kbps"
fi

# =====================================================================
echo ""
echo "================ SUMMARY ================"
cat "$RESULTS"
echo "-----------------------------------------"
echo "PASS: $(grep -c ' PASS ' "$RESULTS")   WARN: $(grep -c ' WARN ' "$RESULTS")   FAIL: $(grep -c ' FAIL ' "$RESULTS")"
echo "Details and logs: $OUT"
