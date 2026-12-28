#!/usr/bin/env python3
"""Local fixture server for the web tools tests. Only 127.0.0.1; no internet."""
import argparse, json, os, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

def watch_parent(parent_pid):
    def stdin_watch():
        try:
            while os.read(0, 64):
                pass
        except OSError:
            pass
        os._exit(0)
    threading.Thread(target=stdin_watch, daemon=True).start()

EXA_SSE = "data: {\"jsonrpc\":\"2.0\",\"method\":\"notifications/message\",\"params\":{}}\n\ndata: {\"jsonrpc\":\"2.0\",\"id\":1,\"result\":{\"content\":[{\"type\":\"text\",\"text\":\"Title: First Result\\nURL: https://example.org/one\\nPublished: 2026-02-02\\nHighlights: A short excerpt.\\n\\n---\\n\\nTitle: Second Result\\nURL: https://example.org/two\\nText: Another excerpt.\"}]}}\n\n"
PARALLEL_JSON = json.dumps({"jsonrpc":"2.0","id":1,"result":{"structuredContent":{"results":[{"url":"https://parallel.example/a","title":"Par A","publish_date":"2026-01-01","excerpts":["pa one","pa two"]}]}}})
TAVILY_JSON = json.dumps({"results":[{"title":"Tav A","url":"https://tavily.example/a","content":"tav body"}]})
TINY_JSON = json.dumps({"jsonrpc":"2.0","id":1,"result":{"content":[{"type":"text","text":json.dumps({"results":[{"url":"https://tiny.example/a","title":"Tiny A","snippet":"tiny snip"}]})}]}})
BRAVE_JSON = json.dumps({"web":{"results":[{"title":"Brave A","url":"https://brave.example/a","description":"brave body","age":"1 day"}]}})
SEARX_JSON = json.dumps({"results":[{"title":"Searx A","url":"https://searx.example/a","content":"searx body"}]})
FC_JSON = json.dumps({"result":{"content":[{"type":"text","text":json.dumps({"web":[{"url":"https://fc.example/a","title":"FC A","description":"fc body"}]})}]}})

PAGE_HTML = "<html><head><title>Test</title><script>var evil=1;</script><style>.x{color:red}</style></head><body><nav>nav menu</nav><h1>Main Title</h1><p>Hello &amp; welcome.</p><ul><li>one</li><li>two</li></ul><pre>code line</pre><table><tr><th>H1</th><th>H2</th></tr><tr><td>D1</td><td>D2</td></tr></table><footer>footer text</footer></body></html>"

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def _send(self, status, body, ctype="application/json", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
            self.wfile.flush()
        except OSError:
            pass
    def do_GET(self):
        self._handle()
    def do_POST(self):
        ln = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(ln)
        self._handle()
    def _handle(self):
        path = self.path.split("?")[0]
        if path == "/search" or path.endswith("/search") and "searxng" not in path and path != "/brave/search":
            path = "/searxng/search"
        for special in ("status429", "quota", "iserror", "unreadable", "slow"):
            if special in path:
                path = "/" + special
                break
        for suffix in ("/exa/mcp", "/parallel/mcp", "/tavily/search", "/tinyfish/mcp", "/brave/search", "/firecrawl/mcp", "/searxng/search"):
            if path.endswith(suffix):
                path = suffix
                break
        if path == "/exa/mcp":
            if self.headers.get("x-api-key") == "bad":
                self._send(401, '{"error":"bad key"}')
            else:
                self._send(200, EXA_SSE, "text/event-stream")
            return
        if path == "/parallel/mcp":
            self._send(200, PARALLEL_JSON)
            return
        if path == "/tavily/search":
            if self.headers.get("X-Tavily-Access-Mode") == "keyless" or self.headers.get("Authorization"):
                self._send(200, TAVILY_JSON)
            else:
                self._send(400, '{"error":"no mode"}')
            return
        if path == "/tinyfish/mcp":
            if self.path.find("init") >= 0:
                self._send(200, "{}", "application/json")
                return
            self._send(200, TINY_JSON, "text/event-stream")
            return
        if path == "/brave/search":
            if self.headers.get("X-Subscription-Token") != "brave-key":
                self._send(401, "{}")
            else:
                self._send(200, BRAVE_JSON)
            return
        if path == "/firecrawl/mcp":
            self._send(200, FC_JSON, "text/event-stream")
            return
        if path == "/searxng/search":
            self._send(200, SEARX_JSON)
            return
        if path == "/status429":
            self._send(429, '{"error":"rate limited"}', extra={"Retry-After":"2"})
            return
        if path == "/quota":
            self._send(200, '{"error":"quota exceeded"}')
            return
        if path == "/iserror":
            self._send(200, 'data: {"jsonrpc":"2.0","id":1,"result":{"isError":true,"content":[{"type":"text","text":"failed"}]}}\n\n', "text/event-stream")
            return
        if path == "/unreadable":
            self._send(200, "not json at all")
            return
        if path == "/slow":
            time.sleep(3.0)
            self._send(200, TAVILY_JSON)
            return
        if path == "/unicode-boundary":
            self._send(200, ("a" * 199) + "é<div>ok</div>", "text/plain; charset=utf-8")
            return
        if path == "/page":
            self._send(200, PAGE_HTML, "text/html; charset=utf-8")
            return
        if path == "/latin":
            self._send(200, b"caf\xe9 au lait", "text/html; charset=iso-8859-1")
            return
        if path == "/plain.txt":
            self._send(200, "plain line one\nplain line two\n", "text/plain")
            return
        if path == "/data.json":
            self._send(200, '{"a":1,"b":[2,3]}', "application/json")
            return
        if path == "/huge":
            chunk = ("line of text and more words here\n" * 200)
            self._send(200, chunk * 200, "text/plain")
            return
        if path == "/redirect":
            self._send(302, "", "text/plain", extra={"Location": "/page"})
            return
        if path == "/redirect-loop":
            self._send(302, "", "text/plain", extra={"Location": "/redirect-loop"})
            return
        if path == "/redirect-private":
            # redirect to metadata address
            self._send(302, "", "text/plain", extra={"Location": "http://169.254.169.254/latest/meta-data/"})
            return
        if path == "/redirect-local":
            # redirect to localhost fixture on the same port is still localhost
            self._send(302, "", "text/plain", extra={"Location": "http://127.0.0.1:1/private"})
            return
        self._send(404, "not found", "text/plain")

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--parent-pid", type=int, default=0)
    a = ap.parse_args()
    watch_parent(a.parent_pid)
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    print(f"PORT={srv.server_address[1]}", flush=True)
    srv.serve_forever()

if __name__ == "__main__":
    main()
