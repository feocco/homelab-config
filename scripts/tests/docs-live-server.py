#!/usr/bin/env python3
"""Local HTTP fixture for service-rollout live proof.

HTTPServer.server_bind() calls socket.getfqdn(), which does a reverse DNS
lookup and can hang long enough that the caller never sees the port file.
Bind through TCPServer only and skip that lookup.
"""

from __future__ import annotations

import json
import pathlib
import socket
import socketserver
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class LocalHTTPServer(ThreadingHTTPServer):
    address_family = socket.AF_INET
    allow_reuse_address = True
    daemon_threads = True

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        mode = self.server.fixture_mode  # type: ignore[attr-defined]
        if self.path == "/health":
            if mode == "broken":
                self.send_error(500)
                return
            self.send_json({"status": "ok", "service": "validator-demo"})
            return
        if self.path == "/docs":
            if mode == "auth":
                self.send_error(401)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"<!doctype html><title>validator-demo</title>")
            return
        if self.path == "/openapi.json":
            if mode == "auth":
                self.send_error(401)
                return
            payload = (
                {"openapi": "3.1.0", "info": {"title": "validator-demo"}, "paths": {"/health": {}}}
                if mode == "valid"
                else {"info": {"title": "validator-demo"}}
            )
            self.send_json(payload)
            return
        self.send_error(404)

    def send_json(self, payload: object) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: object) -> None:
        return


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    port_file = pathlib.Path(args[0])
    mode = args[1] if len(args) > 1 else "valid"
    server = LocalHTTPServer(("127.0.0.1", 0), Handler)
    server.fixture_mode = mode
    port_file.write_text(str(server.server_port))
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
