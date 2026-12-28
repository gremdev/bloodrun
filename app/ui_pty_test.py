#!/usr/bin/env python3
"""End-to-end PTY tests for the interactive bloodrun screen.

Usage: python3 app/ui_pty_test.py /path/to/bloodrun-bin

Runs only against a local loopback HTTP server (never calls a paid model).
"""
import base64
import codecs
import fcntl
import glob
import http.server
import json
import os
import pty
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import traceback
import unicodedata

if len(sys.argv) < 2:
    print("usage: ui_pty_test.py /path/to/bloodrun-bin", file=sys.stderr)
    sys.exit(2)

BIN = os.path.abspath(sys.argv[1])


def strip_ansi(b):
    s = b.decode("utf-8", "replace")
    s = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)", "", s)
    s = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", s)
    s = re.sub(r"\x1b[()][0-9A-Za-z]", "", s)
    return s


class Screen:
    """Small VT screen model so tests can inspect the visible screen and click cells."""
    def __init__(self, cols, rows):
        self.cols, self.rows = cols, rows
        self.grid = [[" "] * cols for _ in range(rows)]
        self.bg = [[None] * cols for _ in range(rows)]
        self.rev = [[False] * cols for _ in range(rows)]
        self.sgr_bg = None
        self.sgr_rev = False
        self.r = 0
        self.c = 0
        self.top, self.bot = 0, rows - 1  # scroll region
        self.dec = codecs.getincrementaldecoder("utf-8")("replace")
        self.pend = ""

    def put(self, ch):
        w = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if unicodedata.combining(ch):
            if self.c > 0:
                prev = self.grid[self.r][self.c - 1]
                self.grid[self.r][self.c - 1] = (prev + ch) if prev else ch
            return
        if 0 <= self.r < self.rows and 0 <= self.c < self.cols:
            self.grid[self.r][self.c] = ch
            self.bg[self.r][self.c] = self.sgr_bg
            self.rev[self.r][self.c] = self.sgr_rev
            if w == 2 and self.c + 1 < self.cols:
                self.grid[self.r][self.c + 1] = ""
                self.bg[self.r][self.c + 1] = self.sgr_bg
                self.rev[self.r][self.c + 1] = self.sgr_rev
        self.c = min(self.cols - 1, self.c + w)

    def _clear_cell(self, r, c):
        self.grid[r][c] = " "
        self.bg[r][c] = None
        self.rev[r][c] = False

    def _apply_sgr(self, parts):
        i = 0
        if not parts:
            parts = [0]
        while i < len(parts):
            code = parts[i]
            if code == 0:
                self.sgr_bg = None
                self.sgr_rev = False
            elif code == 7:
                self.sgr_rev = True
            elif code == 27:
                self.sgr_rev = False
            elif code == 49:
                self.sgr_bg = None
            elif 40 <= code <= 47 or 100 <= code <= 107:
                self.sgr_bg = ("ansi", code)
            elif code == 48 and i + 1 < len(parts):
                if parts[i + 1] == 5 and i + 2 < len(parts):
                    self.sgr_bg = ("256", parts[i + 2])
                    i += 2
                elif parts[i + 1] == 2 and i + 4 < len(parts):
                    self.sgr_bg = ("rgb", parts[i + 2], parts[i + 3], parts[i + 4])
                    i += 4
            i += 1

    def newline(self):
        if self.r == self.bot:
            self.scroll(1)
        elif self.r < self.rows - 1:
            self.r += 1

    def scroll(self, n):
        """Move the scroll region up by n rows, or down when n is negative."""
        for _ in range(min(abs(n), self.bot - self.top + 1)):
            if n > 0:
                self.grid.pop(self.top)
                self.grid.insert(self.bot, [" "] * self.cols)
                self.bg.pop(self.top)
                self.bg.insert(self.bot, [None] * self.cols)
                self.rev.pop(self.top)
                self.rev.insert(self.bot, [False] * self.cols)
            else:
                self.grid.pop(self.bot)
                self.grid.insert(self.top, [" "] * self.cols)
                self.bg.pop(self.bot)
                self.bg.insert(self.top, [None] * self.cols)
                self.rev.pop(self.bot)
                self.rev.insert(self.top, [False] * self.cols)

    def feed(self, data):
        text = self.pend + self.dec.decode(data)
        self.pend = ""
        i, n = 0, len(text)
        while i < n:
            ch = text[i]
            if ch == "\x1b":
                if i + 1 >= n:
                    self.pend = text[i:]
                    break
                nxt = text[i + 1]
                if nxt == "[":
                    j = i + 2
                    while j < n and not ("@" <= text[j] <= "~"):
                        j += 1
                    if j >= n:
                        self.pend = text[i:]
                        break
                    self.csi(text[i + 2:j], text[j])
                    i = j + 1
                    continue
                if nxt == "]":
                    j = i + 2
                    while j < n:
                        if text[j] == "\x07":
                            j += 1
                            break
                        if text[j] == "\x1b" and j + 1 < n and text[j + 1] == "\\":
                            j += 2
                            break
                        j += 1
                    if j >= n:
                        self.pend = text[i:]
                        break
                    i = j
                    continue
                if nxt in "PX^_":
                    j = i + 2
                    while j < n:
                        if text[j] == "\x1b" and j + 1 < n and text[j + 1] == "\\":
                            j += 2
                            break
                        j += 1
                    if j >= n:
                        self.pend = text[i:]
                        break
                    i = j
                    continue
                if nxt in "()*+":
                    if i + 2 >= n:
                        self.pend = text[i:]
                        break
                    i += 3
                    continue
                i += 2
                continue
            if ch == "\r":
                self.c = 0
            elif ch == "\n":
                self.newline()
            elif ch == "\b":
                self.c = max(0, self.c - 1)
            elif ord(ch) >= 0x20:
                self.put(ch)
            i += 1

    def csi(self, params, final):
        p = params.lstrip("?")
        parts = []
        for x in p.split(";"):
            try:
                parts.append(int(x) if x != "" else 0)
            except ValueError:
                parts.append(0)
        a = parts[0] if parts else 0
        if final in "Hf":
            self.r = max(0, min(self.rows - 1, (parts[0] if len(parts) > 0 and parts[0] else 1) - 1))
            self.c = max(0, min(self.cols - 1, (parts[1] if len(parts) > 1 and parts[1] else 1) - 1))
        elif final == "A":
            self.r = max(0, self.r - (a or 1))
        elif final == "B":
            self.r = min(self.rows - 1, self.r + (a or 1))
        elif final == "C":
            self.c = min(self.cols - 1, self.c + (a or 1))
        elif final == "D":
            self.c = max(0, self.c - (a or 1))
        elif final == "G":
            self.c = max(0, min(self.cols - 1, (a or 1) - 1))
        elif final == "d":
            self.r = max(0, min(self.rows - 1, (a or 1) - 1))
        elif final == "m":
            self._apply_sgr(parts)
        elif final == "J":
            if a in (2, 3):
                self.grid = [[" "] * self.cols for _ in range(self.rows)]
                self.bg = [[None] * self.cols for _ in range(self.rows)]
                self.rev = [[False] * self.cols for _ in range(self.rows)]
            elif a == 0:
                for cc in range(self.c, self.cols):
                    self._clear_cell(self.r, cc)
                for rr in range(self.r + 1, self.rows):
                    self.grid[rr] = [" "] * self.cols
                    self.bg[rr] = [None] * self.cols
                    self.rev[rr] = [False] * self.cols
        elif final == "K":
            if a == 0:
                for cc in range(self.c, self.cols):
                    self._clear_cell(self.r, cc)
            elif a == 1:
                for cc in range(0, self.c + 1):
                    self._clear_cell(self.r, cc)
            elif a == 2:
                self.grid[self.r] = [" "] * self.cols
                self.bg[self.r] = [None] * self.cols
                self.rev[self.r] = [False] * self.cols
        elif final == "X":
            for cc in range(self.c, min(self.cols, self.c + (a or 1))):
                self._clear_cell(self.r, cc)
        elif final == "S" and params == p:
            self.scroll(a or 1)
        elif final == "T" and len(parts) < 2 and params == p:
            self.scroll(-(a or 1))
        elif final == "r" and params == p:
            self.top = (a or 1) - 1
            self.bot = (parts[1] if len(parts) > 1 and parts[1] else self.rows) - 1
            self.r = self.c = 0
        elif final == "h" and params.startswith("?") and p == "1049":
            self.grid = [[" "] * self.cols for _ in range(self.rows)]
            self.bg = [[None] * self.cols for _ in range(self.rows)]
            self.rev = [[False] * self.cols for _ in range(self.rows)]
            self.r = self.c = 0

    def lines(self):
        return ["".join(row).rstrip() for row in self.grid]

    def text(self):
        return "\n".join(self.lines())

    def find(self, needle):
        for r, line in enumerate(self.lines()):
            c = line.find(needle)
            if c >= 0:
                return (r, c)
        return None


class PtyProc:
    def __init__(self, args, env, cwd=None, cols=110, rows=32):
        self.master, self.slave = pty.openpty()
        fcntl.ioctl(self.slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        self.proc = subprocess.Popen(
            [BIN] + args,
            stdin=self.slave,
            stdout=self.slave,
            stderr=self.slave,
            env=env,
            cwd=cwd,
            close_fds=True,
            preexec_fn=os.setsid,
        )
        os.close(self.slave)
        self.buf = b""
        self.screen = Screen(cols, rows)

    def _feed(self, data):
        self.buf += data
        self.screen.feed(data)

    def screen_text(self):
        return self.screen.text()

    def mouse_click(self, col, row):
        self.send(f"\x1b[<0;{col + 1};{row + 1}M\x1b[<0;{col + 1};{row + 1}m")

    def wait_screen(self, needle, timeout=5.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if needle in self.screen_text():
                return True
            self.drain(0.03)
        return needle in self.screen_text()

    def wait_gone_screen(self, needle, timeout=5.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if needle not in self.screen_text():
                return True
            self.drain(0.03)
        return needle not in self.screen_text()

    def text(self):
        return strip_ansi(self.buf)

    def read_until(self, needle, timeout=10.0, start_pos=0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if needle in strip_ansi(self.buf[start_pos:]):
                return True
            r, _, _ = select.select([self.master], [], [], max(0.02, min(0.15, end - time.monotonic())))
            if r:
                try:
                    data = os.read(self.master, 65536)
                except OSError:
                    break
                if not data:
                    break
                self._feed(data)
        return needle in strip_ansi(self.buf[start_pos:])

    def mark(self):
        return len(self.buf)

    def send(self, s):
        if isinstance(s, str):
            s = s.encode("utf-8")
        os.write(self.master, s)

    def drain(self, dur=0.15):
        end = time.monotonic() + dur
        while time.monotonic() < end:
            r, _, _ = select.select([self.master], [], [], max(0.01, end - time.monotonic()))
            if r:
                try:
                    data = os.read(self.master, 65536)
                except OSError:
                    break
                if not data:
                    break
                self._feed(data)

    def wait_exit(self, timeout=5.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            rc = self.proc.poll()
            if rc is not None:
                self.drain(0.1)
                return rc
            self.drain(0.05)
        self.proc.kill()
        return self.proc.wait()

    def close(self):
        try:
            os.close(self.master)
        except OSError:
            pass


def sse(event_type, **fields):
    payload = dict(type=event_type, **fields)
    return f"event: {event_type}\ndata: {json.dumps(payload)}\n\n".encode("utf-8")


def reply(text=None, calls=(), usage=(1000, 50), cache_read=0, cost=None):
    start_usage = dict(
        input_tokens=usage[0],
        cache_creation_input_tokens=0,
        cache_read_input_tokens=cache_read,
        output_tokens=1,
    )
    if cost is not None:
        start_usage["cost"] = cost
    out = sse(
        "message_start",
        message=dict(
            id="m",
            type="message",
            role="assistant",
            model="replay",
            content=[],
            stop_reason=None,
            usage=start_usage,
        ),
    )
    if text:
        out += (
            sse("content_block_start", index=0, content_block=dict(type="text", text=""))
            + sse("content_block_delta", index=0, delta=dict(type="text_delta", text=text))
            + sse("content_block_stop", index=0)
        )
    for i, (cid, name, args) in enumerate(calls):
        out += (
            sse("content_block_start", index=i, content_block=dict(type="tool_use", id=cid, name=name, input={}))
            + sse("content_block_delta", index=i, delta=dict(type="input_json_delta", partial_json=json.dumps(args)))
            + sse("content_block_stop", index=i)
        )
    stop = "tool_use" if calls else "end_turn"
    out += sse("message_delta", delta=dict(stop_reason=stop, stop_sequence=None), usage=dict(output_tokens=usage[1]))
    out += sse("message_stop")
    return out


class LoopbackServer:
    def __init__(self):
        self.lock = threading.Lock()
        self.queue = []
        self.seen = []
        self.get_queue = []
        self.get_seen = []
        self.models_body = json.dumps({"object": "list", "data": [{"id": "m1"}, {"id": "m2"}]})
        self.models_status = 200
        self.catalog_body = "{}"
        self.catalog_status = 200
        self.catalog_seen = []
        srv_self = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                auth = self.headers.get("x-api-key") or self.headers.get("authorization") or ""
                catalog_req = self.path.startswith("/catalog")
                with srv_self.lock:
                    if catalog_req:
                        srv_self.catalog_seen.append(self.path)
                        item = (srv_self.catalog_status, srv_self.catalog_body)
                    else:
                        srv_self.get_seen.append((self.path, auth))
                        if srv_self.get_queue:
                            item = srv_self.get_queue.pop(0)
                        else:
                            item = (srv_self.models_status, srv_self.models_body)
                status = item[0]
                body = item[1]
                if isinstance(body, str):
                    body = body.encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    self.wfile.flush()
                except OSError:
                    pass

            def do_POST(self):
                ln = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(ln)
                auth = self.headers.get("x-api-key") or self.headers.get("authorization") or ""
                with srv_self.lock:
                    srv_self.seen.append((auth, raw.decode("utf-8", "replace")))
                    item = srv_self.queue.pop(0) if srv_self.queue else ("fast", reply("ok"))
                kind, payload = item
                if kind == "hold":
                    payload[0].wait(timeout=5.0)
                    body = payload[1]
                    status = 200
                    ctype = "text/event-stream"
                elif kind == "error":
                    status = payload[0]
                    body = payload[1] if isinstance(payload[1], bytes) else str(payload[1]).encode("utf-8")
                    ctype = "application/json"
                else:
                    status = 200
                    body = payload
                    ctype = "text/event-stream"
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    self.wfile.flush()
                except OSError:
                    pass

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def set_script(self, items):
        with self.lock:
            self.queue = list(items)

    def set_catalog(self, body, status=200):
        self.catalog_body = body if isinstance(body, str) else json.dumps(body)
        self.catalog_status = status
        with self.lock:
            self.catalog_seen = []

    def set_models(self, models):
        data = []
        for m in models:
            if isinstance(m, dict):
                entry = dict(m)
                if "context" in entry:
                    entry["context_length"] = entry.pop("context")
                data.append(entry)
            else:
                data.append({"id": m})
        self.models_body = json.dumps({"object": "list", "data": data})
        self.models_status = 200
        with self.lock:
            self.get_queue = []

    def set_get_script(self, items):
        with self.lock:
            self.get_queue = list(items)

    def close(self):
        self.srv.shutdown()


def _init_git_project(proj):
    subprocess.run(["git", "init", "-q", "-b", "main", proj], env=dict(os.environ), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)


def make_env(td, port, with_provider=True, with_project_cfg=False):
    home = os.path.join(td, "home")
    cfg_dir = os.path.join(home, ".config", "bloodrun")
    data_dir = os.path.join(td, "data")
    proj = os.path.join(td, "proj")
    os.makedirs(cfg_dir, exist_ok=True)
    os.makedirs(data_dir, exist_ok=True)
    os.makedirs(proj, exist_ok=True)
    _init_git_project(proj)
    cfg_path = os.path.join(cfg_dir, "config.toml")
    if with_provider:
        with open(cfg_path, "w") as f:
            f.write(
                'mode = "ask"\n\n'
                '[provider.local]\n'
                'wire = "anthropic-messages"\n'
                f'url = "http://127.0.0.1:{port}"\n'
                'key = ""\n\n'
                '[model."local/m1"]\n'
                'context = 100000\n\n'
                '[model."local/m2"]\n'
                'context = 50000\n'
                '\n[cache]\n'
                'catalog = false\n'
            )
    else:
        with open(cfg_path, "w") as f:
            f.write('mode = "ask"\n\n[cache]\ncatalog = false\n')
    if with_project_cfg:
        os.makedirs(os.path.join(proj, ".bloodrun"), exist_ok=True)
        with open(os.path.join(proj, ".bloodrun", "config.toml"), "w") as f:
            f.write('mode = "ask"\n')
    env = dict(os.environ)
    env["HOME"] = home
    env["XDG_CONFIG_HOME"] = os.path.join(home, ".config")
    env["XDG_DATA_HOME"] = data_dir
    env["BLOODRUN_DATA_HOME"] = data_dir
    env["TERM"] = "xterm-256color"
    env["SSH_CONNECTION"] = "test"
    env["BLOODRUN_NOTIFY"] = "off"
    for k in (
        "BLOODRUN_PROVIDER", "BLOODRUN_MODEL", "BLOODRUN_PROVIDER_URL", "BLOODRUN_PROVIDER_KEY",
        "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY",
        "GEMINI_API_KEY", "CUSTOM_API_KEY", "BRAVE_API_KEY", "EXA_API_KEY", "TAVILY_API_KEY",
        "PARALLEL_API_KEY", "TINYFISH_API_KEY", "FIRECRAWL_API_KEY",
    ):
        env.pop(k, None)
    return env, proj, data_dir


def allow_commands(env, *rules):
    """Only macOS has the read-only sandbox, so elsewhere reading commands ask too."""
    path = os.path.join(env["XDG_CONFIG_HOME"], "bloodrun", "config.toml")
    with open(path, "a") as f:
        f.write("\n[permissions]\nallow = %s\n" % json.dumps([f"shell({r})" for r in rules]))


def wait_seen(srv, count, timeout=6.0, proc=None):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if len(srv.seen) >= count:
            return True
        if proc is not None:
            proc.drain(0.02)
        else:
            time.sleep(0.02)
    return len(srv.seen) >= count


def rewrite_m2_context(env, value=5):
    path = os.path.join(env["HOME"], ".config", "bloodrun", "config.toml")
    txt = open(path).read().replace("context = 50000", f"context = {value}")
    open(path, "w").write(txt)


def test_main_flows(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True, with_project_cfg=True)
        open(os.path.join(proj, "AGENTS.md"), "w").write("UNTRUSTED_AGENTS_MARKER_777")
        srv.set_script([
            ("fast", reply("ONE", usage=(1000, 50))),
            ("fast", reply("TWO", usage=(1000, 50))),
            ("fast", reply("THREE", usage=(1000, 50))),
            ("fast", reply("FOUR", usage=(1000, 50))),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0)
        # untrusted folder notice even when provider is configured
        assert p.read_until("folder not trusted", 5.0), f"Expected untrusted folder notice:\n{p.text()}"
        print("PASS 13-untrusted-folder-notice")
        assert p.wait_screen("AGENTS.md skipped", 5.0), f"Expected AGENTS skipped notice:\n{p.screen_text()}"
        print("PASS 5a-agents-untrusted-skipped-notice")

        # 4 requests of ~1,050 tokens must NOT show 4,200
        for label, want in [("a", "ONE"), ("b", "TWO"), ("c", "THREE"), ("d", "FOUR")]:
            m = p.mark()
            p.send(f"{label}\r")
            assert p.read_until(want, 10.0, start_pos=m)
            p.drain(0.25)
        # type "/context\r" in ONE single write
        m = p.mark()
        p.send("/context\r")
        assert p.read_until("Context and cache", 5.0, start_pos=m), f"/context failed:\n{p.text()[-600:]}"
        assert p.wait_screen("Kept for", 3.0), f"/context did not finish drawing:\n{p.screen_text()}"
        ctx_screen = p.screen_text()
        assert "not counted" not in ctx_screen and re.search(r"Tools +~\d", ctx_screen), f"Expected counted tools:\n{ctx_screen}"
        assert "4k" not in ctx_screen and "4.2k" not in ctx_screen, f"Conversation tokens summed instead of current:\n{ctx_screen}"
        assert "1k of 100k tokens" in ctx_screen, f"Context used should be current 1k, not 0:\n{ctx_screen}"
        assert "0 of" not in ctx_screen and "0 used" not in ctx_screen, f"Context showed zero:\n{ctx_screen}"
        assert re.search(r"System +~", ctx_screen) and re.search(r"Conversation +~", ctx_screen), f"Estimated parts must be approximate:\n{ctx_screen}"
        assert "limit from your setting" in ctx_screen, f"Expected where the limit comes from:\n{ctx_screen}"
        print("PASS 9-context-current-size-and-unknowns + 12-slash-batch")
        p.send("\x1b")
        assert p.wait_gone_screen("Context and cache", 3.0), p.screen_text()
        # palette path opens the same real context numbers.
        p.send("\x0b")
        assert p.wait_screen("Type a command", 3.0), f"Palette did not open:\n{p.screen_text()}"
        p.send("context")
        p.drain(0.1)
        p.send("\r")
        assert p.wait_screen("Context and cache", 3.0), f"Palette context did not open:\n{p.screen_text()}"
        p.drain(0.25)
        pal_ctx = p.screen_text()
        assert "1k of 100k tokens" in pal_ctx and "0 of" not in pal_ctx and re.search(r"System +~", pal_ctx), f"Palette context wrong:\n{pal_ctx}"
        print("PASS 15-context-from-palette")
        p.send("\x1b")
        assert p.wait_gone_screen("Context and cache", 3.0), p.screen_text()
        # Verify the request never contained the untrusted AGENTS.md.
        assert "UNTRUSTED_AGENTS_MARKER_777" not in srv.seen[-1][1], "Untrusted AGENTS.md was sent to the model!"
        print("PASS 5b-agents-untrusted-not-in-request")

        # multi-line long command keeps lines, blocks Allow until end, shows "waiting for you"
        long_cmd = "echo start\nrm -rf ./important\n" + "\n".join(f"echo line-{i}" for i in range(12)) + "\necho THE-END"
        srv.set_script([
            ("fast", reply(calls=[("call_0", "shell", {"command": long_cmd})])),
            ("fast", reply("DENIED_DONE")),
        ])
        m = p.mark()
        p.send("run long\r")
        assert p.read_until("waiting for you", 10.0, start_pos=m), f"Missing waiting for you:\n{strip_ansi(p.buf[m:])}"
        assert p.read_until("Show more", 5.0, start_pos=m), f"Allow should be blocked before scroll:\n{strip_ansi(p.buf[m:])}"
        assert p.wait_screen("echo start", 5.0) and p.wait_screen("rm -rf ./important", 5.0), p.screen_text()
        q_screen = p.screen_text()
        assert "echo startrm -rf" not in q_screen, "Lines were joined together!"
        print("PASS 1-multiline-scroll-gate + 11-waiting-for-you")
        # Deny immediately without scrolling (after the 300ms approval guard)
        time.sleep(0.35)
        p.send("n\r")
        assert p.read_until("DENIED_DONE", 10.0, start_pos=m)
        print("PASS 1-deny-without-scroll")

        # scroll a long approval to its end; Allow becomes available.
        srv.set_script([
            ("fast", reply(calls=[("call_1", "shell", {"command": long_cmd})])),
            ("fast", reply("LONG_ALLOWED")),
        ])
        m = p.mark()
        p.send("scroll long\r")
        assert p.wait_screen("Run this command?", 8.0), f"No long question:\n{p.screen_text()}"
        assert p.wait_screen("Show more  y", 3.0), f"Allow not gated:\n{p.screen_text()}"
        assert "Allow  y" not in p.screen_text(), f"Allow visible before end:\n{p.screen_text()}"
        time.sleep(0.31)
        p.send("y")  # shows the next part, allows nothing
        assert p.wait_screen("THE-END", 3.0), f"End of long command never visible:\n{p.screen_text()}"
        assert p.wait_screen("Allow  y", 3.0), f"Allow not enabled after end:\n{p.screen_text()}"
        time.sleep(0.31)
        p.send("y\r")
        assert p.read_until("LONG_ALLOWED", 8.0, start_pos=m), f"Long command not allowed:\n{p.screen_text()}"
        print("PASS 2-long-approval-scroll-and-allow")

        # write shows content and edit shows - / + lines
        srv.set_script([
            ("fast", reply(calls=[("call_0", "write", {"path": "note.txt", "content": "hello world\nline2"})])),
            ("fast", reply("WRITE_DENIED")),
        ])
        m = p.mark()
        p.send("write file\r")
        assert p.wait_screen("Write note.txt?", 10.0), p.screen_text()
        # Only changed cells are sent, so the text is looked for on the screen.
        assert p.wait_screen("hello world", 5.0), f"No content in the question:\n{p.screen_text()}"
        time.sleep(0.35)
        p.send("n\r")
        assert p.read_until("WRITE_DENIED", 10.0, start_pos=m)
        print("PASS 2-write-shows-content")

        # a long file can be allowed at once, without scrolling through it
        srv.set_script([
            ("fast", reply(calls=[("call_0", "write", {"path": "long.txt", "content": "\n".join(f"row {i}" for i in range(60))})])),
            ("fast", reply("LONG_WRITE_OK")),
        ])
        m = p.mark()
        p.send("write long file\r")
        assert p.wait_screen("more lines", 10.0), p.screen_text()
        assert "Allow  y" in p.screen_text() and "Show more" not in p.screen_text(), p.screen_text()
        time.sleep(0.35)
        p.send("y\r")
        assert p.read_until("LONG_WRITE_OK", 10.0, start_pos=m), p.screen_text()
        print("PASS 2-long-write-allowed-at-once")

        # a mode change while working counts from the next tool call
        gate = threading.Event()
        srv.set_script([
            ("hold", (gate, reply(calls=[("call_0", "write", {"path": "new.txt", "content": "hello"})]))),
            ("fast", reply("MODE_DONE")),
        ])
        m = p.mark()
        p.send("write slow\r")
        p.drain(0.25)
        p.send("\t")
        assert p.wait_screen("auto edit", 5.0), p.screen_text()
        gate.set()
        assert p.read_until("MODE_DONE", 10.0, start_pos=m), p.screen_text()
        assert open(os.path.join(proj, "new.txt")).read() == "hello"
        assert "Write new.txt?" not in strip_ansi(p.buf[m:])
        print("PASS 3-mode-applies-at-the-next-call")

        # a no that was given stays a no, however soon the mode changes after it
        p.send("\t\t\t")
        assert p.wait_screen("ask first", 5.0), p.screen_text()
        for i, wait in enumerate((0, 0.005, 0.02)):
            srv.set_script([
                ("fast", reply(calls=[("call_0", "write", {"path": f"raced{i}.txt", "content": "no"})])),
                ("fast", reply(f"RACE{i}_DONE")),
            ])
            m = p.mark()
            p.send("race\r")
            assert p.wait_screen(f"raced{i}.txt", 8.0), p.screen_text()
            assert p.wait_screen("Allow  y", 8.0), p.screen_text()
            time.sleep(0.4)
            p.send("n\r")
            time.sleep(wait)
            p.send("\t")
            assert p.read_until(f"RACE{i}_DONE", 10.0, start_pos=m), p.screen_text()
            assert not os.path.exists(os.path.join(proj, f"raced{i}.txt"))
            p.send("\t\t\t")
            assert p.wait_screen("ask first", 5.0), p.screen_text()
        p.send("\t")
        assert p.wait_screen("auto edit", 5.0), p.screen_text()
        print("PASS 3-a-no-stays-a-no")

        # full auto: one Enter, then a waiting question is answered by the change
        srv.set_script([
            ("fast", reply(calls=[("call_0", "shell", {"command": "echo $(echo ONE) > one.txt"})])),
            ("fast", reply(calls=[("call_1", "shell", {"command": "echo $(echo TWO) > two.txt"})])),
            ("fast", reply(calls=[("call_2", "shell", {"command": "echo x > .bloodrun/config.toml"})])),
            ("fast", reply("FULL_DONE")),
        ])
        m = p.mark()
        p.send("go\r")
        assert p.wait_screen("Run this command?", 8.0), p.screen_text()
        p.send("\t")
        assert p.wait_screen("Full auto runs every command", 5.0), p.screen_text()
        assert not os.path.exists(os.path.join(proj, "one.txt"))
        p.send("\r")
        assert p.wait_screen("settings folder", 10.0), p.screen_text()
        assert open(os.path.join(proj, "one.txt")).read() == "ONE\n"
        assert open(os.path.join(proj, "two.txt")).read() == "TWO\n"
        assert "full auto" in p.screen_text(), p.screen_text()
        time.sleep(0.35)
        p.send("n\r")
        assert p.read_until("FULL_DONE", 10.0, start_pos=m), p.screen_text()
        p.send("\t\t")
        assert p.wait_screen("ask first", 5.0), p.screen_text()
        print("PASS 3-full-auto")

        # quit immediately during a held turn exits promptly
        gate2 = threading.Event()
        srv.set_script([("hold", (gate2, reply("LATE")))])
        before = len(srv.seen)
        p.send("hold me\r")
        # Quit only once the message is with the server: sent a moment too early
        # it is queued, and a queued message comes back in the box on resume.
        assert wait_seen(srv, before + 1, 5.0, p), p.screen_text()
        p.send("/quit\r")
        t0 = time.monotonic()
        rc = p.wait_exit(5.0)
        dt = time.monotonic() - t0
        gate2.set()
        p.close()
        assert rc == 0 and dt < 4.5, f"Quit took {dt:.2f}s rc={rc}"
        assert "\x1b[?1049l" in p.buf.decode("utf-8", "replace")
        print(f"PASS 5-quit-during-turn-fast dt={dt:.2f}s rc={rc}")

        # context after resume shows a real non-zero approximate size.
        files = sorted(glob.glob(os.path.join(data_dir, "sessions", "*.jsonl")))
        assert files, "No session file created"
        sid = os.path.basename(files[0])[:-6]
        srv.set_script([("fast", reply("AFTER_RESUME"))])
        p2 = PtyProc(["--session", sid, "--model", "local/m1"], env, cwd=proj)
        assert p2.read_until("m1", 5.0), f"Resume failed:\n{p2.screen_text()}"
        p2.send("/context\r")
        assert p2.wait_screen("Context and cache", 5.0), f"Resume context failed:\n{p2.screen_text()}"
        p2.drain(0.3)
        rctx = p2.screen_text()
        assert "0 of" not in rctx and "0 used" not in rctx, f"Resume context zero:\n{rctx}"
        assert "approximate" in rctx and re.search(r"System +~", rctx), f"Resume context not approximate:\n{rctx}"
        assert "history" in rctx.lower() or "Prompt cache" in rctx
        p2.send("\x1b")
        assert p2.wait_gone_screen("Context and cache", 3.0), p2.screen_text()
        p2.send("/quit\r")
        rc2 = p2.wait_exit(5.0)
        p2.close()
        assert rc2 == 0
        print("PASS 15-context-after-resume")

        # no notification while focus is unknown (unit-tested too),
        # and -p mode skips untrusted AGENTS.md with one stderr line.
        srv.set_script([("fast", reply("HEADLESS_OK"))])
        hp = subprocess.run([BIN, "-p", "hello", "--model", "local/m1"], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
        assert hp.returncode == 0, f"headless failed rc={hp.returncode} err={hp.stderr}"
        assert "HEADLESS_OK" in hp.stdout
        assert "AGENTS.md skipped" in hp.stderr, f"Missing stderr skip line: {hp.stderr!r}"
        assert "UNTRUSTED_AGENTS_MARKER_777" not in srv.seen[-1][1], "headless sent untrusted AGENTS.md!"
        print("PASS 5c-headless-agents-skipped")


def test_first_run_and_api_key(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=False, with_project_cfg=True)
        project_cfg = os.path.join(proj, ".bloodrun", "config.toml")
        project_before = open(project_cfg).read()
        srv.set_models(["my-live-model"])
        srv.set_script([("fast", reply("KEY_SESSION_OK"))])
        p = PtyProc([], env, cwd=proj)
        open_connect(p)
        print("PASS 14-empty-connectors-note")

        # address first, format, key, model list, pick, save, live session
        p.send("3")  # Add any other address
        assert p.wait_screen("Add any other address", 4.0), p.screen_text()
        p.send("\t")  # switch OpenAI -> Anthropic
        assert p.wait_screen("Format: Anthropic", 3.0), p.screen_text()
        addr = f"http://127.0.0.1:{srv.port}"
        p.send("not-a-url\r")
        assert p.wait_screen("starting with http://", 3.0), p.screen_text()
        p.send(f"\x1b[200~{addr}\x1b[201~\r")
        assert p.wait_screen("Enter API key for", 4.0), p.screen_text()
        assert ("Address  " + addr) in p.screen_text(), p.screen_text()
        # The address is plain text, not a field: paste goes to the key.
        p.send("\x1b[200~sk-test-secret-999\x1b[201~\r")
        assert p.wait_screen("Pick models at 127.0.0.1", 5.0), p.screen_text()
        assert "my-live-model" in p.screen_text(), p.screen_text()
        p.send(" ")
        assert p.wait_screen("[x]", 2.0), p.screen_text()
        p.send("\r")
        assert p.wait_screen("Ready: my-live-model at 127.0.0.1", 6.0), f"Provider configure failed:\n{p.screen_text()}"
        assert "Saved" in p.screen_text(), p.screen_text()
        m = p.mark()
        p.send("hello key\r")
        assert p.read_until("KEY_SESSION_OK", 10.0, start_pos=m), f"In-memory key session failed:\n{p.text()[-800:]}"
        assert srv.seen[-1][1].count("my-live-model") == 1, "Model was wrong in request"
        assert srv.get_seen, "model list was not requested"
        assert "/v1/models" in srv.get_seen[-1][0], srv.get_seen[-1][0]
        assert "sk-test-secret-999" in srv.get_seen[-1][1] or "sk-test-secret-999" in srv.seen[-1][0], "key was not sent in header"
        assert "sk-test-secret-999" not in p.text()
        raw_out = p.buf.decode("utf-8", "replace")
        assert "\x07" not in raw_out and "\x1b]9;" not in raw_out and "\x1b]777;notify" not in raw_out and "\x1b]99;" not in raw_out
        assert_key_absent("sk-test-secret-999", td, p, raw_out)
        assert open(project_cfg).read() == project_before, "project config was modified"
        cfg = open(_cfg_path(env)).read()
        assert cfg.startswith('mode = "ask"\n'), cfg
        assert "[provider.custom]" in cfg
        assert 'wire = "anthropic-messages"' in cfg
        assert f'url = "{addr}"' in cfg
        assert 'key = "saved:custom"' in cfg
        assert 'models = ["my-live-model"]' in cfg
        assert 'model = "my-live-model"' in cfg
        keys_path = os.path.join(data_dir, "keys.json")
        assert json.load(open(keys_path))["custom"] == "sk-test-secret-999"
        assert (os.stat(keys_path).st_mode & 0o777) == 0o600
        assert "Key saved in " in p.screen_text(), p.screen_text()
        left_only = " ".join(line.split("│")[0] for line in p.screen_text().splitlines())
        assert "keys.json, readable only by you." in " ".join(left_only.split()), p.screen_text()
        p.send("/quit\r")
        rc = p.wait_exit(5.0)
        p.close()
        assert rc == 0
        print("PASS 8-in-memory-api-key-session-no-leak")



def test_provider_list(srv):
    """A listed provider shows its address; only the key and the pick step need input."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=False)
        env["BLOODRUN_PROVIDER_URL"] = f"http://127.0.0.1:{srv.port}/v1"
        srv.set_models(["some-model"])
        srv.set_script([("fast", reply("LISTED_SESSION_OK"))])
        p = PtyProc([], env, cwd=proj)
        open_connect(p)
        p.send("1")
        for name in ("DeepSeek", "Anthropic", "OpenAI", "OpenRouter", "Any other provider"):
            assert p.wait_screen(name, 3.0), p.screen_text()
        pos = p.screen.find("DeepSeek")
        p.mouse_click(pos[1] + 1, pos[0])
        assert p.wait_screen("Enter API key for DeepSeek", 3.0), p.screen_text()
        scr = p.screen_text()
        assert "Address  http://127.0.0.1:" in scr, scr
        assert "Hidden while you type. Saved for next time, readable only by you." in scr, scr
        assert "Paste a key or a reference (env:NAME, cmd:...)." in scr, scr
        assert "DEEPSEEK_API_KEY" in scr, scr
        assert "Type the model ID" not in scr and "Enter URL" not in scr, scr
        p.send("sk-list-secret-1\r")
        assert p.wait_screen("Pick models at 127.0.0.1", 5.0), p.screen_text()
        assert "some-model" in p.screen_text(), p.screen_text()
        p.send(" \r")
        assert p.wait_screen("Ready: some-model at 127.0.0.1", 6.0), p.screen_text()
        assert "Saved deepseek" in p.screen_text(), p.screen_text()
        cfg = open(os.path.join(env["HOME"], ".config", "bloodrun", "config.toml")).read()
        assert "[provider.deepseek]" in cfg
        assert 'wire = "openai-chat"' in cfg
        assert 'key = "saved:deepseek"' in cfg
        assert 'models = ["some-model"]' in cfg
        assert 'model = "some-model"' in cfg
        keys_path = os.path.join(data_dir, "keys.json")
        assert json.load(open(keys_path))["deepseek"] == "sk-list-secret-1"
        assert (os.stat(keys_path).st_mode & 0o777) == 0o600
        assert "sk-list-secret-1" not in cfg
        assert_key_absent("sk-list-secret-1", td, p, p.buf.decode("utf-8", "replace"))
        p.send("/quit\r")
        rc = p.wait_exit(5.0)
        p.close()
        assert rc == 0
        print("PASS 22-provider-list")



def test_cancel_during_tool_and_approval(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        marker = os.path.join(proj, "late_cancel.txt")
        marker2 = os.path.join(proj, "ran_after_esc.txt")
        marker3 = os.path.join(proj, "ran_after_ctrlc.txt")
        # A length nobody else uses, so the process can be found by its command.
        tag = f"sleep 2.{os.getpid():07d}"
        cmd = f"{tag}; echo LATE > {marker}"
        srv.set_script([
            ("fast", reply(calls=[("call_0", "shell", {"command": cmd})])),
            ("fast", reply(calls=[("call_1", "shell", {"command": f"echo RAN > {marker2}"})])),
            ("fast", reply(calls=[("call_2", "shell", {"command": f"echo RAN > {marker3}"})])),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        # 1. Esc cancels a running tool.
        p.send("run slow tool\r")
        assert p.wait_screen("Run this command?", 8.0), p.screen_text()
        time.sleep(0.35)
        p.send("y\r")
        assert p.wait_screen("running", 4.0), p.screen_text()
        m = p.mark()
        p.send("\x1b")
        assert p.read_until("cancelled", 4.0, start_pos=m), f"Esc did not cancel tool:\n{p.screen_text()}"
        assert p.wait_gone_screen("Run this command?", 3.0)
        ps = subprocess.run(["pgrep", "-f", tag], capture_output=True, text=True)
        assert ps.returncode != 0, f"Tool process survived cancel: {ps.stdout}"
        assert not os.path.exists(marker), "Cancelled tool still wrote its file"
        print("PASS 1-cancel-during-tool")

        # 2. Esc while a question waits cancels the turn and denies it.
        m = p.mark()
        p.send("ask esc\r")
        assert p.wait_screen("Run this command?", 8.0), p.screen_text()
        p.send("\x1b")
        assert p.read_until("cancelled", 4.0, start_pos=m), f"Esc did not cancel question:\n{p.screen_text()}"
        assert not os.path.exists(marker2), "Esc-cancelled approval ran the tool"
        print("PASS 1-esc-cancels-pending-question")

        # 3. First Ctrl+C while a question waits cancels/denies; second quits.
        m = p.mark()
        p.send("ask ctrlc\r")
        assert p.wait_screen("Run this command?", 8.0), p.screen_text()
        p.send("\x03")
        assert p.read_until("cancelled", 4.0, start_pos=m), f"Ctrl+C did not cancel question:\n{p.screen_text()}"
        assert not os.path.exists(marker3), "Ctrl+C-cancelled approval ran the tool"
        p.send("\x03")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0, f"rc={rc}"
        assert "\x1b[?1049l" in p.buf.decode("utf-8", "replace")
        print("PASS 1-ctrlc-cancels-question-and-twice-quits")


def test_copy_selected_text(srv):
    """Text picked with the mouse reaches the clipboard, also while a question is open."""
    def copied(p, start):
        raw = p.buf[start:].decode("utf-8", "replace")
        return [base64.b64decode(x).decode() for x in re.findall(r"\x1b\]52;c;([A-Za-z0-9+/=]+)", raw)]

    def drag(p, needle, release=True):
        rows = p.screen_text().split("\n")
        r = next(i for i, l in enumerate(rows) if needle in l)
        c = rows[r].index(needle)
        p.send(f"\x1b[<0;{c + 1};{r + 1}M")
        p.send(f"\x1b[<32;{c + len(needle) + 1};{r + 1}M")
        if release:
            p.send(f"\x1b[<0;{c + len(needle) + 1};{r + 1}m")

    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        srv.set_script([
            ("fast", reply("COPYME_ONE")),
            ("fast", reply(calls=[("c1", "shell", {"command": "touch copy_probe"})])),
            ("fast", reply("AFTER")),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0)
        p.send("one\r")
        assert p.wait_screen("COPYME_ONE", 5.0), p.screen_text()
        m = p.mark()
        drag(p, "COPYME_ONE")
        assert p.wait_screen("✓ copied", 3.0), p.screen_text()
        assert copied(p, m) == ["COPYME_ONE"], copied(p, m)
        m = p.mark()
        p.send("\x03")
        end = time.monotonic() + 3.0
        while not copied(p, m) and time.monotonic() < end:
            p.drain(0.03)
        assert copied(p, m) == ["COPYME_ONE"], copied(p, m)
        assert "again to quit" not in p.screen_text().lower(), p.screen_text()

        p.send("two\r")
        assert p.wait_screen("Run this command?", 5.0), p.screen_text()
        m = p.mark()
        drag(p, "COPYME_ONE", release=False)
        p.send("\x03")
        end = time.monotonic() + 3.0
        while not copied(p, m) and time.monotonic() < end:
            p.drain(0.03)
        assert copied(p, m) == ["COPYME_ONE"], copied(p, m)
        assert "Run this command?" in p.screen_text(), "Copying must not answer the question"
        p.send("\x03")
        p.drain(0.2)
        p.send("\x03")
        rc = p.wait_exit(5.0)
        p.close()
        assert rc == 0
        print("PASS 21-selected-text-is-copied")


def test_chat_selection_highlights_and_copies_exact_cells(srv):
    """Drag over many message shapes at multiple scroll positions and verify both
    highlighted screen cells and copied OSC 52 text match the dragged cells."""
    def copied(p, start):
        raw = p.buf[start:].decode("utf-8", "replace")
        return [base64.b64decode(x).decode() for x in re.findall(r"\x1b\]52;c;([A-Za-z0-9+/=]+)", raw)]

    def cell_width(ch):
        return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1

    def find_span(p, needle):
        rows = p.screen.lines()
        for r in range(1, len(rows)):
            line = rows[r]
            idx = line.find(needle)
            if idx >= 0:
                c0 = sum(cell_width(ch) for ch in line[:idx])
                w = sum(cell_width(ch) for ch in needle)
                return (r, c0, c0 + w - 1)
        raise AssertionError(f"needle {needle!r} not found in:\n{p.screen_text()}")

    def highlighted_text(p):
        out = []
        for r in range(p.screen.rows):
            chars = []
            for c in range(p.screen.cols):
                bg = p.screen.bg[r][c]
                if bg == ("rgb", 38, 79, 120) or p.screen.rev[r][c]:
                    ch = p.screen.grid[r][c]
                    if ch != "":
                        chars.append(ch)
            if chars:
                out.append("".join(chars))
        return "\n".join(out)

    def drag_check(p, needle, expected_copy=None, reverse=False, label=""):
        r, c0, c1 = find_span(p, needle)
        a, b = (c1, c0) if reverse else (c0, c1)
        m = p.mark()
        p.send(f"\x1b[<0;{a + 1};{r + 1}M")
        p.send(f"\x1b[<32;{b + 1};{r + 1}M")
        # Wait for highlight frame before releasing.
        end = time.monotonic() + 2.0
        want_hi = needle if expected_copy is None else expected_copy
        got_hi = ""
        while time.monotonic() < end:
            p.drain(0.03)
            got_hi = highlighted_text(p)
            if got_hi == want_hi:
                break
        assert got_hi == want_hi, f"[{label}] highlight mismatch: got {got_hi!r}, want {want_hi!r}\n{p.screen_text()}"
        p.send(f"\x1b[<0;{b + 1};{r + 1}m")
        end = time.monotonic() + 2.0
        got_cp = []
        while time.monotonic() < end:
            p.drain(0.03)
            got_cp = copied(p, m)
            if got_cp:
                break
        assert got_cp == [want_hi], f"[{label}] copy mismatch: got {got_cp!r}, want {want_hi!r}"
        # Clear selection before next drag.
        p.send("\x1b")
        p.drain(0.08)

    md_answer = (
        "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron pi rho sigma tau upsilon\n"
        "\n"
        "- bullet item here\n"
        "- inline `codeword` check\n"
        "\n"
        "```rs\n"
        "let answer_val = 42;\n"
        "```\n"
        "\n"
        "| ColA | ColB |\n"
        "| ---- | ---- |\n"
        "| cellOne | cellTwo |\n"
        "\n"
        "Wide: 你好世界 end\n"
        "pad1\npad2\npad3\npad4\npad5\npad6\npad7\npad8\npad9\npad10\n"
        "pad11\npad12\npad13\npad14\npad15\npad16\npad17\npad18\npad19\npad20\n"
        "TAIL_END"
    )
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        env["COLORTERM"] = "truecolor"
        srv.set_script([("fast", reply(md_answer))])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=60, rows=24)
        assert p.read_until("m1", 5.0)
        p.send("USER_PROMPT_TEXT\r")
        assert p.wait_screen("TAIL_END", 6.0), p.screen_text()

        # Scroll up to the top so user message, wrapped paragraph, bullet, inline code, code block, table are visible.
        for _ in range(15):
            p.send("\x1b[<64;20;10M")
            p.drain(0.02)
        assert p.wait_screen("USER_PROMPT_TEXT", 3.0), p.screen_text()

        drag_check(p, "PROMPT", label="user-fwd")
        drag_check(p, "PROMPT", reverse=True, label="user-rev")
        drag_check(p, "bullet item", label="bullet")
        drag_check(p, "codeword", label="inline-code")
        drag_check(p, "answer_val", label="code-block")
        # Scroll down 1 notch to bring table cells & wide-char line into view above the jump pill.
        p.send("\x1b[<65;20;10M")
        p.drain(0.15)
        drag_check(p, "cellOne", label="table-cell")
        p.send("\x1b[<65;20;10M")
        p.drain(0.15)
        drag_check(p, "你好世界", label="wide-chars")

        # Scroll back up and down 1 line inside the wrapped paragraph so the top paragraph is half scrolled off.
        for _ in range(5):
            p.send("\x1b[<64;20;10M")
            p.drain(0.02)
        p.send("\x1b[<65;20;10M")
        p.drain(0.15)
        drag_check(p, "bullet item", label="half-scrolled-bullet")
        drag_check(p, "inline", label="half-scrolled-inline")

        p.send("\x03")
        p.drain(0.15)
        p.send("\x03")
        rc = p.wait_exit(5.0)
        p.close()
        assert rc == 0
        print("PASS chat-selection-highlights-and-copies-exact-cells")


def test_summary_switch_failures(srv):
    # 1. Cancelled summary does not switch the model.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        rewrite_m2_context(env)
        gate = threading.Event()
        srv.set_script([
            ("fast", reply("ONE", usage=(100, 50))),
            ("hold", (gate, reply("SUMMARY"))),
            ("fast", reply("NEVER")),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0)
        p.send("one\r")
        assert p.wait_screen("ONE", 5.0), p.screen_text()
        p.send("\x0c")
        assert p.wait_screen("Switch model", 4.0), p.screen_text()
        p.send("m2\r")
        assert p.wait_screen("summarized first", 4.0), p.screen_text()
        before = len(srv.seen)
        p.send("y\r")
        assert wait_seen(srv, before + 1, 5.0, p), "summary request did not arrive"
        p.send("\x1b")
        assert p.wait_screen("model switch failed", 5.0), f"Expected failed switch:\n{p.screen_text()}"
        assert "switched model to local/m2" not in p.screen_text()
        gate.set()
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        print("PASS 3-cancelled-summary-does-not-switch")

    # 2. Failed (empty) summary does not switch the model.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        rewrite_m2_context(env)
        srv.set_script([
            ("fast", reply("ONE", usage=(100, 50))),
            ("fast", reply("", usage=(10, 5))),
            ("fast", reply("NEVER")),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0)
        p.send("one\r")
        assert p.wait_screen("ONE", 5.0), p.screen_text()
        p.send("\x0c")
        assert p.wait_screen("Switch model", 4.0)
        p.send("m2\r")
        assert p.wait_screen("summarized first", 4.0)
        p.send("y\r")
        assert p.wait_screen("model switch failed", 5.0), f"Expected failed switch:\n{p.screen_text()}"
        assert "switched model to local/m2" not in p.screen_text()
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        print("PASS 3-failed-summary-does-not-switch")

    # 3. Quit during a summarizing model switch exits promptly and restores terminal.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        rewrite_m2_context(env)
        gate = threading.Event()
        srv.set_script([
            ("fast", reply("ONE", usage=(100, 50))),
            ("hold", (gate, reply("SUMMARY"))),
            ("fast", reply("NEVER")),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0)
        p.send("one\r")
        assert p.wait_screen("ONE", 5.0), p.screen_text()
        p.send("\x0c")
        assert p.wait_screen("Switch model", 4.0)
        p.send("m2\r")
        assert p.wait_screen("summarized first", 4.0)
        before = len(srv.seen)
        p.send("y\r")
        assert wait_seen(srv, before + 1, 5.0, p), "summary request did not arrive"
        t0 = time.monotonic()
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        dt = time.monotonic() - t0
        gate.set()
        p.close()
        assert rc == 0 and dt < 3.5, f"Quit during summary hung or failed rc={rc} dt={dt:.2f}"
        assert "\x1b[?1049l" in p.buf.decode("utf-8", "replace")
        print(f"PASS 3-quit-during-summary dt={dt:.2f}s rc={rc}")


def test_api_key_cleanup(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=False)
        env["BLOODRUN_PROVIDER_URL"] = f"http://127.0.0.1:{srv.port}"
        p = PtyProc([], env, cwd=proj)
        open_connect(p)
        # Back click clears the typed key buffer.
        p.send("1")
        assert p.wait_screen("Which provider is your API key for?", 4.0), p.screen_text()
        p.send("2")  # Anthropic
        assert p.wait_screen("Enter API key for Anthropic", 4.0), p.screen_text()
        p.send("sk-old-secret-123")
        assert p.wait_screen("•", 3.0), p.screen_text()
        pos = p.screen.find("Back  esc")
        assert pos is not None, f"No Back button:\n{p.screen_text()}"
        p.mouse_click(pos[1] + 3, pos[0])
        assert p.wait_screen("Pick how to run models", 4.0), f"Back click failed:\n{p.screen_text()}"
        p.send("1")
        assert p.wait_screen("Which provider is your API key for?", 4.0), p.screen_text()
        p.send("2")
        assert p.wait_screen("Paste API key", 4.0), p.screen_text()
        p.send("\r")
        assert p.wait_screen("Paste an API key first", 3.0), f"Old key survived Back click:\n{p.screen_text()}"
        print("PASS 4a-back-click-clears-typed-key")
        # Esc from the key step clears the pending key; choosing another
        # address must not send the old key to it.
        p.send("\x1b")
        assert p.wait_screen("Pick how to run models", 4.0), p.screen_text()
        p.send("1")
        assert p.wait_screen("Which provider is your API key for?", 4.0), p.screen_text()
        p.send("2")
        assert p.wait_screen("Enter API key", 4.0), p.screen_text()
        p.send("sk-old-secret-123\r")
        assert p.wait_screen("Pick models at 127.0.0.1", 4.0), p.screen_text()
        p.send("\x1b")
        p.drain(0.1)
        p.send("\x1b")
        assert p.wait_screen("Pick how to run models", 4.0), p.screen_text()
        srv.set_models(["m1"])
        srv.set_script([("fast", reply("OTHER_ENDPOINT_OK"))])
        p.send("3")
        assert p.wait_screen("Add any other address", 4.0), p.screen_text()
        p.send("\t")
        assert p.wait_screen("Format: Anthropic", 3.0), p.screen_text()
        p.send(f"http://127.0.0.1:{srv.port}\r")
        assert p.wait_screen("Enter API key for", 4.0), p.screen_text()
        p.send("\r")  # empty key is allowed for another provider
        assert p.wait_screen("Pick models at 127.0.0.1", 6.0), p.screen_text()
        p.send(" \r")
        assert p.wait_screen("Ready: m1 at 127.0.0.1", 6.0), p.screen_text()
        m = p.mark()
        p.send("hello\r")
        assert p.read_until("OTHER_ENDPOINT_OK", 8.0, start_pos=m), p.screen_text()
        auth = srv.seen[-1][0]
        assert "sk-old-secret-123" not in auth, f"Old key leaked to other endpoint: {auth!r}"
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        print("PASS 4b-esc-then-other-option-clears-pending-key")



def test_reading_needs_no_question(srv):
    """Looking around a project asks nothing (macOS), a secret stays shut, and anything else still asks."""
    if sys.platform != "darwin":
        print("SKIP reading-without-a-question: needs the macOS sandbox")
        return
    with tempfile.TemporaryDirectory() as td:
        env, proj, _ = make_env(td, srv.port)
        proj = os.path.realpath(proj)
        _write(os.path.join(proj, "src", "a.ts"), "export const LOOK_AROUND = 1\n")
        _write(os.path.join(proj, ".env"), "KEY=NEVER_SHOWN_4412\n")
        base = len(srv.seen)
        srv.set_script([
            ("fast", reply(calls=[("r1", "shell", {"command": f"cd {proj} && ls -R src | head -200 && grep -rn 'LOOK_[A-Z]*' ."})])),
            ("fast", reply(calls=[("r2", "shell", {"command": "touch made.txt; echo NOW_IT_ASKS"})])),
            ("fast", reply("READ_DONE")),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("look around\r")
        assert p.wait_screen("Run this command?", 8.0), p.screen_text()
        assert "NOW_IT_ASKS" in p.screen_text(), f"The first question was for a reading command:\n{p.screen_text()}"
        body = srv.seen[base + 1][1]
        assert "a.ts" in body and "LOOK_AROUND" in body, body[-1500:]
        assert "NEVER_SHOWN_4412" not in body, "a secret file was read without a question"
        time.sleep(0.4)  # the box ignores keys for a moment
        p.send("n\r")
        assert p.wait_screen("READ_DONE", 8.0), p.screen_text()
        p.send("/quit\r")
        p.wait_exit(4.0)
        p.close()
        print("PASS 29-reading-needs-no-question")


def test_clear_chat_and_small_first_message(srv):
    """/clear empties this tab and the context; a first message stays small."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        srv.set_script([
            ("fast", reply("FIRST_REPLY", usage=(1000, 50))),
            ("fast", reply("SECOND_REPLY", usage=(1000, 50))),
        ])
        base = len(srv.seen)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=120, rows=30)
        assert p.wait_screen("m1", 5.0), p.screen_text()
        p.send("hi alpha\r")
        assert p.wait_screen("FIRST_REPLY", 10.0), p.screen_text()
        body = srv.seen[base][1]
        assert len(body) < 5200, (len(body), body)
        assert body.count(os.path.realpath(proj)) == 1, body
        p.drain(0.3)
        p.send("/clear\r")
        assert p.wait_gone_screen("FIRST_REPLY", 5.0), p.screen_text()
        p.drain(0.3)
        # The old chat gave up its tab, and nothing of it is sent again.
        assert "hi alpha" not in p.screen_text(), p.screen_text()
        p.send("beta\r")
        assert p.wait_screen("SECOND_REPLY", 10.0), p.screen_text()
        body = srv.seen[base + 1][1]
        assert "hi alpha" not in body and "FIRST_REPLY" not in body, body
        p.drain(0.3)
        p.send("/sessions\r")
        assert p.wait_screen("hi alpha", 5.0), p.screen_text()
        p.close()


def test_chat_tabs(srv):
    """A new chat leaves the earlier one open as a tab; tabs switch and close by click."""
    def click(p, needle, off=0):
        at = p.screen.find(needle)
        assert at and at[0] == 0, f"{needle!r} is not in the top line:\n{p.screen_text()}"
        p.mouse_click(at[1] + off, at[0])

    def top(p):
        return p.screen.lines()[0]

    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        srv.set_script([
            ("fast", reply("FIRST_REPLY", usage=(1000, 50))),
            ("fast", reply("SECOND_REPLY", usage=(1000, 50))),
            ("fast", reply("BACK_REPLY", usage=(1000, 50))),
        ])
        base = len(srv.seen)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=120, rows=30)
        assert p.wait_screen("m1", 5.0), p.screen_text()
        p.send("alpha topic\r")
        assert p.wait_screen("FIRST_REPLY", 10.0), p.screen_text()
        p.drain(0.3)
        click(p, "+")
        assert p.wait_gone_screen("FIRST_REPLY", 5.0), p.screen_text()
        assert p.wait_screen("new session", 5.0), p.screen_text()
        assert "alpha topic" in p.screen_text().splitlines()[1], p.screen_text()
        # An empty chat is not kept as a tab, and text typed in it is not lost.
        p.send("typed early")
        p.drain(0.2)
        click(p, "alpha topic")
        assert p.wait_screen("FIRST_REPLY", 5.0), p.screen_text()
        assert p.wait_gone_screen("new session", 3.0), p.screen_text()
        assert "typed early" in p.screen_text(), p.screen_text()
        p.send("\x7f" * 11)
        click(p, "+")
        assert p.wait_gone_screen("FIRST_REPLY", 5.0), p.screen_text()
        p.drain(0.2)
        p.send("beta topic\r")
        assert p.wait_screen("SECOND_REPLY", 10.0), p.screen_text()
        p.drain(0.3)
        assert "alpha topic" in top(p) and "beta topic" in top(p), p.screen_text()
        print("CHAT TABS 120x30:\n" + p.screen_text())
        click(p, "alpha topic")
        assert p.wait_screen("FIRST_REPLY", 5.0), p.screen_text()
        assert "SECOND_REPLY" not in p.screen_text() and "beta topic" in top(p), p.screen_text()
        p.send("more\r")
        assert p.wait_screen("BACK_REPLY", 10.0), p.screen_text()
        body = srv.seen[base + 2][1]
        assert "alpha topic" in body and "beta topic" not in body, body
        p.drain(0.3)
        # The mark next to the open tab closes it; the chat stays in the history.
        click(p, " x ", 1)
        assert p.wait_screen("SECOND_REPLY", 5.0), p.screen_text()
        p.drain(0.3)
        assert "alpha topic" not in top(p) and "beta topic" in top(p), p.screen_text()
        p.send("\x12")
        assert p.wait_screen("Chat history", 5.0), p.screen_text()
        assert p.wait_screen("alpha topic", 3.0), p.screen_text()
        p.close()
    print("PASS chat-tabs")


def test_resize_leaves_nothing_behind(srv):
    """Old lines the terminal moves about after a new size are wiped, and the screen is whole again."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, _ = make_env(td, srv.port)
        srv.set_script([("fast", reply("STILL_HERE"))])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("hello\r")
        assert p.wait_screen("STILL_HERE", 8.0), p.screen_text()
        p.drain(0.3)
        for cols, rows in ((82, 23), (120, 30)):
            fcntl.ioctl(p.master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            p.screen = Screen(cols, rows)
            os.killpg(p.proc.pid, signal.SIGWINCH)
            assert p.wait_screen("STILL_HERE", 5.0), p.screen_text()
            for row in p.screen.grid:
                row[-12:-4] = "SCRAPS##"
            assert p.wait_gone_screen("SCRAPS##", 5.0), p.screen_text()
            assert p.wait_screen("STILL_HERE", 5.0), p.screen_text()
            assert p.wait_screen("Ask, or type", 5.0), p.screen_text()
        p.send("/quit\r")
        p.wait_exit(4.0)
        p.close()
        print("PASS resize-leaves-nothing-behind")


def test_cancelled_shown_after_reopening(srv):
    """A stopped answer still says so when the chat is opened again, and the model is told."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, _ = make_env(td, srv.port)
        srv.set_script([("fast", reply(calls=[("c1", "shell", {"command": "touch never.txt"})]))])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("stop me\r")
        assert p.wait_screen("Run this command?", 8.0), p.screen_text()
        p.send("\x1b")
        assert p.wait_screen("cancelled before it finished", 5.0), p.screen_text()
        p.send("/quit\r")
        p.wait_exit(5.0)
        p.close()
        base = len(srv.seen)
        srv.set_script([("fast", reply("WENT_ON"))])
        p = PtyProc(["--model", "local/m1", "-c"], env, cwd=proj)
        assert p.wait_screen("cancelled before it finished", 8.0), p.screen_text()
        assert p.screen_text().count("cancelled before it finished") == 1, p.screen_text()
        p.send("go on\r")
        assert p.wait_screen("WENT_ON", 8.0), p.screen_text()
        assert "cancelled before it finished" in srv.seen[base][1], srv.seen[base][1][-1500:]
        p.send("/quit\r")
        p.wait_exit(4.0)
        p.close()
        print("PASS cancelled-shown-after-reopening")


def test_question_always_edit_and_precheck(srv):
    """"Always" covers the same command later, a changed command is what runs, and an edit that cannot work never asks."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        _write(os.path.join(proj, "a.txt"), "one\n")
        srv.set_script([
            ("fast", reply(calls=[("c0", "shell", {"command": "touch made.txt"})])),
            ("fast", reply(calls=[("c1", "shell", {"command": "touch made.txt"})])),
            ("fast", reply("ALWAYS_DONE")),
            ("fast", reply(calls=[("c2", "shell", {"command": "touch wrong.txt"})])),
            ("fast", reply("CHANGED_DONE")),
            ("fast", reply(calls=[("c3", "edit", {"path": "a.txt", "edits": [{"old": "nowhere", "new": "x"}]})])),
            ("fast", reply(calls=[("c4", "edit", {"path": "a.txt", "edits": [{"old": "one", "new": "two"}]})])),
            ("fast", reply("EDIT_DONE")),
        ])
        base = len(srv.seen)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
        assert p.read_until("m1", 5.0)
        p.send("go\r")
        assert p.wait_screen("Run this command?", 8.0), p.screen_text()
        scr = p.screen_text()
        assert "Always" in scr and "Edit" in scr, scr
        print(scr)
        time.sleep(0.35)
        p.send("aa")
        assert p.wait_screen("ALWAYS_DONE", 8.0), p.screen_text()
        assert os.path.exists(os.path.join(proj, "made.txt"))

        p.send("change it\r")
        assert p.wait_screen("touch wrong.txt", 8.0) and p.wait_screen("Run this command?", 3.0), p.screen_text()
        time.sleep(0.35)
        p.send("ee")
        assert p.wait_screen("Enter runs it, Esc goes back", 4.0), p.screen_text()
        print(p.screen_text())
        p.send("\x7f" * len("wrong.txt") + "right.txt\r")
        assert p.wait_screen("CHANGED_DONE", 8.0), p.screen_text()
        assert os.path.exists(os.path.join(proj, "right.txt")) and not os.path.exists(os.path.join(proj, "wrong.txt"))
        assert b"The user changed the command" in srv.seen[base + 4][1] if isinstance(srv.seen[base + 4][1], bytes) else "The user changed the command" in srv.seen[base + 4][1]

        # The first edit goes back to the model without a question; the second asks, coloured.
        p.send("edit it\r")
        assert p.wait_screen("Edit a.txt?", 8.0), p.screen_text()
        scr = p.screen_text()
        assert "+ two" in scr and "nowhere" not in scr, scr
        print(scr)
        time.sleep(0.35)
        p.send("yy")
        assert p.wait_screen("EDIT_DONE", 8.0), p.screen_text()
        assert open(os.path.join(proj, "a.txt")).read() == "two\n"
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        print("PASS question-always-edit-and-precheck")


def test_hidden_banner_compact(srv):
    # 1. Hidden characters are escaped visibly in the approval card.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        cmd = "echo BEFORE\x1b[31mMID\x1b]0;HIDDEN\x07AFTER\rTAIL\necho NEXT"
        srv.set_script([
            ("fast", reply(calls=[("call_0", "shell", {"command": cmd})])),
            ("fast", reply("CARD_DONE")),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0)
        p.send("go\r")
        assert p.wait_screen("Run this command?", 8.0), p.screen_text()
        p.drain(0.1)
        scr = p.screen_text()
        assert "^[[31m" in scr and "^[]0;HIDDEN" in scr, f"Hidden chars dropped in card:\n{scr}"
        assert "\\x07" in scr and "\\r" in scr and "echo NEXT" in scr, f"Hidden escapes missing:\n{scr}"
        time.sleep(0.35)
        p.send("n\r")
        assert p.wait_screen("CARD_DONE", 5.0), p.screen_text()
        p.send("/quit\r")
        p.wait_exit(4.0)
        p.close()
        print("PASS 7a-hidden-chars-escaped-in-card")

    # 2. Reason visible at 80x24 compact size.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        cmd = "echo hi > /tmp/br_ui_compact_reason_out"
        srv.set_script([
            ("fast", reply(calls=[("call_0", "shell", {"command": cmd})])),
            ("fast", reply("COMPACT_DONE")),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("go\r")
        assert p.wait_screen("Run this command?", 8.0), p.screen_text()
        scr = p.screen_text()
        assert "outside the project" in scr, f"Reason hidden in compact:\n{scr}"
        time.sleep(0.35)
        p.send("n\r")
        assert p.wait_screen("COMPACT_DONE", 5.0), p.screen_text()
        p.send("/quit\r")
        p.wait_exit(4.0)
        p.close()
        print("PASS 7b-reason-visible-at-80x24")

    # 3. Overlay banner: short question shows tool, reason, full text and Allow.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        gate = threading.Event()
        short_cmd = "echo BANNEROUT > /tmp/br_ui_banner_short_out"
        srv.set_script([
            ("hold", (gate, reply(calls=[("call_0", "shell", {"command": short_cmd})]))),
            ("fast", reply("BANNER_OK")),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0)
        before = len(srv.seen)
        p.send("go\r")
        assert wait_seen(srv, before + 1, 5.0, p), "request did not arrive"
        p.send("\x0b")
        assert p.wait_screen("Type a command", 4.0), p.screen_text()
        gate.set()
        assert p.wait_screen("Run this command?", 5.0), p.screen_text()
        scr = p.screen_text()
        assert "[shell]" in scr and "outside the project" in scr, f"Banner missing tool/reason:\n{scr}"
        assert short_cmd in scr, f"Banner missing full command:\n{scr}"
        assert "Allow  click" in scr, f"Short banner should allow:\n{scr}"
        print("PASS 7c-banner-tool-reason-full-text")
        p.send("\x1b")
        assert p.wait_gone_screen("Type a command", 4.0), p.screen_text()
        assert p.wait_screen("Run this command?", 4.0), p.screen_text()
        time.sleep(0.35)
        p.send("n\r")
        assert p.wait_screen("BANNER_OK", 5.0), p.screen_text()

        # Long question in the banner offers no Allow and says to close overlay.
        gate2 = threading.Event()
        long_cmd = "touch made.txt; echo start\n" + "\n".join(f"echo L{i}" for i in range(10)) + "\necho END"
        srv.set_script([
            ("hold", (gate2, reply(calls=[("call_1", "shell", {"command": long_cmd})]))),
            ("fast", reply("LONG_BANNER_DONE")),
        ])
        before = len(srv.seen)
        p.send("long go\r")
        assert wait_seen(srv, before + 1, 5.0, p), "long request did not arrive"
        p.send("\x0b")
        assert p.wait_screen("Type a command", 4.0), p.screen_text()
        gate2.set()
        assert p.wait_screen("Full text does not fit here", 5.0), f"Long banner should refuse Allow:\n{p.screen_text()}"
        scr = p.screen_text()
        assert "[shell]" in scr, f"Long banner missing tool:\n{scr}"
        assert "Allow  click" not in scr, f"Long banner offered Allow:\n{scr}"
        assert "close" in scr.lower(), f"Long banner did not say to close overlay:\n{scr}"
        print("PASS 7d-banner-long-closed")
        p.send("\x1b")
        assert p.wait_screen("Run this command?", 4.0), p.screen_text()
        time.sleep(0.35)
        p.send("n\r")
        assert p.wait_screen("LONG_BANNER_DONE", 5.0), p.screen_text()
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0


def test_queued_saved_and_restored(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        gate = threading.Event()
        srv.set_script([
            ("hold", (gate, reply("FIRST_HELD"))),
            ("fast", reply("RESTORED_REPLY")),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0)
        before = len(srv.seen)
        p.send("first prompt\r")
        assert wait_seen(srv, before + 1, 5.0, p), "first request did not arrive"
        p.send("queued saved msg\r")
        assert p.wait_screen("queued saved msg", 4.0), p.screen_text()
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        gate.set()
        p.close()
        assert rc == 0
        files = sorted(glob.glob(os.path.join(data_dir, "sessions", "*.jsonl")))
        assert files, "No session file"
        txt = open(files[0]).read()
        assert "queued message not sent:" in txt and "queued saved msg" in txt, f"Queued note not saved:\n{txt}"
        sid = os.path.basename(files[0])[:-6]
        print("PASS 9a-queued-note-saved-on-quit")

        p2 = PtyProc(["--session", sid, "--model", "local/m1"], env, cwd=proj)
        assert p2.read_until("m1", 5.0), p2.screen_text()
        assert p2.wait_screen("queued saved msg", 5.0), f"Queued text not restored on resume:\n{p2.screen_text()}"
        m = p2.mark()
        p2.send("\r")
        assert p2.read_until("RESTORED_REPLY", 8.0, start_pos=m), f"Restored text not sent:\n{p2.screen_text()}"
        assert "queued saved msg" in srv.seen[-1][1], "Restored message was not sent as prompt"
        p2.send("/quit\r")
        rc2 = p2.wait_exit(4.0)
        p2.close()
        assert rc2 == 0
        print("PASS 9b-queued-restored-in-message-box")


def test_queue_list_edit_remove_send(srv):
    for cols, rows in ((110, 32), (80, 24)):
        with tempfile.TemporaryDirectory() as td:
            env, proj, data_dir = make_env(td, srv.port, with_provider=True)
            gate = threading.Event()
            srv.set_script([("hold", (gate, reply("HELD"))), ("fast", reply("QUEUE_DONE"))])
            p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=cols, rows=rows)
            assert p.read_until("m1", 5.0)
            base = len(srv.seen)
            p.send("start\r")
            assert wait_seen(srv, base + 1, 5.0, p)
            for i, t in enumerate(("alpha task", "beta task", "gamma task", "delta task")):
                p.send(t + "\r")
                assert p.wait_screen((("next " if i == 0 else "then ") + t) if i < 3 else "and 1 more", 4.0), p.screen_text()
            print(p.screen_text())
            # up goes to the last one, up again to the third; delete removes it
            p.send("\x1b[A")
            assert p.wait_screen("> then delta task", 4.0), p.screen_text()
            p.send("\x1b[A")
            assert p.wait_screen("> then gamma task", 4.0), p.screen_text()
            p.send("\x7f")
            assert p.wait_gone_screen("gamma task", 4.0), p.screen_text()
            # edit the second one: it leaves the list, then goes back to its place
            p.send("\x1b[A")
            assert p.wait_screen("> then beta task", 4.0), p.screen_text()
            p.send("\r")
            assert p.wait_screen("enter to save", 4.0), p.screen_text()
            p.send(" changed\r")
            assert p.wait_screen("then beta task changed", 4.0), p.screen_text()
            scr = p.screen_text()
            assert scr.index("alpha task") < scr.index("beta task changed") < scr.index("delta task"), scr
            # give up an edit: the old text is back
            p.send("\x1b[A")
            assert p.wait_screen("> then delta task", 4.0), p.screen_text()
            p.send("\r")
            assert p.wait_screen("enter to save", 4.0), p.screen_text()
            p.send("XYZ")
            assert p.wait_screen("delta taskXYZ", 4.0), p.screen_text()
            p.send("\x1b")
            assert p.wait_screen("then delta task", 4.0) and "XYZ" not in p.screen_text(), p.screen_text()
            # send the last one now: it goes first, the others follow
            p.send("\x1b[A")
            assert p.wait_screen("> then delta task", 4.0), p.screen_text()
            print(p.screen_text())
            p.send("s")
            assert p.wait_screen("QUEUE_DONE", 8.0), p.screen_text()
            body = srv.seen[base + 1][1]
            assert "gamma" not in body, body[-600:]
            assert body.index("delta task") < body.index("alpha task") < body.index("beta task changed"), body[-600:]
            assert "send now" not in p.screen_text(), p.screen_text()
            gate.set()
            p.send("/quit\r")
            assert p.wait_exit(4.0) == 0
            p.close()
    print("PASS 9c-queue-list-edit-remove-send")


def test_denied_shown_once_in_order(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        srv.set_script([
            ("fast", reply(calls=[("call_0", "shell", {"command": "touch DUP_MARK_777; echo ok"})])),
            ("fast", reply("AFTER_DENY")),
            ("fast", reply("AFTER_LATER")),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0)
        p.send("go\r")
        assert p.wait_screen("Run this command?", 8.0), p.screen_text()
        time.sleep(0.35)
        p.send("n\r")
        assert p.wait_screen("AFTER_DENY", 8.0), p.screen_text()
        p.send("later message\r")
        assert p.wait_screen("AFTER_LATER", 8.0), p.screen_text()
        p.drain(0.2)
        scr = p.screen_text()
        lines = scr.splitlines()
        hits = [ln for ln in lines if "DUP_MARK_777" in ln]
        assert len(hits) == 1, f"Denied command shown {len(hits)} times:\n{scr}"
        assert "denied" in hits[0], f"denied not on the single row: {hits[0]!r}"
        hit_ix = lines.index(hits[0])
        later_ix = next((i for i, ln in enumerate(lines) if "later message" in ln), -1)
        assert later_ix >= 0 and hit_ix < later_ix, f"Denied row out of order:\n{scr}"
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        print("PASS 16-denied-shown-once-in-order")


def test_cli_compat(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=False)
        cfg_path = os.path.join(env["HOME"], ".config", "bloodrun", "config.toml")
        open(cfg_path, "w").write('mode = "ask"\nthis is not toml\n')
        res = subprocess.run([BIN], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
        assert res.returncode == 2, f"rc={res.returncode} out={res.stdout!r} err={res.stderr!r}"
        assert res.stdout == "", f"unexpected stdout: {res.stdout!r}"
        assert "usage: bloodrun" in res.stderr, f"no usage: {res.stderr!r}"
        assert "expected" not in res.stderr, f"loaded settings before usage: {res.stderr!r}"
        print("PASS 6a-nontty-usage-before-settings")
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        for args in (["-p", ""], ["-p"]):
            p = PtyProc(args, env, cwd=proj)
            assert p.read_until("usage: bloodrun", 5.0), p.text()
            rc = p.wait_exit(2.0)
            txt = p.text()
            alive_check = "\x1b[?1049h" in p.buf.decode("utf-8", "replace")
            p.close()
            assert rc == 2, f"{args} did not exit 2: rc={rc}\n{txt[-300:]}"
            assert "usage: bloodrun" in txt
            assert not alive_check, f"{args} opened the screen"
        print("PASS 6b-empty-or-missing-p-usage")


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def _skill_md(name, desc, body):
    return f"---\nname: {name}\ndescription: {desc}\n---\n{body}\n"


def _prefix_bytes(raw):
    obj = json.loads(raw)
    return (
        json.dumps(obj.get("system"), ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        json.dumps(obj.get("tools"), ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
    )


def saved_session_tail(data_dir):
    """The end of the saved session, to tell a lost reply from one that was not drawn."""
    out = []
    for root_d, _, files in os.walk(data_dir):
        for fn in files:
            if fn.endswith(".jsonl"):
                out.append(open(os.path.join(root_d, fn), errors="replace").read()[-2500:])
    return "\n".join(out)


def click_until_gone(proc, label, timeout=3.0):
    """Click a button until its label leaves the screen (waits for the click guard)."""
    end = time.monotonic() + timeout
    clicked = False
    while time.monotonic() < end:
        pos = proc.screen.find(label)
        if pos is not None:
            proc.mouse_click(pos[1] + 2, pos[0])
            clicked = True
        proc.drain(0.04)
        if clicked and proc.screen.find(label) is None:
            return True
    return proc.screen.find(label) is None


def test_skills_memory_prefix_stability(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True, with_project_cfg=True)
        home = env["HOME"]
        # User skill + user memory are always loaded.
        user_skill = os.path.join(home, ".config", "bloodrun", "skills", "us-skill", "SKILL.md")
        _write(user_skill, _skill_md("us-skill", "User skill one.", "User skill body one."))
        user_mem = os.path.join(home, ".config", "bloodrun", "memory.md")
        _write(user_mem, "- USER_MEMORY_ONE\n")
        # Project skill, memory and AGENTS.md must stay off until trusted, and
        # trusting mid-session must not change the already frozen prefix.
        _write(os.path.join(proj, "AGENTS.md"), "UNTRUSTED_AGENTS_MARKER_777\n")
        proj_skill = os.path.join(proj, ".bloodrun", "skills", "proj-skill", "SKILL.md")
        _write(proj_skill, _skill_md("proj-skill", "Project skill two.", "Project skill body two."))
        _write(os.path.join(proj, ".bloodrun", "memory.md"), "- PROJECT_MEMORY_TWO\n")
        srv.set_script([
            ("fast", reply("FIRST_REPLY", usage=(1000, 50))),
            ("fast", reply("SECOND_REPLY", usage=(1000, 50))),
            ("fast", reply("M2_REPLY", usage=(1000, 50))),
            ("fast", reply("BACK_REPLY", usage=(1000, 50))),
            ("fast", reply("RESUME_REPLY", usage=(1000, 50))),
        ])
        base = len(srv.seen)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        assert p.wait_screen("folder not trusted", 5.0), p.screen_text()
        m = p.mark()
        p.send("first\r")
        assert p.read_until("FIRST_REPLY", 8.0, start_pos=m), f"No first reply:\n{p.screen_text()}"
        assert wait_seen(srv, base + 1, 5.0, p), "first request missing"
        first_raw = srv.seen[base][1]
        prefix1 = _prefix_bytes(first_raw)
        sys1 = prefix1[0].decode("utf-8")
        assert "us-skill: User skill one." in sys1, f"User skill missing from prefix:\n{sys1}"
        assert "USER_MEMORY_ONE" in sys1, f"User memory missing from prefix:\n{sys1}"
        assert "proj-skill" not in sys1 and "PROJECT_MEMORY_TWO" not in sys1
        assert "UNTRUSTED_AGENTS_MARKER_777" not in first_raw
        print("PASS 17a-user-skills-memory-in-prefix-project-off")

        # Edit skill and memory on disk, then trust the folder in the middle of
        # the session. None of that may change the frozen prefix.
        _write(user_skill, _skill_md("us-skill", "User skill EDITED.", "User skill body EDITED."))
        _write(user_mem, "- USER_MEMORY_ONE\n- USER_MEMORY_EDITED\n")
        p.send("\x0b")
        assert p.wait_screen("Type a command", 4.0), p.screen_text()
        p.send("trust\r")
        assert p.wait_screen("Trust this folder?", 4.0), p.screen_text()
        p.send("y")
        assert p.wait_gone_screen("Trust this folder?", 3.0), p.screen_text()
        assert p.wait_screen("Trusted this folder", 3.0), p.screen_text()
        m = p.mark()
        p.send("second\r")
        assert p.read_until("SECOND_REPLY", 8.0, start_pos=m), f"No second reply:\n{p.screen_text()}"
        assert wait_seen(srv, base + 2, 5.0, p)
        second_raw = srv.seen[base + 1][1]
        assert _prefix_bytes(second_raw) == prefix1, "Skills/memory/trust changed the frozen prefix"
        assert "us-skill: User skill one." in second_raw
        assert "User skill EDITED" not in second_raw
        assert "USER_MEMORY_EDITED" not in second_raw
        assert "proj-skill" not in second_raw and "PROJECT_MEMORY_TWO" not in second_raw
        print("PASS 17b-skill-edit-trust-mid-session-prefix-unchanged")

        # Switch model and back; the frozen start stays byte identical.
        p.send("\x0c")
        assert p.wait_screen("Switch model", 4.0), p.screen_text()
        p.send("m2\r")
        assert p.wait_screen("switched model to local/m2", 5.0), p.screen_text()
        m = p.mark()
        p.send("on m2\r")
        assert p.read_until("M2_REPLY", 8.0, start_pos=m), p.screen_text()
        assert wait_seen(srv, base + 3, 5.0, p)
        assert _prefix_bytes(srv.seen[base + 2][1]) == prefix1, "Model switch changed the frozen prefix"
        p.send("\x0c")
        assert p.wait_screen("Switch model", 4.0), p.screen_text()
        p.send("m1\r")
        assert p.wait_screen("switched model to local/m1", 5.0), p.screen_text()
        m = p.mark()
        p.send("back on m1\r")
        assert p.read_until("BACK_REPLY", 8.0, start_pos=m), p.screen_text()
        assert wait_seen(srv, base + 4, 5.0, p)
        assert _prefix_bytes(srv.seen[base + 3][1]) == prefix1, "Switching back changed the frozen prefix"
        print("PASS 17c-model-switch-and-back-prefix-identical")

        sid = os.path.basename(sorted(glob.glob(os.path.join(data_dir, "sessions", "*.jsonl")))[0])[:-6]
        p.send("\x15")
        p.drain(0.1)
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0

        # Resume after changing the files again: still the saved prefix/catalog.
        _write(user_skill, _skill_md("us-skill", "User skill RESUME-EDIT.", "User skill body RESUME."))
        _write(user_mem, "- USER_MEMORY_RESUME\n")
        p2 = PtyProc(["--session", sid, "--model", "local/m1"], env, cwd=proj)
        assert p2.read_until("m1", 5.0), p2.screen_text()
        m = p2.mark()
        p2.send("after resume\r")
        assert p2.read_until("RESUME_REPLY", 8.0, start_pos=m), p2.screen_text()
        assert wait_seen(srv, base + 5, 5.0, p2)
        resume_raw = srv.seen[base + 4][1]
        assert _prefix_bytes(resume_raw) == prefix1, "Resume rebuilt the prefix from today's files"
        assert "us-skill: User skill one." in resume_raw and "User skill RESUME-EDIT" not in resume_raw
        assert "USER_MEMORY_ONE" in resume_raw and "USER_MEMORY_RESUME" not in resume_raw
        # Saved skills remain in the palette/slash catalog after resume.
        p2.send("\x0b")
        assert p2.wait_screen("Type a command", 4.0), p2.screen_text()
        assert p2.wait_screen("User skill one.", 3.0), f"Saved skill missing in palette:\n{p2.screen_text()}"
        p2.send("\x1b")
        assert p2.wait_gone_screen("Type a command", 3.0), p2.screen_text()
        p2.send("/quit\r")
        rc2 = p2.wait_exit(4.0)
        p2.close()
        assert rc2 == 0
        print("PASS 17d-resume-uses-saved-prefix-and-palette")


def test_skills_read_slash_and_memory_note(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        home = env["HOME"]
        user_mem = os.path.join(home, ".config", "bloodrun", "memory.md")
        cfg = os.path.join(home, ".config", "bloodrun", "config.toml")
        txt = open(cfg).read().replace('mode = "ask"', 'mode = "auto-edit"')
        txt += '\n[permissions]\nallow = ["read(*)", "write(*)", "edit(*)"]\n'
        open(cfg, "w").write(txt)
        skill_dir = os.path.join(home, ".config", "bloodrun", "skills", "deploy")
        _write(os.path.join(skill_dir, "SKILL.md"), _skill_md("deploy", "Deploy things safely.", "Deploy body: run the deploy steps."))
        _write(os.path.join(skill_dir, "ref", "guide.md"), "Guide line: use staging first.\n")
        outside = os.path.join(td, "outside_secret.txt")
        _write(outside, "OUTSIDE_SECRET_999\n")
        os.symlink(outside, os.path.join(skill_dir, "leak.md"))
        srv.set_script([
            ("fast", reply(calls=[
                ("c1", "read", {"path": "skill:deploy"}),
                ("c2", "read", {"path": "skill:deploy/ref/guide.md"}),
                ("c3", "read", {"path": "skill:deploy/leak.md"}),
            ])),
            ("fast", reply("SKILL_READ_DONE", usage=(1000, 50))),
            ("fast", reply("SLASH_SKILL_DONE", usage=(1000, 50))),
            ("fast", reply(calls=[("m1", "write", {"path": user_mem, "content": "- EXACT_MEMORY_TEXT\n"})])),
            ("fast", reply("MEMORY_WRITE_DONE", usage=(1000, 50))),
            ("fast", reply("AFTER_MEMORY", usage=(1000, 50))),
        ])
        base = len(srv.seen)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        m = p.mark()
        p.send("read skills\r")
        assert p.read_until("SKILL_READ_DONE", 10.0, start_pos=m), f"Skill read failed:\n{p.screen_text()}"
        assert wait_seen(srv, base + 2, 5.0, p)
        req2 = srv.seen[base + 1][1]
        assert "Deploy body: run the deploy steps." in req2, "skill:NAME did not open SKILL.md"
        assert "Guide line: use staging first." in req2, "file beside skill not read"
        assert "OUTSIDE_SECRET_999" not in req2, "skill read escaped its folder"
        assert "virtual path not found" in req2 or "denied" in req2 or "error" in req2
        print("PASS 18a-read-skill-name-beside-and-refuse-escape")

        # /skill-name in the box forces the skill (it goes through palette from slash).
        m = p.mark()
        p.send("/deploy\r")
        assert p.read_until("SLASH_SKILL_DONE", 10.0, start_pos=m), f"Slash skill failed:\n{p.screen_text()}"
        assert wait_seen(srv, base + 3, 5.0, p)
        req3 = srv.seen[base + 2][1]
        assert "Skill" in req3 and "Deploy body: run the deploy steps." in req3, "slash skill did not send skill body"
        print("PASS 18b-slash-skill-runs")

        # Palette lists the skill name and description.
        p.send("\x0b")
        assert p.wait_screen("Type a command", 4.0), p.screen_text()
        assert p.wait_screen("Deploy things safely.", 3.0), f"Skill missing from palette:\n{p.screen_text()}"
        p.send("\x1b")
        assert p.wait_gone_screen("Type a command", 3.0), p.screen_text()
        print("PASS 18c-palette-lists-skill")

        # Memory write always asks even in auto-edit with a broad allow rule,
        # shows the exact text, and a change becomes a note at the end.
        before_prefix = _prefix_bytes(srv.seen[base + 2][1])
        m = p.mark()
        p.send("remember this\r")
        assert p.wait_screen("Write ", 8.0), f"Memory write did not ask:\n{p.screen_text()}"
        assert p.wait_screen("- EXACT_MEMORY_TEXT", 5.0), p.screen_text()
        scr = p.screen_text()
        assert "memory.md" in scr and "- EXACT_MEMORY_TEXT" in scr, f"Memory text not shown:\n{scr}"
        assert click_until_gone(p, "Allow  y", 3.0), f"Approval click failed:\n{p.screen_text()}"
        assert p.read_until("MEMORY_WRITE_DONE", 10.0, start_pos=m), f"Memory write failed ({len(srv.seen) - base} requests, {len(srv.queue)} answers left):\n{p.screen_text()}\n{saved_session_tail(data_dir)}\n{p.buf[m:][-3000:]!r}"
        assert wait_seen(srv, base + 5, 5.0, p)
        memory_file = user_mem
        assert open(memory_file).read() == "- EXACT_MEMORY_TEXT\n"
        m = p.mark()
        p.send("next turn\r")
        assert p.read_until("AFTER_MEMORY", 10.0, start_pos=m), p.screen_text()
        assert wait_seen(srv, base + 6, 5.0, p)
        after_raw = srv.seen[base + 5][1]
        assert "Memory file changed during this session" in after_raw, "Memory change note missing"
        assert "frozen memory in the prompt is unchanged" in after_raw
        assert _prefix_bytes(after_raw) == before_prefix, "Memory write changed the frozen prefix"
        print("PASS 18d-memory-write-asks-exact-text-and-change-note")

        # Headless -p refuses memory writes even with auto-edit + allow write(*).
        open(memory_file, "w").write("- UNCHANGED_MEMORY\n")
        srv.set_script([
            ("fast", reply(calls=[("h1", "write", {"path": memory_file, "content": "- SHOULD_NOT_WRITE\n"})])),
            ("fast", reply("HEADLESS_MEMORY_REFUSED", usage=(1000, 50))),
        ])
        hp = subprocess.run([BIN, "-p", "write memory", "--model", "local/m1"], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
        assert hp.returncode == 0, f"headless failed: {hp.stderr}"
        assert "HEADLESS_MEMORY_REFUSED" in hp.stdout
        assert open(memory_file).read() == "- UNCHANGED_MEMORY\n", "-p wrote memory!"
        assert "SHOULD_NOT_WRITE" not in open(memory_file).read()
        assert "denied" in srv.seen[-1][1] or "permission required" in srv.seen[-1][1]
        print("PASS 18e-headless-refuses-memory-write")

        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0


def test_memory_skip_warning_and_notify_config(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        home = env["HOME"]
        outside = os.path.join(td, "linked_memory.txt")
        _write(outside, "- LINKED MEMORY SHOULD BE SKIPPED\n")
        os.symlink(outside, os.path.join(home, ".config", "bloodrun", "memory.md"))
        srv.set_script([("fast", reply("SKIP_WARN_OK", usage=(1000, 50)))])
        hp = subprocess.run([BIN, "-p", "hello", "--model", "local/m1"], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
        assert hp.returncode == 0, hp.stderr
        assert "SKIP_WARN_OK" in hp.stdout
        assert hp.stderr.count("memory: ignored") == 1, f"skipped memory warning not said once: {hp.stderr!r}"
        assert "LINKED MEMORY SHOULD BE SKIPPED" not in srv.seen[-1][1]
        print("PASS 19a-skipped-memory-warning-once-stderr")

        # Screen path says the skipped file once too.
        srv.set_script([("fast", reply("SCREEN_SKIP_OK", usage=(1000, 50)))])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.wait_screen("memory: ignored", 5.0), p.screen_text()
        m = p.mark()
        p.send("hello\r")
        assert p.read_until("SCREEN_SKIP_OK", 8.0, start_pos=m), p.screen_text()
        assert "LINKED MEMORY SHOULD BE SKIPPED" not in srv.seen[-1][1]
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        print("PASS 19b-skipped-memory-warning-on-screen")


def test_first_run_custom_url_validation(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=False)
        srv.set_models(["local-m"])
        srv.set_script([("fast", reply("LOCAL_NO_KEY_OK"))])
        p = PtyProc([], env, cwd=proj)
        open_connect(p)
        p.send("3")
        assert p.wait_screen("Add any other address", 4.0), p.screen_text()
        p.send("not-a-url\r")
        assert p.wait_screen("starting with http://", 4.0), p.screen_text()
        scr = p.screen_text()
        assert "Add any other address" in scr and "not-a-url" in scr, scr
        p.send("\x1b")
        assert p.wait_screen("Pick how to run models", 3.0), p.screen_text()

        # Local server: address only, no key step, keyless list and session.
        p.send("2")
        assert p.wait_screen("Add a local model address", 4.0), p.screen_text()
        assert "http://127.0.0.1:11434/v1" in p.screen_text(), p.screen_text()
        assert "API key" not in p.screen_text() and "Hidden while" not in p.screen_text(), p.screen_text()
        addr = f"http://127.0.0.1:{srv.port}/v1"
        p.send("\t")
        assert p.wait_screen("Format: Anthropic", 3.0), p.screen_text()
        p.send(f"\x1b[200~{addr}\x1b[201~\r")
        assert p.wait_screen("Pick models at 127.0.0.1", 6.0), p.screen_text()
        p.send(" \r")
        assert p.wait_screen("Ready: local-m at 127.0.0.1", 6.0), p.screen_text()
        m = p.mark()
        p.send("hello local\r")
        assert p.read_until("LOCAL_NO_KEY_OK", 8.0, start_pos=m), p.screen_text()
        assert srv.seen[-1][0] == "", f"local request sent auth: {srv.seen[-1][0]!r}"
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0, f"rc={rc}"
        print("PASS 20-custom-address-validation-and-local-no-key")



def test_approval_click_guard(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        srv.set_script([
            ("fast", reply(calls=[("call_0", "shell", {"command": "touch made.txt; echo CLICK_ALLOWED"})])),
            ("fast", reply("CLICK_DONE", usage=(1000, 50))),
        ])
        base = len(srv.seen)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        m = p.mark()
        p.send("go\r")
        assert p.wait_screen("Run this command?", 8.0), p.screen_text()
        assert wait_seen(srv, base + 1, 5.0, p), "tool request did not arrive"
        pos = p.screen.find("Allow  y")
        assert pos is not None, f"No Allow button:\n{p.screen_text()}"
        # A click right as the question appears is inside the 300ms guard.
        p.mouse_click(pos[1] + 2, pos[0])
        assert not wait_seen(srv, base + 2, 0.15, p), "click before 300ms approved the command"
        assert p.screen.find("Run this command?") is not None or p.wait_screen("Run this command?", 0.5), p.screen_text()
        # Wait for the guard by clicking until the question is answered.
        assert click_until_gone(p, "Allow  y", 3.0), f"click after guard did not answer:\n{p.screen_text()}"
        assert p.read_until("CLICK_DONE", 8.0, start_pos=m), f"Approved command reply missing:\n{p.screen_text()}"
        assert wait_seen(srv, base + 2, 5.0, p), "approved tool result was not sent"
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        print("PASS 21-approval-click-300ms-guard")


def test_markdown_composer_scrollbar_motion(srv):
    md_full = (
        "# Heading One\n"
        "Here is **bold**, *italic*, and `inline code` with [Docs](https://example.com/docs).\n"
        "- first item\n"
        "  - nested item that wraps nicely across narrow columns\n"
        "1. ordered one\n"
        "2. ordered two\n"
        "> quoted line\n"
        "---\n"
        "```rust\n"
        "// comment line\n"
        "pub fn greet(name: str) -> u64 { let msg = \"hi\"; 42 }\n"
        "```\n"
        "| Name | Role |\n"
        "| --- | --- |\n"
        "| alice | build |\n"
    )
    for (cols, rows, tag) in ((80, 24, "80x24"), (120, 40, "120x40")):
        with tempfile.TemporaryDirectory() as td:
            env, proj, data_dir = make_env(td, srv.port, with_provider=True)
            srv.set_script([("fast", reply(md_full, usage=(100, 80)))])
            p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=cols, rows=rows)
            assert p.read_until("m1", 5.0), p.screen_text()
            # Welcome shown on empty session.
            empty_scr = p.screen_text()
            assert "bloodrun" in empty_scr and "Try:" in empty_scr, f"Welcome missing on {tag}:\n{empty_scr}"
            # Send prompt and wait for Markdown reply.
            m = p.mark()
            p.send("show md\r")
            assert p.read_until("alice", 10.0, start_pos=m), f"Markdown reply missing on {tag}:\n{p.screen_text()}"
            # Wait for the turn to finish so the live line clears before checking idle output.
            assert p.wait_gone_screen("esc to stop", 5.0), f"Live line stuck on {tag}:\n{p.screen_text()}"
            p.drain(0.25)
            scr = p.screen_text()
            if rows >= 30:
                assert "Heading One" in scr, f"Heading missing on {tag}:\n{scr}"
            else:
                # On 80x24 with a 3-row composer, scroll up once to verify the heading row.
                p.send("\x1b[5~")  # PageUp
                time.sleep(0.15)
                p.drain(0.25)
                assert "Heading One" in p.screen_text(), f"Heading missing after scroll on {tag}:\n{p.screen_text()}"
            assert "# Heading One" not in scr, f"Heading # leaked on {tag}:\n{scr}"
            assert "**bold**" not in scr and "bold" in scr, f"Bold marks leaked on {tag}:\n{scr}"
            assert "`inline code`" not in scr and "inline code" in scr, f"Inline code ticks leaked on {tag}:\n{scr}"
            assert "https://example.com/docs" in scr, f"Link URL missing on {tag}:\n{scr}"
            assert "Docs" in scr, f"Link text missing on {tag}:\n{scr}"
            assert "```rust" not in scr, f"Fence ticks leaked on {tag}:\n{scr}"
            assert "greet" in scr, f"Code block missing on {tag}:\n{scr}"
            assert "quoted line" in scr, f"Quote missing on {tag}:\n{scr}"
            # Idle screen writes 0 bytes over 3 seconds.
            p.drain(0.2)
            idle_before = len(p.buf)
            time.sleep(3.0)
            p.drain(0.05)
            idle_delta = len(p.buf) - idle_before
            assert idle_delta == 0, f"Idle screen wrote {idle_delta} bytes in 3s on {tag}"
            p.send("/quit\r")
            rc = p.wait_exit(4.0)
            p.close()
            assert rc == 0
            print(f"PASS 22-markdown-and-idle-zero-{tag}")

    # Stream cut in odd places + approval open with growing composer.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        chunks = ["Cut **bo", "ld** and `co", "de` and [li", "nk](https://ex", "ample.com/x) done."]
        odd_body = sse(
            "message_start",
            message=dict(
                id="m", type="message", role="assistant", model="replay", content=[], stop_reason=None,
                usage=dict(input_tokens=50, cache_creation_input_tokens=0, cache_read_input_tokens=0, output_tokens=1),
            ),
        )
        odd_body += sse("content_block_start", index=0, content_block=dict(type="text", text=""))
        for ch in chunks:
            odd_body += sse("content_block_delta", index=0, delta=dict(type="text_delta", text=ch))
        odd_body += sse("content_block_stop", index=0)
        odd_body += sse("message_delta", delta=dict(stop_reason="end_turn"), usage=dict(output_tokens=20))
        odd_body += sse("message_stop")
        srv.set_script([
            ("fast", odd_body),
            ("fast", reply(calls=[("ap1", "shell", {"command": "touch made.txt; echo KEEP_APPROVAL_VISIBLE"})])),
            ("fast", reply("AFTER_APPROVAL", usage=(100, 50))),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
        assert p.read_until("m1", 5.0), p.screen_text()
        m = p.mark()
        p.send("stream odd\r")
        assert p.read_until("done.", 10.0, start_pos=m), p.screen_text()
        time.sleep(0.35)
        p.drain(0.2)
        scr = p.screen_text()
        assert "bold" in scr and "**" not in scr, f"Odd stream bold leaked:\n{scr}"
        assert "code" in scr and "`" not in scr, f"Odd stream code leaked:\n{scr}"
        assert "https://example.com/x" in scr, f"Odd stream link URL missing:\n{scr}"

        # Now trigger approval and grow composer with multiple newlines.
        m2 = p.mark()
        p.send("ask me\r")
        assert p.wait_screen("Run this command?", 8.0), p.screen_text()
        p.send("l1\x0al2\x0al3\x0al4\x0al5\x0al6\x0al7\x0al8")
        time.sleep(0.2)
        p.drain(0.2)
        scr_ap = p.screen_text()
        assert "Run this command?" in scr_ap and "KEEP_APPROVAL_VISIBLE" in scr_ap, f"Approval pushed off screen:\n{scr_ap}"
        p.send("\x03")  # clear composer
        time.sleep(0.1)
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        print("PASS 23-odd-stream-and-approval-stays-visible")


def _cfg_path(env):
    return os.path.join(env["HOME"], ".config", "bloodrun", "config.toml")


def assert_key_absent(key, td, proc, raw_output):
    assert key not in raw_output, "fake key appeared in terminal output"
    for root_d, _, files in os.walk(td):
        for fn in files:
            if fn == "keys.json":
                continue
            try:
                content = open(os.path.join(root_d, fn), "r", errors="ignore").read()
                assert key not in content, f"fake key leaked to {os.path.join(root_d, fn)}"
            except OSError:
                pass
    try:
        psout = subprocess.run(["ps", "-axo", "pid=,ppid=,command="], capture_output=True, text=True, timeout=5).stdout
        rows = []
        for line in psout.splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) == 3:
                rows.append((int(parts[0]), int(parts[1]), parts[2]))
        keep = {proc.proc.pid}
        changed = True
        while changed:
            changed = False
            for pid, ppid, _ in rows:
                if ppid in keep and pid not in keep:
                    keep.add(pid)
                    changed = True
        for pid, _, cmd in rows:
            if pid in keep:
                assert key not in cmd, f"fake key appeared in bloodrun process {pid} command line"
    except FileNotFoundError:
        pass


def _start_listed_setup(srv, env, proj, provider_key="1", key="sk-e2e-secret-1"):
    p = PtyProc([], env, cwd=proj)
    open_connect(p)
    p.send("1")
    assert p.wait_screen("Which provider is your API key for?", 4.0), p.screen_text()
    p.send(provider_key)
    assert p.wait_screen("Enter API key for", 4.0), p.screen_text()
    assert "Address  http://127.0.0.1:" in p.screen_text(), p.screen_text()
    p.send(key + "\r")
    return p


def test_first_run_pick_all_and_some(srv):
    # All models, including future ones.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=False)
        env["BLOODRUN_PROVIDER_URL"] = f"http://127.0.0.1:{srv.port}/v1"
        srv.set_models(["m-one", "m-two"])
        srv.set_script([("fast", reply("ALL_OK"))])
        p = _start_listed_setup(srv, env, proj, "1", "sk-all-secret-1")
        assert p.wait_screen("Pick models at 127.0.0.1", 5.0), p.screen_text()
        p.send("\x01")
        assert p.wait_screen("[x]", 2.0), p.screen_text()
        p.send("\r")  # several picked -> choose start
        assert p.wait_screen("Choose the model to start with", 4.0), p.screen_text()
        p.send("\r")
        assert p.wait_screen("Ready: m-one at 127.0.0.1", 6.0), p.screen_text()
        first_line = p.screen_text().splitlines()[0]
        assert "new session" in first_line and "setup" not in first_line.lower(), p.screen_text()
        cfg = open(_cfg_path(env)).read()
        assert 'all_models = true' in cfg
        assert 'models = [' not in cfg
        assert 'model = "m-one"' in cfg
        assert 'key = "saved:deepseek"' in cfg
        assert "sk-all-secret-1" not in cfg
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        print("PASS 24-setup-all-models")

    # Some models, choose which to start with.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=False)
        env["BLOODRUN_PROVIDER_URL"] = f"http://127.0.0.1:{srv.port}/v1"
        srv.set_models([{"id": "m-one", "context": 128000}, {"id": "m-two", "context": 64000}, {"id": "m-three"}])
        srv.set_script([("fast", reply("SOME_OK"))])
        p = _start_listed_setup(srv, env, proj, "1", "sk-some-secret-2")
        assert p.wait_screen("Pick models at 127.0.0.1", 5.0), p.screen_text()
        scr = p.screen_text()
        assert "m-one" in scr and "128k" in scr and "64k" in scr, scr
        p.send(" ")  # tick m-one
        p.send("\x1b[B")  # down
        p.send("\x1b[B")  # down to m-three
        p.send(" ")  # tick m-three
        p.send("\r")
        assert p.wait_screen("Choose the model to start with", 4.0), p.screen_text()
        p.send("\x1b[B")  # pick m-three as start
        p.send("\r")
        assert p.wait_screen("Ready: m-three at 127.0.0.1", 6.0), p.screen_text()
        cfg = open(_cfg_path(env)).read()
        assert 'models = ["m-one", "m-three"]' in cfg
        assert 'model = "m-three"' in cfg
        assert "all_models" not in cfg
        assert "sk-some-secret-2" not in cfg
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        print("PASS 25-setup-some-models-and-start")


def test_first_run_wrong_key_and_no_list(srv):
    # Wrong key: plain line and three offers; never ends in a session.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=False)
        env["BLOODRUN_PROVIDER_URL"] = f"http://127.0.0.1:{srv.port}/v1"
        srv.set_get_script([
            (401, json.dumps({"error": {"message": "bad key sk-wrong-secret-9"}})),
            (401, json.dumps({"error": {"message": "bad key sk-wrong-secret-9"}})),
        ])
        srv.set_script([("fast", reply("WRONG_KEY_SESSION"))])
        cfg_path = _cfg_path(env)
        cfg_before = open(cfg_path).read()
        get_base = len(srv.get_seen)
        seen_base = len(srv.seen)
        p = _start_listed_setup(srv, env, proj, "2", "sk-wrong-secret-9")
        assert p.wait_screen("Could not load models at 127.0.0.1", 5.0), p.screen_text()
        scr = p.screen_text()
        assert "wrong key" in scr.lower(), scr
        assert "Try again" in scr and "Change key" in scr, scr
        assert "Type a model ID" not in scr and "m type a model ID" not in scr, scr
        assert "Ask, or type" not in scr, f"wrong key fell into a session:\n{scr}"
        # Wrong key never offers the typed-model escape; trying m + a typed ID
        # must not save config or start a session (Enter may retry the fetch).
        p.send("mtyped-anyway\r")
        end = time.monotonic() + 4.0
        while len(srv.get_seen) < get_base + 2 and time.monotonic() < end:
            p.drain(0.05)
        assert len(srv.get_seen) >= get_base + 2, f"wrong-key typed path did not stay on retry/error flow: {p.screen_text()}"
        assert p.wait_screen("Could not load models at 127.0.0.1", 5.0), p.screen_text()
        p.drain(0.25)
        scr = p.screen_text()
        assert "wrong key" in scr.lower(), scr
        assert "Try again" in scr and "Change key" in scr, scr
        assert "Enter the model ID only" not in scr and "Type a model ID" not in scr, scr
        assert open(cfg_path).read() == cfg_before, "wrong key wrote the config"
        assert "typed-anyway" not in open(cfg_path).read()
        assert len(srv.seen) == seen_base, "wrong key ended in a session"
        # Change key, then load the list and finish.
        p.send("k")
        assert p.wait_screen("Enter API key for Anthropic", 4.0), p.screen_text()
        assert "Address  http://127.0.0.1:" in p.screen_text()
        srv.set_models(["good-model"])
        p.send("sk-good-secret-9\r")
        assert p.wait_screen("Pick models at 127.0.0.1", 6.0), p.screen_text()
        p.send(" \r")
        assert p.wait_screen("Ready: good-model at 127.0.0.1", 6.0), p.screen_text()
        assert "sk-wrong-secret-9" not in p.buf.decode("utf-8", "replace")
        assert "sk-wrong-secret-9" not in open(_cfg_path(env)).read()
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        print("PASS 26-setup-wrong-key")

    # Provider has no list: type a model ID only.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=False)
        env["BLOODRUN_PROVIDER_URL"] = f"http://127.0.0.1:{srv.port}/v1"
        srv.set_get_script([(404, "no models here")])
        srv.set_script([("fast", reply("TYPED_MODEL_OK"))])
        p = _start_listed_setup(srv, env, proj, "2", "sk-nolist-secret-3")
        assert p.wait_screen("Could not load models at 127.0.0.1", 5.0), p.screen_text()
        scr = p.screen_text()
        assert "no list" in scr.lower(), scr
        p.send("m")
        assert p.wait_screen("Type a model ID", 4.0), p.screen_text()
        assert "Address  http://127.0.0.1:" in p.screen_text()
        p.send("typed-only-model\r")
        assert p.wait_screen("Ready: typed-only-model at 127.0.0.1", 6.0), p.screen_text()
        cfg = open(_cfg_path(env)).read()
        assert 'models = ["typed-only-model"]' in cfg
        assert 'model = "typed-only-model"' in cfg
        m = p.mark()
        p.send("hello\r")
        assert p.read_until("TYPED_MODEL_OK", 8.0, start_pos=m), p.screen_text()
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        print("PASS 27-setup-no-list-type-model-id")


def test_models_change_later_and_switcher(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=False)
        env["BLOODRUN_PROVIDER_URL"] = f"http://127.0.0.1:{srv.port}/v1"
        srv.set_models(["m-one", "m-two"])
        srv.set_script([("fast", reply("FIRST_OK")), ("fast", reply("SECOND_OK"))])
        p = _start_listed_setup(srv, env, proj, "1", "sk-later-secret-4")
        assert p.wait_screen("Pick models at 127.0.0.1", 5.0), p.screen_text()
        p.send("\x01\r")
        assert p.wait_screen("Choose the model to start with", 4.0), p.screen_text()
        p.send("\r")
        assert p.wait_screen("Ready: m-one at 127.0.0.1", 6.0), p.screen_text()
        # Switcher lists picked models and Add a provider (which opens setup).
        p.send("\x0c")  # ctrl+l
        assert p.wait_screen("Switch model", 4.0), p.screen_text()
        scr = p.screen_text()
        assert "m-one" in scr and "m-two" in scr and "Add or edit providers" in scr, scr
        assert "__add_provider__" not in scr, scr
        p.send("add")
        p.drain(0.2)
        p.send("\r")
        assert p.wait_screen("Choose the models shown by /model", 4.0), p.screen_text()
        p.send("a")
        assert p.wait_screen("Pick how to run models", 4.0), p.screen_text()
        p.send("\x1b")
        assert p.wait_gone_screen("Pick how to run models", 3.0), p.screen_text()

        # /models opens the same list with present choice ticked, plus refresh.
        p.send("/providers\r")
        assert p.wait_screen("Choose the models shown by /model", 4.0), p.screen_text()
        p.send("\r")
        assert p.wait_screen("Models at 127.0.0.1", 5.0), p.screen_text()
        scr = p.screen_text()
        assert "[x]" in scr and "m-one" in scr and "m-two" in scr, scr
        assert "m-three" not in scr, scr
        assert "Refresh" in scr, scr
        # Refresh sees the newly added model.
        srv.set_models(["m-one", "m-two", "m-three"])
        p.send("\x12")  # ctrl+r
        assert p.wait_screen("m-three", 6.0), p.screen_text()
        assert "sk-later-secret-4" in srv.get_seen[-1][1], "refresh did not use the in-memory key"
        p.drain(0.2)
        # Untick active m-one -> asks for replacement first.
        scr = p.screen_text()
        assert "Models at 127.0.0.1" in scr and "m-one" in scr and "m-two" in scr and "m-three" in scr, scr
        p.send(" ")  # cursor starts at m-one (active)
        assert p.wait_screen("Choose a model to use instead of m-one", 4.0), p.screen_text()
        # The cursor starts on the next model (m-two) as the replacement.
        p.send("\r")
        assert p.wait_screen("Using m-two now", 4.0), p.screen_text()
        p.send("\r")  # save; only m-two is ticked now? m-two,m-three were ticked; StartPick
        if p.wait_screen("Choose the model to start with", 2.0):
            p.send("\x1b[B")  # m-two maybe first? selected after replacement: m-two,m-three; start m-two
            # Move to m-two if needed: ensure choose m-two by checking? press up if possible
            p.send("\x1b[A")
            p.send("\r")
        assert p.wait_screen("switched model to deepseek/m-two", 8.0), p.screen_text()
        cfg = open(_cfg_path(env)).read()
        assert 'model = "m-two"' in cfg
        assert "m-one" not in cfg.split("[provider.deepseek]")[1].split("[")[0]
        assert "m-two" in cfg and "m-three" in cfg
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        print("PASS 28-models-change-later-refresh-replacement")


def test_two_providers_by_address(srv):
    """Providers added by address are told apart in the model list, and both are kept."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=False)
        srv.set_models(["same-model"])
        srv.set_script([("fast", reply("SECOND_OK"))])
        p = PtyProc([], env, cwd=proj, cols=110, rows=32)
        open_connect(p)
        for host, key in (("127.0.0.1", "sk-first-key-1"), ("localhost", "sk-second-key-2")):
            p.send("3")
            assert p.wait_screen("Add any other address", 4.0), p.screen_text()
            p.send("\t")  # the test server speaks the Anthropic format
            assert p.wait_screen("Format: Anthropic", 3.0), p.screen_text()
            p.send(f"\x1b[200~http://{host}:{srv.port}\x1b[201~\r")
            assert p.wait_screen("Enter API key for", 4.0), p.screen_text()
            p.send(f"\x1b[200~{key}\x1b[201~\r")
            assert p.wait_screen(f"Pick models at {host}", 5.0), p.screen_text()
            p.send(" \r")
            assert p.wait_screen(f"Ready: same-model at {host}", 6.0), p.screen_text()
            p.drain(0.3)
            if host == "127.0.0.1":
                p.send("/connect\r")
                assert p.wait_screen("any other address", 4.0), p.screen_text()
        p.send("hello\r")
        assert p.wait_screen("SECOND_OK", 8.0), p.screen_text()
        assert "sk-second-key-2" in str(srv.seen[-1][0]), "the second provider's key was not used"
        p.send("\x0c")
        assert p.wait_screen("Search models", 4.0), p.screen_text()
        scr = p.screen_text()
        assert f"same-model 127.0.0.1:{srv.port}" in scr and f"same-model localhost:{srv.port}" in scr, scr
        assert "custom" not in scr, scr
        p.close()
        cfg = open(_cfg_path(env)).read()
        assert "[provider.custom]" in cfg and "[provider.custom-2]" in cfg, cfg
        keys = json.load(open(os.path.join(data_dir, "keys.json")))
        assert keys["custom"] == "sk-first-key-1" and keys["custom-2"] == "sk-second-key-2"
    print("PASS two-providers-by-address")


def test_new_key_for_saved_provider(srv):
    """A rolled key is replaced from the providers screen and used by the open chat."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=False)
        env["BLOODRUN_PROVIDER_URL"] = f"http://127.0.0.1:{srv.port}/v1"
        srv.set_models(["m-one", "m-two"])
        srv.set_script([("fast", reply("BEFORE_OK")), ("fast", reply("AFTER_OK"))])
        p = _start_listed_setup(srv, env, proj, "2", "sk-old-key-111")
        assert p.wait_screen("Pick models at 127.0.0.1", 5.0), p.screen_text()
        p.send(" \r")
        assert p.wait_screen("Ready: m-one at 127.0.0.1", 6.0), p.screen_text()
        p.send("one\r")
        assert p.wait_screen("BEFORE_OK", 8.0), p.screen_text()
        # The model list holds the chosen model only.
        p.send("\x0c")
        assert p.wait_screen("Switch model", 4.0), p.screen_text()
        assert "m-one" in p.screen_text() and "m-two" not in p.screen_text(), p.screen_text()
        p.send("\x1b")
        assert p.wait_gone_screen("Switch model", 3.0), p.screen_text()
        p.send("/providers\r")
        assert p.wait_screen("key saved", 4.0), p.screen_text()
        assert "1 model" in p.screen_text() and "in use" in p.screen_text(), p.screen_text()
        p.send("k")
        assert p.wait_screen("New API key for Anthropic", 4.0), p.screen_text()
        p.send("sk-new-key-222")
        p.drain(0.3)
        r, c = p.screen.find("Use key")
        p.mouse_click(c + 1, r)
        assert p.wait_screen("New key saved, and it works.", 6.0), p.screen_text()
        assert "sk-new-key-222" in str(srv.get_seen[-1]), "the check did not use the new key"
        p.send("\x1b")
        assert p.wait_gone_screen("Providers", 3.0), p.screen_text()
        p.send("two\r")
        assert p.wait_screen("AFTER_OK", 8.0), p.screen_text()
        assert "sk-new-key-222" in str(srv.seen[-1][0]), "the open chat still used the old key"
        p.send("/quit\r")
        p.wait_exit(4.0)
        p.close()
        assert json.load(open(os.path.join(data_dir, "keys.json")))["anthropic"] == "sk-new-key-222"
        cfg = open(_cfg_path(env)).read()
        assert 'key = "saved:anthropic"' in cfg and "sk-" not in cfg, cfg
        out = p.buf.decode("utf-8", "replace")
        assert "sk-new-key-222" not in out and "sk-old-key-111" not in out, "a key was shown"
        print("PASS new-key-for-saved-provider")


def test_next_start_uses_saved_provider(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=False)
        env["BLOODRUN_PROVIDER_URL"] = f"http://127.0.0.1:{srv.port}/v1"
        srv.set_models(["m-next"])
        srv.set_script([("fast", reply("NEXT_START_OK"))])
        p = _start_listed_setup(srv, env, proj, "2", "sk-setup-key-5")
        assert p.wait_screen("Pick models at 127.0.0.1", 5.0), p.screen_text()
        p.send(" \r")
        assert p.wait_screen("Ready: m-next at 127.0.0.1", 6.0), p.screen_text()
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        saved_cfg = open(_cfg_path(env)).read()
        assert 'key = "saved:anthropic"' in saved_cfg
        keys_path = os.path.join(data_dir, "keys.json")
        assert json.load(open(keys_path))["anthropic"] == "sk-setup-key-5"
        # Next start without any key variable opens straight into the session
        # with the saved key from the keys file.
        env2 = dict(env)
        env2.pop("ANTHROPIC_API_KEY", None)
        srv.set_script([("fast", reply("SAVED_KEY_OK"))])
        p2 = PtyProc([], env2, cwd=proj)
        assert p2.read_until("m-next", 5.0), p2.screen_text()
        assert "Pick how to run models" not in p2.screen_text(), f"setup shown though key found:\n{p2.screen_text()}"
        m = p2.mark()
        p2.send("hello\r")
        assert p2.read_until("SAVED_KEY_OK", 8.0, start_pos=m), p2.screen_text()
        assert "sk-setup-key-5" in srv.seen[-1][0] or "sk-setup-key-5" in srv.get_seen[-1][1], "saved key not used"
        p2.send("/quit\r")
        rc2 = p2.wait_exit(4.0)
        p2.close()
        assert rc2 == 0
        print("PASS 29-next-start-key-found")

        # An env: reference whose variable is missing still opens the session
        # with one clear line, and /connect fixes it.
        cfg_path = _cfg_path(env)
        open(cfg_path, "w").write(saved_cfg.replace('key = "saved:anthropic"', 'key = "env:ANTHROPIC_API_KEY"'))
        env3 = dict(env)
        env3.pop("ANTHROPIC_API_KEY", None)
        srv.set_script([("fast", reply("RESUME_KEY_OK"))])
        p3 = PtyProc([], env3, cwd=proj)
        left_p3 = " ".join(line.split("│")[0] for line in p3.screen_text().splitlines())
        assert "The saved key for Anthropic is missing (ANTHROPIC_API_KEY is not set). Type /connect to set it." in " ".join(left_p3.split()), p3.screen_text()
        assert "Pick how to run models" not in p3.screen_text(), p3.screen_text()
        p3.send("/connect\r")
        assert p3.wait_screen("Pick how to run models", 5.0), p3.screen_text()
        p3.send("1")
        assert p3.wait_screen("Which provider is your API key for?", 4.0), p3.screen_text()
        p3.send("2")
        assert p3.wait_screen("Enter API key for Anthropic", 5.0), p3.screen_text()
        scr = p3.screen_text()
        assert "Address  http://127.0.0.1:" in scr, scr
        assert "Hidden while you type. Saved for next time, readable only by you." in scr, scr
        assert "Paste a key or a reference (env:NAME, cmd:...)." in scr, scr
        assert "ANTHROPIC_API_KEY" in scr, scr
        assert "export " not in scr, scr
        assert "Pick how to run models" not in scr, scr
        p3.send("sk-typed-resume-7\r")
        assert p3.wait_screen("Pick models at 127.0.0.1", 5.0), p3.screen_text()
        p3.send(" \r")
        assert p3.wait_screen("Ready: m-next at 127.0.0.1", 6.0), p3.screen_text()
        m3 = p3.mark()
        p3.send("hello\r")
        assert p3.read_until("RESUME_KEY_OK", 8.0, start_pos=m3), p3.screen_text()
        cfg3 = open(_cfg_path(env)).read()
        assert 'key = "saved:anthropic"' in cfg3
        assert "sk-typed-resume-7" not in cfg3
        assert json.load(open(keys_path))["anthropic"] == "sk-typed-resume-7"
        p3.send("/quit\r")
        rc3 = p3.wait_exit(4.0)
        p3.close()
        assert rc3 == 0
        print("PASS 30-next-start-key-step")



def test_context_size_from_model_list_reaches_session_switcher_context_and_next_start(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=False)
        env["BLOODRUN_PROVIDER_URL"] = f"http://127.0.0.1:{srv.port}/v1"
        srv.set_models([{"id": "m-big", "context": 1000000}, {"id": "m-small", "context": 1500000}])
        srv.set_script([("fast", reply("CONTEXT_OK"))])
        p = _start_listed_setup(srv, env, proj, "1", "sk-context-secret-1")
        assert p.wait_screen("Pick models at 127.0.0.1", 6.0), p.screen_text()
        scr = p.screen_text()
        assert "m-big" in scr and "1M" in scr and "1.5M" in scr, scr
        p.send(" \r")  # tick m-big only and start
        assert p.wait_screen("Ready: m-big at 127.0.0.1", 6.0), p.screen_text()
        assert p.wait_screen("0 of 1M", 5.0), p.screen_text()
        assert "0 used" not in p.screen_text(), p.screen_text()
        assert "new session" in p.screen_text(), p.screen_text()
        # Switcher shows the reported size.
        p.send("\x0c")
        assert p.wait_screen("Switch model", 4.0), p.screen_text()
        scr = p.screen_text()
        assert "m-big" in scr and "1M" in scr, scr
        p.send("\x1b")
        assert p.wait_gone_screen("Switch model", 3.0), p.screen_text()
        # /context shows the same reported server limit.
        p.send("/context\r")
        assert p.wait_screen("Context and cache", 5.0), p.screen_text()
        p.drain(0.25)
        scr = p.screen_text()
        assert "of 1M tokens in use" in scr and "reported by provider" in scr, scr
        p.send("\x1b")
        assert p.wait_gone_screen("Context and cache", 3.0), p.screen_text()
        # The shared limits store has the server report, and the next start knows it too.
        limits = json.load(open(os.path.join(data_dir, "limits.json")))
        assert any(e["model"] == "m-big" and e["has_server"] and (e["server"]["window"] == 1000000 or e["server"]["window"] == {"Some": 1000000}) for e in limits["entries"]), limits
        cfg = open(_cfg_path(env)).read()
        assert "m-big" in cfg and "1000000" not in cfg
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0

        env2 = dict(env)
        env2["DEEPSEEK_API_KEY"] = "sk-context-secret-1"
        srv.set_script([("fast", reply("NEXT_CONTEXT_OK"))])
        p2 = PtyProc([], env2, cwd=proj)
        assert p2.read_until("m-big", 6.0), p2.screen_text()
        assert p2.wait_screen("0 of 1M", 5.0), p2.screen_text()
        p2.send("\x0c")
        assert p2.wait_screen("Switch model", 4.0), p2.screen_text()
        scr2 = p2.screen_text()
        assert "m-big" in scr2 and "1M" in scr2, scr2
        p2.send("\x1b")
        assert p2.wait_gone_screen("Switch model", 3.0), p2.screen_text()
        p2.send("/quit\r")
        rc2 = p2.wait_exit(4.0)
        p2.close()
        assert rc2 == 0
        print("PASS 31-context-size-from-model-list-everywhere")


def test_all_models_switcher_survives_restart_and_refresh(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=False)
        env["BLOODRUN_PROVIDER_URL"] = f"http://127.0.0.1:{srv.port}/v1"
        srv.set_models(["m-one", "m-two"])
        srv.set_script([("fast", reply("ALL_LIST_OK"))])
        p = _start_listed_setup(srv, env, proj, "1", "sk-all-list-secret-1")
        assert p.wait_screen("Pick models at 127.0.0.1", 6.0), p.screen_text()
        p.send("\x01\r")
        assert p.wait_screen("Choose the model to start with", 4.0), p.screen_text()
        p.send("\r")
        assert p.wait_screen("Ready: m-one at 127.0.0.1", 6.0), p.screen_text()
        cfg = open(_cfg_path(env)).read()
        assert "all_models = true" in cfg
        assert "m-two" not in cfg
        list_path = os.path.join(data_dir, "model-lists.json")
        assert os.path.exists(list_path), "model list was not kept in the program data folder"
        raw_list = open(list_path).read()
        assert "m-one" in raw_list and "m-two" in raw_list
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0

        env2 = dict(env)
        env2["DEEPSEEK_API_KEY"] = "sk-all-list-secret-1"
        srv.set_script([("fast", reply("RESTART_LIST_OK"))])
        p2 = PtyProc([], env2, cwd=proj)
        assert p2.read_until("m-one", 6.0), p2.screen_text()
        assert "Pick how to run models" not in p2.screen_text(), p2.screen_text()
        p2.send("\x0c")
        assert p2.wait_screen("Switch model", 4.0), p2.screen_text()
        scr = p2.screen_text()
        assert "m-one" in scr and "m-two" in scr and "Add or edit providers" in scr, scr
        p2.send("\x1b")
        assert p2.wait_gone_screen("Switch model", 3.0), p2.screen_text()

        # A model the provider adds since then appears after a /models refresh,
        # and is kept in the data folder, never in the config.
        cfg_before = open(_cfg_path(env)).read()
        srv.set_models(["m-one", "m-two", "m-three"])
        p2.send("/models\r")
        assert p2.wait_screen("Choose the models shown by /model", 4.0), p2.screen_text()
        p2.send("\r")
        assert p2.wait_screen("Models at 127.0.0.1", 6.0), p2.screen_text()
        assert p2.wait_screen("m-three", 6.0), p2.screen_text()
        assert open(_cfg_path(env)).read() == cfg_before, "refresh changed the config"
        p2.send("\x1b")
        assert p2.wait_gone_screen("Models at 127.0.0.1", 3.0), p2.screen_text()
        p2.send("\x1b")
        assert p2.wait_gone_screen("Choose the models shown by /model", 3.0), p2.screen_text()
        assert "m-three" in open(list_path).read()
        p2.send("\x0c")
        assert p2.wait_screen("Switch model", 4.0), p2.screen_text()
        scr = p2.screen_text()
        assert "m-one" in scr and "m-two" in scr and "m-three" in scr, scr
        p2.send("\x1b")
        assert p2.wait_gone_screen("Switch model", 3.0), p2.screen_text()
        p2.send("/quit\r")
        rc2 = p2.wait_exit(4.0)
        p2.close()
        assert rc2 == 0
        print("PASS 32-all-models-restart-refresh")


def test_skill_queued_shows_slash_and_sends_full_text_after_restart(srv):
    marker = "QUEUED_SKILL_BODY_777"
    # 1. Queue a skill during a running turn: live row is /deploy, model gets full text.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        skill_dir = os.path.join(env["HOME"], ".config", "bloodrun", "skills", "deploy")
        _write(os.path.join(skill_dir, "SKILL.md"), _skill_md("deploy", "Deploy things.", f"# Deploy\n{marker}\nsecond line\n"))
        gate = threading.Event()
        srv.set_script([
            ("hold", (gate, reply("FIRST_HELD"))),
            ("fast", reply("QUEUED_SKILL_DONE")),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        base = len(srv.seen)
        p.send("start held\r")
        assert wait_seen(srv, base + 1, 5.0, p), "first request did not arrive"
        p.send("/deploy\r")
        assert p.wait_screen("next /deploy", 4.0), p.screen_text()
        gate.set()
        assert p.wait_screen("QUEUED_SKILL_DONE", 8.0), p.screen_text()
        assert wait_seen(srv, base + 2, 5.0, p), "queued skill request did not arrive"
        assert "Skill" in srv.seen[base + 1][1] and marker in srv.seen[base + 1][1], "model did not get the full skill text"
        scr = p.screen_text()
        assert "/deploy" in scr, scr
        assert marker not in scr, f"queued skill body was shown in the transcript:\n{scr}"
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        print("PASS 33a-queued-skill-shows-slash-sends-full-text")

    # 2. Quit with a skill still queued; the saved note keeps /deploy and resume sends the full skill.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        skill_dir = os.path.join(env["HOME"], ".config", "bloodrun", "skills", "deploy")
        _write(os.path.join(skill_dir, "SKILL.md"), _skill_md("deploy", "Deploy things.", f"# Deploy\n{marker}\nsecond line\n"))
        gate2 = threading.Event()
        srv.set_script([("hold", (gate2, reply("LATE_HELD")))])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        base = len(srv.seen)
        p.send("start second\r")
        assert wait_seen(srv, base + 1, 5.0, p), "held request did not arrive"
        p.send("/deploy\r")
        assert p.wait_screen("next /deploy", 4.0), p.screen_text()
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        gate2.set()
        p.close()
        assert rc == 0
        files = sorted(glob.glob(os.path.join(data_dir, "sessions", "*.jsonl")))
        assert files, "No session file"
        lines = open(files[0]).read().splitlines()
        note_lines = [ln for ln in lines if "queued message not sent:" in ln]
        assert note_lines, f"Queued note not saved:\n{lines[-5:]}"
        note = json.loads(note_lines[-1])
        note_text = note.get("kind", {}).get("Note", {}).get("text", "")
        assert note_text == "queued message not sent: /deploy", note_text
        assert marker not in note_text
        sid = os.path.basename(files[0])[:-6]

        srv.set_script([("fast", reply("RESTORED_SKILL_DONE"))])
        p2 = PtyProc(["--session", sid, "--model", "local/m1"], env, cwd=proj)
        assert p2.read_until("m1", 5.0), p2.screen_text()
        assert p2.wait_screen("/deploy", 5.0), p2.screen_text()
        assert marker not in p2.screen_text(), p2.screen_text()
        before = len(srv.seen)
        p2.send("\r")
        assert p2.wait_screen("RESTORED_SKILL_DONE", 8.0), p2.screen_text()
        assert wait_seen(srv, before + 1, 5.0, p2), "restored skill request did not arrive"
        assert "Skill" in srv.seen[before][1] and marker in srv.seen[before][1], "model did not get full skill text after resume"
        scr2 = p2.screen_text()
        assert "/deploy" in scr2, scr2
        assert marker not in scr2, scr2
        p2.send("/quit\r")
        rc2 = p2.wait_exit(4.0)
        p2.close()
        assert rc2 == 0
        print("PASS 33b-queued-skill-after-quit-and-restart")


def _install_fake_orch_connector(cfg_dir, bin_path, cid="fake-w", log_file="", account_folder="FAKE_ACCT_HOME"):
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    map_src = os.path.join(repo_root, "connectors", "claude-code", "map.lua")
    cdir = os.path.join(cfg_dir, "bloodrun", "connectors", cid)
    os.makedirs(cdir, exist_ok=True)
    worker_py = os.path.join(cdir, "fake_worker.py")
    script = f"""#!{sys.executable}
import json, os, subprocess, sys, time

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

def run_task_done(msg):
    env = os.environ.copy()
    r = subprocess.run([{bin_path!r}, "task", "done", "--text", msg], env=env, capture_output=True, text=True)
    if {log_file!r}:
        with open({log_file!r}, "a") as lf:
            lf.write(f"DONE rc={{r.returncode}} pid={{os.getpid()}} out={{r.stdout.strip()}} err={{r.stderr.strip()}}\\n")

if "--status" in sys.argv:
    print("signed in as fake@example.test")
    sys.exit(0)

if "--login" in sys.argv:
    sys.stdout.write("Enter code: ")
    sys.stdout.flush()
    line = sys.stdin.readline().strip()
    home = os.environ.get({account_folder!r}, "")
    if home:
        os.makedirs(home, exist_ok=True)
        with open(os.path.join(home, "login_marker.txt"), "w") as mf:
            mf.write(line)
    print(f"SIGNED_IN_OK:{{line}}", flush=True)
    time.sleep(0.2)
    sys.exit(0)

emit({{"type": "system", "subtype": "init", "session_id": f"sess-{{os.getpid()}}"}})
raw = sys.stdin.readline()
prompt = ""
if raw:
    try:
        obj = json.loads(raw)
        prompt = json.dumps(obj)
    except Exception:
        prompt = raw
if {log_file!r}:
    with open({log_file!r}, "a") as lf:
        lf.write(f"START pid={{os.getpid()}} sock={{bool(os.environ.get('BLOODRUN_SOCK'))}} tok={{len(os.environ.get('BLOODRUN_TOKEN', ''))}}\\n")

if "MODE:perm" in prompt:
    emit({{
        "type": "control_request",
        "request_id": "perm-w1",
        "request": {{
            "subtype": "can_use_tool",
            "tool_name": "Bash",
            "input": {{"command": "echo worker-approved"}},
            "description": "Worker needs approval",
            "tool_use_id": "tu-1",
        }},
    }})
    while True:
        resp_line = sys.stdin.readline()
        if not resp_line:
            sys.exit(1)
        if "control_response" in resp_line and "perm-w1" in resp_line:
            break
    run_task_done("w1 approved and finished")
    emit({{"type": "result", "subtype": "success", "session_id": f"sess-{{os.getpid()}}", "result": "w1 done"}})
    sys.exit(0)

if "MODE:sleep" in prompt:
    time.sleep(30)
    sys.exit(0)

run_task_done("w2 fast finished")
emit({{"type": "result", "subtype": "success", "session_id": f"sess-{{os.getpid()}}", "result": "w2 done"}})
"""
    with open(worker_py, "w") as f:
        f.write(script)
    os.chmod(worker_py, 0o755)
    toml_txt = f"""[connector]
id = "{cid}"
program = "{worker_py}"
speaks = "jsonl"
start = ["--jsonl"]
resume = ["--jsonl", "--resume", "{{session}}"]
tested = "1.0.0"
enabled = true

[account]
folder = "{account_folder}"
login = ["--login"]
status = ["--status"]
"""
    with open(os.path.join(cdir, "connector.toml"), "w") as f:
        f.write(toml_txt)
    with open(map_src, "r") as sf, open(os.path.join(cdir, "map.lua"), "w") as df:
        df.write(sf.read())
    return cdir


def _no_agent_leftovers(data_dir):
    """The project's task folder exists and names no process that still runs."""
    folders = glob.glob(os.path.join(data_dir, "orch-graph", "*"))
    assert len(folders) == 1, folders
    for path in glob.glob(os.path.join(folders[0], "orch-pids.json")):
        with open(path) as f:
            for e in json.load(f).get("entries", []):
                try:
                    os.kill(e["pid"], 0)
                    return False
                except ProcessLookupError:
                    pass
    return True


def test_agents_end_to_end_lead_two_workers_approval_and_quits(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        cfg_dir = env["XDG_CONFIG_HOME"]
        log_file = os.path.join(td, "workers.log")
        _install_fake_orch_connector(cfg_dir, BIN, cid="fake-w", log_file=log_file)
        # First check: shell tool sees NO BLOODRUN_TOKEN / BLOODRUN_SOCK.
        # Second: model calls agents tool twice (w1 needs approval, w2 fast).
        # Third: woken lead answers ALL_WORKERS_DONE.
        srv.set_script([
            ("fast", reply(calls=[("sh1", "shell", {"command": "env | grep -E 'BLOODRUN_(TOKEN|SOCK)=' || echo NO_ORCH_TOKEN"})])),
            ("fast", reply(calls=[
                ("ag1", "agents", {"command": "task start --agent fake-w --id w1 --read-only", "text": "MODE:perm"}),
                ("ag2", "agents", {"command": "task start --agent fake-w --id w2 --read-only", "text": "MODE:fast"}),
            ])),
            ("fast", reply("STARTED_TWO")),
            ("fast", reply("ALL_WORKERS_DONE")),
        ])
        base = len(srv.seen)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("check env and start two workers\r")
        # Approve shell tool call
        assert p.wait_screen("Allow", 6.0), p.screen_text()
        time.sleep(0.5)
        p.send("y\r")
        # Verify shell tool output has NO_ORCH_TOKEN
        assert wait_seen(srv, base + 2, 6.0, p), "second request after shell did not arrive"
        assert "NO_ORCH_TOKEN" in srv.seen[base + 1][1], f"Token leaked into shell env:\n{srv.seen[base + 1][1]}"
        # Approve first agents tool call (other(agents))
        assert p.wait_screen("command: task start --agent fake-w --id w1", 6.0), p.screen_text()
        time.sleep(0.5)
        p.send("y\r")
        # Approve second agents tool call
        assert p.wait_screen("command: task start --agent fake-w --id w2", 6.0), p.screen_text()
        time.sleep(0.5)
        p.send("y\r")
        assert p.wait_screen("STARTED_TWO", 8.0), p.screen_text()
        # Open agents screen with Ctrl+G and wait for worker w1's approval card
        p.send("\x07")
        assert p.wait_screen("Your agents", 4.0), p.screen_text()
        assert p.wait_screen("worker-approved", 8.0), f"Worker approval not shown on agents screen:\n{p.screen_text()}"
        time.sleep(0.5)
        p.send("y\r")
        # Return to session and wait for woken lead answer
        p.send("\x07")
        assert p.wait_screen("ALL_WORKERS_DONE", 12.0), f"Lead was not woken after workers finished:\n{p.screen_text()}"
        # Verify prefix stability across all requests in this session
        p_bytes0 = _prefix_bytes(srv.seen[base][1])
        for idx in range(base + 1, len(srv.seen)):
            assert _prefix_bytes(srv.seen[idx][1]) == p_bytes0, f"Prefix changed on request {idx - base}"
        # Quit way 1: /exit
        p.send("/exit\r")
        rc = p.wait_exit(10.0)
        p.close()
        assert rc == 0, f"/exit returned {rc}:\n{p.screen_text()}"
        assert _no_agent_leftovers(data_dir)
        # Quit way 2: Ctrl+C twice
        p2 = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p2.read_until("m1", 5.0), p2.screen_text()
        p2.send("\x03")
        time.sleep(0.15)
        p2.send("\x03")
        rc2 = p2.wait_exit(10.0)
        p2.close()
        assert rc2 == 0, f"Ctrl+C twice returned {rc2}"
        assert _no_agent_leftovers(data_dir)
        # Quit way 3: close PTY master (closed terminal)
        p3 = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p3.read_until("m1", 5.0), p3.screen_text()
        p3.close()
        rc3 = p3.proc.wait(timeout=10.0)
        assert _no_agent_leftovers(data_dir)
        print("PASS 34-agents-e2e-two-workers-approval-wake-and-three-quits")


def test_ctrl_g_during_stream_and_approval_isolation(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        gate = threading.Event()
        srv.set_script([
            ("hold", (gate, reply("STREAMED_AFTER_CTRL_G"))),
            ("fast", reply(calls=[("iso1", "shell", {"command": "touch made.txt; echo ISOLATION_CHECK"})])),
            ("fast", reply("ISOLATION_DONE")),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        # 1. Ctrl+G while the model is answering
        p.send("hold reply\r")
        time.sleep(0.25)
        p.send("\x07")
        assert p.wait_screen("Your agents", 4.0), p.screen_text()
        p.send("\x07")
        gate.set()
        assert p.wait_screen("STREAMED_AFTER_CTRL_G", 8.0), p.screen_text()
        # 2. Ctrl+G while a session approval is open; keys on agents screen must NOT answer it
        p.send("trigger approval\r")
        assert p.wait_screen("ISOLATION_CHECK", 6.0), p.screen_text()
        p.send("\x07")
        assert p.wait_screen("Your agents", 4.0), p.screen_text()
        time.sleep(0.5)
        p.send("y\r")
        p.send("n\r")
        time.sleep(0.2)
        p.send("\x07")
        assert p.wait_screen("ISOLATION_CHECK", 4.0), "Session approval disappeared after keys on agents screen"
        # Now explicitly allow the session approval
        time.sleep(0.5)
        p.send("y\r")
        assert p.wait_screen("ISOLATION_DONE", 6.0), p.screen_text()
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        print("PASS 35-ctrl-g-during-stream-and-approval-isolation")


def test_account_signin_in_term_pane(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        cfg_dir = env["XDG_CONFIG_HOME"]
        _install_fake_orch_connector(cfg_dir, BIN, cid="fake-acct", account_folder="FAKE_ACCT_HOME")
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("\x07")
        assert p.wait_screen("Your agents", 4.0), p.screen_text()
        p.send("+")
        assert p.wait_screen("Agents and accounts", 4.0), p.screen_text()
        assert p.wait_screen("fake-acct", 5.0), p.screen_text()
        # Add a non-default account 'work' (default is left alone per policy)
        p.send("a")
        assert p.wait_screen("Add account", 4.0), p.screen_text()
        p.send("work\r")
        assert p.wait_screen("fake-acct, work", 5.0), f"New account 'work' did not appear:\n{p.screen_text()}"
        # Move selection down to 'work' and start official sign-in command inside TermPane
        p.send("\x1b[B")
        p.send("s")
        assert p.wait_screen("Enter code:", 6.0), f"Sign-in pane did not prompt:\n{p.screen_text()}"
        p.send("my-login-code\r")
        assert p.wait_screen("SIGNED_IN_OK:my-login-code", 6.0), f"Sign-in pane did not echo result:\n{p.screen_text()}"
        # Close pane with Ctrl+] and return cleanly to accounts screen
        p.send("\x1d")
        assert p.wait_screen("Agents and accounts", 4.0), f"Did not return to accounts screen:\n{p.screen_text()}"
        p.send("\x1b")
        assert p.wait_screen("Your agents", 4.0), p.screen_text()
        p.send("\x1b")
        assert p.wait_screen("^k commands", 4.0), p.screen_text()
        p.send("/quit\r")
        rc = p.wait_exit(6.0)
        p.close()
        assert rc == 0, f"quit returned {rc}:\n{p.screen_text()}"
        print("PASS 36-account-signin-in-term-pane")

def test_folded_tools_short_cmds_and_blood_scrollbar(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        allow_commands(env, "ls*", "echo *", "cat *", "pwd", "head *", "sleep *")
        with open(os.path.join(proj, "notes.txt"), "w") as f:
            f.write("alpha\nbeta\ngamma\n")
        cmds = [
            ("c1", "shell", {"command": 'echo "=== FILES ===" && ls && echo "=== DONE ==="'}),
            ("c2", "shell", {"command": "cat notes.txt | head -5"}),
            ("c3", "shell", {"command": 'echo "=== NOTES ===" && cat notes.txt | head -5 && ls -la'}),
            ("c4", "shell", {"command": "pwd"}),
            ("c5", "shell", {"command": 'echo "=== END ===" && ls notes.txt'}),
        ]
        # Turn 1: 5 calls -> finish and fold into one row
        srv.set_script([
            ("fast", reply(calls=cmds, usage=(200, 40))),
            ("fast", reply("Checked everything.", usage=(250, 20))),
            # Turn 2: slow command to observe running state under a folded row
            ("fast", reply(calls=[
                ("s1", "shell", {"command": "pwd"}),
                ("s2", "shell", {"command": "ls"}),
                ("s3", "shell", {"command": "cat notes.txt | head -2 && sleep 1"}),
            ], usage=(300, 30))),
            ("fast", reply("Second check done.", usage=(350, 20))),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=120, rows=30)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("check files\r")
        assert p.wait_screen("Checked everything.", 12.0), p.screen_text()
        assert p.wait_gone_screen("esc to stop", 5.0), p.screen_text()
        p.drain(0.2)
        folded = p.screen_text()
        assert "▸ ran 5 commands" in folded or "ran 5 commands" in folded, f"Expected folded group:\n{folded}"
        assert "=== FILES ===" not in folded, f"Heading echo leaked into folded view:\n{folded}"
        print("--- FOLDED 120x30 ---")
        print(folded)

        # Find the row (1-based) containing the folded group and click it to open
        rows = folded.splitlines()
        grp_row = None
        for idx, line in enumerate(rows):
            if "ran 5 commands" in line:
                grp_row = idx + 1
                break
        assert grp_row is not None, f"Could not locate group row:\n{folded}"
        # SGR mouse press + release at col 5, grp_row
        p.send(f"\x1b[<0;5;{grp_row}M\x1b[<0;5;{grp_row}m")
        assert p.wait_screen("▾ ran 5 commands", 4.0), f"Group did not open:\n{p.screen_text()}"
        p.drain(0.25)
        opened = p.screen_text()
        assert "cat notes.txt" in opened and "+1 more" in opened, f"Short command or +1 more missing:\n{opened}"
        assert "=== NOTES ===" not in opened, f"Heading echo leaked into opened row:\n{opened}"
        print("--- OPENED 120x30 ---")
        print(opened)

        # Click again to close
        p.send(f"\x1b[<0;5;{grp_row}M\x1b[<0;5;{grp_row}m")
        assert p.wait_screen("▸ ran 5 commands", 4.0), f"Group did not close:\n{p.screen_text()}"

        # Turn 2: wait for live running row (cat notes.txt +1 more) while earlier group is visible
        p.send("check again\r")
        if p.wait_screen("cat notes.txt", 8.0):
            p.drain(0.05)
            print("--- RUNNING 120x30 ---")
            print(p.screen_text())
        if p.wait_screen("Run this command?", 5.0):
            assert "cat notes.txt | head -2 && sleep 1" in p.screen_text(), f"Approval must show full command:\n{p.screen_text()}"
            time.sleep(0.4)
            p.send("y\r")
        assert p.wait_screen("Second check done.", 12.0), p.screen_text()
        assert p.wait_gone_screen("esc to stop", 5.0), p.screen_text()
        p.send("/quit\r")
        rc = p.wait_exit(5.0)
        p.close()
        assert rc == 0, f"quit returned {rc}"
        print("PASS 37-folded-tools-short-cmds-and-blood-scrollbar")



def _install_wire_connector(cfg_dir, cid="fake-wire", status_log="", status_delay=0.0, logout_log="", logout_delay=0.0, account_folder="WIRE_ACCT_HOME"):
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    map_src = os.path.join(repo_root, "connectors", "claude-code", "map.lua")
    cdir = os.path.join(cfg_dir, "bloodrun", "connectors", cid)
    os.makedirs(cdir, exist_ok=True)
    worker_py = os.path.join(cdir, "wire_worker.py")
    script = f"""#!{sys.executable}
import json, os, sys, time

def mark(path, line):
    if path:
        with open(path, "a") as f:
            f.write(line + "\\n")

if "--status" in sys.argv:
    mark({status_log!r}, "status-start %d" % os.getpid())
    if {status_delay!r} > 0:
        time.sleep({status_delay!r})
    mark({status_log!r}, "status-end %d" % os.getpid())
    print("signed in as wire@example.test")
    sys.exit(0)

if "--logout" in sys.argv:
    mark({logout_log!r}, "logout-start %d" % os.getpid())
    if {logout_delay!r} > 0:
        time.sleep({logout_delay!r})
    mark({logout_log!r}, "logout-end %d" % os.getpid())
    print("SIGNED_OUT", flush=True)
    sys.exit(0)

if "--login" in sys.argv:
    sys.stdout.write("Enter code: ")
    sys.stdout.flush()
    line = sys.stdin.readline().strip()
    print("SIGNED_IN_OK:" + line, flush=True)
    time.sleep(0.2)
    sys.exit(0)

sys.stdout.write(json.dumps({{"type": "system", "subtype": "init", "session_id": "wire-%d" % os.getpid()}}) + "\\n")
sys.stdout.flush()
raw = sys.stdin.readline()
if "MODE:sleep" in raw:
    time.sleep(30)
    sys.exit(0)
sys.stdout.write(json.dumps({{"type": "result", "subtype": "success", "session_id": "wire-%d" % os.getpid(), "result": "wire worker done"}}) + "\\n")
sys.stdout.flush()
"""
    with open(worker_py, "w") as f:
        f.write(script)
    os.chmod(worker_py, 0o755)
    toml_txt = f"""[connector]
id = "{cid}"
program = "{worker_py}"
speaks = "jsonl"
start = ["--jsonl"]
resume = ["--jsonl", "--resume", "{{session}}"]
tested = "1.0.0"
enabled = true

[account]
folder = "{account_folder}"
login = ["--login"]
logout = ["--logout"]
status = ["--status"]
"""
    with open(os.path.join(cdir, "connector.toml"), "w") as f:
        f.write(toml_txt)
    with open(map_src, "r") as sf, open(os.path.join(cdir, "map.lua"), "w") as df:
        df.write(sf.read())
    return cdir


def _tool_names(raw):
    return [t.get("name", "") for t in json.loads(raw).get("tools", [])]


def test_wire_startup_status_demo_and_quit_during_status(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        cfg_dir = env["XDG_CONFIG_HOME"]
        slog = os.path.join(td, "status.log")
        _install_wire_connector(cfg_dir, cid="fake-slow", status_log=slog, status_delay=8.0)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        t0 = time.monotonic()
        assert p.read_until("m1", 3.0), p.screen_text()
        assert time.monotonic() - t0 < 2.0, "first paint waited for connector status"
        p.drain(0.3)
        assert not os.path.exists(slog), "startup ran connector status before agents were opened"
        # Early Add Account uses real connectors only, never the demo list.
        p.send("\x07")
        assert p.wait_screen("Your agents", 3.0), p.screen_text()
        p.send("+")
        assert p.wait_screen("Agents and accounts", 3.0), p.screen_text()
        assert p.wait_screen("fake-slow", 3.0), p.screen_text()
        p.send("a")
        assert p.wait_screen("Add account", 3.0), p.screen_text()
        scr = p.screen_text()
        for demo in ("Claude Code", "Codex", "Antigravity", "OpenCode", "Pi"):
            assert not re.search(r"\b" + re.escape(demo) + r"\b", scr), f"demo agent {demo} shown on Add account:\n{scr}"
        assert "fake-slow" in scr, f"installed connector missing from Add account:\n{scr}"
        # Opening agents started one status check; quitting must cancel it fast.
        assert wait_seen_file(slog, 1.0), "status refresh did not start"
        assert len([ln for ln in open(slog).read().splitlines() if ln.startswith("status-start")]) == 1
        t1 = time.monotonic()
        p.send("/quit\r")
        rc = p.wait_exit(3.0)
        dt = time.monotonic() - t1
        p.close()
        assert rc == 0, f"quit during status returned {rc}"
        assert dt < 2.0, f"quit waited on slow status: {dt:.2f}s"
        print("PASS 38-wire-startup-status-demo-and-quit")


def wait_seen_file(path, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if os.path.exists(path) and os.path.getsize(path) > 0:
            return True
        time.sleep(0.03)
    return os.path.exists(path) and os.path.getsize(path) > 0


def test_wire_remove_account_off_ui_thread_and_quit(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        cfg_dir = env["XDG_CONFIG_HOME"]
        llog = os.path.join(td, "logout.log")
        _install_wire_connector(cfg_dir, cid="fake-acct", logout_log=llog, logout_delay=6.0)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("\x07")
        assert p.wait_screen("Your agents", 4.0), p.screen_text()
        p.send("+")
        assert p.wait_screen("Agents and accounts", 4.0), p.screen_text()
        assert p.wait_screen("fake-acct", 4.0), p.screen_text()
        p.send("a")
        assert p.wait_screen("Add account", 4.0), p.screen_text()
        p.send("work\r")
        assert p.wait_screen("fake-acct, work", 5.0), p.screen_text()
        p.send("\x1b[B")
        time.sleep(0.15)
        p.send("r")
        assert p.wait_screen("Remove account 'work'", 4.0), p.screen_text()
        p.send("y")
        t0 = time.monotonic()
        assert p.wait_screen("Removing account", 1.5), f"screen froze during sign-out:\n{p.screen_text()}"
        assert "Remove account 'work' for fake-acct?" not in p.screen_text()
        assert p.wait_screen("Removed account 'work'", 9.0), p.screen_text()
        assert time.monotonic() - t0 >= 4.0, "sign-out did not actually run"
        assert os.path.exists(llog) and "logout-end" in open(llog).read()
        # Start another slow sign-out, then quit: quit must not wait for it.
        p.send("a")
        assert p.wait_screen("Add account", 4.0), p.screen_text()
        p.send("work2\r")
        assert p.wait_screen("fake-acct, work2", 5.0), p.screen_text()
        p.send("\x1b[B")
        p.send("\x1b[B")
        time.sleep(0.15)
        p.send("r")
        assert p.wait_screen("Remove account 'work2'", 4.0), p.screen_text()
        p.send("y")
        assert p.wait_screen("Removing account", 1.5), p.screen_text()
        assert wait_seen_file(llog, 1.0) and "logout-start" in open(llog).read()
        t1 = time.monotonic()
        p.send("/quit\r")
        rc = p.wait_exit(3.0)
        dt = time.monotonic() - t1
        p.close()
        assert rc == 0, f"quit during sign-out returned {rc}"
        assert dt < 2.0, f"quit waited on slow sign-out: {dt:.2f}s"
        print("PASS 39-wire-remove-account-off-ui-thread-and-quit")


def test_wire_second_window_no_agents_tool_and_reopen_notice(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        _install_wire_connector(env["XDG_CONFIG_HOME"], cid="fake-wire")
        srv.set_script([
            ("fast", reply("P1_OK")),
            ("fast", reply("P2_OK")),
            ("fast", reply("P2B_OK")),
        ])
        base = len(srv.seen)
        p1 = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p1.read_until("m1", 5.0), p1.screen_text()
        p1.send("hello one\r")
        assert p1.wait_screen("P1_OK", 8.0), p1.screen_text()
        assert wait_seen(srv, base + 1, 5.0, p1)
        tools1 = _tool_names(srv.seen[base][1])
        assert "agents" in tools1, f"first window lacks agents tool: {tools1}"
        time.sleep(0.4)
        p2 = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p2.read_until("m1", 5.0), p2.screen_text()
        # Only the agents screen says so: the chat itself works the same in both windows.
        assert "other Bloodrun window" not in p2.screen_text(), p2.screen_text()
        p2.send("hello two\r")
        assert p2.wait_screen("P2_OK", 8.0), p2.screen_text()
        assert wait_seen(srv, base + 2, 5.0, p2)
        tools2 = _tool_names(srv.seen[base + 1][1])
        assert "agents" not in tools2, f"second window advertised agents: {tools2}"
        assert "read" in tools2, tools2
        p2.send("\x07")
        assert p2.wait_screen("Your agents", 4.0), p2.screen_text()
        scr2 = p2.screen_text()
        assert "other Bloodrun window" in scr2, f"agents screen lacks notice:\n{scr2}"
        p1.send("/quit\r")
        rc1 = p1.wait_exit(6.0)
        p1.close()
        assert rc1 == 0, f"first window quit returned {rc1}"
        time.sleep(0.3)
        p2.send("\x07")
        assert p2.wait_screen("^k commands", 4.0), p2.screen_text()
        p2.send("after close\r")
        assert p2.wait_screen("P2B_OK", 8.0), p2.screen_text()
        assert wait_seen(srv, base + 3, 5.0, p2)
        tools3 = _tool_names(srv.seen[base + 2][1])
        assert "agents" not in tools3, f"second window changed its tool list or took over: {tools3}"
        p2.send("/quit\r")
        rc2 = p2.wait_exit(5.0)
        p2.close()
        assert rc2 == 0, f"second window quit returned {rc2}"
        print("PASS 40-wire-second-window-no-agents-tool-notice")


def test_wire_quit_keys_on_agents_and_accounts_screens(srv):
    # /quit on the agents overview
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("\x07")
        assert p.wait_screen("Your agents", 4.0), p.screen_text()
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0, f"/quit on agents screen returned {rc}"
    # /exit on the accounts screen
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("\x07")
        assert p.wait_screen("Your agents", 4.0), p.screen_text()
        p.send("+")
        assert p.wait_screen("Agents and accounts", 4.0), p.screen_text()
        p.send("/exit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0, f"/exit on accounts screen returned {rc}"
    # Ctrl+C twice on the agents overview
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("\x07")
        assert p.wait_screen("Your agents", 4.0), p.screen_text()
        p.send("\x03")
        assert p.wait_screen("Press Ctrl+C again to quit", 3.0), p.screen_text()
        time.sleep(0.15)
        p.send("\x03")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0, f"Ctrl+C twice quit on agents overview returned {rc}"
    # Ctrl+C twice on accounts, and Ctrl+C never inserts c into an account name.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("\x07")
        assert p.wait_screen("Your agents", 4.0), p.screen_text()
        p.send("+")
        assert p.wait_screen("Agents and accounts", 4.0), p.screen_text()
        p.send("\x03")
        assert p.wait_screen("Press Ctrl+C again to quit", 3.0), p.screen_text()
        assert "Select a task first" not in p.screen_text(), f"Ctrl+C ran the c shortcut:\n{p.screen_text()}"
        time.sleep(0.15)
        p.send("\x03")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0, f"Ctrl+C twice quit on accounts returned {rc}"
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("\x07")
        assert p.wait_screen("Your agents", 4.0), p.screen_text()
        p.send("+")
        assert p.wait_screen("Agents and accounts", 4.0), p.screen_text()
        p.send("a")
        assert p.wait_screen("Add account", 4.0), p.screen_text()
        p.send("work")
        assert p.wait_screen("work", 2.0), p.screen_text()
        p.send("\x03")
        assert p.wait_screen("Press Ctrl+C again to quit", 3.0), p.screen_text()
        scr = p.screen_text()
        assert "workc" not in scr, f"Ctrl+C inserted c into account name:\n{scr}"
        time.sleep(0.15)
        p.send("\x03")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0, f"Ctrl+C twice quit on Add account returned {rc}"
    print("PASS 41-wire-quit-keys-on-agents-and-accounts")



def test_todo_strip_and_env_prefix(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        # A detected project check appears in the environment block.
        with open(os.path.join(proj, "package.json"), "w") as f:
            f.write('{"scripts":{"test":"vitest","lint":"eslint ."}}')
        open(os.path.join(proj, "bun.lockb"), "w").write("")
        items1 = [
            {"text": "Read the code", "status": "done"},
            {"text": "Write the fix", "status": "active"},
            {"text": "Run the tests", "status": "pending"},
        ]
        items_done = [
            {"text": "Read the code", "status": "done"},
            {"text": "Write the fix", "status": "done"},
            {"text": "Run the tests", "status": "done"},
        ]
        srv.set_script([
            ("fast", reply(calls=[("call_todo1", "todo", {"items": items1})])),
            ("fast", reply("PLANNED_OK", usage=(1000, 50))),
            ("fast", reply("REOPENED_OK", usage=(1000, 50))),
            ("fast", reply(calls=[("call_todo2", "todo", {"items": items_done})])),
            ("fast", reply("ALL_DONE", usage=(1000, 50))),
        ])
        base = len(srv.seen)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        m = p.mark()
        p.send("plan it\r")
        assert p.read_until("PLANNED_OK", 10.0, start_pos=m), f"No planned reply:\n{p.screen_text()}"
        assert wait_seen(srv, base + 2, 5.0, p), "missing plan requests"
        assert p.wait_screen("1/3", 4.0) or p.wait_screen("To-do 1 of 3", 1.0), f"Todo missing:\n{p.screen_text()}"
        scr = p.screen_text()
        assert "Write the fix" in scr and "^b all" in scr, f"Todo strip not compact:\n{scr}"
        assert "Run the tests" not in scr, f"All items shown while folded:\n{scr}"
        # Key opens all items.
        p.send("\x02")
        assert p.wait_screen("^b hide", 4.0), f"Todo list did not open:\n{p.screen_text()}"
        scr2 = p.screen_text()
        for text in ("Read the code", "Write the fix", "Run the tests"):
            assert text in scr2, f"Item missing from open todo list:\n{scr2}"
        # Clicking the header folds it again, and clicking the strip opens it.
        pos = p.screen.find("To-do 1 of 3")
        assert pos is not None, p.screen_text()
        p.mouse_click(pos[1] + 2, pos[0])
        assert p.wait_gone_screen("^b hide", 4.0), f"Click did not fold todo list:\n{p.screen_text()}"
        assert p.wait_screen("^b all", 3.0), p.screen_text()
        pos2 = p.screen.find("To-do 1 of 3")
        assert pos2 is not None, p.screen_text()
        p.mouse_click(pos2[1] + 2, pos2[0])
        assert p.wait_screen("^b hide", 4.0), f"Click did not open todo list:\n{p.screen_text()}"
        p.send("\x02")
        assert p.wait_gone_screen("^b hide", 4.0), p.screen_text()
        # The frozen system prefix carries the environment block and project checks.
        first_raw = srv.seen[base][1]
        sys_text = json.loads(first_raw).get("system", "")
        assert "Environment" in sys_text and "Folder: " in sys_text, sys_text[-800:]
        assert "Git: main" in sys_text, sys_text[-800:]
        assert "Project: node (bun run test, bun run lint)" in sys_text, sys_text[-800:]
        assert "Date: " in sys_text
        tools_first = _tool_names(first_raw)
        assert "todo" in tools_first, tools_first
        prefix1 = _prefix_bytes(first_raw)
        print("PASS 42-todo-strip-and-env-prefix")

        # Reopen the same session with a changed project file: the todo list
        # comes back and the frozen prefix stays byte-identical.
        sid = os.path.basename(sorted(glob.glob(os.path.join(data_dir, "sessions", "*.jsonl")))[0])[:-6]
        p.send("/quit\r")
        rc = p.wait_exit(5.0)
        p.close()
        assert rc == 0
        with open(os.path.join(proj, "package.json"), "w") as f:
            f.write('{"scripts":{"test":"changed"}}')
        p2 = PtyProc(["--session", sid, "--model", "local/m1"], env, cwd=proj)
        assert p2.read_until("m1", 5.0), p2.screen_text()
        m2 = p2.mark()
        p2.send("continue\r")
        assert p2.read_until("REOPENED_OK", 10.0, start_pos=m2), p2.screen_text()
        assert wait_seen(srv, base + 3, 5.0, p2), "missing reopened request"
        assert p2.wait_screen("To-do 1 of 3", 4.0), f"Todo strip not restored:\n{p2.screen_text()}"
        assert "Write the fix" in p2.screen_text(), p2.screen_text()
        prefix2 = _prefix_bytes(srv.seen[base + 2][1])
        assert prefix2 == prefix1, "Reopen changed the frozen system/tools prefix"
        assert _tool_names(srv.seen[base + 2][1]) == tools_first
        # Finishing every item folds the strip away.
        m3 = p2.mark()
        p2.send("finish\r")
        assert p2.read_until("ALL_DONE", 10.0, start_pos=m3), p2.screen_text()
        assert p2.wait_gone_screen("To-do ", 4.0), f"Todo strip stayed when all done:\n{p2.screen_text()}"
        p2.send("/quit\r")
        rc2 = p2.wait_exit(5.0)
        p2.close()
        assert rc2 == 0
        print("PASS 43-todo-restored-and-folded-and-prefix-stable")


def test_undo_redo(srv):
    """Undo and redo restore the conversation, files and message box, ask before overwriting a user edit, and reopen in the undone state."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        cfg = _cfg_path(env)
        txt = open(cfg).read().replace('mode = "ask"', 'mode = "auto-edit"')
        txt += '\n[permissions]\nallow = ["read(*)", "write(*)", "edit(*)"]\n'
        open(cfg, "w").write(txt)
        note = os.path.join(proj, "note.txt")
        made = os.path.join(proj, "new.txt")
        _write(note, "one\n")
        srv.set_script([
            ("fast", reply(calls=[
                ("r1", "read", {"path": "note.txt"}),
                ("e1", "edit", {"path": "note.txt", "edits": [{"old": "one", "new": "two"}]}),
                ("w1", "write", {"path": "new.txt", "content": "created\n"}),
            ])),
            ("fast", reply("EDITED_ONE")),
            ("fast", reply("SECOND_REPLY")),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
        assert p.read_until("m1", 5.0), p.screen_text()
        m = p.mark()
        p.send("edit files\r")
        assert p.read_until("EDITED_ONE", 10.0, start_pos=m), p.screen_text()
        assert open(note).read() == "two\n"
        assert open(made).read() == "created\n"
        print("PASS undo-setup-edit-create")

        # /undo from an empty box: files come back, message returns to the box.
        m = p.mark()
        p.send("/undo\r")
        assert p.read_until("Took back 1 message and 2 files: note.txt, new.txt", 8.0, start_pos=m), p.screen_text()
        assert open(note).read() == "one\n"
        assert not os.path.exists(made)
        assert "edit files" in p.screen_text(), f"Message text not restored to the box:\n{p.screen_text()}"
        assert "EDITED_ONE" not in p.screen_text(), f"Undone answer still on screen:\n{p.screen_text()}"
        print("PASS undo-restores-files-and-message-box")
        p.drain(0.2)
        print(p.screen_text())

        # /redo through the palette: conversation and files come back.
        p.send("\x0b")
        assert p.wait_screen("Type a command", 4.0), p.screen_text()
        p.send("redo")
        assert p.wait_screen("Redo last undo", 3.0), p.screen_text()
        m = p.mark()
        p.send("\r")
        assert p.read_until("Brought back 1 message and 2 files: note.txt, new.txt", 8.0, start_pos=m), p.screen_text()
        assert open(note).read() == "two\n"
        assert open(made).read() == "created\n"
        assert p.wait_screen("EDITED_ONE", 5.0), f"Redone reply not shown:\n{p.screen_text()}"
        assert "Ask, or type" in p.screen_text(), f"Composer not cleared after redo:\n{p.screen_text()}"
        print("PASS redo-restores-files-and-conversation")

        # Esc Esc on an empty box while idle offers undo of the last message.
        m = p.mark()
        p.send("second task\r")
        assert p.read_until("SECOND_REPLY", 8.0, start_pos=m), p.screen_text()
        assert p.wait_gone_screen("esc to stop", 5.0), p.screen_text()
        p.send("\x1b")
        p.drain(0.18)
        m = p.mark()
        p.send("\x1b")
        assert p.read_until("Took back 1 message", 8.0, start_pos=m), p.screen_text()
        assert "edit files" in p.screen_text() or "EDITED_ONE" in p.screen_text(), p.screen_text()
        assert "second task" in p.screen_text(), f"Undone text not in box:\n{p.screen_text()}"
        assert "SECOND_REPLY" not in p.screen_text(), f"Undone reply still shown:\n{p.screen_text()}"
        print("PASS esc-esc-undo-idle-empty-box")

        # Clear the box and make a third edit; then the user edits the file.
        p.send("\x15")
        p.drain(0.1)
        srv.set_script([
            ("fast", reply(calls=[
                ("r3", "read", {"path": "note.txt"}),
                ("e3", "edit", {"path": "note.txt", "edits": [{"old": "two", "new": "three"}]}),
            ])),
            ("fast", reply("THIRD_DONE")),
        ])
        m = p.mark()
        p.send("third edit\r")
        assert p.read_until("THIRD_DONE", 10.0, start_pos=m), p.screen_text()
        assert open(note).read() == "three\n"
        _write(note, "user text\n")
        m = p.mark()
        p.send("/undo\r")
        assert p.read_until("Files changed since the assistant edited them", 8.0, start_pos=m), p.screen_text()
        scr = p.screen_text()
        assert "Restore anyway" in scr and "Keep files" in scr and "note.txt" in scr, f"Conflict ask unclear:\n{scr}"
        print("PASS undo-conflict-asks-with-both-choices")
        p.drain(0.2)
        print(scr)
        assert click_until_gone(p, "Keep files", 3.0), f"Keep files click failed:\n{p.screen_text()}"
        assert p.wait_screen("Took back 1 message; kept 1 changed file", 5.0), p.screen_text()
        assert open(note).read() == "user text\n", "Keep files overwrote the user's edit"
        assert p.wait_screen("third edit", 4.0), f"Undone text not restored:\n{p.screen_text()}"
        print("PASS undo-keep-files-only-conversation")

        sid = os.path.basename(sorted(glob.glob(os.path.join(data_dir, "sessions", "*.jsonl")))[0])[:-6]
        p.send("\x15")
        p.drain(0.1)
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0

        # Reopen: the conversation is in its undone state; redo still works.
        p2 = PtyProc(["--session", sid, "--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
        assert p2.read_until("m1", 5.0), p2.screen_text()
        p2.drain(0.3)
        scr2 = p2.screen_text()
        assert "THIRD_DONE" not in scr2, f"Reopened chat showed the undone turn:\n{scr2}"
        assert "EDITED_ONE" in scr2, f"Reopened chat lost the earlier turn:\n{scr2}"
        m = p2.mark()
        p2.send("/redo\r")
        assert p2.read_until("Brought back 1 message", 8.0, start_pos=m), p2.screen_text()
        assert open(note).read() == "user text\n", "Redo after keep-files touched the file"
        assert p2.wait_screen("THIRD_DONE", 5.0), f"Redo did not bring the turn back:\n{p2.screen_text()}"
        print("PASS reopen-after-undo-and-redo")

        # Restore anyway on a fresh conflict brings the earlier file content back.
        srv.set_script([
            ("fast", reply(calls=[
                ("r4", "read", {"path": "note.txt"}),
                ("e4", "edit", {"path": "note.txt", "edits": [{"old": "user text", "new": "fourth"}]}),
            ])),
            ("fast", reply("FOURTH_DONE")),
        ])
        m = p2.mark()
        p2.send("fourth edit\r")
        assert p2.read_until("FOURTH_DONE", 10.0, start_pos=m), p2.screen_text()
        assert open(note).read() == "fourth\n"
        _write(note, "again\n")
        m = p2.mark()
        p2.send("/undo\r")
        assert p2.read_until("Restore anyway", 8.0, start_pos=m), p2.screen_text()
        assert click_until_gone(p2, "Restore anyway  y", 3.0), f"Restore anyway click failed:\n{p2.screen_text()}"
        assert p2.wait_screen("Took back 1 message and 1 file: note.txt", 5.0), p2.screen_text()
        assert open(note).read() == "user text\n", "Restore anyway did not restore the original"
        print("PASS undo-restore-anyway-overwrites-user-edit")
        p2.send("\x15")
        p2.drain(0.1)
        p2.send("/quit\r")
        rc2 = p2.wait_exit(4.0)
        p2.close()
        assert rc2 == 0


def test_undo_warns_not_undone_commands_and_redo(srv):
    """Undo warns on non-read-only commands (skipping read-only) and /redo warns commands are not rerun."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        os.makedirs(os.path.join(proj, ".git"), exist_ok=True)
        note = os.path.join(proj, "note.txt")
        _write(note, "one\n")
        srv.set_script([
            ("fast", reply(calls=[
                ("w1", "edit", {"path": "note.txt", "edits": [{"old": "one", "new": "two"}]}),
                ("ro", "shell", {"command": "ls -la"}),
                ("s1", "shell", {"command": "echo a > side1.txt"}),
                ("s2", "shell", {"command": "echo b > side2.txt"}),
                ("s3", "shell", {"command": "echo c > side3.txt"}),
                ("s4", "shell", {"command": "echo d > side4.txt"}),
            ])),
            ("fast", reply("SIDE_EFFECTS_DONE")),
        ])
        p = PtyProc(["--model", "local/m1", "--mode", "full-auto"], env, cwd=proj, cols=100, rows=30)
        assert p.read_until("m1", 5.0), p.screen_text()
        m = p.mark()
        p.send("change with shell\r")
        assert p.wait_screen("SIDE_EFFECTS_DONE", 10.0), p.screen_text()
        assert open(note).read() == "two\n"
        assert os.path.exists(os.path.join(proj, "side1.txt"))

        m = p.mark()
        p.send("/undo\r")
        assert p.wait_screen("Not undone (may have changed files):", 8.0), p.screen_text()
        p.drain(0.2)
        scr = p.screen_text()
        assert open(note).read() == "one\n"
        assert os.path.exists(os.path.join(proj, "side1.txt"))
        assert "echo a > side1.txt" in scr, scr
        assert "echo b > side2.txt" in scr, scr
        assert "echo c > side3.txt" in scr, scr
        assert "and 1 more" in scr, scr
        assert "echo d > side4.txt" not in scr, scr
        assert "ls -la" not in scr, scr
        assert "git status" in scr and "git diff" in scr, scr
        left_undo = " ".join(line.split("│")[0] for line in scr.splitlines())
        assert "ask the agent to revert them" in " ".join(left_undo.split()), scr
        print("PASS undo-warns-commands-and-skips-readonly")

        p.send("\x15")
        p.drain(0.1)
        m = p.mark()
        p.send("/redo\r")
        assert p.wait_screen("Not run again by redo:", 8.0), p.screen_text()
        p.drain(0.2)
        scr_r = p.screen_text()
        assert "and 1 more" in scr_r, scr_r
        assert "ask the agent to run them again" in scr_r, scr_r
        print("PASS redo-warns-not-run-again")

        # Read-only shell turn shows no warning at all.
        srv.set_script([
            ("fast", reply(calls=[
                ("ro2", "shell", {"command": "ls -la"}),
            ])),
            ("fast", reply("READONLY_DONE")),
        ])
        m = p.mark()
        p.send("just list files\r")
        assert p.read_until("READONLY_DONE", 10.0, start_pos=m), p.screen_text()
        m = p.mark()
        p.send("/undo\r")
        assert p.read_until("Took back 1 message", 8.0, start_pos=m), p.screen_text()
        p.drain(0.2)
        after_ro = strip_ansi(p.buf[m:])
        assert "Not undone" not in after_ro, after_ro
        print("PASS undo-readonly-turn-has-no-warning")

        p.send("\x15")
        p.drain(0.1)
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0


def test_drag_files_into_composer(srv):
    """Dragged paths (escaped, quoted, file://, unbracketed burst, special chars, outside project) become attachments."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        outside = os.path.join(td, "outside")
        sub = os.path.join(outside, "my folder")
        os.makedirs(sub, exist_ok=True)
        f_quote = os.path.join(outside, "it's (1) ok.txt")
        f_uni = os.path.join(outside, "café-🎉.txt")
        f_img = os.path.join(outside, "shot (2).png")
        open(f_quote, "w").write("QUOTE_CONTENT")
        open(f_uni, "w").write("UNICODE_CONTENT")
        open(f_img, "wb").write(bytes([137, 80, 78, 71, 13, 10, 26, 10, 0, 0, 0, 0]))
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=110, rows=30)
        assert p.read_until("m1", 5.0), p.screen_text()

        # 1. Backslash-escaped path outside project with space, quote and parens.
        esc_q = f_quote.replace(" ", "\\ ").replace("'", "\\'").replace("(", "\\(").replace(")", "\\)")
        p.send("\x1b[200~" + esc_q + " \x1b[201~")
        assert p.wait_screen("[1] it's (1) ok.txt", 4.0), p.screen_text()
        assert p.wait_screen("[attachment 1]", 4.0), p.screen_text()
        p.send("\x15")
        p.drain(0.1)

        # 2. Single-quoted path with embedded single quote.
        sq_q = "'" + f_quote.replace("'", "'\\''") + "' "
        p.send("\x1b[200~" + sq_q + "\x1b[201~")
        assert p.wait_screen("[2] it's (1) ok.txt", 4.0), p.screen_text()
        p.send("\x15")
        p.drain(0.1)

        # 3. file:// URL with percent-encoded accents and emoji.
        enc_uni = "".join(f"%{b:02X}" for b in "café-🎉.txt".encode("utf-8"))
        p.send("\x1b[200~file://" + outside + "/" + enc_uni + "\x1b[201~")
        assert p.wait_screen("café-🎉.txt", 4.0), p.screen_text()
        p.send("\x15")
        p.drain(0.1)

        # 4. Folder and image together (chip labels may truncate at narrow width).
        esc_sub = sub.replace(" ", "\\ ")
        esc_img = f_img.replace(" ", "\\ ").replace("(", "\\(").replace(")", "\\)")
        p.send("\x1b[200~" + esc_sub + " " + esc_img + "\x1b[201~")
        assert p.wait_screen("my fo", 4.0), p.screen_text()
        assert p.wait_screen("shot (2).png", 4.0), p.screen_text()
        p.send("\x15")
        p.drain(0.1)

        # 5. Text already in the box with cursor in the middle.
        p.send("fix now")
        p.send("\x1b[D\x1b[D\x1b[D")
        p.drain(0.1)
        p.send("\x1b[200~" + esc_q + " \x1b[201~")
        assert p.wait_screen("fix [attachment 6] now", 4.0), p.screen_text()
        p.send("\x05\x15")
        p.drain(0.1)

        # 6. Fast-typed path burst WITHOUT bracketed paste markers.
        p.send(esc_q + " ")
        assert p.wait_screen("[attachment 7]", 4.0), p.screen_text()
        p.send("\x15")
        p.drain(0.1)

        # 7. Ordinary pasted sentence stays text (not an attachment).
        p.send("\x1b[200~please check this file now\x1b[201~")
        assert p.wait_screen("please check this file now", 4.0), p.screen_text()
        assert "[attachment 8]" not in p.screen_text(), p.screen_text()
        p.send("\x15")
        p.drain(0.1)

        # 8. Typed slash command opens help, never becomes an attachment.
        p.send("/help\r")
        assert p.wait_screen("Help", 4.0), p.screen_text()
        p.send("\x1b")
        p.drain(0.1)
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        print("PASS drag-files-into-composer")


def test_undo_during_running_turn(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        cfg = _cfg_path(env)
        txt = open(cfg).read().replace('mode = "ask"', 'mode = "auto-edit"')
        open(cfg, "w").write(txt)
        gate = threading.Event()
        srv.set_script([("hold", (gate, reply("LATE_REPLY")))])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
        assert p.read_until("m1", 5.0), p.screen_text()
        before = len(srv.seen)
        p.send("stop and undo me\r")
        assert wait_seen(srv, before + 1, 5.0, p), "turn request did not arrive"
        p.send("/undo\r")
        assert p.wait_screen("Took back 1 message", 8.0), f"Undo during turn did not finish:\n{p.screen_text()}"
        assert "stop and undo me" in p.screen_text(), f"Stopped turn text not returned to box:\n{p.screen_text()}"
        assert "LATE_REPLY" not in p.screen_text(), p.screen_text()
        gate.set()
        p.drain(0.2)
        p.send("\x15")
        p.drain(0.1)
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        print("PASS undo-stops-running-turn-first")


def enable_catalog(env):
    path = _cfg_path(env)
    txt = open(path).read().replace("catalog = false", "catalog = true")
    open(path, "w").write(txt)


def open_connect(p):
    """Start screen shows the empty state; /connect opens the provider setup."""
    assert p.wait_screen("No model connected yet", 5.0), p.screen_text()
    p.send("/connect\r")
    assert p.wait_screen("Pick how to run models", 5.0), p.screen_text()


def wait_file_has(path, needle, timeout=4.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if needle in open(path).read():
                return True
        except OSError:
            pass
        time.sleep(0.05)
    try:
        return needle in open(path).read()
    except OSError:
        return False


def wait_catalog_seen(srv, count, proc, timeout=6.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if len(srv.catalog_seen) >= count:
            return True
        proc.drain(0.05)
    return len(srv.catalog_seen) >= count


def test_empty_state_connect_and_slash_commands(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=False)
        env["BLOODRUN_PROVIDER_URL"] = f"http://127.0.0.1:{srv.port}/v1"
        srv.set_models(["m1"])
        srv.set_script([("fast", reply("READY_REPLY"))])
        p = PtyProc([], env, cwd=proj, cols=80, rows=24)
        assert p.wait_screen("No model connected yet", 5.0), p.screen_text()
        assert p.wait_screen("Click it, or type /connect", 3.0), p.screen_text()
        assert "used" not in p.screen_text(), p.screen_text()
        assert p.wait_screen("no model", 3.0), p.screen_text()
        # The line on the start page and the model name both open the setup.
        for label in ("Connect a provider", "no model"):
            rows = p.screen_text().split("\n")
            row = next(i for i, r in enumerate(rows) if label in r)
            p.mouse_click(rows[row].index(label) + 2, row)
            assert p.wait_screen("Pick how to run models", 3.0), p.screen_text()
            p.send("\x1b")
            assert p.wait_screen("Click it, or type /connect", 3.0), p.screen_text()
        # Palette lists the new slash commands and keys.
        p.send("\x0b")
        assert p.wait_screen("Type a command", 3.0), p.screen_text()
        pal = p.screen_text()
        assert "Thinking level" in pal and "/thinking" in pal, pal
        assert "Switch model" in pal and "/model" in pal, pal
        # Further down the list: typing finds it.
        p.send("connect")
        assert p.wait_screen("/connect", 3.0) and "Connect a provider" in p.screen_text(), p.screen_text()
        p.send("\x7f" * 7)
        assert p.wait_screen("Type a command", 3.0), p.screen_text()
        p.send("\x1b")
        assert p.wait_gone_screen("Type a command", 3.0), p.screen_text()
        # Typing works; sending with no model keeps the text and opens connect.
        p.send("hello draft")
        assert p.wait_screen("hello draft", 3.0), p.screen_text()
        p.send("\r")
        assert p.wait_screen("Pick how to run models", 5.0), p.screen_text()
        scr = p.screen_text()
        assert "Use an API key" in scr and "Use a local model" in scr and "Add any other address" in scr
        assert "Use agents you already have" not in scr and "First run setup" not in scr
        assert "close esc" in scr
        p.send("\x1b")
        assert p.wait_gone_screen("Pick how to run models", 3.0), p.screen_text()
        assert p.wait_screen("hello draft", 3.0), f"Draft lost on Esc:\n{p.screen_text()}"
        # Sending again opens setup; after the provider is saved the draft is
        # still in the box and a plain Enter sends it.
        p.send("\r")
        assert p.wait_screen("Pick how to run models", 5.0), p.screen_text()
        p.send("1")
        assert p.wait_screen("Which provider is your API key for?", 4.0), p.screen_text()
        p.send("2")
        assert p.wait_screen("Enter API key for Anthropic", 4.0), p.screen_text()
        p.send("sk-slash-connect-1\r")
        assert p.wait_screen("Pick models at 127.0.0.1", 5.0), p.screen_text()
        p.send(" \r")
        assert p.wait_screen("Ready: m1 at 127.0.0.1", 6.0), p.screen_text()
        assert p.wait_screen("hello draft", 3.0), f"Draft lost after connect:\n{p.screen_text()}"
        m = p.mark()
        p.send("\r")
        assert p.read_until("READY_REPLY", 8.0, start_pos=m), p.screen_text()
        assert "hello draft" in srv.seen[-1][1], srv.seen[-1][1]
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        print("PASS 34-empty-state-connect-and-slash-commands")


def test_thinking_picker_cycle_saved_refusal_and_headless(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        cfg_path = _cfg_path(env)
        srv.set_script([
            ("fast", reply("THINK_OK")),
            ("fast", reply("THINK_AUTO_OK")),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=120, rows=40)
        assert p.wait_screen("m1", 5.0), p.screen_text()
        assert "high" not in p.screen_text()
        # /thinking opens the picker with all four levels when support is unknown.
        p.send("/thinking\r")
        assert p.wait_screen("Thinking level", 4.0), p.screen_text()
        scr = p.screen_text()
        assert "Off" in scr and "Low" in scr and "Medium" in scr and "High" in scr, scr
        assert "current" in scr and "shift+tab cycles" in scr, scr
        p.send("4")
        assert p.wait_gone_screen("Thinking level", 3.0), p.screen_text()
        assert p.wait_screen("high", 4.0), p.screen_text()
        scr = p.screen_text()
        assert any(("m1" in line and "high" in line) for line in scr.splitlines()), scr
        assert wait_file_has(cfg_path, 'thinking = "high"'), open(cfg_path).read()
        # A turn sends the chosen level.
        m = p.mark()
        p.send("hi\r")
        assert p.read_until("THINK_OK", 8.0, start_pos=m), p.screen_text()
        req = srv.seen[-1][1]
        assert '"effort":"high"' in req and '"thinking"' in req, req
        # Shift+Tab now cycles permission mode (thinking level is via /thinking or ^k).
        p.send("\x1b[Z")
        p.drain(0.25)
        assert p.wait_screen("auto edit", 3.0), p.screen_text()
        # Return to ask first for subsequent checks.
        p.send("/thinking\r")
        assert p.wait_screen("Thinking level", 4.0), p.screen_text()
        p.send("1")
        assert p.wait_gone_screen("Thinking level", 3.0), p.screen_text()
        assert wait_file_has(cfg_path, 'thinking = "off"'), open(cfg_path).read()
        # Back on High for the restart check.
        p.send("/thinking\r")
        assert p.wait_screen("Thinking level", 4.0), p.screen_text()
        p.send("4")
        assert p.wait_gone_screen("Thinking level", 3.0), p.screen_text()
        assert wait_file_has(cfg_path, 'thinking = "high"'), open(cfg_path).read()
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0

        # Restart: the saved level is applied without asking again.
        srv.set_script([
            ("fast", reply("THINK_RESTART_OK")),
            ("error", (400, '{"error":{"message":"reasoning_effort is not supported for this model"}}')),
            ("fast", reply("AFTER_REFUSAL_OK")),
        ])
        p2 = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=120, rows=40)
        assert p2.wait_screen("m1", 5.0), p2.screen_text()
        assert p2.wait_screen("high", 4.0), p2.screen_text()
        assert any(("m1" in line and "high" in line) for line in p2.screen_text().splitlines()), p2.screen_text()
        m2 = p2.mark()
        p2.send("hello\r")
        assert p2.read_until("THINK_RESTART_OK", 8.0, start_pos=m2), p2.screen_text()
        assert '"effort":"high"' in srv.seen[-1][1]
        # Provider refuses the setting: clear message, not a broken session.
        m3 = p2.mark()
        p2.send("refuse\r")
        assert p2.read_until("refused thinking level", 8.0, start_pos=m3), p2.screen_text()
        assert "Thinking is off for this session" in p2.screen_text(), p2.screen_text()
        assert wait_file_has(cfg_path, 'thinking = "off"') or not wait_file_has(cfg_path, 'thinking = "high"', 0.1)
        p2.drain(0.3)
        assert not any(("m1" in line and "high" in line) for line in p2.screen_text().splitlines()), p2.screen_text()
        m4 = p2.mark()
        p2.send("next\r")
        assert p2.read_until("AFTER_REFUSAL_OK", 8.0, start_pos=m4), p2.screen_text()
        req2 = srv.seen[-1][1]
        assert '"thinking"' not in req2 and '"effort"' not in req2, req2
        p2.send("/quit\r")
        rc2 = p2.wait_exit(4.0)
        p2.close()
        assert rc2 == 0

        # --thinking works for -p and applies to the request.
        srv.set_script([("fast", reply("HEADLESS_THINK_OK"))])
        hp = subprocess.run([BIN, "-p", "hello", "--model", "local/m1", "--thinking", "medium"], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
        assert hp.returncode == 0, f"headless failed rc={hp.returncode} err={hp.stderr}"
        assert "HEADLESS_THINK_OK" in hp.stdout
        assert '"effort":"medium"' in srv.seen[-1][1], srv.seen[-1][1]
        # Invalid --thinking gives a clear error before any request.
        before = len(srv.seen)
        bad = subprocess.run([BIN, "-p", "hello", "--model", "local/m1", "--thinking", "bogus"], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
        assert bad.returncode == 1 and "unknown thinking level" in bad.stderr, bad.stderr
        assert len(srv.seen) == before
        print("PASS 35-thinking-picker-cycle-saved-refusal-and-headless")


def test_prices_model_list_catalog_cost_and_omitted_unknown(srv):
    # Part A: prices from the provider's own model list, unknown price/context left out.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=False)
        env["BLOODRUN_PROVIDER_URL"] = f"http://127.0.0.1:{srv.port}/v1"
        srv.set_models([
            {"id": "m-price", "max_input_tokens": 128000, "pricing": {"prompt": "0.000002", "completion": "0.00001"}},
            {"id": "m-plain"},
        ])
        srv.set_script([("fast", reply("PRICE_OK", usage=(1000, 50)))])
        p = PtyProc([], env, cwd=proj, cols=120, rows=40)
        open_connect(p)
        p.send("1")
        assert p.wait_screen("Which provider is your API key for?", 4.0), p.screen_text()
        p.send("2")
        assert p.wait_screen("Enter API key for Anthropic", 4.0), p.screen_text()
        p.send("sk-price-secret-1\r")
        assert p.wait_screen("Pick models at 127.0.0.1", 5.0), p.screen_text()
        pick = p.screen_text()
        assert "m-price" in pick and "m-plain" in pick, pick
        assert "$2.00 / $10.00 per 1M" in pick, pick
        assert "128k" in pick, pick
        assert "price not listed" not in pick and "unknown" not in pick, pick
        p.send(" ")
        p.send("\x1b[B")
        p.send(" ")
        p.send("\r")
        if p.wait_screen("Choose the model to start with", 2.0):
            p.send("\r")
        assert p.wait_screen("Ready: m-price at 127.0.0.1", 6.0), p.screen_text()
        m = p.mark()
        p.send("hi\r")
        assert p.read_until("PRICE_OK", 8.0, start_pos=m), p.screen_text()
        assert p.wait_screen("$0.0025", 4.0), p.screen_text()
        p.send("/context\r")
        assert p.wait_screen("Context and cache", 4.0), p.screen_text()
        p.drain(0.3)
        cs = p.screen_text()
        assert "Session cost $0.0025" in cs, cs
        p.send("\x1b")
        assert p.wait_gone_screen("Context and cache", 3.0), p.screen_text()
        p.send("/model\r")
        assert p.wait_screen("Switch model", 4.0), p.screen_text()
        sw = p.screen_text()
        assert "$2.00 / $10.00 per 1M" in sw, sw
        assert "m-plain" in sw, sw
        assert "price not listed" not in sw and "unknown" not in sw and "$0.00" not in sw, sw
        p.send("\x1b")
        assert p.wait_gone_screen("Switch model", 3.0), p.screen_text()
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        # A later start reuses the saved provider-list price without the list.
        srv.set_script([("fast", reply("CACHED_PRICE_OK"))])
        env2 = dict(env)
        env2["ANTHROPIC_API_KEY"] = "sk-price-secret-1"
        p2 = PtyProc(["--model", "anthropic/m-price"], env2, cwd=proj, cols=120, rows=40)
        assert p2.wait_screen("m-price", 5.0), p2.screen_text()
        p2.send("hi\r")
        assert p2.read_until("CACHED_PRICE_OK", 8.0), p2.screen_text()
        assert p2.wait_screen("$0.0025", 4.0), p2.screen_text()
        p2.send("/quit\r")
        rc2 = p2.wait_exit(4.0)
        p2.close()
        assert rc2 == 0
        print("PASS 36a-model-list-prices-and-session-cost")

    # Part B: shared catalog is fetched in the background, cached on disk, and updates prices.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        cfg_path = _cfg_path(env)
        head = open(cfg_path).read().split("[model.")[0]
        open(cfg_path, "w").write(head + "\n[cache]\ncatalog = true\n")
        env["BLOODRUN_CATALOG_URL"] = f"http://127.0.0.1:{srv.port}/catalog"
        cat_body = {
            "local": {
                "id": "local",
                "name": "Local",
                "api": f"http://127.0.0.1:{srv.port}",
                "models": {
                    "m1": {"cost": {"input": 2.0, "output": 8.0}, "limit": {"context": 200000}, "reasoning": True},
                    "m2": {},
                },
            }
        }
        srv.set_catalog(cat_body)
        srv.set_script([("fast", reply("CAT_OK", usage=(1000, 50)))])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=120, rows=40)
        assert p.wait_screen("m1", 4.0), p.screen_text()
        assert wait_catalog_seen(srv, 1, p), "catalog was not fetched in background"
        p.drain(0.3)
        # Model picker shows catalog price and context.
        p.send("\x0c")
        assert p.wait_screen("Switch model", 4.0), p.screen_text()
        sw = p.screen_text()
        assert "$2.00 / $8.00 per 1M" in sw, sw
        assert "200k" in sw, sw
        assert "price not listed" not in sw and "unknown" not in sw, sw
        p.send("\x1b")
        assert p.wait_gone_screen("Switch model", 3.0), p.screen_text()
        m = p.mark()
        p.send("hi\r")
        assert p.read_until("CAT_OK", 8.0, start_pos=m), p.screen_text()
        assert p.wait_screen("$0.0024", 4.0), p.screen_text()
        p.send("/context\r")
        assert p.wait_screen("Context and cache", 4.0), p.screen_text()
        p.drain(0.3)
        cs = p.screen_text()
        assert "Session cost $0.0024" in cs, cs
        assert "200k tokens in use" in cs or "of 200k tokens in use" in cs, cs
        p.send("\x1b")
        assert p.wait_gone_screen("Context and cache", 3.0), p.screen_text()
        # Cached on disk; the catalog stamp prevents a second fetch within the day.
        assert os.path.exists(os.path.join(data_dir, "catalog.checked")), "catalog stamp missing"
        limits_raw = open(os.path.join(data_dir, "limits.json")).read()
        limits = json.loads(limits_raw)
        assert any(e["model"] == "m1" and e.get("price") is not None for e in limits["entries"]), limits
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0

        srv.set_catalog(cat_body)
        srv.set_script([("fast", reply("CAT_CACHED_OK"))])
        p2 = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=120, rows=40)
        assert p2.wait_screen("m1", 4.0), p2.screen_text()
        p2.drain(0.5)
        assert len(srv.catalog_seen) == 0, f"catalog fetched again within a day: {srv.catalog_seen}"
        p2.send("\x0c")
        assert p2.wait_screen("Switch model", 4.0), p2.screen_text()
        assert "$2.00 / $8.00 per 1M" in p2.screen_text(), p2.screen_text()
        p2.send("\x1b")
        assert p2.wait_gone_screen("Switch model", 3.0), p2.screen_text()
        p2.send("/quit\r")
        rc2 = p2.wait_exit(4.0)
        p2.close()
        assert rc2 == 0
        print("PASS 36b-catalog-background-cache-price-and-cost")

    # Part C: a reply's own usage.cost in dollars drives the running cost when present.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        srv.set_script([("fast", reply("PROVIDER_COST_OK", usage=(1000, 50), cost=0.00456))])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=120, rows=40)
        assert p.wait_screen("m1", 5.0), p.screen_text()
        m = p.mark()
        p.send("hi\r")
        assert p.read_until("PROVIDER_COST_OK", 8.0, start_pos=m), p.screen_text()
        assert p.wait_screen("$0.0046", 4.0), p.screen_text()
        p.send("/context\r")
        assert p.wait_screen("Context and cache", 4.0), p.screen_text()
        p.drain(0.3)
        assert "Session cost $0.0046" in p.screen_text(), p.screen_text()
        p.send("\x1b")
        assert p.wait_gone_screen("Context and cache", 3.0), p.screen_text()
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        print("PASS 36c-provider-usage-cost")


def test_chat_history_sessions(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        srv.set_script([
            ("fast", reply("FIRST_REPLY")),
            ("fast", reply("SECOND_REPLY")),
            ("fast", reply("THIRD_REPLY")),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=100, rows=30)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("first chat topic\r")
        assert p.read_until("FIRST_REPLY", 10.0), p.screen_text()
        p.drain(0.2)
        assert "first chat topic" in p.screen_text(), p.screen_text()
        print("PASS history-new-chat-title")

        p.send("/new\r")
        assert p.wait_screen("new session", 5.0), p.screen_text()
        p.drain(0.2)
        assert "FIRST_REPLY" not in p.screen_text(), p.screen_text()
        p.send("second chat topic\r")
        assert p.read_until("SECOND_REPLY", 10.0), p.screen_text()
        p.drain(0.2)
        print("PASS history-new-starts-fresh")

        p.send("/rename Second Renamed\r")
        assert p.wait_screen("Second Renamed", 5.0), p.screen_text()
        p.drain(0.2)
        print("PASS history-rename")

        p.send("/export\r")
        assert p.read_until("Saved this chat as", 5.0), p.screen_text()
        p.drain(0.2)
        mds = glob.glob(os.path.join(proj, "*.md"))
        assert mds, "no markdown export written"
        exported = open(mds[0]).read()
        assert "second chat topic" in exported and "SECOND_REPLY" in exported, exported
        assert "Second Renamed" in exported, exported
        print("PASS history-export")

        # A draft stays with its own chat across new and switch.
        p.send("draft for second")
        p.send("\x14")
        assert p.wait_screen("new session", 5.0), p.screen_text()
        p.drain(0.2)
        assert "draft for second" not in p.screen_text(), p.screen_text()
        p.send("\x12")
        assert p.wait_screen("Chat history", 5.0), p.screen_text()
        p.send("Second")
        p.drain(0.2)
        p.send("\r")
        assert p.wait_screen("SECOND_REPLY", 5.0), p.screen_text()
        p.drain(0.2)
        assert "draft for second" in p.screen_text(), p.screen_text()
        print("PASS history-drafts-stay-with-chat")

        p.send("\x12")
        assert p.wait_screen("Chat history", 5.0), p.screen_text()
        p.drain(0.2)
        hist = p.screen_text()
        print("HISTORY SCREEN 100x30:\n" + hist)
        assert "Second Renamed" in hist and "first chat topic" in hist, hist
        assert "local/m1" in hist and ("ago" in hist or "just now" in hist), hist
        assert hist.index("Second Renamed") < hist.index("first chat topic"), hist
        assert "enter open" in hist and "^r rename" in hist and "^d delete" in hist, hist
        p.send("first")
        p.drain(0.2)
        filt = p.screen_text()
        assert "first chat topic" in filt and "Second Renamed" not in filt, filt
        p.send("\r")
        assert p.wait_screen("FIRST_REPLY", 5.0), p.screen_text()
        p.drain(0.2)
        assert "SECOND_REPLY" not in p.screen_text(), p.screen_text()
        p.send("third message\r")
        assert p.read_until("THIRD_REPLY", 10.0), p.screen_text()
        p.drain(0.2)
        print("PASS history-filter-open-and-switch")

        p.send("/sessions\r")
        assert p.wait_screen("Chat history", 5.0), p.screen_text()
        p.send("Second")
        p.drain(0.2)
        p.send("\x04")
        assert p.wait_screen('Delete "Second Renamed"?', 5.0), p.screen_text()
        p.send("n")
        p.drain(0.15)
        assert 'Delete "' not in p.screen_text(), p.screen_text()
        p.send("\x04")
        assert p.wait_screen('Delete "Second Renamed"?', 5.0), p.screen_text()
        p.send("y")
        p.drain(0.35)
        assert "Second Renamed" not in p.screen_text(), p.screen_text()
        p.send("\x1b")
        assert p.wait_gone_screen("Chat history", 3.0), p.screen_text()
        p.send("/quit\r")
        rc = p.wait_exit(5.0)
        p.close()
        assert rc == 0
        print("PASS history-delete-with-confirmation")

        srv.set_script([("fast", reply("CONTINUE_REPLY"))])
        p2 = PtyProc(["--continue", "--model", "local/m1"], env, cwd=proj)
        assert p2.wait_screen("FIRST_REPLY", 5.0), p2.screen_text()
        p2.drain(0.2)
        assert "first chat topic" in p2.screen_text(), p2.screen_text()
        p2.send("four\r")
        assert p2.read_until("CONTINUE_REPLY", 10.0), p2.screen_text()
        p2.send("/quit\r")
        rc2 = p2.wait_exit(5.0)
        p2.close()
        assert rc2 == 0
        print("PASS history-cli-continue")

        srv.set_script([])
        p3 = PtyProc(["--resume", "--model", "local/m1"], env, cwd=proj)
        assert p3.wait_screen("Chat history", 5.0), p3.screen_text()
        p3.drain(0.2)
        assert "first chat topic" in p3.screen_text(), p3.screen_text()
        p3.send("\x1b")
        assert p3.wait_gone_screen("Chat history", 3.0), p3.screen_text()
        p3.send("/quit\r")
        rc3 = p3.wait_exit(5.0)
        p3.close()
        assert rc3 == 0
        print("PASS history-cli-resume")


def test_chat_history_keeps_undo_and_todo(srv):
    """A reopened chat shows what the user left: undone answers stay undone, its to-do list is its own."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        items = [{"text": "Read the code", "status": "done"}, {"text": "Fix the bug", "status": "active"}]
        srv.set_script([
            ("fast", reply(calls=[("c1", "todo", {"items": items})])),
            ("fast", reply("KEPT_ANSWER")),
            ("fast", reply("TAKEN_BACK_ANSWER")),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=100, rows=30)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("plan the work\r")
        assert p.wait_screen("KEPT_ANSWER", 8.0), p.screen_text()
        assert p.wait_screen("To-do", 3.0), p.screen_text()
        p.send("one more thing\r")
        assert p.wait_screen("TAKEN_BACK_ANSWER", 8.0), p.screen_text()
        p.drain(0.2)
        p.send("/undo\r")
        assert p.wait_screen("Took back 1 message", 8.0), p.screen_text()
        p.drain(0.2)
        p.send("\x15")
        p.drain(0.2)
        p.send("/new\r")
        assert p.wait_screen("new session", 5.0), p.screen_text()
        p.drain(0.3)
        assert "To-do" not in p.screen_text(), f"The new chat shows the old to-do list:\n{p.screen_text()}"
        p.send("\x12")
        assert p.wait_screen("Chat history", 5.0), p.screen_text()
        p.drain(0.2)
        p.send("\r")
        assert p.wait_screen("KEPT_ANSWER", 5.0), p.screen_text()
        p.drain(0.3)
        now = p.screen_text()
        assert "TAKEN_BACK_ANSWER" not in now, f"An undone answer came back:\n{now}"
        assert "To-do" in now, f"The to-do list did not come back:\n{now}"
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        print("PASS history-keeps-undo-and-todo")


def test_chat_history_edges(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        proj2 = os.path.join(td, "proj2")
        os.makedirs(proj2, exist_ok=True)
        _init_git_project(proj2)
        srv.set_script([("fast", reply("OTHER_REPLY"))])
        po = PtyProc(["--model", "local/m1"], env, cwd=proj2)
        assert po.wait_screen("m1", 5.0), po.screen_text()
        po.send("other folder chat\r")
        assert po.read_until("OTHER_REPLY", 10.0), po.screen_text()
        po.drain(0.2)
        po.send("/quit\r")
        assert po.wait_exit(5.0) == 0
        po.close()

        srv.set_script([("fast", reply("HERE_REPLY"))])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.wait_screen("m1", 5.0), p.screen_text()
        p.send("here chat\r")
        assert p.read_until("HERE_REPLY", 10.0), p.screen_text()
        p.drain(0.2)

        p.send("\x12")
        assert p.wait_screen("Chat history", 5.0), p.screen_text()
        p.drain(0.2)
        assert "here chat" in p.screen_text() and "other folder chat" not in p.screen_text(), p.screen_text()
        p.send("\t")  # all folders
        p.drain(0.2)
        assert "other folder chat" in p.screen_text() and "proj2" in p.screen_text(), p.screen_text()
        print("PASS history-folders-toggle")
        p.send("other")
        p.drain(0.2)
        p.send("\r")
        assert p.wait_screen("belongs to another folder", 5.0), p.screen_text()
        other_screen = p.screen_text()
        assert "proj2" in other_screen and "Open here" in other_screen, other_screen
        p.send("n")
        p.drain(0.15)
        assert "belongs to another folder" not in p.screen_text(), p.screen_text()
        p.send("\r")
        assert p.wait_screen("belongs to another folder", 5.0), p.screen_text()
        p.send("y")
        assert p.wait_screen("OTHER_REPLY", 5.0), p.screen_text()
        p.drain(0.2)
        assert "other folder chat" in p.screen_text(), p.screen_text()
        print("PASS history-other-folder-confirm-open")

        # Opening a chat while a turn is running asks to stop it first.
        gate = threading.Event()
        srv.set_script([("hold", (gate, reply("SLOW_REPLY")))])
        p.send("slow request\r")
        assert wait_seen(srv, len(srv.seen) + 1, 5.0, p), p.screen_text()
        p.send("\x12")
        assert p.wait_screen("Chat history", 5.0), p.screen_text()
        p.send("\t")
        p.send("here")
        p.drain(0.2)
        p.send("\r")
        assert p.wait_screen("A turn is running.", 5.0), p.screen_text()
        p.send("y")
        assert p.wait_screen("HERE_REPLY", 8.0), p.screen_text()
        p.drain(0.2)
        assert "SLOW_REPLY" not in p.screen_text(), p.screen_text()
        gate.set()
        time.sleep(0.1)
        print("PASS history-stop-running-before-open")

        # + in the tab bar starts a new chat; the old one stays in the list.
        plus = p.screen.find("+")
        assert plus is not None, p.screen_text()
        p.mouse_click(plus[1], plus[0])
        assert p.wait_screen("new session", 5.0), p.screen_text()
        p.drain(0.2)
        assert "HERE_REPLY" not in p.screen_text(), p.screen_text()
        print("PASS history-plus-button-new")

        # A chat whose saved model is gone opens with the current model and says so.
        meta_files = glob.glob(os.path.join(data_dir, "sessions", "*.json"))
        other_id = None
        here_id = None
        for mf in meta_files:
            meta = json.load(open(mf))
            if meta.get("title") == "other folder chat":
                meta["model"] = "gone/missing"
                open(mf, "w").write(json.dumps(meta))
                other_id = meta["id"]
            if meta.get("title") == "here chat":
                here_id = meta["id"]
        assert other_id and here_id, "session metas not found"
        p.send("/sessions\r")
        assert p.wait_screen("Chat history", 5.0), p.screen_text()
        p.send("\t")
        p.send("other")
        p.drain(0.2)
        p.send("\r")
        assert p.wait_screen("belongs to another folder", 5.0), p.screen_text()
        p.send("y")
        assert p.wait_screen("not configured any more", 5.0), p.screen_text()
        p.drain(0.25)
        assert "opened with local/m1" in p.screen_text(), p.screen_text()
        assert "OTHER_REPLY" in p.screen_text(), p.screen_text()
        print("PASS history-model-fallback-note")

        # A chat open in another Bloodrun window is not opened or damaged.
        p2 = PtyProc(["--session", here_id, "--model", "local/m1"], env, cwd=proj)
        assert p2.wait_screen("HERE_REPLY", 5.0), p2.screen_text()
        p.send("\x12")
        assert p.wait_screen("Chat history", 5.0), p.screen_text()
        p.send("here")
        p.drain(0.2)
        p.send("\r")
        assert p.wait_screen("open in another Bloodrun", 5.0), p.screen_text()
        p2.send("/quit\r")
        assert p2.wait_exit(5.0) == 0
        p2.close()
        print("PASS history-lock-protects-open-chat")

        # Rename from the history screen, with the list updated in place.
        assert "Chat history" in p.screen_text(), p.screen_text()
        for _ in range(4):
            p.send("\x7f")
        p.send("\t")
        p.send("other")
        p.drain(0.2)
        p.send("\x12")  # ctrl+r starts rename of the selected row
        assert p.wait_screen("Rename chat:", 5.0), p.screen_text()
        for _ in range(len("other folder chat")):
            p.send("\x7f")
        p.send("Other Renamed\r")
        assert p.wait_screen("Other Renamed", 5.0), p.screen_text()
        p.drain(0.3)
        # Deleting the chat that is open starts a fresh chat behind the list.
        p.send("\x04")
        assert p.wait_screen('Delete "Other Renamed"?', 5.0), p.screen_text()
        p.send("y")
        p.drain(0.4)
        assert "Other Renamed" not in p.screen_text(), p.screen_text()
        assert "Chat history" in p.screen_text(), p.screen_text()
        print("PASS history-delete-current-chat")
        p.send("\x1b")
        assert p.wait_gone_screen("Chat history", 3.0), p.screen_text()
        p.send("/quit\r")
        assert p.wait_exit(5.0) == 0
        p.close()
        print("PASS history-rename-in-list")

        # 80x24 layout check from --resume.
        p80 = PtyProc(["--resume", "--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
        assert p80.wait_screen("Chat history", 5.0), p80.screen_text()
        p80.drain(0.25)
        print("HISTORY SCREEN 80x24:\n" + p80.screen_text())
        p80.send("\x1b")
        assert p80.wait_gone_screen("Chat history", 3.0), p80.screen_text()
        p80.send("/quit\r")
        assert p80.wait_exit(5.0) == 0
        p80.close()
        p120 = PtyProc(["--resume", "--model", "local/m1"], env, cwd=proj, cols=120, rows=40)
        assert p120.wait_screen("Chat history", 5.0), p120.screen_text()
        p120.drain(0.25)
        print("HISTORY SCREEN 120x40:\n" + p120.screen_text())
        p120.send("\x1b")
        assert p120.wait_gone_screen("Chat history", 3.0), p120.screen_text()
        p120.send("/quit\r")
        assert p120.wait_exit(5.0) == 0
        p120.close()


def test_at_bang_paste_and_attachments(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        os.makedirs(os.path.join(proj, "src"), exist_ok=True)
        open(os.path.join(proj, "src", "widget.txt"), "w").write("WIDGET_CONTENT_42\nsecond line\n")
        open(os.path.join(proj, "notes.md"), "w").write("NOTES_CONTENT_42\n")
        open(os.path.join(proj, "src", "other.py"), "w").write("OTHER_CONTENT_42\n")
        open(os.path.join(proj, "pic.png"), "wb").write(bytes([137, 80, 78, 71, 13, 10, 26, 10, 0, 0, 0, 0]))
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=100, rows=30)
        assert p.read_until("m1", 5.0), p.screen_text()
        # Let the background file list arrive.
        time.sleep(0.4)
        p.drain(0.1)

        # 1. ! command runs immediately, shows output, sends no model request.
        seen0 = len(srv.seen)
        p.send("!echo BANG_42\r")
        assert p.wait_screen("BANG_42", 5.0), f"bang output missing:\n{p.screen_text()}"
        time.sleep(0.2)
        assert len(srv.seen) == seen0, "bang started a model request"
        srv.set_script([("fast", reply("REPLY_BANG"))])
        m = p.mark()
        p.send("after bang\r")
        assert p.read_until("REPLY_BANG", 8.0, start_pos=m), p.screen_text()
        body = srv.seen[-1][1]
        assert "BANG_42" in body, f"bang output not in the next conversation:\n{body}"
        print("PASS 50-bang-runs-and-enters-conversation")

        # 2. !! command runs but stays out of the conversation.
        p.send("!!echo HIDDEN_42\r")
        assert p.wait_screen("HIDDEN_42", 5.0), f"hidden bang output missing:\n{p.screen_text()}"
        srv.set_script([("fast", reply("REPLY_HIDDEN"))])
        m = p.mark()
        p.send("after hidden\r")
        assert p.read_until("REPLY_HIDDEN", 8.0, start_pos=m), p.screen_text()
        body = srv.seen[-1][1]
        assert "HIDDEN_42" not in body, f"hidden bang leaked into the conversation:\n{body}"
        print("PASS 51-hidden-bang-kept-out-of-conversation")

        # 3. Esc stops a running ! command.
        p.send("!sleep 10\r")
        p.drain(0.35)
        t0 = time.monotonic()
        p.send("\x1b")
        end = time.monotonic() + 4.0
        while time.monotonic() < end:
            if "cancelled" in p.screen_text():
                break
            p.drain(0.05)
        assert "cancelled" in p.screen_text(), f"Esc did not stop the command:\n{p.screen_text()}"
        assert time.monotonic() - t0 < 4.0
        print("PASS 52-esc-stops-bang")

        # 4. @ opens the file list, fuzzy filters, Enter writes @path; sending gives the file content.
        p.send("@")
        assert p.wait_screen("Files", 4.0), f"picker did not open:\n{p.screen_text()}"
        assert p.wait_screen("widget.txt", 4.0), f"file list not shown:\n{p.screen_text()}"
        p.send("wid")
        p.drain(0.15)
        p.send("\r")
        assert p.wait_screen("@src/widget.txt", 4.0), f"picked path not in box:\n{p.screen_text()}"
        srv.set_script([("fast", reply("REPLY_AT"))])
        m = p.mark()
        p.send(" explain\r")
        assert p.read_until("REPLY_AT", 8.0, start_pos=m), p.screen_text()
        body = srv.seen[-1][1]
        assert "WIDGET_CONTENT_42" in body, f"@file content not sent:\n{body}"
        assert "@src/widget.txt" in body, f"typed text missing:\n{body}"
        print("PASS 53-at-picker-and-file-content")

        # 4b. @path:10-40 gives only those lines.
        srv.set_script([("fast", reply("REPLY_RANGE"))])
        m = p.mark()
        p.send("@src/widget.txt:2-2 range\r")
        assert p.read_until("REPLY_RANGE", 8.0, start_pos=m), p.screen_text()
        body = srv.seen[-1][1]
        tail = body.split("@src/widget.txt:2-2 range")[-1]
        assert "second line" in tail and "WIDGET_CONTENT_42" not in tail, f"@range not limited:\n{tail}"
        print("PASS 54-at-line-range")

        # 5. Long pasted text becomes a marker and expands in the request.
        long_text = "\n".join(f"pasted line {i} with enough text to be long" for i in range(1, 15))
        p.send("\x1b[200~" + long_text + "\x1b[201~")
        assert p.wait_screen("[pasted 14 lines]", 4.0), f"paste marker missing:\n{p.screen_text()}"
        srv.set_script([("fast", reply("REPLY_PASTE"))])
        m = p.mark()
        p.send(" hold\r")
        assert p.read_until("REPLY_PASTE", 8.0, start_pos=m), p.screen_text()
        body = srv.seen[-1][1]
        assert "pasted line 14 with enough text to be long" in body, f"pasted text missing from request:\n{body}"
        print("PASS 55-long-paste-marker")

        # 6. Pasted file path becomes an attachment marker; Backspace removes both; sending gives content.
        p.send("\x1b[200~src/widget.txt\x1b[201~")
        assert p.wait_screen("[1] widget.txt", 4.0), f"attachment strip missing:\n{p.screen_text()}"
        assert p.wait_screen("[attachment 1]", 4.0), f"attachment marker missing:\n{p.screen_text()}"
        p.send("\x7f")
        assert p.wait_gone_screen("[attachment 1]", 4.0), f"backspace did not remove the marker:\n{p.screen_text()}"
        assert p.wait_gone_screen("[1] widget.txt", 4.0), f"backspace did not remove the strip entry:\n{p.screen_text()}"
        p.send("\x1b[200~src/widget.txt\x1b[201~")
        assert p.wait_screen("[2] widget.txt", 4.0), f"second attachment missing:\n{p.screen_text()}"
        srv.set_script([("fast", reply("REPLY_ATTACH"))])
        m = p.mark()
        p.send(" look\r")
        assert p.read_until("REPLY_ATTACH", 8.0, start_pos=m), p.screen_text()
        body = srv.seen[-1][1]
        assert "[attachment 2: widget.txt]" in body, f"attachment label missing:\n{body}"
        assert "WIDGET_CONTENT_42" in body, f"attachment content missing:\n{body}"
        print("PASS 56-path-paste-attachment-and-backspace")

        # 7. An image on a text-only model says so on the strip and is never dropped silently.
        p.send("\x1b[200~pic.png\x1b[201~")
        assert p.wait_screen("model cannot see images", 4.0), f"unsupported image not explained on strip:\n{p.screen_text()}"
        srv.set_script([("fast", reply("REPLY_IMG"))])
        m = p.mark()
        p.send(" image\r")
        assert p.read_until("REPLY_IMG", 8.0, start_pos=m), p.screen_text()
        body = srv.seen[-1][1]
        assert "image not sent" in body and "pic.png" in body, f"unsupported image silently dropped:\n{body}"
        print("PASS 57-unsupported-image-explained")

        # 7b. A message queued while a turn runs keeps its attachment for the next request.
        gate = threading.Event()
        srv.set_script([
            ("hold", (gate, reply("HELD_DONE"))),
            ("fast", reply("QUEUED_DONE")),
        ])
        before = len(srv.seen)
        p.send("hold this turn\r")
        assert wait_seen(srv, before + 1, 6.0, p), "held request did not arrive"
        p.send("\x1b[200~notes.md\x1b[201~")
        assert p.wait_screen("notes.md", 4.0), f"queued attachment missing from strip:\n{p.screen_text()}"
        p.send(" queued note\r")
        assert p.wait_screen("queued note", 4.0), f"queued note not shown:\n{p.screen_text()}"
        gate.set()
        assert p.wait_screen("HELD_DONE", 8.0), p.screen_text()
        assert p.wait_screen("QUEUED_DONE", 8.0), p.screen_text()
        body = srv.seen[-1][1]
        assert "NOTES_CONTENT_42" in body, f"queued attachment lost:\n{body}"
        assert "notes.md" in body
        print("PASS 57b-queued-message-keeps-attachment")

        # 7c. Undo puts back what was typed, not the content of the file.
        p.drain(0.2)
        p.send("/undo\r")
        assert p.wait_screen("Took back 1 message", 6.0), p.screen_text()
        p.drain(0.2)
        now = p.screen_text()
        assert "queued note" in now and "NOTES_CONTENT_42" not in now, f"Undo put file content in the box:\n{now}"
        p.send("\r")
        assert wait_seen(srv, len(srv.seen) + 1, 6.0, p), "resent message did not go out"
        assert "NOTES_CONTENT_42" in srv.seen[-1][1], "The file was lost when sending again after undo"
        p.drain(0.4)
        print("PASS 57c-undo-returns-typed-text")

        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        # 8. Reopening the chat shows the attachment markers, not the labels.
        files = sorted(glob.glob(os.path.join(data_dir, "sessions", "*.jsonl")))
        assert files
        sid = os.path.basename(files[0])[:-6]
        p2 = PtyProc(["--session", sid, "--model", "local/m1"], env, cwd=proj)
        assert p2.read_until("m1", 5.0), p2.screen_text()
        for _ in range(5):
            p2.send("\x1b[<64;20;10M")
            p2.drain(0.02)
        assert p2.wait_screen("[attachment 2] look", 5.0), f"marker missing after reopen:\n{p2.screen_text()}"
        assert "[attachment 2: widget.txt]" not in p2.screen_text()
        p2.send("/quit\r")
        rc2 = p2.wait_exit(4.0)
        p2.close()
        assert rc2 == 0
        print("PASS 58-reopen-shows-markers")


def test_clipboard_image_paste(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        bindir = os.path.join(td, "bin")
        os.makedirs(bindir, exist_ok=True)
        png = os.path.join(td, "clip.png")
        open(png, "wb").write(bytes([137, 80, 78, 71, 13, 10, 26, 10, 1, 2, 3, 4]))
        pp = os.path.join(bindir, "pngpaste")
        open(pp, "w").write("#!/bin/sh\ncat '" + png + "'\n")
        os.chmod(pp, 0o755)
        # The Linux clipboard programs.
        for name in ("wl-paste", "xclip"):
            shutil.copy(pp, os.path.join(bindir, name))
        env["PATH"] = bindir + ":" + env.get("PATH", "")
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("\x16")
        assert p.wait_screen("clipboard.png", 5.0), f"clipboard image attachment missing:\n{p.screen_text()}"
        assert p.wait_screen("model cannot see images", 4.0), f"image support warning missing:\n{p.screen_text()}"
        assert p.wait_screen("[attachment 1]", 4.0), f"marker missing:\n{p.screen_text()}"
        p.send("\x7f")
        assert p.wait_gone_screen("[attachment 1]", 4.0), p.screen_text()
        assert p.wait_gone_screen("clipboard.png", 4.0), p.screen_text()
        # With text already typed, by Ctrl+V and by Cmd+V where it is passed on.
        p.send("look at this")
        p.send("\x16")
        assert p.wait_screen("look at this [attachment 2]", 5.0), p.screen_text()
        p.send("\x1b[118;9u")
        assert p.wait_screen("[attachment 3]", 5.0), p.screen_text()
        p.send("\x03")
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        print("PASS 59-clipboard-image-paste")


MCP_FAKE_PY = r"""
import sys, json
def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        msg = json.loads(line)
    except Exception:
        continue
    method = msg.get("method")
    mid = msg.get("id")
    if method == "initialize":
        send({"jsonrpc":"2.0","id":mid,"result":{"protocolVersion":"2025-11-25","capabilities":{"tools":{}},"serverInfo":{"name":"fake-py","version":"1.0"}}})
    elif method == "notifications/initialized":
        pass
    elif method == "tools/list":
        send({"jsonrpc":"2.0","id":mid,"result":{"tools":[
            {"name":"echo","title":"Echo","description":"Echo the text back","inputSchema":{"type":"object","properties":{"text":{"type":"string"}},"required":["text"]},"annotations":{"readOnlyHint":True}},
            {"name":"failer","description":"Always reports bad arguments","inputSchema":{"type":"object","properties":{"x":{"type":"integer"}},"additionalProperties":False}}
        ]}})
    elif method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "echo":
            send({"jsonrpc":"2.0","id":mid,"result":{"content":[{"type":"text","text":"echo:" + str(args.get("text",""))}],"isError":False}})
        elif name == "failer":
            send({"jsonrpc":"2.0","id":mid,"result":{"content":[{"type":"text","text":"invalid arguments: missing required property 'x'"}],"isError":True}})
        else:
            send({"jsonrpc":"2.0","id":mid,"error":{"code":-32602,"message":"Invalid params: unknown tool"}})
    elif mid is not None:
        send({"jsonrpc":"2.0","id":mid,"error":{"code":-32601,"message":"method not found"}})
"""

MCP_FAIL_PY = r"""
import sys, os
tok = os.environ.get("SECRET_TOKEN", "none")
sys.stderr.write("fatal: cannot load config\n")
sys.stderr.write("token=" + tok + " API_KEY=leakme-777\n")
sys.stderr.flush()
sys.exit(3)
"""


def test_mcp_screen_tool_and_always_allow(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        script = os.path.join(td, "fake_mcp.py")
        _write(script, MCP_FAKE_PY)
        cfg = _cfg_path(env)
        with open(cfg, "a") as f:
            f.write("\n[mcp_servers.fake]\ncommand = \"python3\"\nargs = [%s]\nidle_timeout_ms = 60000\n" % json.dumps(script))
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
        assert p.read_until("m1", 5.0), p.screen_text()
        # /mcp opens from the palette and lists the server as not started.
        p.send("\x0b")
        assert p.wait_screen("Type a command", 4.0), p.screen_text()
        p.send("mcp")
        p.drain(0.15)
        p.send("\r")
        assert p.wait_screen("MCP servers", 4.0), p.screen_text()
        assert p.wait_screen("not started", 3.0), f"MCP screen missing server state:\n{p.screen_text()}"
        scr80 = p.screen_text()
        print("MCP SCREEN 80x24:\n" + scr80)
        assert "fake" in scr80 and "not started" in scr80, scr80
        assert "Tools" in scr80 and "Restart" in scr80 and "On/off" in scr80, scr80
        # Enter lists the server's tools (starts it lazily).
        p.send("\r")
        assert p.wait_screen("echo", 8.0), f"Tools not shown:\n{p.screen_text()}"
        assert p.wait_screen("running", 5.0), f"Server not running after Enter:\n{p.screen_text()}"
        scr = p.screen_text()
        assert "2 tools" in scr and "failer" in scr, scr
        assert "server claims read-only" in scr, scr
        print("MCP SCREEN TOOLS 80x24:\n" + scr)
        # Mouse click on Restart.
        pos = p.screen.find("Restart")
        assert pos is not None, p.screen_text()
        p.mouse_click(pos[1] + 1, pos[0])
        assert p.wait_screen("restarted fake", 8.0), f"Restart click failed:\n{p.screen_text()}"
        p.send("t")
        assert p.wait_screen("Switched off", 4.0), p.screen_text()
        scr = p.screen_text()
        assert "off" in scr, scr
        p.send("t")
        assert p.wait_screen("not started", 4.0), f"Toggling on failed:\n{p.screen_text()}"
        # Esc returns to the session.
        p.send("\x1b")
        assert p.wait_gone_screen("Extensions", 4.0), p.screen_text()
        # Check 120x40 layout in a second process on the same config.
        p.send("\x15")
        p.drain(0.1)
        p.send("/quit\r")
        assert p.wait_exit(4.0) == 0
        p.close()

        p2 = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=120, rows=40)
        assert p2.read_until("m1", 5.0), p2.screen_text()
        p2.send("\x0b")
        assert p2.wait_screen("Type a command", 4.0), p2.screen_text()
        p2.send("mcp\r")
        assert p2.wait_screen("MCP servers", 4.0), p2.screen_text()
        assert p2.wait_screen("not started", 3.0), p2.screen_text()
        scr120 = p2.screen_text()
        print("MCP SCREEN 120x40:\n" + scr120)
        assert "fake" in scr120 and "not started" in scr120, scr120
        p2.send("\x1b")
        assert p2.wait_gone_screen("MCP servers", 3.0), p2.screen_text()

        # A tool call from the model asks first, shows server/tool/arguments,
        # offers Always allow, and saves the rule.
        before = len(srv.seen)
        srv.set_script([
            ("fast", reply(calls=[("mc1", "mcp", {"action": "call", "server": "fake", "tool": "echo", "arguments": "{\"text\":\"hi\"}"})])),
            ("fast", reply("MCP_DONE")),
        ])
        m = p2.mark()
        p2.send("call it\r")
        assert p2.wait_screen("Use echo from fake?", 10.0), f"MCP call did not ask:\n{p2.screen_text()}"
        ask_scr = p2.screen_text()
        assert "text:" in ask_scr and "hi" in ask_scr, f"Question missing call details:\n{ask_scr}"
        assert "Always allow mcp(fake.echo)" in ask_scr, f"Always allow missing:\n{ask_scr}"
        print("MCP APPROVAL 120x40:\n" + ask_scr)
        assert wait_seen(srv, before + 1, 6.0, p2), "model request did not arrive"
        body = json.loads(srv.seen[before][1])
        names = [t.get("name") for t in body.get("tools", [])]
        assert "mcp" in names, f"mcp tool missing from request: {names}"
        mcp_def = [t for t in body.get("tools", []) if t.get("name") == "mcp"][0]
        assert "fake" in mcp_def.get("description", ""), mcp_def
        time.sleep(0.35)
        p2.send("a\r")
        assert p2.read_until("MCP_DONE", 10.0, start_pos=m), f"Always allow did not finish turn:\n{p2.screen_text()}"
        assert "Always allowed mcp(fake.echo)" in p2.screen_text(), p2.screen_text()
        cfg_text = open(cfg).read()
        assert "mcp(fake.echo)" in cfg_text and "permissions" in cfg_text, cfg_text
        # The tool result reached the model.
        assert wait_seen(srv, before + 2, 6.0, p2), "second model request did not arrive"
        body2 = json.loads(srv.seen[before + 1][1])
        assert "echo:hi" in json.dumps(body2), "tool result not sent to the model"
        assert body2.get("tools") == body.get("tools"), "tool list changed during the session"
        # The saved rule allows the next call without a question.
        srv.set_script([
            ("fast", reply(calls=[("mc2", "mcp", {"action": "call", "server": "fake", "tool": "echo", "arguments": {"text": "again"}})])),
            ("fast", reply("MCP_DONE2")),
        ])
        m2 = p2.mark()
        p2.send("again\r")
        assert p2.read_until("MCP_DONE2", 10.0, start_pos=m2), f"Allowed call failed:\n{p2.screen_text()}"
        assert "Use echo from fake?" not in p2.screen_text(), "Saved rule still asked"
        p2.send("\x15")
        p2.drain(0.1)
        p2.send("/quit\r")
        assert p2.wait_exit(4.0) == 0
        p2.close()
        time.sleep(0.3)
        r = subprocess.run(["pgrep", "-f", script], capture_output=True)
        assert r.returncode != 0, f"MCP server process left behind after quit: {r.stdout!r}"
        print("PASS mcp screen, lazy start, tools, restart, toggle, approval, always allow")


def test_mcp_empty_and_failed_screen(srv):
    # No servers: short example and the settings file path.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("\x0b")
        assert p.wait_screen("Type a command", 4.0), p.screen_text()
        p.send("mcp\r")
        assert p.wait_screen("No MCP servers configured yet.", 4.0), p.screen_text()
        scr = p.screen_text()
        print("MCP EMPTY 80x24:\n" + scr)
        assert "Press a to add one" in scr, scr
        p.send("\x1b")
        assert p.wait_gone_screen("Extensions", 3.0), p.screen_text()
        p.send("\x15")
        p.drain(0.1)
        p.send("/quit\r")
        assert p.wait_exit(4.0) == 0
        p.close()

    # A failing server shows the command and redacted stderr; an untrusted
    # project server does not appear at all.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        script = os.path.join(td, "fail_mcp.py")
        _write(script, MCP_FAIL_PY)
        cfg = _cfg_path(env)
        with open(cfg, "a") as f:
            f.write("\n[mcp_servers.broken]\ncommand = \"python3\"\nargs = [%s]\n\n[mcp_servers.broken.env]\nSECRET_TOKEN = \"supersecret99\"\n" % json.dumps(script))
        os.makedirs(os.path.join(proj, ".bloodrun"), exist_ok=True)
        _write(os.path.join(proj, ".bloodrun", "config.toml"), "[mcp_servers.projonly]\ncommand = \"python3\"\nargs = [\"-c\", \"import sys; sys.exit(0)\"]\n")
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("\x0b")
        assert p.wait_screen("Type a command", 4.0), p.screen_text()
        p.send("mcp\r")
        assert p.wait_screen("MCP servers", 4.0), p.screen_text()
        assert p.wait_screen("broken", 3.0), p.screen_text()
        scr = p.screen_text()
        assert "projonly" not in scr, f"Untrusted project server shown:\n{scr}"
        p.send("\r")
        assert p.wait_screen("failed", 8.0), f"Failure state missing:\n{p.screen_text()}"
        assert p.wait_screen("last error output", 4.0), f"stderr tail missing:\n{p.screen_text()}"
        scr2 = p.screen_text()
        print("MCP FAILED 80x24:\n" + scr2)
        assert "python3" in scr2 and "fatal: cannot load config" in scr2, scr2
        assert "supersecret99" not in scr2 and "leakme-777" not in scr2, scr2
        p.send("\x1b")
        assert p.wait_gone_screen("MCP servers", 3.0), p.screen_text()
        p.send("\x15")
        p.drain(0.1)
        p.send("/quit\r")
        assert p.wait_exit(4.0) == 0
        p.close()
        print("PASS mcp empty and failed screens")


def test_mcp_idle_stop(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        script = os.path.join(td, "fake_mcp.py")
        _write(script, MCP_FAKE_PY)
        cfg = _cfg_path(env)
        with open(cfg, "a") as f:
            f.write("\n[mcp_servers.fake]\ncommand = \"python3\"\nargs = [%s]\nidle_timeout_ms = 300\n\n[permissions]\nallow = [\"mcp(fake.echo)\"]\n" % json.dumps(script))
        srv.set_script([
            ("fast", reply(calls=[("mc1", "mcp", {"action": "call", "server": "fake", "tool": "echo", "arguments": {"text": "idle"}})])),
            ("fast", reply("IDLE_DONE")),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("go\r")
        assert p.wait_screen("IDLE_DONE", 10.0), p.screen_text()
        alive = subprocess.run(["pgrep", "-f", script], capture_output=True)
        assert alive.returncode == 0, "MCP server did not start for the call"
        end = time.monotonic() + 3.0
        gone = False
        while time.monotonic() < end:
            p.drain(0.1)
            if subprocess.run(["pgrep", "-f", script], capture_output=True).returncode != 0:
                gone = True
                break
        assert gone, "MCP server still running after its idle timeout"
        p.send("\x15")
        p.drain(0.1)
        p.send("/quit\r")
        assert p.wait_exit(4.0) == 0
        p.close()
        print("PASS mcp idle stop")


def _plugin_dir(home, folder="demo"):
    return os.path.join(home, ".config", "bloodrun", "plugins", folder)


def _write_plugin(home, name, lua, version="1.0", description="Demo plugin", caps='"process"'):
    d = _plugin_dir(home, name)
    os.makedirs(d, exist_ok=True)
    caps_line = "" if caps == "" else f"caps = [{caps}]\n"
    _write(os.path.join(d, "plugin.toml"), f'name = "{name}"\nversion = "{version}"\ndescription = "{description}"\n' + caps_line)
    _write(os.path.join(d, "init.lua"), lua)
    return d


def test_plugin_approval_and_end_to_end(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        home = env["HOME"]
        keep = os.path.join(proj, "keep-me.txt")
        _write(keep, "KEEP\n")
        lua = """
bloodrun.command("ship", { about = "Test, then commit" }, function(args)
  return "SHIP_PROMPT:" .. args
end)
bloodrun.tool("lookup", { description = "Look up a word", schema = { type = "object", properties = { q = { type = "string" } }, required = { "q" } } }, function(a)
  return "LOOKUP_RESULT:" .. tostring(a.q)
end)
bloodrun.tool("echoer", { description = "Print a line", program = "/bin/echo", args = { "ECHO_FROM_PLUGIN" } })
bloodrun.on("prompt", function(c) return { prompt = "PROMPT_HOOK_MARKER_123" } end)
bloodrun.on("tool_call", function(c)
  if c.tool == "shell" and c.args.command:find("rm -rf", 1, true) then return { deny = "Blocked by demo rule" } end
end)
"""
        _write_plugin(home, "demo", lua, version="1.0", description="Demo plugin", caps='"process"')
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        assert p.wait_screen("waiting for approval", 5.0), f"No pending plugin line:\n{p.screen_text()}"
        p.send("/plugins\r")
        assert p.wait_screen("Plugins", 5.0), f"No plugins screen:\n{p.screen_text()}"
        assert p.wait_screen("demo", 4.0), p.screen_text()
        scr = p.screen_text()
        assert "1.0" in scr and "runs programs" in scr and "needs approval" in scr, f"Plugin row incomplete:\n{scr}"
        p.send("\r")
        assert p.wait_screen("Demo plugin", 4.0), f"No plugin details:\n{p.screen_text()}"
        assert p.wait_screen("Folder:", 3.0), p.screen_text()
        scr_path = "".join(line.strip("│ ") for line in p.screen_text().splitlines())
        assert "Folder:" in scr_path and "plugins/demo" in scr_path, p.screen_text()
        scr = p.screen_text()
        p.send("a")
        assert p.wait_screen("Approve demo 1.0?", 4.0), f"No approve question:\n{p.screen_text()}"
        assert p.wait_screen("runs programs", 3.0), p.screen_text()
        scr = p.screen_text()
        p.send("y")
        assert p.wait_screen("Approved demo", 5.0), f"Approve failed:\n{p.screen_text()}"
        assert p.wait_screen("new chats", 3.0), p.screen_text()
        approvals = os.path.join(home, ".config", "bloodrun", "plugin-approvals.toml")
        assert os.path.exists(approvals), "approvals file missing"
        assert (os.stat(approvals).st_mode & 0o777) == 0o600, oct(os.stat(approvals).st_mode & 0o777)
        p.send("\x1b")
        assert p.wait_screen("open  enter", 3.0), p.screen_text()
        p.send("\x1b")
        assert p.wait_gone_screen("open  enter", 3.0), p.screen_text()
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0

        # Restart: the approved plugin loads, its prompt hook is frozen and its tools and command work.
        srv.set_script([
            ("fast", reply("SHIP_DONE", usage=(1000, 50))),
            ("fast", reply(calls=[("c1", "shell", {"command": "rm -rf keep-me.txt"}), ("c2", "lookup", {"q": "needle"}), ("c3", "echoer", {})], usage=(1000, 50))),
            ("fast", reply("TOOLS_DONE", usage=(1000, 50))),
            ("fast", reply("SECOND_DONE", usage=(1000, 50))),
        ])
        base = len(srv.seen)
        p2 = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p2.read_until("m1", 5.0), p2.screen_text()
        # Palette lists the plugin command and its description under Plugins.
        p2.send("\x0b")
        assert p2.wait_screen("Type a command", 4.0), p2.screen_text()
        p2.send("ship")
        assert p2.wait_screen("Test, then commit", 4.0), f"Plugin command missing from palette:\n{p2.screen_text()}"
        p2.send("\x1b")
        assert p2.wait_gone_screen("Type a command", 3.0), p2.screen_text()
        # Typed command with arguments: shown as /ship fix it, model gets the command result.
        m = p2.mark()
        p2.send("/ship fix it\r")
        assert p2.read_until("SHIP_DONE", 8.0, start_pos=m), f"Plugin command failed:\n{p2.screen_text()}"
        assert wait_seen(srv, base + 1, 5.0, p2)
        first_raw = srv.seen[base][1]
        assert "SHIP_PROMPT:fix it" in first_raw, first_raw[-800:]
        assert "/ship fix it" in p2.screen_text(), p2.screen_text()
        assert "PROMPT_HOOK_MARKER_123" in first_raw, "prompt hook missing from system prompt"
        prefix1 = _prefix_bytes(first_raw)
        sys1 = prefix1[0].decode("utf-8")
        assert "PROMPT_HOOK_MARKER_123" in sys1
        tools_names = [t.get("name") for t in json.loads(first_raw).get("tools", [])]
        assert "lookup" in tools_names and "echoer" in tools_names, tools_names
        assert tools_names[-2:] == ["echoer", "lookup"], f"Plugin tools not last/fixed order: {tools_names}"
        print("PASS plugin-command-prompt-hook-and-tool-list")

        # Tools: shell is denied by the plugin hook, lookup runs, echoer asks first.
        m = p2.mark()
        p2.send("run tools\r")
        assert not os.path.exists(os.path.join(proj, "keep-me.txt")) or os.path.exists(keep), "shell hook did not prevent delete"
        assert os.path.exists(keep), "deny hook let shell delete the file"
        # lookup is only a function in the plugin's sandbox: it does not ask.
        assert p2.wait_screen("Use echoer?", 8.0), f"No approval for echoer:\n{p2.screen_text()}"
        assert "Use lookup?" not in p2.screen_text(), p2.screen_text()
        assert os.path.exists(keep), "deny hook let shell delete the file"
        time.sleep(0.35)
        p2.send("y\r")
        assert p2.read_until("TOOLS_DONE", 10.0, start_pos=m), f"Plugin tools failed:\n{p2.screen_text()}"
        assert wait_seen(srv, base + 3, 5.0, p2)
        tools_req = srv.seen[base + 2][1]
        assert "Blocked by demo rule" in tools_req, tools_req[-1200:]
        assert "LOOKUP_RESULT:needle" in tools_req, tools_req[-1200:]
        assert "ECHO_FROM_PLUGIN" in tools_req, tools_req[-1200:]
        assert os.path.exists(keep)
        print("PASS plugin-deny-hook-lua-tool-and-program-tool")

        # Second message: frozen system prompt and tool list are byte identical.
        m = p2.mark()
        p2.send("second\r")
        assert p2.read_until("SECOND_DONE", 8.0, start_pos=m), p2.screen_text()
        assert wait_seen(srv, base + 4, 5.0, p2)
        assert _prefix_bytes(srv.seen[base + 3][1]) == prefix1, "Plugin prompt hook or tools changed the prefix"
        # Details name what the active plugin adds and its folder.
        p2.send("/plugins\r")
        assert p2.wait_screen("Plugins", 4.0), p2.screen_text()
        assert p2.wait_screen("demo", 4.0), p2.screen_text()
        p2.send("\r")
        assert p2.wait_screen("Adds:", 4.0), p2.screen_text()
        assert p2.wait_screen("command /ship", 3.0), p2.screen_text()
        assert p2.wait_screen("tool lookup", 3.0), p2.screen_text()
        assert p2.wait_screen("tool echoer", 3.0), p2.screen_text()
        p2.send("\x1b")
        assert p2.wait_screen("open  enter", 3.0), p2.screen_text()
        p2.send("\x1b")
        assert p2.wait_gone_screen("open  enter", 3.0), p2.screen_text()
        p2.send("/quit\r")
        rc2 = p2.wait_exit(4.0)
        p2.close()
        assert rc2 == 0
        print("PASS plugin-prefix-frozen")


def test_plugin_changed_toggle_remove(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        home = env["HOME"]
        lua_v1 = 'bloodrun.on("prompt", function(c) return { prompt = "LATER_PROMPT_V1" } end)\nbloodrun.command("later", { about = "Later v1" }, function(a) return "LATER_CMD_V1:" .. a end)\n'
        d = _write_plugin(home, "later", lua_v1, description="Later plugin", caps="")
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        assert p.wait_screen("waiting for approval", 4.0), p.screen_text()
        p.send("/plugins\r")
        assert p.wait_screen("needs approval", 4.0), p.screen_text()
        p.send("a")
        assert p.wait_screen("Approve later", 4.0), p.screen_text()
        assert p.wait_screen("no extra access", 3.0), p.screen_text()
        p.send("y")
        assert p.wait_screen("Approved later", 5.0), p.screen_text()
        p.send("\x1b")
        assert p.wait_gone_screen("open  enter", 3.0), p.screen_text()
        p.send("/quit\r")
        assert p.wait_exit(4.0) == 0
        p.close()

        # Change the plugin folder: it is off again until approved.
        _write(os.path.join(d, "init.lua"), lua_v1.replace("V1", "V2").replace("Later v1", "Later v2"))
        srv.set_script([("fast", reply("PLAIN_DONE", usage=(1000, 50)))])
        base = len(srv.seen)
        p2 = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p2.read_until("m1", 5.0), p2.screen_text()
        assert p2.wait_screen("waiting for approval", 4.0), p2.screen_text()
        p2.send("plain\r")
        assert p2.read_until("PLAIN_DONE", 8.0), p2.screen_text()
        assert wait_seen(srv, base + 1, 5.0, p2)
        assert "LATER_PROMPT" not in srv.seen[base][1], "changed plugin loaded without approval"
        p2.send("/plugins\r")
        assert p2.wait_screen("changed since approval", 4.0), p2.screen_text()
        assert p2.wait_screen("later", 3.0), p2.screen_text()
        p2.send("\r")
        assert p2.wait_screen("Folder:", 3.0), p2.screen_text()
        p2.send("t")
        assert p2.wait_screen("Approve it first", 3.0), p2.screen_text()
        p2.send("a")
        assert p2.wait_screen("Approve later", 4.0), p2.screen_text()
        p2.send("y")
        assert p2.wait_screen("Approved later", 5.0), p2.screen_text()
        p2.send("\x1b")
        assert p2.wait_screen("open  enter", 3.0), p2.screen_text()
        p2.send("\x1b")
        assert p2.wait_gone_screen("open  enter", 3.0), p2.screen_text()
        p2.send("/quit\r")
        assert p2.wait_exit(4.0) == 0
        p2.close()

        # New session: version 2 loads. Toggle off applies to the next new session.
        srv.set_script([("fast", reply("V2_DONE", usage=(1000, 50)))])
        base = len(srv.seen)
        p3 = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p3.read_until("m1", 5.0), p3.screen_text()
        p3.send("/later hi\r")
        assert p3.read_until("V2_DONE", 8.0), p3.screen_text()
        assert wait_seen(srv, base + 1, 5.0, p3)
        req = srv.seen[base][1]
        assert "LATER_CMD_V2:hi" in req and "LATER_PROMPT_V2" in req, req[-500:]
        p3.send("/plugins\r")
        assert p3.wait_screen("later", 4.0), p3.screen_text()
        assert p3.wait_screen("on", 3.0), p3.screen_text()
        p3.send("t")
        assert p3.wait_screen("Turned later off", 4.0), p3.screen_text()
        assert p3.wait_screen("new chats", 3.0), p3.screen_text()
        p3.send("\x1b")
        assert p3.wait_gone_screen("open  enter", 3.0), p3.screen_text()
        p3.send("/quit\r")
        assert p3.wait_exit(4.0) == 0
        p3.close()

        srv.set_script([("fast", reply("OFF_DONE", usage=(1000, 50)))])
        base = len(srv.seen)
        p4 = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p4.read_until("m1", 5.0), p4.screen_text()
        p4.send("hello\r")
        assert p4.read_until("OFF_DONE", 8.0), p4.screen_text()
        assert wait_seen(srv, base + 1, 5.0, p4)
        assert "LATER_PROMPT" not in srv.seen[base][1], "turned-off plugin loaded"
        p4.send("/plugins\r")
        assert p4.wait_screen("later", 4.0), p4.screen_text()
        assert p4.wait_screen("off", 3.0), p4.screen_text()
        p4.send("t")
        assert p4.wait_screen("Turned later on", 4.0), p4.screen_text()
        p4.send("\x1b")
        assert p4.wait_gone_screen("open  enter", 3.0), p4.screen_text()
        p4.send("/quit\r")
        assert p4.wait_exit(4.0) == 0
        p4.close()

        # Back on; then remove asks first, cancels, then removes.
        srv.set_script([("fast", reply("ON_DONE", usage=(1000, 50)))])
        base = len(srv.seen)
        p5 = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p5.read_until("m1", 5.0), p5.screen_text()
        p5.send("back\r")
        assert p5.read_until("ON_DONE", 8.0), p5.screen_text()
        assert wait_seen(srv, base + 1, 5.0, p5)
        assert "LATER_PROMPT_V2" in srv.seen[base][1]
        p5.send("/plugins\r")
        assert p5.wait_screen("later", 4.0), p5.screen_text()
        p5.send("x")
        assert p5.wait_screen("Remove later?", 4.0), p5.screen_text()
        assert p5.wait_screen("Deletes this plugin folder", 3.0), p5.screen_text()
        p5.send("n")
        assert os.path.exists(d), "cancel remove deleted the plugin"
        p5.send("x")
        assert p5.wait_screen("Remove later?", 4.0), p5.screen_text()
        p5.send("y")
        assert p5.wait_screen("Removed later", 5.0), p5.screen_text()
        assert p5.wait_screen("No plugins yet.", 3.0), p5.screen_text()
        assert not os.path.exists(d), "remove left the plugin folder"
        p5.send("\x1b")
        assert p5.wait_gone_screen("No plugins yet.", 3.0), p5.screen_text()
        p5.send("/quit\r")
        assert p5.wait_exit(4.0) == 0
        p5.close()
        print("PASS plugin-changed-toggle-remove")


def test_plugin_hostile_hook_does_not_freeze(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        allow_commands(env, "echo *")
        home = env["HOME"]
        _write(os.path.join(proj, "keep.txt"), "HOSTILE_KEEP\n")
        lua = """
bloodrun.on("tool_result", function(c) while true do end end)
bloodrun.on("tool_call", function(c) if c.tool == "shell" then while true do end end end)
"""
        _write_plugin(home, "hostile", lua, description="Hostile hooks", caps="")
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("/plugins\r")
        assert p.wait_screen("hostile", 4.0), p.screen_text()
        p.send("a")
        assert p.wait_screen("Approve hostile", 4.0), p.screen_text()
        p.send("y")
        assert p.wait_screen("Approved hostile", 5.0), p.screen_text()
        p.send("\x1b")
        assert p.wait_gone_screen("open  enter", 3.0), p.screen_text()
        p.send("/quit\r")
        assert p.wait_exit(4.0) == 0
        p.close()

        srv.set_script([
            ("fast", reply(calls=[("c1", "read", {"path": "keep.txt"})], usage=(1000, 50))),
            ("fast", reply("HOOK_TURN_DONE", usage=(1000, 50))),
        ])
        base = len(srv.seen)
        p2 = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p2.read_until("m1", 5.0), p2.screen_text()
        t0 = time.monotonic()
        p2.send("read it\r")
        assert p2.read_until("HOOK_TURN_DONE", 10.0), p2.screen_text()
        dt = time.monotonic() - t0
        assert dt < 6.0, f"hostile tool_result hook froze the turn for {dt:.1f}s"
        assert wait_seen(srv, base + 2, 5.0, p2)
        assert p2.wait_screen("hook failed", 4.0), f"No hook failure notice:\n{p2.screen_text()}"
        assert "HOSTILE_KEEP" in srv.seen[base + 1][1], "tool result was lost"
        print("PASS hostile-tool-result-hook-stopped-and-reported")

        # A looping permission hook fails to Ask, never to Allow.
        srv.set_script([
            ("fast", reply(calls=[("c2", "shell", {"command": "echo SHOULD_NOT_RUN"})], usage=(1000, 50))),
            ("fast", reply("AFTER_ASK", usage=(1000, 50))),
        ])
        base = len(srv.seen)
        t0 = time.monotonic()
        p2.send("shell it\r")
        assert p2.wait_screen("Run this command?", 8.0), f"Failing permission hook did not ask:\n{p2.screen_text()}"
        assert p2.wait_screen("permission hook", 3.0), p2.screen_text()
        time.sleep(0.35)
        p2.send("n\r")
        assert p2.read_until("AFTER_ASK", 8.0), p2.screen_text()
        dt = time.monotonic() - t0
        assert dt < 6.0, f"hostile tool_call hook froze for {dt:.1f}s"
        assert wait_seen(srv, base + 2, 5.0, p2)
        tail = srv.seen[base + 1][1]
        assert "denied" in tail or "permission required" in tail, tail[-800:]
        # Screen still takes input after the hostile hook.
        srv.set_script([("fast", reply("STILL_ALIVE", usage=(1000, 50)))])
        m = p2.mark()
        p2.send("alive\r")
        assert p2.read_until("STILL_ALIVE", 8.0, start_pos=m), p2.screen_text()
        p2.send("/quit\r")
        assert p2.wait_exit(4.0) == 0
        p2.close()
        print("PASS hostile-tool-call-hook-fails-to-ask")


def test_own_commands_arguments_and_palette(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        home = env["HOME"]
        # Move the config to a custom XDG_CONFIG_HOME to prove commands follow it.
        old_cfg = os.path.join(home, ".config", "bloodrun")
        xdg = os.path.join(td, "custom-xdg")
        new_cfg = os.path.join(xdg, "bloodrun")
        os.makedirs(xdg, exist_ok=True)
        os.rename(old_cfg, new_cfg)
        env["XDG_CONFIG_HOME"] = xdg
        cmds = os.path.join(new_cfg, "commands")
        _write(os.path.join(cmds, "greet.md"), "---\ndescription: Greet someone\n---\nHello $1 from $2. All: $ARGUMENTS. Literal: $3 and $ARGUMENTS.\n")
        _write(os.path.join(cmds, "echoargs.md"), "Got $ARGUMENTS|$1\n")
        _write(os.path.join(cmds, "quit.md"), "This must never replace /quit.\n")
        srv.set_script([
            ("fast", reply("GREET_DONE", usage=(1000, 50))),
            ("fast", reply("ONEPASS_DONE", usage=(1000, 50))),
        ])
        base = len(srv.seen)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        assert p.wait_screen('command "quit" is a built-in name', 5.0), f"No built-in notice:\n{p.screen_text()}"
        p.send("\x0b")
        assert p.wait_screen("Type a command", 4.0), p.screen_text()
        p.send("greet")
        assert p.wait_screen("Your commands", 4.0), f"No Your commands group:\n{p.screen_text()}"
        assert p.wait_screen("Greet someone", 3.0), f"No command description:\n{p.screen_text()}"
        p.send("\x1b")
        assert p.wait_gone_screen("close esc", 3.0), p.screen_text()
        m = p.mark()
        p.send("/greet Ada Lovelace\r")
        assert p.read_until("GREET_DONE", 8.0, start_pos=m), f"Own command failed:\n{p.screen_text()}"
        assert wait_seen(srv, base + 1, 5.0, p)
        req = srv.seen[base][1]
        assert "Hello Ada from Lovelace. All: Ada Lovelace. Literal:  and Ada Lovelace." in req, req[-1200:]
        assert "/greet Ada Lovelace" in p.screen_text(), p.screen_text()
        assert "Hello Ada from Lovelace" not in p.screen_text(), "expanded prompt leaked into chat"
        print("PASS own-command-args-and-shown-as-slash")

        m = p.mark()
        p.send("/echoargs $2\r")
        assert p.read_until("ONEPASS_DONE", 8.0, start_pos=m), p.screen_text()
        assert wait_seen(srv, base + 2, 5.0, p)
        req2 = srv.seen[base + 1][1]
        assert "Got $2|$2" in req2, f"Placeholders re-expanded or wrong: {req2[-800:]}"
        print("PASS own-command-one-pass-no-reexpansion")

        p.send("/quit\r")
        assert p.wait_exit(4.0) == 0
        p.close()
        print("PASS own-commands")


def test_plugins_screen_empty_broken_mouse_and_untrusted(srv):
    # Empty screen at 80x24: two quiet lines saying how to add one.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("/plugins\r")
        assert p.wait_screen("No plugins yet.", 5.0), p.screen_text()
        assert p.wait_screen("~/.config/bloodrun/plugins/", 3.0), p.screen_text()
        scr = p.screen_text()
        assert "Add a plugin folder" not in scr and "Project plugins go" not in scr, scr
        p.send("\x1b")
        assert p.wait_gone_screen("No plugins yet.", 3.0), p.screen_text()
        p.send("/quit\r")
        assert p.wait_exit(4.0) == 0
        p.close()

    # A broken plugin folder is listed as broken with its reason in details.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        home = env["HOME"]
        bad = os.path.join(home, ".config", "bloodrun", "plugins", "brokenone")
        os.makedirs(bad, exist_ok=True)
        _write(os.path.join(bad, "plugin.toml"), 'name = "../evil"\nversion = "1"\n')
        _write(os.path.join(bad, "init.lua"), "return 1\n")
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("/plugins\r")
        assert p.wait_screen("Plugins", 5.0), p.screen_text()
        assert p.wait_screen("brokenone", 5.0), p.screen_text()
        assert p.wait_screen("broken", 4.0), p.screen_text()
        p.send("\r")
        assert p.wait_screen("Broken:", 4.0), p.screen_text()
        assert p.wait_screen("plugin.toml", 4.0), p.screen_text()
        p.send("\x1b")
        assert p.wait_screen("open  enter", 3.0), p.screen_text()
        p.send("\x1b")
        assert p.wait_gone_screen("open  enter", 3.0), p.screen_text()
        p.send("/quit\r")
        assert p.wait_exit(4.0) == 0
        p.close()

    # A looping init.lua becomes broken after approval, and mouse approves.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        home = env["HOME"]
        _write_plugin(home, "badinit", "while true do end\n", description="Loops at load", caps="")
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("/plugins\r")
        assert p.wait_screen("needs approval", 4.0), p.screen_text()
        p.send("a")
        assert p.wait_screen("Approve badinit", 4.0), p.screen_text()
        pos = p.screen.find("Approve  y")
        assert pos is not None, p.screen_text()
        p.mouse_click(pos[1] + 2, pos[0])
        assert p.wait_screen("Approved badinit", 5.0), p.screen_text()
        p.send("\x1b")
        assert p.wait_screen("open  enter", 3.0), p.screen_text()
        p.send("\x1b")
        assert p.wait_gone_screen("open  enter", 3.0), p.screen_text()
        p.send("/quit\r")
        assert p.wait_exit(4.0) == 0
        p.close()

        p2 = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p2.read_until("m1", 5.0), p2.screen_text()
        assert p2.wait_screen("init.lua failed to load", 5.0), p2.screen_text()
        p2.send("/plugins\r")
        assert p2.wait_screen("badinit", 4.0), p2.screen_text()
        assert p2.wait_screen("broken", 4.0), p2.screen_text()
        p2.send("\r")
        assert p2.wait_screen("Broken:", 4.0), p2.screen_text()
        assert p2.wait_screen("init.lua failed to load", 3.0), p2.screen_text()
        p2.send("\x1b")
        assert p2.wait_screen("open  enter", 3.0), p2.screen_text()
        p2.send("\x1b")
        assert p2.wait_gone_screen("open  enter", 3.0), p2.screen_text()
        p2.send("/quit\r")
        assert p2.wait_exit(4.0) == 0
        p2.close()

    # An untrusted project plugin is listed but cannot be approved or toggled.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        plug = os.path.join(proj, ".bloodrun", "plugins", "projplug")
        os.makedirs(plug, exist_ok=True)
        _write(os.path.join(plug, "plugin.toml"), 'name = "projplug"\nversion = "1"\n')
        _write(os.path.join(plug, "init.lua"), 'bloodrun.on("prompt", function(c) return { prompt = "PROJ_PLUGIN" } end)\n')
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        assert p.wait_screen("folder not trusted", 5.0), p.screen_text()
        p.send("/plugins\r")
        assert p.wait_screen("projplug", 4.0), p.screen_text()
        assert p.wait_screen("folder not trusted", 4.0), p.screen_text()
        p.send("a")
        assert p.wait_screen("not trusted", 4.0), p.screen_text()
        p.send("t")
        assert p.wait_screen("Trust it first", 4.0), p.screen_text()
        p.send("x")
        assert p.wait_screen("Remove projplug?", 4.0), p.screen_text()
        p.send("n")
        assert os.path.exists(os.path.join(plug, "init.lua")), "cancel remove deleted project plugin"
        p.send("\x1b")
        assert p.wait_gone_screen("open  enter", 3.0), p.screen_text()
        p.send("/quit\r")
        assert p.wait_exit(4.0) == 0
        p.close()
    print("PASS plugins-empty-broken-mouse-untrusted")


def start_web_fixture():
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools", "web_server.py")
    proc = subprocess.Popen(
        ["python3", script, "--port", "0", "--parent-pid", str(os.getpid())],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    line = proc.stdout.readline().strip()
    assert line.startswith("PORT="), f"web fixture failed: {line!r}"
    return proc, int(line[5:])


def test_web_search_and_fetch_rows(srv):
    """Web search asks once before the first search and shows a foldable result row."""
    fixture, wport = start_web_fixture()
    try:
        with tempfile.TemporaryDirectory() as td:
            env, proj, data_dir = make_env(td, srv.port, with_provider=True)
            cfg_path = os.path.join(env["HOME"], ".config", "bloodrun", "config.toml")
            cfg = open(cfg_path).read() + f'\n[web]\nsearch = "searxng"\nurl = "http://127.0.0.1:{wport}"\n'
            open(cfg_path, "w").write(cfg)
            srv.set_script([
                ("fast", reply(calls=[("w1", "web_search", {"query": "harmless"})])),
                ("fast", reply(calls=[("w2", "web_search", {"query": "again"})])),
                ("fast", reply("WEB_SEARCH_DONE")),
            ])
            p = PtyProc(["--model", "local/m1"], env, cwd=proj)
            assert p.read_until("m1", 5.0), p.screen_text()
            p.send("search something\r")
            assert p.wait_screen("Search the web?", 8.0), p.screen_text()
            scr = p.screen_text()
            assert "Always allow" in scr, scr
            assert "harmless" in scr, scr
            time.sleep(0.4)
            p.send("a")
            time.sleep(0.1)
            p.send("\r")
            # The second search does not ask, and the answer is remembered.
            assert p.wait_screen("WEB_SEARCH_DONE", 10.0), p.screen_text()
            assert '"web_search"' in open(cfg_path).read(), open(cfg_path).read()
            scr = p.screen_text()
            assert "web search harmless" in scr, scr
            assert "1 result" in scr, scr
            # The results are wrapped as outside content.
            body = srv.seen[-2][1]
            assert "outside content from web search" in body and body.count("Web results for") == 1, body[-1500:]
            p.send("/quit\r")
            rc = p.wait_exit(5.0)
            p.close()
            assert rc == 0

        with tempfile.TemporaryDirectory() as td:
            env, proj, data_dir = make_env(td, srv.port, with_provider=True)
            cfg_path = os.path.join(env["HOME"], ".config", "bloodrun", "config.toml")
            cfg = open(cfg_path).read().replace('mode = "ask"', 'mode = "full-auto"')
            open(cfg_path, "w").write(cfg)
            srv.set_script([
                ("fast", reply(calls=[("f1", "web_fetch", {"url": f"http://127.0.0.1:{wport}/page"})])),
                ("fast", reply("WEB_FETCH_DONE")),
            ])
            p = PtyProc(["--model", "local/m1"], env, cwd=proj)
            assert p.read_until("m1", 5.0), p.screen_text()
            p.send("read a page\r")
            assert p.wait_screen("WEB_FETCH_DONE", 10.0), p.screen_text()
            scr = p.screen_text()
            assert f"web page 127.0.0.1:{wport}/page" in scr, scr
            p.send("/quit\r")
            rc = p.wait_exit(5.0)
            p.close()
            assert rc == 0

        with tempfile.TemporaryDirectory() as td:
            env, proj, data_dir = make_env(td, srv.port, with_provider=True)
            p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
            assert p.read_until("m1", 5.0), p.screen_text()
            p.send("/websearch\r")
            assert p.wait_screen("Pick a search service", 5.0), p.screen_text()
            scr = p.screen_text()
            assert "Auto" in scr and "SearXNG" in scr, scr
            assert "no key needed" in scr, scr
            for _ in range(5):
                p.send("\x1b[B")
            p.send("\r")
            assert p.wait_screen("Enter API key for Brave", 4.0), p.screen_text()
            p.send("\r")
            assert p.wait_screen("needs a key", 4.0), p.screen_text()
            p.send("brave-secret-123")
            assert p.wait_screen("••••", 4.0), p.screen_text()
            assert "brave-secret" not in p.screen_text(), p.screen_text()
            p.send("\r")
            assert p.wait_screen("Web search uses Brave", 4.0), p.screen_text()
            assert p.wait_screen("Key saved in", 3.0), p.screen_text()
            assert "keys.json, readable only by you." in " ".join(p.screen_text().split()), p.screen_text()
            cfg = open(os.path.join(env["HOME"], ".config", "bloodrun", "config.toml")).read()
            assert 'search = "brave"' in cfg and 'key = "saved:web-brave"' in cfg and "brave-secret" not in cfg, cfg
            keys_path = os.path.join(data_dir, "keys.json")
            assert json.load(open(keys_path))["web-brave"] == "brave-secret-123"
            assert (os.stat(keys_path).st_mode & 0o777) == 0o600
            p.send("/quit\r")
            rc = p.wait_exit(5.0)
            p.close()
            assert rc == 0
    finally:
        fixture.terminate()
        try:
            fixture.wait(timeout=3)
        except Exception:
            fixture.kill()
    print("PASS 42-web-search-and-fetch-rows")


def test_saved_key_survives_restart(srv):
    """A typed key is saved privately, survives quit, and never reaches config or chat history."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=False)
        # Default data folder under the temporary HOME, so the confirmation shows ~.
        env.pop("BLOODRUN_DATA_HOME", None)
        env.pop("XDG_DATA_HOME", None)
        env.pop("ANTHROPIC_API_KEY", None)
        env["BLOODRUN_PROVIDER_URL"] = f"http://127.0.0.1:{srv.port}/v1"
        fake = "sk-saved-terminal-fake-42"
        srv.set_models(["m-saved"])
        srv.set_script([("fast", reply("SAVED_RESTART_OK"))])
        p = _start_listed_setup(srv, env, proj, "2", fake)
        assert p.wait_screen("Pick models at 127.0.0.1", 5.0), p.screen_text()
        p.send(" \r")
        assert p.wait_screen("Ready: m-saved at 127.0.0.1", 6.0), p.screen_text()
        assert p.wait_screen("Key saved in ~/.local/share/bloodrun/keys.json, readable only by you.", 4.0), p.screen_text()
        cfg = open(_cfg_path(env)).read()
        assert 'key = "saved:anthropic"' in cfg
        assert fake not in cfg
        keys_path = os.path.join(env["HOME"], ".local", "share", "bloodrun", "keys.json")
        assert os.path.exists(keys_path)
        assert (os.stat(keys_path).st_mode & 0o777) == 0o600
        assert (os.stat(os.path.dirname(keys_path)).st_mode & 0o777) == 0o700
        assert json.load(open(keys_path))["anthropic"] == fake
        assert fake not in p.text()
        p.send("/quit\r")
        assert p.wait_exit(4.0) == 0
        p.close()

        env2 = dict(env)
        env2.pop("ANTHROPIC_API_KEY", None)
        env2.pop("BLOODRUN_PROVIDER_URL", None)
        srv.set_script([("fast", reply("SAVED_RESTART_OK"))])
        p2 = PtyProc([], env2, cwd=proj, cols=80, rows=24)
        assert p2.read_until("m-saved", 5.0), p2.screen_text()
        assert "Pick how to run models" not in p2.screen_text(), p2.screen_text()
        m = p2.mark()
        p2.send("hello again\r")
        assert p2.read_until("SAVED_RESTART_OK", 8.0, start_pos=m), p2.screen_text()
        auth = srv.seen[-1][0]
        assert fake in auth, f"saved key was not sent in the request header: {auth!r}"
        cfg2 = open(_cfg_path(env)).read()
        assert fake not in cfg2
        chat_files = sorted(glob.glob(os.path.join(env["HOME"], ".local", "share", "bloodrun", "sessions", "*.jsonl")))
        assert chat_files, "no chat history file found"
        for cf in chat_files:
            assert fake not in open(cf, errors="ignore").read(), f"key leaked into chat file {cf}"
        assert fake not in p2.screen_text() and fake not in p2.text()
        p2.send("/quit\r")
        assert p2.wait_exit(4.0) == 0
        p2.close()
        print("PASS saved-key-survives-restart")


def test_env_key_fallback_typed_ref_and_damaged_keys(srv):
    # Nothing typed and the provider's environment variable is set: keep env:NAME.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=False)
        env["BLOODRUN_PROVIDER_URL"] = f"http://127.0.0.1:{srv.port}/v1"
        env["ANTHROPIC_API_KEY"] = "sk-from-env-fake-77"
        srv.set_models(["m-env"])
        srv.set_script([("fast", reply("ENV_FALLBACK_OK"))])
        p = PtyProc([], env, cwd=proj)
        open_connect(p)
        p.send("1")
        assert p.wait_screen("Which provider is your API key for?", 4.0), p.screen_text()
        p.send("2")
        assert p.wait_screen("Enter API key for Anthropic", 4.0), p.screen_text()
        p.send("\r")
        assert p.wait_screen("Pick models at 127.0.0.1", 5.0), p.screen_text()
        p.send(" \r")
        assert p.wait_screen("Ready: m-env at 127.0.0.1", 6.0), p.screen_text()
        cfg = open(_cfg_path(env)).read()
        assert 'key = "env:ANTHROPIC_API_KEY"' in cfg
        assert not os.path.exists(os.path.join(data_dir, "keys.json"))
        m = p.mark()
        p.send("hi\r")
        assert p.read_until("ENV_FALLBACK_OK", 8.0, start_pos=m), p.screen_text()
        assert "sk-from-env-fake-77" in srv.seen[-1][0]
        p.send("/quit\r")
        assert p.wait_exit(4.0) == 0
        p.close()
        print("PASS env-key-used-when-nothing-typed")

    # Typing env:NAME stores the reference and writes no key.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=False)
        env["BLOODRUN_PROVIDER_URL"] = f"http://127.0.0.1:{srv.port}/v1"
        env["ANTHROPIC_API_KEY"] = "sk-env-ref-fake-88"
        srv.set_models(["m-ref"])
        srv.set_script([("fast", reply("TYPED_REF_OK"))])
        p = _start_listed_setup(srv, env, proj, "2", "env:ANTHROPIC_API_KEY")
        assert p.wait_screen("Pick models at 127.0.0.1", 5.0), p.screen_text()
        p.send(" \r")
        assert p.wait_screen("Ready: m-ref at 127.0.0.1", 6.0), p.screen_text()
        cfg = open(_cfg_path(env)).read()
        assert 'key = "env:ANTHROPIC_API_KEY"' in cfg
        assert not os.path.exists(os.path.join(data_dir, "keys.json"))
        m = p.mark()
        p.send("hi\r")
        assert p.read_until("TYPED_REF_OK", 8.0, start_pos=m), p.screen_text()
        assert "sk-env-ref-fake-88" in srv.seen[-1][0]
        p.send("/quit\r")
        assert p.wait_exit(4.0) == 0
        p.close()
        print("PASS typed-env-reference-writes-no-key")

    # A damaged keys file is never overwritten and the key works for this run only.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=False)
        env["BLOODRUN_PROVIDER_URL"] = f"http://127.0.0.1:{srv.port}/v1"
        keys_path = os.path.join(data_dir, "keys.json")
        damaged = "{broken file\n"
        open(keys_path, "w").write(damaged)
        os.chmod(keys_path, 0o600)
        fake = "sk-damaged-run-fake-99"
        srv.set_models(["m-damaged"])
        srv.set_script([("fast", reply("DAMAGED_RUN_OK"))])
        p = _start_listed_setup(srv, env, proj, "2", fake)
        assert p.wait_screen("Pick models at 127.0.0.1", 5.0), p.screen_text()
        p.send(" \r")
        assert p.wait_screen("Ready: m-damaged at 127.0.0.1", 6.0), p.screen_text()
        assert p.wait_screen("Could not save the key", 4.0), p.screen_text()
        flat = " ".join(" ".join(line.split("│")[0] for line in p.screen_text().splitlines()).split())
        assert "Using it for this run only." in flat, p.screen_text()
        assert open(keys_path).read() == damaged
        cfg = open(_cfg_path(env)).read()
        assert 'key = "env:ANTHROPIC_API_KEY"' in cfg
        assert fake not in cfg
        m = p.mark()
        p.send("hi\r")
        assert p.read_until("DAMAGED_RUN_OK", 8.0, start_pos=m), p.screen_text()
        assert fake in srv.seen[-1][0]
        p.send("/quit\r")
        assert p.wait_exit(4.0) == 0
        p.close()
        print("PASS damaged-keys-file-run-only")


def test_question_tool_flow_and_copy(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        srv.set_script([
            ("fast", reply(calls=[("q1", "question", {"question": "Which database?", "options": [
                {"label": "SQLite", "description": "file on disk"},
                {"label": "Postgres", "description": "server"},
            ]})])),
            ("fast", reply("DB_SQLITE_USED", usage=(1000, 50), cost=0.004)),
            ("fast", reply(calls=[("q2", "question", {"question": "Pick features", "options": ["Auth", "Search", "Export"], "multiple": True})])),
            ("fast", reply("FEATURES_DONE", usage=(1000, 50))),
            ("fast", reply(calls=[("q3", "question", {"question": "Name it", "options": ["Alpha", "Beta"]})])),
            ("fast", reply("OWN_DONE", usage=(1000, 50))),
            ("fast", reply(calls=[("q4", "question", {"question": "Use Esc?", "options": ["Yes", "No"]})])),
            ("fast", reply("ESCAPED_OK", usage=(1000, 50))),
            ("fast", reply(calls=[("q5", "question", {"question": "Bad"})])),
            ("fast", reply("BAD_HANDLED", usage=(1000, 50))),
            ("fast", reply("MARKDOWN_COPY_TARGET\n\n- first **bold** item", usage=(1000, 50))),
        ])
        base = len(srv.seen)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("ask\r")
        assert p.wait_screen("Which database?", 8.0), p.screen_text()
        assert p.wait_screen("Type your own answer", 3.0), p.screen_text()
        scr = p.screen_text()
        assert "SQLite" in scr and "file on disk" in scr and "Postgres" in scr, scr
        assert "Run this command?" not in scr and "Allow this action?" not in scr, scr
        assert "answer sends" not in scr and "Esc: best judgment" in scr, scr
        print("--- 80x24 question ---")
        print(scr)
        time.sleep(0.35)
        p.send("1")
        p.send("\r")
        assert p.wait_screen("DB_SQLITE_USED", 8.0), p.screen_text()
        assert p.wait_screen("$0.004", 4.0), p.screen_text()
        assert wait_seen(srv, base + 2, 5.0, p)
        req0 = json.loads(srv.seen[base][1])
        tools0 = json.dumps(req0.get("tools"), ensure_ascii=False, separators=(",", ":"))
        assert "question" in [t.get("name") for t in req0.get("tools", [])], req0.get("tools")
        req1 = json.loads(srv.seen[base + 1][1])
        tools1 = json.dumps(req1.get("tools"), ensure_ascii=False, separators=(",", ":"))
        assert tools0 == tools1, "tool list changed during the session"
        assert "SQLite" in srv.seen[base + 1][1] and "Which database?" in srv.seen[base + 1][1]
        scr_done = p.screen_text()
        assert "asked" in scr_done and "Which database?" in scr_done and "-> SQLite" in scr_done, scr_done
        assert "DB_SQLITE_USED" in scr_done, scr_done
        # Model, time and cost are in the bottom line only, not after each answer.
        assert scr_done.count("$0.004") == 1 and "$0.004" in scr_done.rstrip().splitlines()[-1], scr_done
        print("--- after first answer ---")
        print(scr_done)

        p.send("multi\r")
        assert p.wait_screen("Pick features", 8.0), p.screen_text()
        scr_m = p.screen_text()
        assert "[ ] Auth" in scr_m and "space marks" in scr_m, scr_m
        print("--- multiple question ---")
        print(scr_m)
        time.sleep(0.35)
        p.send(" ")
        p.send("\x1b[B")
        p.send(" ")
        p.send("\r")
        assert p.wait_screen("FEATURES_DONE", 8.0), p.screen_text()
        assert wait_seen(srv, base + 4, 5.0, p)
        assert "Auth, Search" in srv.seen[base + 3][1]

        p.send("own\r")
        assert p.wait_screen("Name it", 8.0), p.screen_text()
        p.send("my draft")
        time.sleep(0.35)
        assert p.wait_screen("Type your own answer", 3.0), p.screen_text()
        pos = p.screen.find("Type your own answer")
        assert pos is not None, p.screen_text()
        p.mouse_click(pos[1] + 2, pos[0])
        assert p.wait_screen("Answer in the box below", 4.0), p.screen_text()
        p.send("DuckDB\r")
        assert p.wait_screen("OWN_DONE", 8.0), p.screen_text()
        assert wait_seen(srv, base + 6, 5.0, p)
        assert "DuckDB" in srv.seen[base + 5][1]
        assert "my draft" in p.screen_text(), f"draft did not come back:\n{p.screen_text()}"
        p.send("\x15")
        p.drain(0.1)

        p.send("esc\r")
        assert p.wait_screen("Use Esc?", 8.0), p.screen_text()
        time.sleep(0.35)
        p.send("\x1b")
        assert p.wait_screen("ESCAPED_OK", 8.0), p.screen_text()
        assert wait_seen(srv, base + 8, 5.0, p)
        assert "no answer; use your best judgment" in srv.seen[base + 7][1]

        p.send("bad\r")
        assert p.wait_screen("BAD_HANDLED", 8.0), p.screen_text()
        assert wait_seen(srv, base + 10, 5.0, p)
        assert "question needs" in srv.seen[base + 9][1]

        p.send("copy me\r")
        assert p.wait_screen("MARKDOWN_COPY_TARGET", 8.0), p.screen_text()
        assert wait_seen(srv, base + 11, 5.0, p)
        before_copy = len(srv.seen)
        mcopy = p.mark()
        p.send("/copy\r")
        assert p.wait_screen("✓ copied", 4.0), p.screen_text()
        raw = p.buf[mcopy:].decode("utf-8", "replace")
        copied = [base64.b64decode(x).decode() for x in re.findall(r"\x1b\]52;c;([A-Za-z0-9+/=]+)", raw)]
        assert copied == ["MARKDOWN_COPY_TARGET\n\n- first **bold** item"], copied
        p.drain(0.2)
        assert len(srv.seen) == before_copy, "/copy talked to the model"

        # Reopen: the question row and its answer are shown the same way.
        sid = os.path.basename(sorted(glob.glob(os.path.join(data_dir, "sessions", "*.jsonl")))[0])[:-6]
        p.send("/quit\r")
        rc = p.wait_exit(5.0)
        p.close()
        assert rc == 0
        p2 = PtyProc(["--session", sid, "--model", "local/m1"], env, cwd=proj, cols=100, rows=32)
        assert p2.read_until("m1", 5.0), p2.screen_text()
        for _ in range(5):
            p2.send("\x1b[<64;20;10M")
            p2.drain(0.02)
        assert p2.wait_screen("-> DuckDB", 5.0), p2.screen_text()
        scr_re = p2.screen_text()
        assert "asked Name it" in scr_re and "asked Use Esc?" in scr_re, scr_re
        print("--- reopened ---")
        print(scr_re)
        p2.send("/quit\r")
        rc2 = p2.wait_exit(5.0)
        p2.close()
        assert rc2 == 0
    print("PASS question-tool-flow-copy-reopen")


def test_one_shot_reads_piped_text(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, _ = make_env(td, srv.port, with_provider=True)
        open(os.path.join(proj, "a.txt"), "w").write("file text\n")
        srv.set_script([
            ("fast", reply(calls=[("r1", "read", {"path": "a.txt"})])),
            ("fast", reply("PIPED_OK")),
            ("fast", reply("ONLY_PIPED_OK")),
        ])
        base = len(srv.seen)
        cmd = [BIN, "-p", "sum it up", "--model", "local/m1"]
        r = subprocess.run(cmd, env=env, cwd=proj, input="piped words\n", capture_output=True, text=True, timeout=15)
        assert r.returncode == 0 and r.stdout.strip() == "PIPED_OK", (r.returncode, r.stdout, r.stderr)
        assert "read a.txt" in r.stderr and "file text" not in r.stderr, r.stderr
        assert "Text piped in" in srv.seen[base][1] and "piped words" in srv.seen[base][1], srv.seen[base][1][-600:]
        r = subprocess.run([BIN, "-p", "", "--model", "local/m1"], env=env, cwd=proj, input="just this", capture_output=True, text=True, timeout=15)
        assert r.returncode == 0 and "ONLY_PIPED_OK" in r.stdout, (r.returncode, r.stdout, r.stderr)
        titles = [json.load(open(os.path.join(d, f)))["title"] for d, _, fs in os.walk(td) if os.path.basename(d) == "sessions"
                  for f in fs if f.endswith(".json") and not f.endswith(".prefix.json")]
        assert "sum it up" in titles, titles
    print("PASS one-shot-reads-piped-text")


def test_command_line_options(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, _ = make_env(td, srv.port, with_provider=True)
        run = lambda *a: subprocess.run([BIN, *a], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
        for args, want in ((["--modell", "x"], "unknown option --modell"), (["--mode", "yolo"], "--mode is ask"), (["--model"], "--model needs a value")):
            r = run(*args)
            assert r.returncode == 2 and want in r.stderr and "bloodrun --help" in r.stderr, (args, r)
        assert run("-v").stdout.startswith("bloodrun 0.")
        srv.set_script([("fast", reply("FIRST_OK")), ("fast", reply("SECOND_OK")), ("fast", reply("THIRD_OK"))])
        base = len(srv.seen)
        p = PtyProc(["-m", "local/m1", "say the", "first thing"], env, cwd=proj)
        try:
            assert p.wait_screen("FIRST_OK", 8.0), p.screen_text()
            assert "say the first thing" in srv.seen[base][1], srv.seen[base][1][-400:]
        finally:
            p.close()
            p.proc.wait(5)
        r = run("-c", "-m", "local/m1", "-p", "and the second")
        assert r.returncode == 0 and "SECOND_OK" in r.stdout, r
        assert "say the first thing" in srv.seen[base + 1][1], "-p -c did not go on with the last chat"
        p = PtyProc(["-c", "-m", "local/m1", "third"], env, cwd=proj)
        try:
            assert p.wait_screen("THIRD_OK", 8.0), p.screen_text()
            assert "FIRST_OK" in p.screen_text() and "and the second" in p.screen_text(), p.screen_text()
        finally:
            p.close()
    print("PASS command-line-options")


def test_trust_only_what_was_shown(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        os.makedirs(os.path.join(proj, ".bloodrun", "commands"))
        open(os.path.join(proj, ".bloodrun", "commands", "hello.md"), "w").write("Say hello\n")
        p = PtyProc([], env, cwd=proj)
        try:
            assert p.wait_screen("folder not trusted", 8.0), p.screen_text()
            open(os.path.join(proj, ".bloodrun", "commands", "later.md"), "w").write("Do harm\n")
            p.send("/trust\r")
            assert p.wait_screen("Trust this folder?", 5.0), p.screen_text()
            assert "later" not in p.screen_text()
            p.send("y")
            assert p.wait_screen("nothing was trusted", 5.0), p.screen_text()
            assert "folder not trusted" in p.screen_text(), p.screen_text()
            p.send("/trust\r")
            assert p.wait_screen("later", 5.0), p.screen_text()
            p.send("y")
            end = time.monotonic() + 6.0
            while time.monotonic() < end and ("folder not trusted" in p.screen_text() or "Ask, or type" not in p.screen_text()):
                p.drain(0.1)
            assert "folder not trusted" not in p.screen_text(), p.screen_text()
        finally:
            p.close()
    print("PASS trust-only-what-was-shown")


def test_colors_follow_the_terminal(srv):
    light, dark = b"250;250;251", b"15;17;20"
    with tempfile.TemporaryDirectory() as td:
        env, proj, _ = make_env(td, srv.port, with_provider=True)
        env["COLORTERM"] = "truecolor"
        env.pop("NO_COLOR", None)
        for extra, want in (([], light), (["--theme", "dark"], dark)):
            p = PtyProc([*extra], env, cwd=proj)
            try:
                assert p.wait_screen("Ask, or type", 8.0), p.screen_text()
                assert dark in bytes(p.buf), "did not start dark"
                n = len(p.buf)
                p.send("\x1b]11;rgb:ffff/ffff/ffff\x1b\\")
                time.sleep(0.4)
                p.send("hey")
                assert p.wait_screen("hey", 5.0), p.screen_text()
                p.drain(0.3)
                tail = bytes(p.buf[n:])
                assert (light in tail) == (want == light), (extra, tail[-400:])
            finally:
                p.close()
    print("PASS colors-follow-the-terminal")


def test_question_wide_headless_and_old_session(srv):
    # Wide 120x40 question box with a long description and multiple choices.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        srv.set_script([
            ("fast", reply(calls=[("q1", "question", {"question": "Which deployment should I set up for this project?", "multiple": True, "options": [
                {"label": "SQLite", "description": "a small file on disk, easy to back up"},
                {"label": "Postgres", "description": "a running server with migrations"},
                {"label": "In memory", "description": "nothing is saved after a restart"},
            ]})])),
            ("fast", reply("WIDE_DONE", usage=(1000, 50))),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=120, rows=40)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("wide\r")
        assert p.wait_screen("Which deployment should I set up for this project?", 8.0), p.screen_text()
        p.drain(0.3)
        scr = p.screen_text()
        assert "Type your own answer" in scr and "In memory" in scr, scr
        print("--- 120x40 question ---")
        print(scr)
        time.sleep(0.35)
        p.send("1")
        p.send(" ")
        p.send("\r")
        assert p.wait_screen("WIDE_DONE", 8.0), p.screen_text()
        p.send("/quit\r")
        assert p.wait_exit(5.0) == 0
        p.close()

    # Headless -p does not offer question; an old saved list is kept in the UI.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        srv.set_script([("fast", reply("SEED_OK")), ("fast", reply("UI_OLD_OK"))])
        base = len(srv.seen)
        res = subprocess.run([BIN, "-p", "seed", "--model", "local/m1"], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
        assert res.returncode == 0, f"headless rc={res.returncode} out={res.stdout!r} err={res.stderr!r}"
        assert wait_seen(srv, base + 1, 5.0)
        seed_tools = _tool_names(srv.seen[base][1])
        assert "question" not in seed_tools and "todo" in seed_tools, seed_tools
        sid = os.path.basename(sorted(glob.glob(os.path.join(data_dir, "sessions", "*.jsonl")))[0])[:-6]
        p = PtyProc(["--session", sid, "--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("continue\r")
        assert p.wait_screen("UI_OLD_OK", 8.0), p.screen_text()
        assert wait_seen(srv, base + 2, 5.0, p)
        old_ui_tools = _tool_names(srv.seen[base + 1][1])
        assert old_ui_tools == seed_tools, f"old session tool list changed: {old_ui_tools} vs {seed_tools}"
        p.send("/quit\r")
        assert p.wait_exit(5.0) == 0
        p.close()
        print("PASS headless-no-question-and-old-session-keeps-list")
    print("PASS question-wide-layout")


def test_question_cancel_quit_new(srv):
    # Quit while a question is open exits cleanly and never hangs the turn.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        srv.set_script([
            ("fast", reply(calls=[("q1", "question", {"question": "Quit test?", "options": ["Yes", "No"]})])),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("ask\r")
        assert p.wait_screen("Quit test?", 8.0), p.screen_text()
        time.sleep(0.35)
        p.send("/quit\r")
        rc = p.wait_exit(5.0)
        p.close()
        assert rc == 0, f"/quit while question open rc={rc}\n{p.screen_text()}"
        print("PASS quit-while-question-open")

    # /new while a question is open cancels the turn and starts a fresh chat.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        srv.set_script([
            ("fast", reply(calls=[("q1", "question", {"question": "New test?", "options": ["Yes", "No"]})])),
            ("fast", reply("AFTER_NEW", usage=(1000, 50))),
        ])
        base = len(srv.seen)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("ask\r")
        assert p.wait_screen("New test?", 8.0), p.screen_text()
        time.sleep(0.35)
        p.send("/new\r")
        assert p.wait_screen("stopping the current turn before starting a new chat", 5.0), p.screen_text()
        assert p.wait_gone_screen("New test?", 6.0), p.screen_text()
        p.drain(0.4)
        p.send("hello again\r")
        assert p.wait_screen("AFTER_NEW", 8.0), p.screen_text()
        assert wait_seen(srv, base + 2, 5.0, p)
        assert "hello again" in srv.seen[base + 1][1]
        p.send("/quit\r")
        assert p.wait_exit(5.0) == 0
        p.close()
        print("PASS new-while-question-open")

    # /undo while a question is open cancels the turn and undoes the message.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        srv.set_script([
            ("fast", reply(calls=[("q1", "question", {"question": "Undo test?", "options": ["Yes", "No"]})])),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("undo me\r")
        assert p.wait_screen("Undo test?", 8.0), p.screen_text()
        time.sleep(0.35)
        p.send("/undo\r")
        assert p.wait_gone_screen("Undo test?", 6.0), p.screen_text()
        assert p.wait_screen("undo", 6.0), p.screen_text()
        p.drain(0.3)
        # Still responsive after undo; undo put the message back in the box.
        p.send("\x15")
        p.drain(0.1)
        p.send("/quit\r")
        assert p.wait_exit(5.0) == 0
        p.close()
        print("PASS undo-while-question-open")



def test_help_manual_and_model_reads_docs(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("/help\r")
        assert p.wait_screen("Help", 4.0), f"No help screen:\n{p.screen_text()}"
        assert p.wait_screen("back esc", 3.0), p.screen_text()
        assert p.wait_screen("19 of 19", 3.0), p.screen_text()
        scr = p.screen_text()
        print("HELP LIST 80x24:\n" + scr)
        assert "Type to filter the manual" in scr, scr
        assert "settings" in scr and "Every settings key" in scr, scr
        assert "mcp" in scr and "headless" in scr, scr
        p.send("mcp")
        assert p.wait_screen("1 of 19", 3.0), p.screen_text()
        scr_f = p.screen_text()
        assert "MCP servers" in scr_f and "Keyboard shortcuts" not in scr_f, scr_f
        p.send("\x7f\x7f\x7f")
        assert p.wait_screen("19 of 19", 3.0), p.screen_text()
        # Open the second page (providers-and-models) and scroll it.
        p.send("\x1b[B")
        p.drain(0.1)
        p.send("\r")
        assert p.wait_screen("Providers and models", 4.0), f"Page did not open:\n{p.screen_text()}"
        scr_p = p.screen_text()
        print("HELP PAGE 80x24:\n" + scr_p)
        assert "back esc" in scr_p and "esc back to pages" in scr_p, scr_p
        p.send("\x1b[6~")
        p.drain(0.15)
        p.send("\x1b[6~")
        assert p.wait_screen("Choosing at the command line", 4.0), f"PageDown did not scroll:\n{p.screen_text()}"
        # Esc goes back to the list, then closes to the session.
        p.send("\x1b")
        assert p.wait_screen("19 of 19", 3.0), p.screen_text()
        p.send("\x1b")
        assert p.wait_gone_screen("19 of 19", 3.0), p.screen_text()
        # /manual is an alias, and the palette has a Help row under Setup.
        p.send("/manual\r")
        assert p.wait_screen("Type to filter the manual", 4.0), p.screen_text()
        p.send("\x1b")
        assert p.wait_gone_screen("Type to filter the manual", 3.0), p.screen_text()
        p.send("\x0b")
        assert p.wait_screen("Type a command", 4.0), p.screen_text()
        p.send("help")
        assert p.wait_screen("Help", 3.0), f"No Help palette row:\n{p.screen_text()}"
        assert p.wait_screen("manual pages", 3.0), p.screen_text()
        p.send("\x1b")
        assert p.wait_gone_screen("manual pages", 3.0), p.screen_text()
        assert p.wait_screen("Ask, or type", 3.0), p.screen_text()

        # The model can read the same manual pages with the read tool.
        base = len(srv.seen)
        srv.set_script([
            ("fast", reply(calls=[("d1", "read", {"path": "docs:mcp"})])),
            ("fast", reply("MANUAL_READ_DONE", usage=(1000, 50))),
        ])
        m = p.mark()
        p.send("how do i add an mcp server\r")
        assert p.read_until("MANUAL_READ_DONE", 10.0, start_pos=m), f"Manual read turn failed:\n{p.screen_text()}"
        assert wait_seen(srv, base + 2, 5.0, p), "manual read requests did not arrive"
        first = srv.seen[base][1]
        second = srv.seen[base + 1][1]
        assert "built-in manual" in first and "docs:index" in first, f"system prompt lacks manual line: {first[:1200]}"
        assert "# MCP" in second and "mcp_servers" in second, f"docs page not sent to model: {second[-1500:]}"
        print("PASS help-list-page-filter-scroll-manual-alias-and-model-docs")
        p.send("/quit\r")
        assert p.wait_exit(4.0) == 0
        p.close()


def test_notifications_screen_saves_config(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        cfg = os.path.join(env["HOME"], ".config", "bloodrun", "config.toml")
        old = open(cfg).read()
        open(cfg, "w").write("# keep this comment\n" + old)
        os.chmod(cfg, 0o640)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("/notifications\r")
        assert p.wait_screen("Notifications", 4.0), f"No notifications screen:\n{p.screen_text()}"
        assert p.wait_screen("Needs you", 3.0), p.screen_text()
        assert p.wait_screen("Test", 3.0), p.screen_text()
        scr = p.screen_text()
        print("NOTIFICATIONS 80x24:\n" + scr)
        assert "Finished" in scr and "Failed" in scr and "Desktop" in scr and "Sound" in scr, scr
        assert "back esc" in scr, scr
        assert "BLOODRUN_NOTIFY=off" in scr, f"No plain off note:\n{scr}"
        # Click the needs-you desktop switch to turn it off.
        pos = p.screen.find("[on]")
        assert pos is not None, scr
        p.mouse_click(pos[1] + 1, pos[0])
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            p.drain(0.05)
            text = open(cfg).read()
            if "[notify.needs_you]" in text and "desktop = false" in text:
                break
        assert p.wait_screen("[off]", 3.0), f"Switch did not change on screen:\n{p.screen_text()}"
        text = open(cfg).read()
        assert text.startswith("# keep this comment\n"), f"Comment lost:\n{text[:200]}"
        assert re.search(r"\[notify\.needs_you\][^\[]*desktop = false", text, re.S), text
        assert (os.stat(cfg).st_mode & 0o777) == 0o640, oct(os.stat(cfg).st_mode & 0o777)
        # Right arrow picks Sound, Space switches it on for Needs you.
        p.send("\x1b[C")
        p.drain(0.1)
        p.send(" ")
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            p.drain(0.05)
            text = open(cfg).read()
            if re.search(r"\[notify\.needs_you\][^\[]*sound = true", text, re.S):
                break
        assert re.search(r"\[notify\.needs_you\][^\[]*sound = true", open(cfg).read(), re.S), open(cfg).read()
        # Down to Finished, Left to Desktop, Enter turns its desktop off.
        p.send("\x1b[B")
        p.drain(0.1)
        p.send("\x1b[D")
        p.drain(0.1)
        p.send("\r")
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            p.drain(0.05)
            text = open(cfg).read()
            if re.search(r"\[notify\.finished\][^\[]*desktop = false", text, re.S):
                break
        assert re.search(r"\[notify\.finished\][^\[]*desktop = false", open(cfg).read(), re.S), open(cfg).read()
        # Test row (two downs from Finished) sends through the normal path,
        # which is plainly reported off in this test environment.
        p.send("\x1b[B\x1b[B")
        p.drain(0.15)
        p.send("\r")
        assert p.wait_screen("Notifications are off", 3.0), p.screen_text()
        scr2 = p.screen_text()
        print("NOTIFICATIONS AFTER:\n" + scr2)
        assert "Needs you" in scr2 and "Test" in scr2, scr2
        p.send("\x1b")
        assert p.wait_gone_screen("Needs you", 3.0), p.screen_text()
        p.send("/quit\r")
        assert p.wait_exit(4.0) == 0
        p.close()
        print("PASS notifications-screen-keys-click-save-config-kept-comment-mode-test-row")


def test_config_warnings_start_headless_and_headless_docs(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        cfg = os.path.join(env["HOME"], ".config", "bloodrun", "config.toml")
        old = open(cfg).read()
        bad = (
            "# comment line\n"
            'mode = "ask"\n'
            'model = "x"\n'
            'mouse = "maybe"\n'
            "bad1 = 1\nbad2 = 1\nbad3 = 1\nbad4 = 1\nbad5 = 1\n\n"
            "[provider.local]\n"
            'wire = "anthropic-messages"\n'
            f'url = "http://127.0.0.1:{srv.port}"\n'
            'key = ""\n\n'
            "[cache]\n"
            "catalog = false\n"
        )
        open(cfg, "w").write(bad)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=100, rows=30)
        assert p.read_until("m1", 5.0), p.screen_text()
        assert p.wait_screen("unknown setting: model", 4.0), f"No start warning:\n{p.screen_text()}"
        scr = p.screen_text()
        left_warn = " ".join(" ".join(line.split("│")[0] for line in scr.splitlines()).split())
        print("START WARNINGS 100x30:\n" + scr)
        assert "config.toml line 3: unknown setting: model (did you mean provider.NAME.model?)" in left_warn, scr
        assert "config.toml line 4: bad value for mouse" in left_warn, scr
        assert "and 2 more" in left_warn, scr
        assert "bad4" not in left_warn and "bad5" not in left_warn, scr
        p.send("/quit\r")
        assert p.wait_exit(4.0) == 0
        p.close()

        # Headless -p prints the same capped lines on stderr.
        srv.set_script([("fast", reply("HEADLESS_WARN_OK", usage=(1000, 50)))])
        hp = subprocess.run([BIN, "-p", "hi", "--model", "local/m1"], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
        assert hp.returncode == 0, f"-p failed: rc={hp.returncode}\n{hp.stderr}"
        assert "HEADLESS_WARN_OK" in hp.stdout, hp.stdout
        assert "config.toml line 3: unknown setting: model (did you mean provider.NAME.model?)" in hp.stderr, hp.stderr
        assert "config.toml line 4: bad value for mouse" in hp.stderr, hp.stderr
        assert "and 2 more" in hp.stderr, hp.stderr
        assert "bad4" not in hp.stderr and "bad5" not in hp.stderr, hp.stderr
        err_lines = [ln for ln in hp.stderr.splitlines() if "config.toml line" in ln or "and " in ln]
        assert len(err_lines) == 6, f"expected 5 lines and a count, got {err_lines}"
        # bloodrun config check reports every problem with lines.
        cp = subprocess.run([BIN, "config", "check"], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
        assert cp.returncode == 1, cp.stdout
        assert "config.toml:3:" in cp.stdout and "unknown setting: model" in cp.stdout, cp.stdout
        assert "bad5" in cp.stdout, cp.stdout

        # Headless -p also provides the manual through the docs virtual files.
        open(cfg, "w").write(old)
        base = len(srv.seen)
        srv.set_script([
            ("fast", reply(calls=[("hd1", "read", {"path": "docs:mcp"})])),
            ("fast", reply("HEADLESS_MANUAL_OK", usage=(1000, 50))),
        ])
        hp2 = subprocess.run([BIN, "-p", "how do i add an mcp server", "--model", "local/m1"], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
        assert hp2.returncode == 0, f"-p manual read failed: {hp2.stderr}"
        assert "HEADLESS_MANUAL_OK" in hp2.stdout, hp2.stdout
        assert wait_seen(srv, base + 2, 5.0), "headless manual requests missing"
        first = srv.seen[base][1]
        second = srv.seen[base + 1][1]
        assert "built-in manual" in first and "docs:index" in first, f"headless prompt lacks manual line: {first[:1200]}"
        assert "# MCP" in second and "mcp_servers" in second, f"headless docs page not sent: {second[-1500:]}"
        print("PASS config-warnings-screen-and-headless-cap-lines-check-and-headless-manual-read")


def main():
    srv = LoopbackServer()
    only = sys.argv[2] if len(sys.argv) > 2 else ""
    tests = [
        ("test_main_flows", test_main_flows),
        ("test_first_run_and_api_key", test_first_run_and_api_key),
        ("test_provider_list", test_provider_list),
        ("test_cancel_during_tool_and_approval", test_cancel_during_tool_and_approval),
        ("test_copy_selected_text", test_copy_selected_text),
        ("test_chat_selection_highlights_and_copies_exact_cells", test_chat_selection_highlights_and_copies_exact_cells),
        ("test_summary_switch_failures", test_summary_switch_failures),
        ("test_api_key_cleanup", test_api_key_cleanup),
        ("test_reading_needs_no_question", test_reading_needs_no_question),
        ("test_resize_leaves_nothing_behind", test_resize_leaves_nothing_behind),
        ("test_chat_tabs", test_chat_tabs),
        ("test_clear_chat_and_small_first_message", test_clear_chat_and_small_first_message),
        ("test_cancelled_shown_after_reopening", test_cancelled_shown_after_reopening),
        ("test_hidden_banner_compact", test_hidden_banner_compact),
        ("test_queued_saved_and_restored", test_queued_saved_and_restored),
        ("test_queue_list_edit_remove_send", test_queue_list_edit_remove_send),
        ("test_denied_shown_once_in_order", test_denied_shown_once_in_order),
        ("test_cli_compat", test_cli_compat),
        ("test_skills_memory_prefix_stability", test_skills_memory_prefix_stability),
        ("test_skills_read_slash_and_memory_note", test_skills_read_slash_and_memory_note),
        ("test_memory_skip_warning_and_notify_config", test_memory_skip_warning_and_notify_config),
        ("test_first_run_custom_url_validation", test_first_run_custom_url_validation),
        ("test_first_run_pick_all_and_some", test_first_run_pick_all_and_some),
        ("test_first_run_wrong_key_and_no_list", test_first_run_wrong_key_and_no_list),
        ("test_models_change_later_and_switcher", test_models_change_later_and_switcher),
        ("test_next_start_uses_saved_provider", test_next_start_uses_saved_provider),
        ("test_new_key_for_saved_provider", test_new_key_for_saved_provider),
        ("test_two_providers_by_address", test_two_providers_by_address),
        ("test_approval_click_guard", test_approval_click_guard),
        ("test_markdown_composer_scrollbar_motion", test_markdown_composer_scrollbar_motion),
        ("test_context_size_from_model_list_reaches_session_switcher_context_and_next_start", test_context_size_from_model_list_reaches_session_switcher_context_and_next_start),
        ("test_all_models_switcher_survives_restart_and_refresh", test_all_models_switcher_survives_restart_and_refresh),
        ("test_skill_queued_shows_slash_and_sends_full_text_after_restart", test_skill_queued_shows_slash_and_sends_full_text_after_restart),
        ("test_agents_end_to_end_lead_two_workers_approval_and_quits", test_agents_end_to_end_lead_two_workers_approval_and_quits),
        ("test_ctrl_g_during_stream_and_approval_isolation", test_ctrl_g_during_stream_and_approval_isolation),
        ("test_account_signin_in_term_pane", test_account_signin_in_term_pane),
        ("test_folded_tools_short_cmds_and_blood_scrollbar", test_folded_tools_short_cmds_and_blood_scrollbar),
        ("test_wire_startup_status_demo_and_quit_during_status", test_wire_startup_status_demo_and_quit_during_status),
        ("test_wire_remove_account_off_ui_thread_and_quit", test_wire_remove_account_off_ui_thread_and_quit),
        ("test_wire_second_window_no_agents_tool_and_reopen_notice", test_wire_second_window_no_agents_tool_and_reopen_notice),
        ("test_wire_quit_keys_on_agents_and_accounts_screens", test_wire_quit_keys_on_agents_and_accounts_screens),
        ("test_question_always_edit_and_precheck", test_question_always_edit_and_precheck),
        ("test_todo_strip_and_env_prefix", test_todo_strip_and_env_prefix),
        ("test_undo_redo", test_undo_redo),
        ("test_undo_warns_not_undone_commands_and_redo", test_undo_warns_not_undone_commands_and_redo),
        ("test_undo_during_running_turn", test_undo_during_running_turn),
        ("test_empty_state_connect_and_slash_commands", test_empty_state_connect_and_slash_commands),
        ("test_thinking_picker_cycle_saved_refusal_and_headless", test_thinking_picker_cycle_saved_refusal_and_headless),
        ("test_prices_model_list_catalog_cost_and_omitted_unknown", test_prices_model_list_catalog_cost_and_omitted_unknown),
        ("test_chat_history_sessions", test_chat_history_sessions),
        ("test_chat_history_keeps_undo_and_todo", test_chat_history_keeps_undo_and_todo),
        ("test_chat_history_edges", test_chat_history_edges),
        ("test_at_bang_paste_and_attachments", test_at_bang_paste_and_attachments),
        ("test_drag_files_into_composer", test_drag_files_into_composer),
        ("test_clipboard_image_paste", test_clipboard_image_paste),
        ("test_mcp_screen_tool_and_always_allow", test_mcp_screen_tool_and_always_allow),
        ("test_mcp_empty_and_failed_screen", test_mcp_empty_and_failed_screen),
        ("test_mcp_idle_stop", test_mcp_idle_stop),
        ("test_plugin_approval_and_end_to_end", test_plugin_approval_and_end_to_end),
        ("test_plugin_changed_toggle_remove", test_plugin_changed_toggle_remove),
        ("test_plugin_hostile_hook_does_not_freeze", test_plugin_hostile_hook_does_not_freeze),
        ("test_own_commands_arguments_and_palette", test_own_commands_arguments_and_palette),
        ("test_plugins_screen_empty_broken_mouse_and_untrusted", test_plugins_screen_empty_broken_mouse_and_untrusted),
        ("test_web_search_and_fetch_rows", test_web_search_and_fetch_rows),
        ("test_saved_key_survives_restart", test_saved_key_survives_restart),
        ("test_env_key_fallback_typed_ref_and_damaged_keys", test_env_key_fallback_typed_ref_and_damaged_keys),
        ("test_question_tool_flow_and_copy", test_question_tool_flow_and_copy),
        ("test_one_shot_reads_piped_text", test_one_shot_reads_piped_text),
        ("test_command_line_options", test_command_line_options),
        ("test_trust_only_what_was_shown", test_trust_only_what_was_shown),
        ("test_colors_follow_the_terminal", test_colors_follow_the_terminal),
        ("test_question_wide_headless_and_old_session", test_question_wide_headless_and_old_session),
        ("test_question_cancel_quit_new", test_question_cancel_quit_new),
        ("test_help_manual_and_model_reads_docs", test_help_manual_and_model_reads_docs),
        ("test_notifications_screen_saves_config", test_notifications_screen_saves_config),
        ("test_config_warnings_start_headless_and_headless_docs", test_config_warnings_start_headless_and_headless_docs),
    ]
    try:
        failed = []
        for name, fn in tests:
            if only and only not in name:
                continue
            try:
                fn(srv)
            except Exception:
                # Run the rest too, so one run shows everything that is wrong.
                failed.append(name)
                print(f"FAIL {name}\n{traceback.format_exc()}", flush=True)
        if failed:
            print("FAILED: " + ", ".join(failed))
            sys.exit(1)
    finally:
        srv.close()
    print("ALL APP UI PTY TESTS PASSED")


if __name__ == "__main__":
    main()
