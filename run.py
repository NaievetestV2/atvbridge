#!/usr/bin/env python3
"""ATVBridge entry point.

Starts the DNS hijacker and the HTTP/HTTPS servers that together turn any
PlexConnect-interceptable Apple TV 3 app into the ATVBridge interface.

Dev/testing: run on high ports without root:
    python3 run.py --dns-port 5353 --http-port 8080 --https-port 8443 --host 127.0.0.1
Production:  systemd unit (see atvbridge.service) runs this on 53/80/443.
"""

import argparse
import logging
import os
import signal
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from atvbridge.config import Config
from atvbridge import certs, dns_server, web_server


def setup_logging(cfg):
    log = logging.getLogger("atvbridge")
    log.setLevel(logging.DEBUG if cfg.log_level >= 3 else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    log.addHandler(sh)
    try:
        os.makedirs(os.path.dirname(cfg.log_file), exist_ok=True)
        fh = logging.FileHandler(cfg.log_file)
        fh.setFormatter(fmt)
        log.addHandler(fh)
    except OSError as e:
        log.warning("cannot open log file %s: %s", cfg.log_file, e)
    return log


def main():
    ap = argparse.ArgumentParser(description="ATVBridge - Apple TV 3 translation layer")
    ap.add_argument("--config", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "settings.cfg"))
    ap.add_argument("--host", default=None, help="override host_ip (the IP the ATV sees)")
    ap.add_argument("--dns-port", type=int, default=None)
    ap.add_argument("--http-port", type=int, default=None)
    ap.add_argument("--https-port", type=int, default=None)
    args = ap.parse_args()

    cfg = Config(args.config)
    if args.host:
        cfg.host_ip = args.host
    if args.dns_port:
        cfg.dns_port = args.dns_port
    if args.http_port:
        cfg.http_port = args.http_port
    if args.https_port:
        cfg.https_port = args.https_port

    log = setup_logging(cfg)
    log.info("ATVBridge starting - host_ip=%s dns=%d http=%d https=%d",
             cfg.host_ip, cfg.dns_port, cfg.http_port, cfg.https_port)
    log.info("hijack domains: %s", ", ".join(cfg.hijack_domains))

    cert_file, key_file = certs.ensure_cert(cfg)
    log.info("certificate ready: %s", cert_file)

    stop = threading.Event()

    dns_thread = dns_server.start(cfg, log, stop)

    srv_https, srv_http = web_server.start(cfg, log, stop, cert_file, key_file)

    def shutdown(signum=None, frame=None):
        if signum is not None:
            log.info("signal %s received, shutting down", signum)
        stop.set()
        for srv in (srv_https, srv_http):
            try:
                srv.shutdown()
            except Exception:
                pass

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    try:
        while not stop.is_set():
            stop.wait(1)
    finally:
        shutdown()
    log.info("ATVBridge stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
