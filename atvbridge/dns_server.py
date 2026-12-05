"""UDP DNS server for ATVBridge.

- A queries for hijacked domains  -> answer with this PC's IP
- AAAA queries for hijacked domains -> empty NOERROR (so the ATV never gets a
  real IPv6 address and bypasses us)
- Apple firmware-update domains -> 127.0.0.1 (blocks accidental updates)
- Everything else -> forwarded to the upstream resolver
"""

import socket
import struct
import threading

# PlexConnect-era list of Apple firmware update hosts
APPLE_UPDATE_DOMAINS = {
    "mesu.apple.com",
    "appldnld.apple.com",
    "appldnld.apple.com.edgesuite.net",
    "updates-http.cdn-apple.com",
    "updates.cdn-apple.com",
    "gdmf.apple.com",
    "swscan.apple.com",
    "swdist.apple.com",
}


def decode_name(buf, pos):
    """Decode a DNS name (with compression pointers). Returns (name, next_pos)."""
    labels = []
    jumped = False
    end = pos
    seen = set()
    while pos < len(buf):
        if pos in seen:
            break
        seen.add(pos)
        length = buf[pos]
        if length == 0:
            pos += 1
            if not jumped:
                end = pos
            break
        if length & 0xC0 == 0xC0:
            if pos + 1 >= len(buf):
                break
            pointer = ((length & 0x3F) << 8) | buf[pos + 1]
            if not jumped:
                end = pos + 2
            pos = pointer
            jumped = True
            continue
        pos += 1
        if pos + length > len(buf):
            break
        labels.append(buf[pos:pos + length].decode("latin-1", "replace"))
        pos += length
        if not jumped:
            end = pos
    return ".".join(labels).lower(), end


def build_response(request, rcode=0, answers=b"", ancount=0, aa=True):
    """Clone the request header/question, splice in our answer section."""
    if len(request) < 12:
        return None
    _, end_q = decode_name(request, 12)
    qend = end_q + 4  # QTYPE + QCLASS
    if qend > len(request):
        qend = len(request)

    flags = 0x8000  # QR
    # request[2] is the HIGH byte of the request flags (opcode + RD); it must
    # be shifted back into place. ORing it unshifted dumped RD (0x01) into the
    # low byte - i.e. the RCODE field - so every answer went out as FORMERR
    # and the Apple TV rejected all of them.
    flags |= (request[2] & 0x79) << 8  # keep opcode + RD bits
    flags |= 0x0400 if aa else 0  # AA
    flags |= 0x0080  # RA
    flags |= rcode & 0x0F
    header = struct.pack("!HHHHHH", struct.unpack("!H", request[0:2])[0], flags,
                         1, ancount, 0, 0)
    return header + request[12:qend] + answers


def make_a_answer(ip, ttl=60):
    return struct.pack("!HHHLH", 0xC00C, 1, 1, ttl, 4) + socket.inet_aton(ip)


def handle_packet(data, cfg, log, respond, peer="?"):
    try:
        qname, qend = decode_name(data, 12)
        if qend + 4 > len(data):
            return
        qtype, qclass = struct.unpack("!HH", data[qend:qend + 4])
    except Exception:
        return

    hijacked = qname in cfg.hijack_domains
    proxied = qname in getattr(cfg, "proxy_domains", ())
    blocked = cfg.block_apple_updates and qname in APPLE_UPDATE_DOMAINS

    if blocked:
        log.info("dns: blocked apple-update %s (for %s)", qname, peer)
        if qtype == 1:  # A
            respond(build_response(data, answers=make_a_answer("127.0.0.1"), ancount=1))
        else:
            respond(build_response(data, rcode=3))  # NXDOMAIN
        return

    if hijacked or proxied:
        kind = "hijack" if hijacked else "proxy"
        if qtype == 1:  # A
            log.info("dns: %s A %s -> %s (for %s)", kind, qname, cfg.host_ip, peer)
            respond(build_response(data, answers=make_a_answer(cfg.host_ip), ancount=1))
        elif qtype == 28:  # AAAA: empty NOERROR so IPv6 never bypasses us
            log.info("dns: %s AAAA %s -> empty (for %s)", kind, qname, peer)
            respond(build_response(data, ancount=0))
        else:
            log.info("dns: %s type%d %s -> empty (for %s)", kind, qtype, qname, peer)
            respond(build_response(data, ancount=0))
        return

    # forward untouched (logged at INFO: seeing these proves the ATV is using
    # this resolver at all - only clients pointed here generate them)
    log.info("dns: fwd %s type%d (for %s)", qname, qtype, peer)
    try:
        up = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        up.settimeout(3.0)
        up.sendto(data, (cfg.upstream_dns, 53))
        resp, _ = up.recvfrom(4096)
        up.close()
        respond(resp)
    except OSError as e:
        log.warning("dns: forward failed for %s: %s", qname, e)
        try:
            respond(build_response(data, rcode=2))  # SERVFAIL
        except Exception:
            pass


def start(cfg, log, stop):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    # Prefer wildcard, but local stub resolvers (systemd-resolved, Cloudflare
    # WARP) often hold 127.x.x.x:53 which makes a wildcard bind fail - fall
    # back to the LAN IP, which is what the Apple TV actually queries anyway.
    bind_addr = "0.0.0.0"
    try:
        sock.bind(("0.0.0.0", cfg.dns_port))
    except OSError:
        bind_addr = cfg.host_ip
        sock.bind((bind_addr, cfg.dns_port))
    sock.settimeout(0.5)
    log.info("dns: listening on %s:%d (upstream %s)", bind_addr, cfg.dns_port,
             cfg.upstream_dns)

    def loop():
        while not stop.is_set():
            try:
                data, addr = sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break

            def respond(pkt, _addr=addr):
                if pkt:
                    try:
                        sock.sendto(pkt, _addr)
                    except OSError:
                        pass

            threading.Thread(
                target=handle_packet,
                args=(data, cfg, log, respond, addr[0]),
                daemon=True,
            ).start()
        sock.close()

    t = threading.Thread(target=loop, name="dns", daemon=True)
    t.start()
    return t
