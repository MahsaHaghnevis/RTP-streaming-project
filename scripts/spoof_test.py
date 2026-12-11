"""
Which way of sending a UDP packet with a FAKE source port works on this Mac?
Run once with sudo:   sudo /opt/homebrew/bin/python3 scripts/spoof_test.py
It sends one test packet per method to a local socket and prints which ones arrive.
"""
import fcntl
import os
import socket
import struct


def checksum(data):
    if len(data) % 2:
        data += b"\0"
    s = sum(struct.unpack("!%dH" % (len(data) // 2), data))
    s = (s >> 16) + (s & 0xFFFF)
    s += s >> 16
    return ~s & 0xFFFF


def packet(src_port, dst_port, payload, host_order, with_sum):
    total = 28 + len(payload)
    hdr_net = struct.pack("!BBHHHBBH4s4s", 0x45, 0, total, 0x7A7A, 0, 64, 17, 0,
                          socket.inet_aton("127.0.0.1"), socket.inet_aton("127.0.0.1"))
    csum = checksum(hdr_net) if with_sum else 0
    lf = "<H" if host_order else "!H"
    ip = (struct.pack("!BB", 0x45, 0) + struct.pack(lf, total) + struct.pack("!H", 0x7A7A)
          + struct.pack(lf, 0) + struct.pack("!BBH", 64, 17, csum)
          + socket.inet_aton("127.0.0.1") * 2)
    udp = struct.pack("!HHHH", src_port, dst_port, 8 + len(payload), 0)
    return ip + udp + payload


def receiver():
    r = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    r.bind(("127.0.0.1", 0))
    r.settimeout(0.4)
    return r


def try_socket(name, make_sock, host_order, with_sum):
    r = receiver()
    dst = ("127.0.0.1", r.getsockname()[1])
    try:
        s = make_sock()
        s.sendto(packet(4242, dst[1], b"probe", host_order, with_sum), dst)
        data, addr = r.recvfrom(100)
        ok = data == b"probe" and addr[1] == 4242
        print("%-45s %s (from port %d)" % (name, "WORKS" if ok else "wrong data", addr[1]))
        return ok
    except Exception as e:
        print("%-45s failed: %s" % (name, e))
        return False


def raw_ipproto_raw():
    return socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_RAW)


def raw_udp_hdrincl():
    s = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_UDP)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_HDRINCL, 1)
    return s


def try_bpf(host_order, with_sum):
    """Write the packet straight onto lo0 through a BPF device (what libpcap's inject does)."""
    name = "bpf on lo0 (%s order, %s)" % ("host" if host_order else "net", "sum" if with_sum else "no sum")
    r = receiver()
    dst_port = r.getsockname()[1]
    try:
        fd = None
        for i in range(0, 50):
            try:
                fd = os.open("/dev/bpf%d" % i, os.O_RDWR)
                break
            except OSError:
                continue
        if fd is None:
            raise OSError("no free /dev/bpf device")
        BIOCSETIF = 0x8020426C
        fcntl.ioctl(fd, BIOCSETIF, struct.pack("16s16x", b"lo0"))
        frame = struct.pack("=I", socket.AF_INET) + packet(4242, dst_port, b"probe", host_order, with_sum)
        os.write(fd, frame)
        data, addr = r.recvfrom(100)
        os.close(fd)
        ok = data == b"probe" and addr[1] == 4242
        print("%-45s %s" % (name, "WORKS" if ok else "wrong data"))
        return ok
    except Exception as e:
        print("%-45s failed: %s" % (name, e))
        return False


if __name__ == "__main__":
    print("running as uid", os.geteuid(), "(must be 0 = root)")
    for host_order in (True, False):
        for with_sum in (False, True):
            tag = "(%s order, %s)" % ("host" if host_order else "net", "sum" if with_sum else "no sum")
            try_socket("raw IPPROTO_RAW " + tag, raw_ipproto_raw, host_order, with_sum)
            try_socket("raw UDP + IP_HDRINCL " + tag, raw_udp_hdrincl, host_order, with_sum)
    for host_order in (False, True):
        for with_sum in (True, False):
            try_bpf(host_order, with_sum)
