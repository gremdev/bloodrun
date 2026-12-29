#!/usr/bin/env python3
"""Local fixture servers for the transport tests.

Only ever talks to 127.0.0.1. Run with --help for modes. No real provider is
contacted and no real key is used; tests pass a fake key.

The server watches its stdin: when the test process exits (even after a failed
assert or trap) the pipe closes, and the server exits immediately instead of
lingering. It also exits when its parent process is gone.

Modes:
  http   (default) local HTTP(S) origin server with /echo, /stream, /slow,
         /slow_post, /hang, /status and /tls endpoints.
  proxy  local HTTP proxy that records requests and tunnels CONNECT.
"""

import argparse
import hashlib
import json
import os
import select
import socket
import ssl
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http import HTTPStatus

LOG_LOCK = threading.Lock()


def log_line(path, text):
    if not path:
        return
    with LOG_LOCK:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text + "\n")
            f.flush()


def watch_parent(parent_pid):
    """Exit when stdin closes (test process gone) or the parent changes."""
    def stdin_watch():
        try:
            while True:
                data = os.read(0, 64)
                if not data:
                    break
        except OSError:
            pass
        os._exit(0)

    threading.Thread(target=stdin_watch, daemon=True).start()
    if parent_pid > 0:
        def ppid_watch():
            while True:
                if os.getppid() != parent_pid:
                    os._exit(0)
                time.sleep(0.2)

        threading.Thread(target=ppid_watch, daemon=True).start()


class OriginHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "bloodrun-transport-fixture/1.0"

    def log_message(self, fmt, *args):
        # Quiet by default; tests read responses, not server logs.
        pass

    def _read_body(self):
        fnv_mask = (1 << 64) - 1
        fnv_prime = 0x100000001B3
        fnv = 0xCBF29CE484222325

        def feed(data):
            nonlocal fnv
            for b in data:
                fnv = ((fnv ^ b) * fnv_prime) & fnv_mask

        length = self.headers.get("Content-Length")
        if length is not None:
            remaining = int(length)
            digest = hashlib.sha256()
            total = 0
            first = b""
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                if total < 32:
                    first += chunk[: 32 - total]
                total += len(chunk)
                digest.update(chunk)
                feed(chunk)
                remaining -= len(chunk)
            return total, digest.hexdigest(), first.hex(), f"{fnv:016x}"
        if (self.headers.get("Transfer-Encoding") or "").lower() == "chunked":
            digest = hashlib.sha256()
            total = 0
            first = b""
            while True:
                line = self.rfile.readline().strip()
                if not line:
                    break
                size = int(line.split(b";", 1)[0], 16)
                if size == 0:
                    while True:
                        t = self.rfile.readline()
                        if t in (b"\r\n", b"\n", b""):
                            break
                    break
                remaining = size
                while remaining > 0:
                    chunk = self.rfile.read(min(remaining, 65536))
                    if not chunk:
                        break
                    if total < 32:
                        first += chunk[: 32 - total]
                    total += len(chunk)
                    digest.update(chunk)
                    feed(chunk)
                    remaining -= len(chunk)
                self.rfile.read(2)  # CRLF after chunk
            return total, digest.hexdigest(), first.hex(), f"{fnv:016x}"
        return 0, hashlib.sha256(b"").hexdigest(), "", f"{fnv:016x}"

    def _send_json(self, code, obj, extra_headers=None):
        payload = json.dumps(obj, separators=(",", ":")).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        for k, v in (extra_headers or []):
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(payload)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.close_connection = True

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        if parsed.path == "/echo":
            total, sha, first, fnv = self._read_body()
            headers = {k.lower(): v for k, v in self.headers.items()}
            self._send_json(
                200,
                {
                    "method": "GET",
                    "path": self.path,
                    "headers": headers,
                    "body_len": total,
                    "body_sha256": sha,
                    "body_fnv1a64": fnv,
                    "body_first_hex": first,
                },
            )
            return
        if parsed.path == "/hang":
            # Send nothing, not even headers, until the client gives up.
            time.sleep(120)
            self.close_connection = True
            return
        if parsed.path == "/drip":
            # A slow header: one byte every 80 ms so a per-read timeout would
            # keep resetting, while the transport's overall head deadline fires.
            payload = b"HTTP/1.1 200 OK\r\n\r\n"
            try:
                for b in payload:
                    self.wfile.write(bytes([b]))
                    self.wfile.flush()
                    time.sleep(0.08)
            except (BrokenPipeError, ConnectionResetError):
                pass
            self.close_connection = True
            return
        if parsed.path == "/interim":
            count = int(query.get("count", ["2"])[0])
            try:
                for _ in range(count):
                    self.wfile.write(b"HTTP/1.1 100 Continue\r\n\r\n")
                    self.wfile.flush()
                body = b'{"interim":true}'
                self.wfile.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                    + body
                )
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            self.close_connection = True
            return
        if parsed.path == "/switch":
            try:
                self.wfile.write(
                    b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: test\r\nConnection: Upgrade\r\n\r\n"
                )
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            self.close_connection = True
            return
        if parsed.path == "/bighead":
            try:
                self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Big: ")
                self.wfile.write(b"a" * 70000)
                self.wfile.write(b"\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            self.close_connection = True
            return
        if parsed.path == "/redirect":
            try:
                self.wfile.write(
                    b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1/echo\r\nX-Fixture: redirect\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                )
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            self.close_connection = True
            return
        if parsed.path == "/stream":
            chunks = int(query.get("chunks", ["5"])[0])
            delay_ms = int(query.get("delay_ms", ["150"])[0])
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                for i in range(chunks):
                    piece = f"data: chunk-{i}\n\n".encode()
                    self.wfile.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
                    self.wfile.flush()
                    if i + 1 < chunks:
                        time.sleep(delay_ms / 1000.0)
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            self.close_connection = True
            return
        if parsed.path == "/slow":
            # Send headers and one chunk so curl is actively streaming, then hang.
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                piece = b"data: started\n\n"
                self.wfile.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
                self.wfile.flush()
                time.sleep(120)
            except (BrokenPipeError, ConnectionResetError):
                pass
            self.close_connection = True
            return
        if parsed.path == "/truncated":
            try:
                self.wfile.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
                    b"Content-Length: 1000\r\nConnection: close\r\n\r\n"
                    + b"x" * 100
                )
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            self.close_connection = True
            return
        if parsed.path == "/status":
            code = int(query.get("code", ["429"])[0])
            retry = query.get("retry", [None])[0]
            try:
                reason = HTTPStatus(code).phrase
            except ValueError:
                reason = "Status"
            body = json.dumps({"error": {"message": f"fixture {code}"}}).encode()
            self.wfile.write(
                f"HTTP/1.1 {code} {reason}\r\n".encode()
                + b"Content-Type: application/json\r\n"
                + b"X-Fixture: status\r\n"
                + (f"Retry-After: {retry}\r\n".encode() if retry is not None else b"")
                + f"Content-Length: {len(body)}\r\n".encode()
                + b"Connection: close\r\n\r\n"
                + body
            )
            self.wfile.flush()
            self.close_connection = True
            return
        if parsed.path == "/tls":
            total, sha, first, fnv = self._read_body()
            headers = {k.lower(): v for k, v in self.headers.items()}
            self._send_json(
                200,
                {
                    "method": "GET",
                    "path": "/tls",
                    "scheme": "https",
                    "headers": headers,
                    "body_len": total,
                    "body_sha256": sha,
                    "body_fnv1a64": fnv,
                    "body_first_hex": first,
                },
            )
            return
        self._send_json(404, {"error": "not found", "path": self.path})

    def do_POST(self):
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/slow_post":
            total, sha, first, fnv = self._read_body()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                piece = f"data: got-{total}\n\n".encode()
                self.wfile.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
                self.wfile.flush()
                time.sleep(120)
            except (BrokenPipeError, ConnectionResetError):
                pass
            self.close_connection = True
            return
        total, sha, first, fnv = self._read_body()
        headers = {k.lower(): v for k, v in self.headers.items()}
        self._send_json(
            200,
            {
                "method": "POST",
                "path": parsed.path,
                "headers": headers,
                "body_len": total,
                "body_sha256": sha,
                "body_fnv1a64": fnv,
                "body_first_hex": first,
            },
        )

    do_PUT = do_POST


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "bloodrun-transport-proxy/1.0"

    def log_message(self, fmt, *args):
        pass

    def _record(self, extra):
        log_line(
            self.server.log_path,
            json.dumps(
                {
                    "command": self.command,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    **extra,
                },
                separators=(",", ":"),
            ),
        )

    def _drain_body(self):
        length = self.headers.get("Content-Length")
        if length:
            remaining = int(length)
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)

    def do_GET(self):
        self._record({})
        body = json.dumps(
            {"proxied": True, "method": "GET", "path": self.path}
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-From-Proxy", "yes")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()
        self.close_connection = True

    def do_POST(self):
        self._drain_body()
        self._record({})
        body = json.dumps(
            {"proxied": True, "method": "POST", "path": self.path}
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-From-Proxy", "yes")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()
        self.close_connection = True

    def do_CONNECT(self):
        self._record({"tunnel": True})
        host, _, port_s = self.path.partition(":")
        port = int(port_s or "443")
        try:
            upstream = socket.create_connection((host, port), timeout=5)
        except OSError as e:
            self.send_error(502, f"connect failed: {e}")
            return
        self.send_response(200, "Connection Established")
        self.end_headers()
        try:
            self.connection.setblocking(True)
            upstream.setblocking(True)
            sockets = [self.connection, upstream]
            while True:
                r, _, _ = select.select(sockets, [], [], 5)
                if not r:
                    break
                for s in r:
                    data = s.recv(65536)
                    if not data:
                        return
                    other = upstream if s is self.connection else self.connection
                    other.sendall(data)
        except OSError:
            pass
        finally:
            try:
                upstream.close()
            except OSError:
                pass
            self.close_connection = True


def serve_http(args):
    server = ThreadingHTTPServer((args.host, args.port), OriginHandler)
    server.daemon_threads = True
    if args.tls_cert:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(args.tls_cert, args.tls_key)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
    actual = server.server_address[1]
    print(f"PORT={actual}", flush=True)
    try:
        server.serve_forever(poll_interval=0.1)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def serve_proxy(args):
    server = ThreadingHTTPServer((args.host, args.port), ProxyHandler)
    server.daemon_threads = True
    server.log_path = args.log
    actual = server.server_address[1]
    print(f"PORT={actual}", flush=True)
    try:
        server.serve_forever(poll_interval=0.1)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", nargs="?", default="http", choices=["http", "proxy"])
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--log", default=None, help="proxy request log path")
    ap.add_argument("--tls-cert", default=None)
    ap.add_argument("--tls-key", default=None)
    ap.add_argument("--parent-pid", type=int, default=0)
    args = ap.parse_args()
    watch_parent(args.parent_pid)
    if args.mode == "proxy":
        serve_proxy(args)
    else:
        serve_http(args)


if __name__ == "__main__":
    main()
