#!/usr/bin/env python3
"""Local fake OAuth + MCP HTTP server for tests. Only 127.0.0.1.

Prints one line `PORT=<n> BASE=<base-url>` on stdout and exits when stdin closes
or the parent process goes away. Never contacts anything off this machine.

Endpoints:
  POST /mcp          MCP Streamable HTTP (JSON or SSE answer). Needs a bearer token.
  GET  /.well-known/oauth-protected-resource/mcp   (and without /mcp)
  GET  /.well-known/oauth-authorization-server
  POST /register     dynamic client registration
  GET  /authorize    immediately redirects to redirect_uri?code=..&state=..
  POST /token        authorization_code and refresh_token grants
  POST /revoke       revocation
  GET  /echo         returns headers seen (for token-leak checks)
  GET  /redirect     redirects to a host given by ?to= (to test cross-host refusal)
"""

import base64
import hashlib
import json
import os
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATE = {
    "clients": {},
    "codes": {},
    "tokens": {},
    "refresh": {},
    "log": [],
    "expires_in": 3600,
    "register_offered": True,
    "refresh_rotates": True,
    "revoked": [],
    "redirect_to": "",
    "fail_with_auth": False,
    "close_session": False,
    "insufficient_scope": False,
    "delay_ms": 0,
    "token_redirect_to": "",
    "client_secret_len": 0,
}


def log(entry):
    path = os.environ.get("OAUTH_LOG", "")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def watch_parent(parent_pid):
    def stdin_watch():
        try:
            while True:
                if not os.read(0, 64):
                    break
        except OSError:
            pass
        os._exit(0)

    threading.Thread(target=stdin_watch, daemon=True).start()
    if parent_pid > 0:
        def ppid_watch():
            while os.getppid() == parent_pid:
                time.sleep(0.2)
            os._exit(0)

        threading.Thread(target=ppid_watch, daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _read_body(self):
        n = int(self.headers.get("Content-Length", "0"))
        return self.rfile.read(n) if n > 0 else b""

    def _send(self, code, ctype, body, extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or []):
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
            self.wfile.flush()
        except OSError:
            pass
        self.close_connection = True

    def _json(self, code, obj, extra=None):
        self._send(code, "application/json", json.dumps(obj), extra)

    def base(self):
        return "http://127.0.0.1:%d" % self.server.server_address[1]

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(u.query)
        log({"method": "GET", "path": u.path, "query": u.query,
             "has_auth": bool(self.headers.get("Authorization", "")), "host": self.headers.get("Host", "")})
        if u.path == "/echo":
            return self._json(200, {"auth": self.headers.get("Authorization", ""),
                                    "path": self.path,
                                    "x": self.headers.get("X-Test", "")})
        if u.path == "/redirect":
            to = q.get("to", [self.base()])[0]
            return self._send(302, "text/plain", "", [("Location", to)])
        if u.path in ("/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource"):
            return self._json(200, {
                "resource": self.base() + "/mcp",
                "authorization_servers": [self.base()],
                "scopes_supported": ["mcp:read"],
            })
        if u.path == "/.well-known/oauth-authorization-server":
            doc = {
                "issuer": self.base(),
                "authorization_endpoint": self.base() + "/authorize",
                "token_endpoint": self.base() + "/token",
                "revocation_endpoint": self.base() + "/revoke",
                "code_challenge_methods_supported": ["S256"],
            }
            if STATE["register_offered"]:
                doc["registration_endpoint"] = self.base() + "/register"
            return self._json(200, doc)
        if u.path == "/authorize":
            cid = q.get("client_id", [""])[0]
            redirect = q.get("redirect_uri", [""])[0]
            state = q.get("state", [""])[0]
            challenge = q.get("code_challenge", [""])[0]
            resource = q.get("resource", [""])[0]
            if not cid or not redirect or not state:
                return self._json(400, {"error": "invalid_request"})
            if not redirect.startswith("http://127.0.0.1:"):
                return self._json(400, {"error": "bad_redirect"})
            code = "code-" + base64.urlsafe_b64encode(os.urandom(12)).decode().rstrip("=")
            STATE["codes"][code] = {"client_id": cid, "redirect_uri": redirect,
                                    "challenge": challenge, "resource": resource, "used": False}
            sep = "&" if "?" in redirect else "?"
            loc = "%s%scode=%s&state=%s" % (redirect, sep, code, urllib.parse.quote(state))
            return self._send(302, "text/plain", "", [("Location", loc)])
        self._json(404, {"error": "not_found"})

    def do_POST(self):
        u = urllib.parse.urlsplit(self.path)
        raw = self._read_body()
        log({"method": "POST", "path": u.path,
             "has_auth": bool(self.headers.get("Authorization", "")),
             "body_len": len(raw)})
        if u.path == "/register":
            try:
                obj = json.loads(raw)
            except Exception:
                return self._json(400, {"error": "invalid_client_metadata"})
            if not STATE["register_offered"]:
                return self._json(404, {"error": "not_found"})
            cid = "client-" + base64.urlsafe_b64encode(os.urandom(9)).decode().rstrip("=")
            STATE["clients"][cid] = {"redirect_uris": obj.get("redirect_uris", [])}
            out = {"client_id": cid, "client_name": obj.get("client_name", ""),
                   "redirect_uris": obj.get("redirect_uris", [])}
            if STATE["client_secret_len"] > 0:
                out["client_secret"] = "s" * STATE["client_secret_len"]
            return self._json(201, out)
        if u.path == "/token":
            if STATE["token_redirect_to"]:
                return self._send(302, "text/plain", "", [("Location", STATE["token_redirect_to"])])
            form = urllib.parse.parse_qs(raw.decode("utf-8"))
            grant = form.get("grant_type", [""])[0]
            cid = form.get("client_id", [""])[0]
            if grant == "authorization_code":
                code = form.get("code", [""])[0]
                info = STATE["codes"].get(code)
                if not info or info["used"]:
                    return self._json(400, {"error": "invalid_grant"})
                if info["client_id"] != cid:
                    return self._json(400, {"error": "invalid_client"})
                if form.get("redirect_uri", [""])[0] != info["redirect_uri"]:
                    return self._json(400, {"error": "invalid_grant"})
                verifier = form.get("code_verifier", [""])[0]
                digest = hashlib.sha256(verifier.encode("ascii")).digest()
                challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
                if not info["challenge"] or challenge != info["challenge"]:
                    return self._json(400, {"error": "invalid_grant", "error_description": "PKCE mismatch"})
                if form.get("resource", [""])[0] != info["resource"]:
                    return self._json(400, {"error": "invalid_target", "error_description": "resource mismatch"})
                info["used"] = True
                access = "at-" + base64.urlsafe_b64encode(os.urandom(18)).decode().rstrip("=")
                refresh = "rt-" + base64.urlsafe_b64encode(os.urandom(18)).decode().rstrip("=")
                STATE["tokens"][access] = {"resource": info["resource"], "client_id": cid}
                STATE["refresh"][refresh] = {"resource": info["resource"], "client_id": cid, "used": False}
                return self._json(200, {"access_token": access, "token_type": "Bearer",
                                        "expires_in": STATE["expires_in"], "refresh_token": refresh,
                                        "scope": "mcp:read"})
            if grant == "refresh_token":
                rt = form.get("refresh_token", [""])[0]
                info = STATE["refresh"].get(rt)
                if not info or info["used"]:
                    return self._json(400, {"error": "invalid_grant"})
                if info["client_id"] != cid:
                    return self._json(400, {"error": "invalid_client"})
                if form.get("resource", [""])[0] != info["resource"]:
                    return self._json(400, {"error": "invalid_target"})
                access = "at-" + base64.urlsafe_b64encode(os.urandom(18)).decode().rstrip("=")
                STATE["tokens"][access] = {"resource": info["resource"], "client_id": cid}
                out = {"access_token": access, "token_type": "Bearer",
                       "expires_in": STATE["expires_in"], "scope": "mcp:read"}
                if STATE["refresh_rotates"]:
                    info["used"] = True
                    new_rt = "rt-" + base64.urlsafe_b64encode(os.urandom(18)).decode().rstrip("=")
                    STATE["refresh"][new_rt] = {"resource": info["resource"], "client_id": cid, "used": False}
                    out["refresh_token"] = new_rt
                return self._json(200, out)
            return self._json(400, {"error": "unsupported_grant_type"})
        if u.path == "/revoke":
            form = urllib.parse.parse_qs(raw.decode("utf-8"))
            tok = form.get("token", [""])[0]
            if tok in STATE["refresh"]:
                STATE["refresh"][tok]["used"] = True
            if tok in STATE["tokens"]:
                del STATE["tokens"][tok]
            STATE["revoked"].append(tok)
            return self._json(200, {})
        if u.path == "/control":
            try:
                cfg = json.loads(raw)
            except Exception:
                return self._json(400, {"error": "bad"})
            if "expires_in" in cfg:
                STATE["expires_in"] = int(cfg["expires_in"])
            if "register_offered" in cfg:
                STATE["register_offered"] = bool(cfg["register_offered"])
            if "refresh_rotates" in cfg:
                STATE["refresh_rotates"] = bool(cfg["refresh_rotates"])
            if "redirect_to" in cfg:
                STATE["redirect_to"] = str(cfg["redirect_to"])
            if "fail_with_auth" in cfg:
                STATE["fail_with_auth"] = bool(cfg["fail_with_auth"])
            if "close_session" in cfg:
                STATE["close_session"] = bool(cfg["close_session"])
            if "insufficient_scope" in cfg:
                STATE["insufficient_scope"] = bool(cfg["insufficient_scope"])
            if "delay_ms" in cfg:
                STATE["delay_ms"] = int(cfg["delay_ms"])
            if "token_redirect_to" in cfg:
                STATE["token_redirect_to"] = str(cfg["token_redirect_to"])
            if "client_secret_len" in cfg:
                STATE["client_secret_len"] = int(cfg["client_secret_len"])
            if cfg.get("expire_access"):
                for t in list(STATE["tokens"].keys()):
                    STATE["tokens"].pop(t, None)
            return self._json(200, {"ok": True, "tokens": len(STATE["tokens"]),
                                    "revoked": len(STATE["revoked"])})
        if u.path == "/mcp":
            return self._mcp(raw)
        self._json(404, {"error": "not_found"})

    def _mcp(self, raw):
        if STATE["delay_ms"] > 0:
            time.sleep(STATE["delay_ms"] / 1000.0)
        auth = self.headers.get("Authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else ""
        if not token or token not in STATE["tokens"]:
            extra = [("WWW-Authenticate", 'Bearer realm="fake", error="invalid_token"')]
            return self._json(401, {"error": "invalid_token"}, extra)
        info = STATE["tokens"][token]
        expected = self.base() + "/mcp"
        if info["resource"] != expected:
            return self._json(401, {"error": "invalid_token", "error_description": "wrong resource"},
                              [("WWW-Authenticate", 'Bearer error="invalid_token"')])
        if STATE["insufficient_scope"]:
            return self._json(403, {"error": "insufficient_scope"},
                              [("WWW-Authenticate", 'Bearer error="insufficient_scope", scope="need %s"' % token)])
        if STATE["close_session"] and self.headers.get("Mcp-Session-Id", ""):
            return self._json(404, {"error": "not_found"})
        if STATE["redirect_to"]:
            return self._send(302, "text/plain", "", [("Location", STATE["redirect_to"])])
        if STATE["fail_with_auth"]:
            return self._json(500, {"error": "backend needs sign-in", "echo": auth})
        try:
            msg = json.loads(raw)
        except Exception:
            return self._json(400, {"error": "bad_json"})
        method = msg.get("method")
        mid = msg.get("id")
        if method == "initialize":
            result = {"protocolVersion": "2025-11-25",
                      "capabilities": {"tools": {}},
                      "serverInfo": {"name": "fake-http", "version": "1.0"}}
            return self._json(200, {"jsonrpc": "2.0", "id": mid, "result": result},
                              [("Mcp-Session-Id", "sess-1")])
        if method == "notifications/initialized":
            return self._send(202, "application/json", "")
        if method == "tools/list":
            if self.headers.get("Mcp-Session-Id", "") != "sess-1":
                return self._json(400, {"error": "no session"})
            result = {"tools": [
                {"name": "echo", "title": "Echo", "description": "Echo the text back",
                 "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
                 "annotations": {"readOnlyHint": True}},
                {"name": "slow", "description": "Reports progress then answers",
                 "inputSchema": {"type": "object"}},
            ]}
            return self._json(200, {"jsonrpc": "2.0", "id": mid, "result": result})
        if method == "tools/call":
            params = msg.get("params") or {}
            name = params.get("name")
            args = params.get("arguments") or {}
            if name == "echo":
                text = "echo:" + str(args.get("text", "")) + ":" + (self.headers.get("Mcp-Session-Id", ""))
                result = {"content": [{"type": "text", "text": text}], "isError": False}
                if args.get("sse"):
                    body = (
                        'data: {"jsonrpc":"2.0","method":"notifications/progress","params":{"progress":1,"total":2,"message":"half way"}}\n\n'
                        + 'data: ' + json.dumps({"jsonrpc": "2.0", "id": mid, "result": result}) + '\n\n'
                    )
                    return self._send(200, "text/event-stream", body)
                return self._json(200, {"jsonrpc": "2.0", "id": mid, "result": result})
            if name == "slow":
                return self._json(200, {"jsonrpc": "2.0", "id": mid, "result": {
                    "content": [{"type": "text", "text": "slow done"}], "isError": False}})
            return self._json(200, {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "unknown tool"}})
        if mid is not None:
            return self._json(200, {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found"}})
        return self._send(202, "application/json", "")


def main():
    arg_port = 0
    log_path = ""
    args = sys.argv[1:]
    for i, a in enumerate(args):
        if a == "--port" and i + 1 < len(args):
            arg_port = int(args[i + 1])
        if a == "--log" and i + 1 < len(args):
            log_path = args[i + 1]
    parent = 0
    for i, a in enumerate(args):
        if a == "--parent-pid" and i + 1 < len(args):
            parent = int(args[i + 1])
    if log_path:
        os.environ["OAUTH_LOG"] = log_path
    watch_parent(parent)
    srv = ThreadingHTTPServer(("127.0.0.1", arg_port), Handler)
    port = srv.server_address[1]
    sys.stdout.write("PORT=%d BASE=http://127.0.0.1:%d\n" % (port, port))
    sys.stdout.flush()
    srv.serve_forever()


if __name__ == "__main__":
    main()
