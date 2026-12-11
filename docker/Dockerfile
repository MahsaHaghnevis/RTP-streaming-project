FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    gstreamer1.0-tools gstreamer1.0-plugins-base gstreamer1.0-plugins-good \
    gstreamer1.0-plugins-bad gstreamer1.0-plugins-ugly gstreamer1.0-libav \
    python3 python3-gi gir1.2-gstreamer-1.0 \
    iproute2 iputils-ping tcpdump \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /work
