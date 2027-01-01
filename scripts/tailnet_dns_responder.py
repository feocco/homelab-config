#!/usr/bin/env python3
"""Authoritative DNS for Cloudflare Tunnel hostnames on the tailnet.

Tailnet clients send mealie.feocco.com (and any other route_public_dns:
cloudflare-tunnel name) here through Tailscale split DNS. This process
answers those names with the Mac mini tailnet address so HTTPS reaches
Caddy. Every other name is REFUSED. The listener binds one address only.
"""

from __future__ import annotations

import argparse
import ipaddress
import os
import socket
import socketserver
import struct
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Iterable

DNS_PORT = 53
HEADER = struct.Struct("!HHHHHH")
QTYPE_A = 1
QTYPE_AAAA = 28
QCLASS_IN = 1
RCODE_NOERROR = 0
RCODE_FORMERR = 1
RCODE_REFUSED = 5
DEFAULT_TTL = 30


def encode_name(name: str) -> bytes:
    labels = [label for label in name.rstrip(".").lower().split(".") if label]
    out = bytearray()
    for label in labels:
        encoded = label.encode("ascii")
        if not 1 <= len(encoded) <= 63:
            raise ValueError(f"bad DNS label in {name}")
        out.append(len(encoded))
        out.extend(encoded)
    out.append(0)
    return bytes(out)


def decode_name(packet: bytes, offset: int) -> tuple[str, int]:
    labels: list[str] = []
    jumped = False
    end = offset
    seen: set[int] = set()
    while True:
        if offset >= len(packet):
            raise ValueError("truncated name")
        length = packet[offset]
        if length == 0:
            offset += 1
            if not jumped:
                end = offset
            break
        if length & 0xC0 == 0xC0:
            if offset + 1 >= len(packet):
                raise ValueError("truncated pointer")
            pointer = ((length & 0x3F) << 8) | packet[offset + 1]
            if pointer in seen:
                raise ValueError("pointer loop")
            seen.add(pointer)
            if not jumped:
                end = offset + 2
            offset = pointer
            jumped = True
            continue
        if length & 0xC0:
            raise ValueError("bad label length")
        offset += 1
        labels.append(packet[offset : offset + length].decode("ascii"))
        offset += length
        if not jumped:
            end = offset
    return ".".join(labels).lower(), end


def parse_question(packet: bytes) -> tuple[int, int, int, str, int, int]:
    if len(packet) < HEADER.size:
        raise ValueError("short header")
    ident, flags, qdcount, _ancount, _nscount, _arcount = HEADER.unpack_from(packet)
    if qdcount != 1:
        raise ValueError("expected one question")
    qname, offset = decode_name(packet, HEADER.size)
    if offset + 4 > len(packet):
        raise ValueError("truncated question")
    qtype, qclass = struct.unpack_from("!HH", packet, offset)
    return ident, flags, offset + 4, qname, qtype, qclass


def build_response(
    packet: bytes,
    names: set[str],
    answer_addr: ipaddress.IPv4Address,
    ttl: int = DEFAULT_TTL,
) -> bytes:
    try:
        ident, flags, _end, qname, qtype, qclass = parse_question(packet)
    except ValueError:
        ident = struct.unpack_from("!H", packet)[0] if len(packet) >= 2 else 0
        return HEADER.pack(ident, 0x8000 | RCODE_FORMERR, 0, 0, 0, 0)

    rd = flags & 0x0100
    opcode = flags & 0x7800
    question = packet[HEADER.size : _end]
    if opcode != 0 or qclass != QCLASS_IN:
        header = HEADER.pack(ident, 0x8000 | rd | RCODE_REFUSED, 1, 0, 0, 0)
        return header + question

    if qname not in names:
        header = HEADER.pack(ident, 0x8400 | rd | RCODE_REFUSED, 1, 0, 0, 0)
        return header + question

    answers = b""
    ancount = 0
    if qtype == QTYPE_A:
        rdata = answer_addr.packed
        answers = encode_name(qname) + struct.pack("!HHIH", QTYPE_A, QCLASS_IN, ttl, len(rdata)) + rdata
        ancount = 1
    # AAAA and any other type for a known name: empty NOERROR (NODATA).
    header = HEADER.pack(ident, 0x8400 | rd | RCODE_NOERROR, 1, ancount, 0, 0)
    return header + question + answers


def load_names(path: str) -> set[str]:
    names: set[str] = set()
    with open(path, encoding="utf-8") as handle:
        for raw in handle:
            line = raw.split("#", 1)[0].strip().lower().rstrip(".")
            if line:
                names.add(line)
    if not names:
        raise SystemExit(f"{path} has no hostnames")
    return names


class DnsState:
    def __init__(self, names: set[str], answer_addr: ipaddress.IPv4Address, bind_addr: str, dns_port: int):
        self.names = names
        self.answer_addr = answer_addr
        self.bind_addr = bind_addr
        self.dns_port = dns_port


class UdpHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        data, sock = self.request
        state: DnsState = self.server.state  # type: ignore[attr-defined]
        sock.sendto(build_response(data, state.names, state.answer_addr), self.client_address)


class TcpHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        state: DnsState = self.server.state  # type: ignore[attr-defined]
        header = self._read_exact(2)
        if header is None:
            return
        (length,) = struct.unpack("!H", header)
        payload = self._read_exact(length)
        if payload is None:
            return
        response = build_response(payload, state.names, state.answer_addr)
        self.request.sendall(struct.pack("!H", len(response)) + response)

    def _read_exact(self, size: int) -> bytes | None:
        buf = bytearray()
        while len(buf) < size:
            chunk = self.request.recv(size - len(buf))
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)


class UdpServer(socketserver.ThreadingUDPServer):
    allow_reuse_address = True


class TcpServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True


def query_a(server: str, port: int, name: str, timeout: float = 2.0) -> list[str]:
    packet = HEADER.pack(0x1234, 0x0100, 1, 0, 0, 0) + encode_name(name) + struct.pack("!HH", QTYPE_A, QCLASS_IN)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        sock.sendto(packet, (server, port))
        data, _addr = sock.recvfrom(512)
    ident, flags, _qd, ancount, _ns, _ar = HEADER.unpack_from(data)
    if ident != 0x1234 or (flags & 0x000F) != RCODE_NOERROR:
        raise RuntimeError(f"unexpected DNS response flags={flags:#x}")
    _qname, offset = decode_name(data, HEADER.size)
    offset += 4
    answers: list[str] = []
    for _ in range(ancount):
        _name, offset = decode_name(data, offset)
        rtype, _rclass, _ttl, rdlength = struct.unpack_from("!HHIH", data, offset)
        offset += 10
        rdata = data[offset : offset + rdlength]
        offset += rdlength
        if rtype == QTYPE_A and rdlength == 4:
            answers.append(str(ipaddress.IPv4Address(rdata)))
    return answers


class HealthHandler(BaseHTTPRequestHandler):
    state: DnsState

    def do_GET(self) -> None:  # noqa: N802
        if self.path.split("?", 1)[0] != "/health":
            self.send_error(404)
            return
        try:
            name = sorted(self.state.names)[0]
            answers = query_a(self.state.bind_addr, self.state.dns_port, name)
            if answers != [str(self.state.answer_addr)]:
                raise RuntimeError(f"{name} answered {answers}")
        except Exception as exc:  # health must fail closed
            body = f"unhealthy: {exc}\n".encode()
            self.send_response(503)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = b"ok\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        sys.stderr.write("health: " + (format % args) + "\n")


def serve(state: DnsState, health_bind: str, health_port: int) -> None:
    udp = UdpServer((state.bind_addr, state.dns_port), UdpHandler)
    tcp = TcpServer((state.bind_addr, state.dns_port), TcpHandler)
    udp.state = state  # type: ignore[attr-defined]
    tcp.state = state  # type: ignore[attr-defined]
    HealthHandler.state = state
    health = ThreadingHTTPServer((health_bind, health_port), HealthHandler)
    threads = [
        threading.Thread(target=udp.serve_forever, name="dns-udp", daemon=True),
        threading.Thread(target=tcp.serve_forever, name="dns-tcp", daemon=True),
        threading.Thread(target=health.serve_forever, name="health", daemon=True),
    ]
    for thread in threads:
        thread.start()
    print(
        f"tailnet-dns listening dns={state.bind_addr}:{state.dns_port} "
        f"health={health_bind}:{health_port} names={','.join(sorted(state.names))}",
        flush=True,
    )
    threading.Event().wait()


def parse_args(argv: Iterable[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--names-file", required=True)
    parser.add_argument("--bind-addr", default=os.environ.get("TAILNET_DNS_BIND_ADDR", ""))
    parser.add_argument("--answer-addr", default=os.environ.get("TAILNET_DNS_ANSWER_ADDR", ""))
    parser.add_argument("--dns-port", type=int, default=int(os.environ.get("TAILNET_DNS_PORT", DNS_PORT)))
    parser.add_argument("--health-bind", default=os.environ.get("TAILNET_DNS_HEALTH_BIND", "127.0.0.1"))
    parser.add_argument("--health-port", type=int, default=int(os.environ.get("TAILNET_DNS_HEALTH_PORT", "8113")))
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Iterable[str] | None = None) -> int:
    args = parse_args(argv)
    if not args.bind_addr or not args.answer_addr:
        raise SystemExit("TAILNET_DNS_BIND_ADDR and TAILNET_DNS_ANSWER_ADDR are required")
    bind_addr = ipaddress.ip_address(args.bind_addr)
    answer_addr = ipaddress.ip_address(args.answer_addr)
    if bind_addr.version != 4 or answer_addr.version != 4:
        raise SystemExit("bind and answer addresses must be IPv4")
    if bind_addr not in ipaddress.ip_network("100.64.0.0/10"):
        raise SystemExit("bind address must be a tailnet IPv4 address")
    if answer_addr not in ipaddress.ip_network("100.64.0.0/10"):
        raise SystemExit("answer address must be a tailnet IPv4 address")
    state = DnsState(load_names(args.names_file), answer_addr, str(bind_addr), args.dns_port)
    serve(state, args.health_bind, args.health_port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
