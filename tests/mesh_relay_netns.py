"""Three simulated nodes on one fake radio, running the rendered config.

Helper for test_mesh_relay.py, run inside `unshare -rnm`. Reads a JSON spec on
stdin and prints, per node, how many copies of the test packets it transmitted
on wlan1 and delivered to its EUD.
"""

import ctypes
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time

CLONE_NEWNET = 0x40000000
libc = ctypes.CDLL(None, use_errno=True)


def sh(cmd, **kw):
    subprocess.run(["sh", "-ec", cmd], check=True, **kw)


def enter(node):
    fd = os.open(f"/run/netns/n{node}", os.O_RDONLY)
    if libc.setns(fd, CLONE_NEWNET):
        raise OSError(ctypes.get_errno(), "setns")
    os.close(fd)


def mac(node):
    return f"02:00:00:00:00:{node:02x}"


def csum(b):
    b += b"\0" * (len(b) % 2)
    s = sum(struct.unpack(f"!{len(b) // 2}H", b))
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    return ~s & 0xFFFF


def frame(src, dst, ident, ttl):
    s, d = socket.inet_aton(src), socket.inet_aton(dst)
    payload = b"T%05d" % ident
    n = 8 + len(payload)
    ck = csum(s + d + struct.pack("!BBHHHHH", 0, 17, n, 5000, 6969, n, 0) + payload)
    ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + n, ident, 0, ttl, 17, 0, s, d)
    ip = ip[:10] + struct.pack("!H", csum(ip)) + ip[12:]
    eth = b"\x01\x00\x5e" + bytes([d[1] & 0x7F, d[2], d[3]]) + b"\x02\0\0\0\0\x99\x08\0"
    return eth + ip + struct.pack("!HHHH", 5000, 6969, n, ck) + payload


def raw(node, dev, proto=0):
    enter(node)
    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(proto))
    s.bind((dev, proto))
    s.settimeout(0.2)
    return s


def main():
    spec = json.load(sys.stdin)
    nodes = spec["nodes"]
    # enter() moves this process out of the namespace holding the fake radio; the
    # open fd keeps the kernel from deleting it (and every wlan1) under the test.
    radio_ns = os.open("/proc/self/ns/net", os.O_RDONLY)
    sh("mount -t tmpfs tmpfs /run; mkdir -p /run/netns;"
       "ip link add air type bridge mcast_snooping 0; ip link set air up")
    daemons = []
    for n in map(int, nodes):
        sh(f"ip netns add n{n}; ip link add w{n} type veth peer name wlan1 netns n{n};"
           f"ip link set w{n} master air up")
        sh(f"""ip netns exec n{n} sh -ec '
            ip link set lo up
            ip link set wlan1 address {mac(n)} up; ip addr add 10.20.1.{n}/24 dev wlan1
            ip link add br-lan type veth peer name eud
            ip link set br-lan up; ip link set eud up; ip addr add 10.20.{n}.1/24 dev br-lan
            for k in all wlan1 br-lan; do echo 0 > /proc/sys/net/ipv4/conf/$k/rp_filter; done
            echo 1 > /proc/sys/net/ipv4/ip_forward'""")
        for ruleset in nodes[str(n)]["nft"]:
            sh(f"ip netns exec n{n} nft -f -", input=ruleset, text=True)
        for peer in spec["deaf"].get(str(n), []):
            sh(f"ip netns exec n{n} nft -f -", text=True, input=(
                "table ip deaf {\n chain p {\n type filter hook prerouting priority -300;\n"
                f" iifname \"wlan1\" ether saddr {mac(peer)} drop\n }}\n}}\n"))
        conf = f"/run/smc{n}.conf"
        with open(conf, "w") as f:
            f.write(nodes[str(n)]["smcroute"])
        daemons.append(subprocess.Popen(
            ["ip", "netns", "exec", f"n{n}", "smcrouted", "-n", "-i", f"s{n}", "-f", conf],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    time.sleep(1.5)

    dst = socket.inet_aton(spec["group"])
    counts = {n: {"tx": [], "eud": []} for n in nodes}
    done = threading.Event()

    def capture(sock, want_out, sink):
        while not done.is_set():
            try:
                data, addr = sock.recvfrom(2048)
            except socket.timeout:
                continue
            if data[12:14] == b"\x08\x00" and data[30:34] == dst \
                    and (addr[2] == socket.PACKET_OUTGOING) == want_out:
                sink.append(data[42:48].decode())

    threads = []
    for n in nodes:
        for dev, want_out, key in (("wlan1", True, "tx"), ("eud", False, "eud")):
            args = (raw(int(n), dev, 3), want_out, counts[n][key])
            threads.append(threading.Thread(target=capture, args=args, daemon=True))
    for t in threads:
        t.start()

    tx = raw(spec["sender"], spec["send_dev"])
    for i in range(spec["count"]):
        tx.send(frame(spec["src"], spec["group"], i + 1, spec["ttl"]))
        time.sleep(0.01)
    time.sleep(0.8)
    done.set()
    for t in threads:
        t.join()
    # nft 1.1.3 crashes listing some set keys, but only once they hold packets.
    for n in nodes:
        sh(f"ip netns exec n{n} nft list ruleset >/dev/null")
    for d in daemons:
        d.terminate()
    os.close(radio_ns)
    print(json.dumps({n: {k: [len(v), len(set(v))] for k, v in c.items()}
                      for n, c in counts.items()}))


if __name__ == "__main__":
    main()
