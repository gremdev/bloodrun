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
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import traceback
import unicodedata
import urllib.request

if len(sys.argv) < 2:
    print("usage: ui_pty_test.py /path/to/bloodrun-bin", file=sys.stderr)
    sys.exit(2)

BIN = os.path.abspath(sys.argv[1])
# No test may ask the real server for updates; the update test turns it on again.
os.environ["BLOODRUN_UPDATE_CHECK"] = "off"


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
            elif code in (38, 58) and i + 1 < len(parts):
                if parts[i + 1] == 5 and i + 2 < len(parts):
                    i += 2
                elif parts[i + 1] == 2 and i + 4 < len(parts):
                    i += 4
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
    def __init__(self, args, env, cwd=None, cols=110, rows=32, program=BIN):
        self.master, self.slave = pty.openpty()
        fcntl.ioctl(self.slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        self.proc = subprocess.Popen(
            [program] + args,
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
        self.marks = {}
        self.screen = Screen(cols, rows)

    def resize(self, cols, rows):
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        self.screen = Screen(cols, rows)
        os.killpg(self.proc.pid, signal.SIGWINCH)

    def _feed(self, data):
        self.buf += data
        self.screen.feed(data)

    def screen_text(self):
        return self.screen.text()

    def mouse_click(self, col, row):
        self.send(f"\x1b[<0;{col + 1};{row + 1}M\x1b[<0;{col + 1};{row + 1}m")

    def settle(self, quiet=0.05, limit=0.3):
        """Read the rest of a screen that is still being drawn."""
        end = time.monotonic() + limit
        while time.monotonic() < end:
            size = len(self.buf)
            self.drain(quiet)
            if len(self.buf) == size:
                break

    def wait_screen(self, needle, timeout=5.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if needle in self.screen_text():
                self.settle()
                return True
            self.drain(0.03)
        return needle in self.screen_text()

    def wait_gone_screen(self, needle, timeout=5.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if needle not in self.screen_text():
                self.settle()
                return True
            self.drain(0.03)
        return needle not in self.screen_text()

    def text(self):
        return strip_ansi(self.buf)

    def read_until(self, needle, timeout=10.0, start_pos=0):
        """Wait for text written after start_pos. The app sends only the cells that
        changed, so text that is new on the screen counts too, in one piece or not."""
        before = self.marks.get(start_pos, "").count(needle)

        def found():
            return needle in strip_ansi(self.buf[start_pos:]) or self.screen_text().count(needle) > before

        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if found():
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
        return found()

    def mark(self):
        self.marks[len(self.buf)] = self.screen_text()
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
        # Let the app write its last log line before the folder is removed.
        try:
            self.proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5.0)


def sse(event_type, **fields):
    payload = dict(type=event_type, **fields)
    return f"event: {event_type}\ndata: {json.dumps(payload)}\n\n".encode("utf-8")


def reply_openai(text=None, calls=(), usage=(100, 10)):
    out = ""
    if text:
        out += "data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}) + "\n\n"
    for i, (cid, name, args) in enumerate(calls):
        delta = {"tool_calls": [{"index": i, "id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}
        out += "data: " + json.dumps({"choices": [{"index": 0, "delta": delta, "finish_reason": None}]}) + "\n\n"
    finish = "tool_calls" if calls else "stop"
    out += "data: " + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}) + "\n\n"
    out += "data: " + json.dumps({"choices": [], "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1], "total_tokens": usage[0] + usage[1]}}) + "\n\n"
    out += "data: [DONE]\n\n"
    return out


def reply_responses(text=None, calls=(), usage=(100, 10)):
    events = []
    seq = 0

    def add(ev):
        nonlocal seq
        ev["sequence_number"] = seq
        seq += 1
        events.append(ev)

    add({"type": "response.created", "response": {"id": "resp_fake", "status": "in_progress", "usage": None}})
    idx = 0
    if text:
        add({"type": "response.output_item.added", "output_index": idx, "item": {"id": "msg_fake", "type": "message", "role": "assistant", "status": "in_progress", "content": []}})
        add({"type": "response.content_part.added", "item_id": "msg_fake", "output_index": idx, "content_index": 0, "part": {"type": "output_text", "text": "", "annotations": []}})
        add({"type": "response.output_text.delta", "item_id": "msg_fake", "output_index": idx, "content_index": 0, "delta": text})
        add({"type": "response.output_text.done", "item_id": "msg_fake", "output_index": idx, "content_index": 0, "text": text})
        add({"type": "response.output_item.done", "output_index": idx, "item": {"id": "msg_fake", "type": "message", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": text, "annotations": []}]}})
        idx += 1
    for i, (cid, name, args) in enumerate(calls):
        item = {"id": f"fc_fake_{i}", "type": "function_call", "call_id": cid, "name": name, "arguments": json.dumps(args), "status": "completed"}
        add({"type": "response.output_item.added", "output_index": idx, "item": {"id": f"fc_fake_{i}", "type": "function_call", "call_id": cid, "name": name, "arguments": ""}})
        add({"type": "response.function_call_arguments.delta", "item_id": f"fc_fake_{i}", "output_index": idx, "delta": json.dumps(args)})
        add({"type": "response.output_item.done", "output_index": idx, "item": item})
        idx += 1
    add({"type": "response.completed", "response": {"id": "resp_fake", "status": "completed", "incomplete_details": None, "usage": {"input_tokens": usage[0], "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}, "output_tokens": usage[1], "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": usage[0] + usage[1]}}})
    return "".join("data: " + json.dumps(e) + "\n\n" for e in events)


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


TITLE_REQUEST = "Write a concise 3-6 word title for this coding chat."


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
                text = raw.decode("utf-8", "replace")
                with srv_self.lock:
                    if TITLE_REQUEST in text:
                        # Naming a chat runs beside the turn; keep it out of the script.
                        item = ("fast", reply(""))
                    else:
                        srv_self.seen.append((auth, text))
                        item = srv_self.queue.pop(0) if srv_self.queue else ("fast", reply("ok"))
                kind, payload = item
                if kind == "hold":
                    payload[0].wait(timeout=payload[2] if len(payload) > 2 else 15.0)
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



class RouteServer:
    """Loopback provider server that routes each request by its JSON body."""

    def __init__(self, handler):
        self.handler = handler
        self.lock = threading.Lock()
        self.seen = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode("utf-8", "replace")
                try:
                    body = json.loads(raw)
                except Exception:
                    body = {}
                with outer.lock:
                    outer.seen.append((raw, body))
                status, data = outer.handler(body)
                if isinstance(data, str):
                    data = data.encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "text/event-stream" if status == 200 else "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    self.wfile.flush()
                except OSError:
                    pass

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()


def _sub_body_user_text(body):
    return json.dumps(body.get("messages", []))


def _sub_tool_names(body):
    return [t.get("name") for t in body.get("tools", [])]


def _any_tool_names(body):
    out = []
    for t in body.get("tools", []):
        if "function" in t:
            out.append(t["function"].get("name"))
        else:
            out.append(t.get("name"))
    return out


def _is_agent_request(body):
    return "agent" in _any_tool_names(body)


def _main_or_sub(body):
    if TITLE_REQUEST in (body.get("system") or ""):
        return "title"
    return "main" if _is_agent_request(body) else "sub"


def _routed_reply(text=None, calls=(), usage=(100, 10), cost=None):
    return 200, reply(text, calls=calls, usage=usage, cost=cost)


def _is_subagent_request(body, markers):
    msgs = body.get("messages", [])
    if len(msgs) != 1 or msgs[0].get("role") != "user":
        return False
    content = msgs[0].get("content", [])
    if not content:
        return False
    txt = content[0].get("text", "")
    return txt in markers

def _init_git_project(proj):
    subprocess.run(["git", "init", "-q", "-b", "main", proj], env=dict(os.environ), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)


def _commit_all(proj):
    who = ["git", "-C", proj, "-c", "user.name=t", "-c", "user.email=t@example.test"]
    subprocess.run(who + ["add", "-A"], check=True, capture_output=True, timeout=15)
    subprocess.run(who + ["commit", "-qm", "start"], check=True, capture_output=True, timeout=15)


def answer_trust(p, key="\x1b"):
    """A folder with files of its own asks first. Esc leaves it unanswered."""
    assert p.wait_screen("Do you trust this folder?", 8.0), p.screen_text()
    p.send(key)
    assert p.wait_gone_screen("Do you trust this folder?", 5.0), p.screen_text()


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


def press_stop(p):
    """Esc twice: the first press asks, the second one stops."""
    p.send("\x1b")
    p.drain(0.15)
    p.send("\x1b")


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


def open_finished_agents(p):
    """Open the details above the message box and unfold the finished agents."""
    p.send("\x12")
    assert p.wait_screen(" finished", 3.0) and p.wait_screen("close ^r", 3.0), p.screen_text()
    fold = None
    for i, line in enumerate(p.screen.lines()):
        if "▸" in line and line.rstrip().endswith("finished"):
            fold = (i, line.index("finished"))
    assert fold is not None, p.screen_text()
    p.mouse_click(fold[1], fold[0])


def test_hover_follows_mouse(srv):
    """Mouse moves change the hovered row without a click, and moves inside one row write nothing."""
    def move(col, row):
        return f"\x1b[<35;{col + 1};{row + 1}M"

    def find_row(p, needle, pred=None):
        for i, line in enumerate(p.screen.lines()):
            if needle in line and (pred is None or pred(line)):
                return i, line.index(needle)
        raise AssertionError(f"Could not find {needle!r}:\n{p.screen_text()}")

    def move_and_bytes(p, col, row, wait=0.3):
        m = p.mark()
        p.send(move(col, row))
        p.drain(wait)
        return bytes(p.buf[m:])

    hover = b"48;2;35;26;29"
    old_file_hover = b"48;2;35;41;48"
    normal = b"48;2;10;10;10"

    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        env["COLORTERM"] = "truecolor"
        env.pop("NO_COLOR", None)
        # Allow the read tool so only the agents tool asks for approval.
        cfg_path = os.path.join(env["XDG_CONFIG_HOME"], "bloodrun", "config.toml")
        with open(cfg_path, "a") as f:
            f.write('\n[permissions]\nallow = ["read(*)"]\n')
        _install_fake_orch_connector(env["XDG_CONFIG_HOME"], BIN, cid="fake-w")
        open(os.path.join(proj, "hover_file.txt"), "w").write("hover file content\n")
        srv.set_script([
            ("fast", reply(calls=[
                ("rf1", "read", {"path": "hover_file.txt"}),
                ("ag1", "agents", {"command": "task start --agent fake-w --id w1 --read-only", "text": "MODE:sleep"}),
            ])),
            ("fast", reply("HOVER_READY")),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=120, rows=36)
        try:
            assert p.wait_screen("m1", 6.0), p.screen_text()
            p.send("show tools\r")
            assert p.wait_screen("command: task start --agent fake-w --id w1", 8.0), p.screen_text()
            time.sleep(0.4)
            p.send("y\r")
            assert p.wait_screen("HOVER_READY", 10.0), p.screen_text()
            assert p.wait_screen("fake-w", 5.0), p.screen_text()
            p.drain(0.3)

            # Moving onto the tool row paints it in pal.hover, even with no click.
            trow, tcol = find_row(p, "hover_file.txt")
            read_col = p.screen.lines()[trow].index("read")
            out = move_and_bytes(p, read_col, trow)
            assert hover in out, (out, p.screen_text())
            # Moving inside the same row writes nothing at all.
            m = p.mark()
            p.send(move(read_col + 1, trow))
            p.drain(0.35)
            assert len(p.buf) == m, p.buf[m:]

            # The hovered row is one even colour, including the file name.
            out = move_and_bytes(p, tcol + 2, trow)
            assert old_file_hover not in out, (out, p.screen_text())
            assert all(c != ("rgb", 35, 41, 48) for c in p.screen.bg[trow]), p.screen.bg[trow]
            assert p.screen.bg[trow][tcol + 2] == ("rgb", 35, 26, 29), p.screen.bg[trow][tcol + 2]
            # Moving inside the file name writes nothing either.
            m = p.mark()
            p.send(move(tcol + 4, trow))
            p.drain(0.35)
            assert len(p.buf) == m, p.buf[m:]
            # Moving away clears the hover row and the file name.
            out = move_and_bytes(p, 5, 1)
            assert normal in out, out
            assert p.screen.bg[trow][tcol + 2] != ("rgb", 35, 26, 29), p.screen.bg[trow][tcol + 2]

            # The Chats button follows the mouse and clears when it leaves.
            chat_row, chat_col = p.screen.find("Chats")
            out = move_and_bytes(p, chat_col + 1, chat_row)
            assert hover in out, (out, p.screen_text())
            out = move_and_bytes(p, 5, 1)
            assert normal in out, (out, p.screen_text())
            assert p.screen.bg[chat_row][chat_col + 1] != ("rgb", 35, 26, 29), p.screen.bg[chat_row][chat_col + 1]

            # So does the button next to it.
            new_row, new_col = p.screen.find("+ New")
            out = move_and_bytes(p, new_col + 1, new_row)
            assert hover in out, (out, p.screen_text())
            move_and_bytes(p, 5, 1)
            assert p.screen.bg[new_row][new_col + 1] != ("rgb", 35, 26, 29), p.screen.bg[new_row][new_col + 1]

            # An agent's row in the details above the message box follows the mouse too.
            p.send("\x12")
            assert p.wait_screen("close ^r", 3.0), p.screen_text()
            p.drain(0.2)
            prow, pcol = find_row(p, "● w1")
            out = move_and_bytes(p, pcol + 1, prow)
            assert hover in out, (out, p.screen_text())
            out = move_and_bytes(p, 5, 1)
            assert b"48;2;20;17;19" in out or b"48;2;14;12;13" in out or normal in out, (out, p.screen_text())
            assert p.screen.bg[prow][pcol + 1] != ("rgb", 35, 26, 29), p.screen.bg[prow][pcol + 1]
            p.send("\x12")
            assert p.wait_screen("open ^r", 3.0), p.screen_text()

            # A click leaves no hover colour behind after the pointer moves away.
            trow, tcol = find_row(p, "hover_file.txt")
            read_col = p.screen.lines()[trow].index("read")
            out = move_and_bytes(p, read_col, trow)
            assert hover in out, (out, p.screen_text())
            p.mouse_click(read_col, trow)
            p.drain(0.35)
            out = move_and_bytes(p, 5, 1)
            assert hover not in out, (out, p.screen_text())
            assert all(c != ("rgb", 35, 41, 48) for c in p.screen.bg[trow]), p.screen.bg[trow]
            assert p.screen.bg[trow][read_col] != ("rgb", 35, 26, 29), p.screen.bg[trow][read_col]
        finally:
            if p.proc.poll() is None:
                p.send("/exit\r")
                try:
                    p.wait_exit(5.0)
                except Exception:
                    p.proc.kill()
                    p.proc.wait(timeout=5)
            p.close()
    print("PASS hover-follows-mouse")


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
        # the question comes first even when a provider is configured
        assert p.wait_screen("Do you trust this folder?", 8.0), p.screen_text()
        assert "AGENTS.md" in p.screen_text() and ".bloodrun/config.toml" in p.screen_text(), p.screen_text()
        print("PASS 13-untrusted-folder-question")
        answer_trust(p)
        assert p.wait_screen("not trusted", 5.0), p.screen_text()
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
        assert p.read_until("Context & Prompt Cache", 5.0, start_pos=m), f"/context failed:\n{p.text()[-600:]}"
        assert p.wait_screen("Keep:", 3.0), f"/context did not finish drawing:\n{p.screen_text()}"
        ctx_screen = p.screen_text()
        assert "not counted" not in ctx_screen and re.search(r"Tools\s+pinned\s+~\d", ctx_screen), f"Expected counted tools:\n{ctx_screen}"
        assert "4k" not in ctx_screen and "4.2k" not in ctx_screen, f"Conversation tokens summed instead of current:\n{ctx_screen}"
        assert "1k of 100k tokens in use" in ctx_screen, f"Context used should be current 1k, not 0:\n{ctx_screen}"
        assert "0 of" not in ctx_screen and "0 used" not in ctx_screen, f"Context showed zero:\n{ctx_screen}"
        assert re.search(r"System\s+pinned\s+~\d", ctx_screen) and re.search(r"Conversation\s+compactable\s+~\d", ctx_screen), f"Estimated parts must be approximate:\n{ctx_screen}"
        assert "limit from your setting" in ctx_screen, f"Expected where the limit comes from:\n{ctx_screen}"
        print("PASS 9-context-current-size-and-unknowns + 12-slash-batch")
        p.send("\x1b")
        assert p.wait_gone_screen("Context & Prompt Cache", 3.0), p.screen_text()
        # palette path opens the same real context numbers.
        p.send("\x0b")
        assert p.wait_screen("Type a command", 3.0), f"Palette did not open:\n{p.screen_text()}"
        p.send("context")
        p.drain(0.1)
        p.send("\r")
        assert p.wait_screen("Context & Prompt Cache", 3.0), f"Palette context did not open:\n{p.screen_text()}"
        p.drain(0.25)
        pal_ctx = p.screen_text()
        assert "1k of 100k tokens in use" in pal_ctx and "0 of" not in pal_ctx and re.search(r"System\s+pinned\s+~\d", pal_ctx), f"Palette context wrong:\n{pal_ctx}"
        print("PASS 15-context-from-palette")
        p.send("\x1b")
        assert p.wait_gone_screen("Context & Prompt Cache", 3.0), p.screen_text()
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
        p.send("\x1b[Z")
        assert p.wait_screen("Auto ▾", 5.0) or p.wait_screen("auto ", 2.0), p.screen_text()
        gate.set()
        assert p.read_until("MODE_DONE", 10.0, start_pos=m), p.screen_text()
        assert open(os.path.join(proj, "new.txt")).read() == "hello"
        assert "Write new.txt?" not in strip_ansi(p.buf[m:])
        print("PASS 3-mode-applies-at-the-next-call")

        # a no that was given stays a no, however soon the mode changes after it
        p.send("\x1b[Z\x1b[Z")
        assert p.wait_screen("Ask ▾", 5.0) or p.wait_screen("ask ", 2.0), p.screen_text()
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
            p.send("\x1b[Z")
            assert p.read_until(f"RACE{i}_DONE", 10.0, start_pos=m), p.screen_text()
            assert not os.path.exists(os.path.join(proj, f"raced{i}.txt"))
            p.send("\x1b[Z\x1b[Z")
            assert p.wait_screen("Ask ▾", 5.0) or p.wait_screen("ask ", 2.0), p.screen_text()
        p.send("\x1b[Z")
        assert p.wait_screen("Auto ▾", 5.0) or p.wait_screen("auto ", 2.0), p.screen_text()
        print("PASS 3-a-no-stays-a-no")

        # full auto: the warning first (Cancel preselected, Enter alone cancels),
        # then Turn on full auto lets commands run without any question.
        srv.set_script([
            ("fast", reply(calls=[("call_0", "shell", {"command": "echo $(echo ONE) > one.txt"})])),
            ("fast", reply("CANCELLED_FULL_DONE")),
        ])
        m = p.mark()
        p.send("go\r")
        assert p.wait_screen("Run this command?", 8.0), p.screen_text()
        p.send("\x1b[Z")
        assert p.wait_screen("Full auto is dangerous", 5.0), p.screen_text()
        scr_w = " ".join(p.screen_text().split())
        assert "That includes your saved" in scr_w, p.screen_text()
        assert "API keys and Bloodrun's settings." in scr_w, p.screen_text()
        assert "Use it only on work you can restore." in scr_w, p.screen_text()
        assert "Turn on full auto" in scr_w and "Cancel" in scr_w, p.screen_text()
        assert not os.path.exists(os.path.join(proj, "one.txt"))
        # Enter alone picks Cancel: the mode and the waiting question stay as they were.
        p.send("\r")
        assert p.wait_gone_screen("Full auto is dangerous", 5.0), p.screen_text()
        assert "Auto ▾" in p.screen_text() or "auto " in p.screen_text(), p.screen_text()
        assert "Run this command?" in p.screen_text(), p.screen_text()
        time.sleep(0.35)
        p.send("n\r")
        assert p.read_until("CANCELLED_FULL_DONE", 10.0, start_pos=m), p.screen_text()
        assert not os.path.exists(os.path.join(proj, "one.txt"))
        # Now switch on purpose: Tab shows the warning, Right moves to Turn on, Enter turns it on.
        srv.set_script([
            ("fast", reply(calls=[("call_0", "shell", {"command": "echo $(echo ONE) > one.txt"})])),
            ("fast", reply(calls=[("call_1", "shell", {"command": "echo $(echo TWO) > two.txt"})])),
            ("fast", reply(calls=[("call_2", "shell", {"command": "echo x > .bloodrun/config.toml"})])),
            ("fast", reply("FULL_AUTO_RAN_DONE")),
        ])
        m = p.mark()
        p.send("\x1b[Z")
        assert p.wait_screen("Full auto is dangerous", 5.0), p.screen_text()
        p.send("\x1b[C")
        time.sleep(0.25)
        p.send("\r")
        assert p.wait_gone_screen("Full auto is dangerous", 5.0), p.screen_text()
        assert "Full ▾" in p.screen_text() or "! full" in p.screen_text(), p.screen_text()
        p.send("go again\r")
        assert p.read_until("FULL_AUTO_RAN_DONE", 10.0, start_pos=m), p.screen_text()
        assert open(os.path.join(proj, "one.txt")).read() == "ONE\n"
        assert open(os.path.join(proj, "two.txt")).read() == "TWO\n"
        assert open(os.path.join(proj, ".bloodrun/config.toml")).read() == "x\n"
        assert "Run this command?" not in strip_ansi(p.buf[m:]), p.screen_text()
        p.send("\x1b[Z")
        assert p.wait_screen("Ask ▾", 5.0) or p.wait_screen("ask ", 2.0), p.screen_text()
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
        p2 = PtyProc(["--session", sid, "--model", "local/m1"], env, cwd=proj, cols=110, rows=32)
        answer_trust(p2)
        assert p2.read_until("m1", 5.0), f"Resume failed:\n{p2.screen_text()}"
        p2.send("/context\r")
        assert p2.wait_screen("Context & Prompt Cache", 5.0), f"Resume context failed:\n{p2.screen_text()}"
        p2.drain(0.3)
        rctx = p2.screen_text()
        assert "0 of" not in rctx and "0 used" not in rctx, f"Resume context zero:\n{rctx}"
        assert re.search(r"System\s+pinned\s+~\d", rctx) and re.search(r"Conversation\s+compactable\s+~\d", rctx), f"Resume context not approximate:\n{rctx}"
        assert "history" in rctx.lower() or "Prompt cache" in rctx
        p2.send("\x1b")
        assert p2.wait_gone_screen("Context & Prompt Cache", 3.0), p2.screen_text()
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
        answer_trust(p)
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
        assert p.wait_screen("Name this provider", 4.0), p.screen_text()
        assert "127.0.0.1:" in p.screen_text(), p.screen_text()
        p.send("\r")
        assert p.wait_screen("Enter API key for", 4.0), p.screen_text()
        assert ("Address  " + addr) in p.screen_text(), p.screen_text()
        # The address is plain text, not a field: paste goes to the key.
        p.send("\x1b[200~sk-test-secret-999\x1b[201~\r")
        assert p.wait_screen("Pick models at 127.0.0.1", 5.0), p.screen_text()
        assert p.wait_screen("my-live-model", 5.0), p.screen_text()
        p.send(" ")
        assert p.wait_screen("[x]", 2.0), p.screen_text()
        p.send("\r")
        assert p.wait_screen("Ready: my-live-model at 127.0.0.1", 6.0), f"Provider configure failed:\n{p.screen_text()}"
        assert "Saved" in p.screen_text(), p.screen_text()
        assert "Key saved in " in p.screen_text(), p.screen_text()
        squash = "".join(ch for ch in p.screen_text() if not ch.isspace() and ch not in "│┃")
        assert "keys.json,readableonlybyyou." in squash, p.screen_text()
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
        assert p.wait_screen("some-model", 3.0), p.screen_text()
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
        press_stop(p)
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
        press_stop(p)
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

    def scroll_into_view(p, needle):
        for _ in range(8):
            if needle in p.screen_text():
                return True
            p.send("\x1b[5~")  # PageUp
            p.drain(0.15)
        return needle in p.screen_text()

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
        assert scroll_into_view(p, "COPYME_ONE"), p.screen_text()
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
                if bg in (("rgb", 90, 34, 54), ("rgb", 38, 79, 120)) or p.screen.rev[r][c]:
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
        # Scroll down 1 notch to bring the code block into view.
        p.send("\x1b[<65;20;10M")
        p.drain(0.15)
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
        assert p.wait_screen("Switch Model", 4.0), p.screen_text()
        p.send("m2\r")
        assert p.wait_screen("summarized first", 4.0), p.screen_text()
        before = len(srv.seen)
        p.send("y\r")
        assert wait_seen(srv, before + 1, 5.0, p), "summary request did not arrive"
        press_stop(p)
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
        assert p.wait_screen("Switch Model", 4.0)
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
        assert p.wait_screen("Switch Model", 4.0)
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
        assert p.wait_screen("Name this provider", 4.0), p.screen_text()
        p.send("\r")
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
        # Includes computer tool (~900 B on macOS) and built-in bloodrun-help line (~105 B).
        assert len(body) < 9000, (len(body), body)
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
        assert p.wait_screen("Alpha", 5.0), p.screen_text()
        p.close()


def click_text(p, label):
    pos = p.screen.find(label)
    assert pos is not None, p.screen_text()
    row, col = pos
    p.mouse_click(col, row)


def test_chat_header(srv):
    """New replaces the visible chat, and Chats switches through history."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, _ = make_env(td, srv.port, with_provider=True)
        srv.set_script([
            ("fast", reply("FIRST_REPLY")),
            ("fast", reply("SECOND_REPLY")),
            ("fast", reply("BACK_REPLY")),
        ])
        base = len(srv.seen)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=120, rows=30)
        assert p.wait_screen("+ New", 5.0), p.screen_text()
        p.send("alpha topic\r")
        assert p.wait_screen("FIRST_REPLY", 10.0), p.screen_text()
        p.drain(0.3)
        click_text(p, "+ New")
        assert p.wait_gone_screen("FIRST_REPLY", 5.0), p.screen_text()
        p.send("beta topic\r")
        assert p.wait_screen("SECOND_REPLY", 10.0), p.screen_text()
        p.drain(0.3)
        header = next(line for line in p.screen.lines() if "BLOODRUN" in line)
        assert "beta topic" in header and "alpha topic" not in header, p.screen_text()
        p.send("draft for beta")
        click_text(p, "Chats")
        assert p.wait_screen("Chat history", 5.0), p.screen_text()
        p.send("alpha topic\r")
        assert p.wait_screen("FIRST_REPLY", 5.0), p.screen_text()
        assert "SECOND_REPLY" not in p.screen_text(), p.screen_text()
        p.send("more\r")
        assert p.wait_screen("BACK_REPLY", 10.0), p.screen_text()
        assert p.wait_screen("● ready", 5.0), p.screen_text()
        body = srv.seen[base + 2][1]
        assert "alpha topic" in body and "beta topic" not in body, body
        click_text(p, "Chats")
        assert p.wait_screen("Chat history", 5.0), p.screen_text()
        p.send("beta topic\r")
        assert p.wait_screen("draft for beta", 5.0), p.screen_text()
        assert "SECOND_REPLY" in p.screen_text(), p.screen_text()
        p.close()
    print("PASS chat-header")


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
            assert p.wait_screen("Message Bloodrun", 5.0), p.screen_text()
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
        press_stop(p)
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
                assert p.wait_screen(t, 4.0) and (cols < 100 or p.wait_screen("Waiting to be read", 4.0)), p.screen_text()
            print(p.screen_text())
            # up goes to the last one, up again to the third; delete removes it
            p.send("\x1b[A")
            assert p.wait_screen("❯ 4 delta task", 4.0), p.screen_text()
            p.send("\x1b[A")
            assert p.wait_screen("❯ 3 gamma task", 4.0), p.screen_text()
            p.send("\x7f")
            assert p.wait_gone_screen("gamma task", 4.0), p.screen_text()
            # edit the second one: it leaves the list, then goes back to its place
            p.send("\x1b[A")
            assert p.wait_screen("❯ 2 beta task", 4.0), p.screen_text()
            p.send("\r")
            assert p.wait_screen("enter to save", 4.0), p.screen_text()
            p.send(" changed\r")
            assert p.wait_screen("beta task changed", 4.0), p.screen_text()
            scr = p.screen_text()
            assert scr.index("alpha task") < scr.index("beta task changed"), scr
            # give up an edit: the old text is back
            p.send("\x1b[A")
            assert p.wait_screen("❯ 3 delta task", 4.0), p.screen_text()
            p.send("\r")
            assert p.wait_screen("enter to save", 4.0), p.screen_text()
            p.send("XYZ")
            assert p.wait_screen("delta taskXYZ", 4.0), p.screen_text()
            p.send("\x1b")
            assert p.wait_gone_screen("XYZ", 4.0) and p.wait_screen("delta task", 4.0), p.screen_text()
            # send the last one now: it goes first, the others follow
            p.send("\x1b[A")
            assert p.wait_screen("❯ 3 delta task", 4.0), p.screen_text()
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
        answer_trust(p)
        assert p.read_until("m1", 5.0), p.screen_text()
        assert p.wait_screen("not trusted", 5.0), p.screen_text()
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
        assert p.wait_screen("Do you trust this folder?", 4.0), p.screen_text()
        p.send("y")
        assert p.wait_gone_screen("Do you trust this folder?", 3.0), p.screen_text()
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
        assert p.wait_screen("Switch Model", 4.0), p.screen_text()
        p.send("m2\r")
        assert p.wait_screen("switched model to local/m2", 5.0), p.screen_text()
        m = p.mark()
        p.send("on m2\r")
        assert p.read_until("M2_REPLY", 8.0, start_pos=m), p.screen_text()
        assert wait_seen(srv, base + 3, 5.0, p)
        assert _prefix_bytes(srv.seen[base + 2][1]) == prefix1, "Model switch changed the frozen prefix"
        p.send("\x0c")
        assert p.wait_screen("Switch Model", 4.0), p.screen_text()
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
        p2.send("us-skill")
        assert p2.wait_screen("User skill one.", 3.0), f"Saved skill missing in palette:\n{p2.screen_text()}"
        p2.send("\x1b")
        assert p2.wait_gone_screen("Command Palette", 3.0), p2.screen_text()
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
        p.drain(0.2)
        if "/deploy" in p.screen_text():
            p.send("\r")
        assert p.read_until("SLASH_SKILL_DONE", 10.0, start_pos=m), f"Slash skill failed:\n{p.screen_text()}"
        assert wait_seen(srv, base + 3, 5.0, p)
        req3 = srv.seen[base + 2][1]
        assert "Skill" in req3 and "Deploy body: run the deploy steps." in req3, "slash skill did not send skill body"
        print("PASS 18b-slash-skill-runs")

        # Palette lists the skill name and description.
        p.send("\x0b")
        assert p.wait_screen("Type a command", 4.0), p.screen_text()
        p.send("deploy")
        assert p.wait_screen("Deploy things safely.", 3.0), f"Skill missing from palette:\n{p.screen_text()}"
        p.send("\x1b")
        assert p.wait_gone_screen("Command Palette", 3.0), p.screen_text()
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
        assert p.wait_screen("Name this provider", 4.0), p.screen_text()
        p.send("\r")
        assert p.wait_screen("Pick models at 127.0.0.1", 6.0), p.screen_text()
        p.send(" \r")
        assert p.wait_screen("Ready: local-m at Local.", 6.0), p.screen_text()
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
        # The box can arrive in two parts, so wait for its last row too.
        assert p.wait_screen("Allow  y", 2.0), p.screen_text()
        # The box says where the command starts; the last folder name always shows.
        assert any("Run this command?" in l or l.lstrip("│ ").startswith("in ") for l in p.screen_text().splitlines()
                   if "/" + os.path.basename(proj) in l), f"No folder in the question:\n{p.screen_text()}"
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
            assert p.wait_screen("attach a file or skill", 4.0), f"Welcome missing on {tag}:\n{p.screen_text()}"
            empty_scr = p.screen_text()
            assert "BLOODRUN" in empty_scr and "attach a file or skill" in empty_scr, f"Welcome missing on {tag}:\n{empty_scr}"
            # Send prompt and wait for Markdown reply.
            m = p.mark()
            p.send("show md\r")
            assert p.read_until("alice", 10.0, start_pos=m), f"Markdown reply missing on {tag}:\n{p.screen_text()}"
            # Wait for the turn to finish so the live line clears before checking idle output.
            assert p.wait_gone_screen("press esc twice to stop", 5.0), f"Live line stuck on {tag}:\n{p.screen_text()}"
            p.drain(0.25)
            scr = p.screen_text()
            if rows >= 30:
                assert "Heading One" in scr, f"Heading missing on {tag}:\n{scr}"
            else:
                # On 80x24 with a taller composer the end of the answer fills the screen;
                # scroll up once to see the start and check both parts.
                p.send("\x1b[5~")  # PageUp
                time.sleep(0.15)
                p.drain(0.25)
                top_scr = p.screen_text()
                assert "Heading One" in top_scr, f"Heading missing after scroll on {tag}:\n{top_scr}"
                scr = scr + "\n" + top_scr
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
        lines = p.screen_text().splitlines()
        assert any("new session" in l for l in lines[:4]) and "First run setup" not in p.screen_text(), p.screen_text()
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
        assert p.wait_screen("64k", 5.0), p.screen_text()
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
        assert p.wait_screen("Switch Model", 4.0), p.screen_text()
        scr = p.screen_text()
        assert "m-one" in scr and "m-two" in scr and "Add or edit providers" in scr, scr
        assert "__add_provider__" not in scr, scr
        p.send("\x01")  # ctrl+a, always shown at the bottom
        assert p.wait_screen("Choose the models shown by /model", 4.0), p.screen_text()
        p.send("\x1b")
        assert p.wait_gone_screen("Choose the models shown by /model", 3.0), p.screen_text()
        p.drain(1.5)  # an Esc right after a closed popup does not count
        p.send("\x0c")
        assert p.wait_screen("Switch Model", 4.0), p.screen_text()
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
        assert p.wait_screen("Refresh", 4.0), p.screen_text()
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
            assert p.wait_screen("Name this provider", 4.0), p.screen_text()
            p.send("\r")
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
        assert p.wait_screen("Switch Model", 4.0), p.screen_text()
        scr = p.screen_text()
        assert f"localhost:{srv.port}" in scr and f"127.0.0.1:{srv.port}" in scr, scr
        assert scr.count("same-model") >= 2, scr
        assert "custom-1" not in scr and f"Active: localhost:{srv.port}/same-model" in scr, scr
        p.close()
        cfg = open(_cfg_path(env)).read()
        assert "[provider.custom]" in cfg and "[provider.custom-2]" in cfg, cfg
        keys = json.load(open(os.path.join(data_dir, "keys.json")))
        assert keys["custom"] == "sk-first-key-1" and keys["custom-2"] == "sk-second-key-2"
    print("PASS two-providers-by-address")


def test_provider_name_setup_and_rename_old_chat(srv):
    """A typed name is shown everywhere; rename keeps the key, models and old chat."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=False)
        srv.set_models(["m-one"])
        srv.set_script([("fast", reply("NAMED_OK")), ("fast", reply("OLD_CHAT_OK"))])
        p = PtyProc([], env, cwd=proj, cols=132, rows=32)
        open_connect(p)
        p.send("3")
        assert p.wait_screen("Add any other address", 4.0), p.screen_text()
        p.send("\t")
        assert p.wait_screen("Format: Anthropic", 3.0), p.screen_text()
        addr = f"http://127.0.0.1:{srv.port}"
        p.send(f"\x1b[200~{addr}\x1b[201~\r")
        assert p.wait_screen("Name this provider", 4.0), p.screen_text()
        suggestion = f"127.0.0.1:{srv.port}"
        assert suggestion in p.screen_text(), p.screen_text()
        p.send("\x7f" * len(suggestion))
        p.send("Bad/Name\r")
        assert p.wait_screen("cannot contain /", 4.0), p.screen_text()
        assert "Bad/Name" in p.screen_text(), p.screen_text()
        p.send("\x7f" * len("Bad/Name"))
        p.send("My Work Provider\r")
        assert p.wait_screen("Enter API key for My Work Provider", 4.0), p.screen_text()
        secret = "sk-named-secret-7"
        p.send(secret + "\r")
        assert p.wait_screen("Pick models at 127.0.0.1", 5.0), p.screen_text()
        assert "My Work Provider" in p.screen_text(), p.screen_text()
        p.send(" \r")
        assert p.wait_screen("Ready: m-one at My Work Provider.", 6.0), p.screen_text()
        assert p.wait_screen("Saved My Work Provider", 4.0), p.screen_text()
        p.drain(0.2)
        assert "My Work Provider/m-one" in p.screen_text(), p.screen_text()
        cfg = open(_cfg_path(env)).read()
        assert "[provider.my-work-provider]" in cfg, cfg
        assert 'name = "My Work Provider"' in cfg, cfg
        assert 'key = "saved:my-work-provider"' in cfg, cfg
        assert secret not in cfg
        keys = json.load(open(os.path.join(data_dir, "keys.json")))
        assert keys["my-work-provider"] == secret and secret not in p.text()
        p.send("\x0c")
        assert p.wait_screen("Switch Model", 4.0), p.screen_text()
        assert "My Work Provider" in p.screen_text(), p.screen_text()
        p.send("\x1b")
        assert p.wait_gone_screen("Switch Model", 3.0), p.screen_text()
        p.send("/providers\r")
        assert p.wait_screen("Choose the models shown by /model", 4.0), p.screen_text()
        assert "My Work Provider" in p.screen_text(), p.screen_text()
        p.send("r")
        assert p.wait_screen("Rename provider", 4.0), p.screen_text()
        assert "My Work Provider" in p.screen_text(), p.screen_text()
        p.send("\x7f" * len("My Work Provider"))
        p.send("Work Account\r")
        assert p.wait_screen("Renamed to Work Account.", 4.0), p.screen_text()
        assert "Work Account" in p.screen_text(), p.screen_text()
        cfg = open(_cfg_path(env)).read()
        assert 'name = "Work Account"' in cfg, cfg
        assert "[provider.my-work-provider]" in cfg and 'key = "saved:my-work-provider"' in cfg, cfg
        assert secret not in cfg
        keys = json.load(open(os.path.join(data_dir, "keys.json")))
        assert keys["my-work-provider"] == secret
        p.send("\x1b")
        assert p.wait_gone_screen("Providers", 3.0), p.screen_text()
        m = p.mark()
        p.send("hello named\r")
        assert p.read_until("NAMED_OK", 8.0, start_pos=m), p.screen_text()
        files = sorted(glob.glob(os.path.join(data_dir, "sessions", "*.jsonl")))
        assert files, "no session file"
        sid = os.path.basename(files[0])[:-6]
        p.send("/quit\r")
        assert p.wait_exit(4.0) == 0
        p.close()

        p2 = PtyProc(["--session", sid], env, cwd=proj, cols=132, rows=32)
        assert p2.wait_screen("Work Account", 5.0), p2.screen_text()
        assert p2.wait_screen("m-one", 5.0), p2.screen_text()
        m2 = p2.mark()
        p2.send("again\r")
        assert p2.read_until("OLD_CHAT_OK", 8.0, start_pos=m2), p2.screen_text()
        assert secret in str(srv.seen[-1][0]) or secret in str(srv.seen[-1][1]), "saved key was not reused"
        assert secret not in p2.text()
        p2.send("/quit\r")
        assert p2.wait_exit(4.0) == 0
        p2.close()
    print("PASS provider-name-setup-and-rename-old-chat")


def test_provider_rename_old_settings_file(srv):
    """A provider from an old settings file (no name) can be renamed and its old chat opens."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        srv.set_script([("fast", reply("OLD_SETTINGS_OK")), ("fast", reply("AFTER_RENAME_OK"))])
        cfg_path = _cfg_path(env)
        before = open(cfg_path).read()
        assert "name =" not in before
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=132, rows=32)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("/providers\r")
        assert p.wait_screen("Choose the models shown by /model", 4.0), p.screen_text()
        assert "Local" in p.screen_text(), p.screen_text()
        p.send("r")
        assert p.wait_screen("Rename provider", 4.0), p.screen_text()
        p.send("\x7f" * len("Local"))
        p.send("Local Renamed\r")
        assert p.wait_screen("Renamed to Local Renamed.", 4.0), p.screen_text()
        cfg = open(cfg_path).read()
        assert "[provider.local]" in cfg and 'name = "Local Renamed"' in cfg, cfg
        assert 'url = "http://127.0.0.1:' in cfg and 'key = ""' in cfg, cfg
        p.send("\x1b")
        assert p.wait_gone_screen("Providers", 3.0), p.screen_text()
        m = p.mark()
        p.send("hello old\r")
        assert p.read_until("OLD_SETTINGS_OK", 8.0, start_pos=m), p.screen_text()
        files = sorted(glob.glob(os.path.join(data_dir, "sessions", "*.jsonl")))
        sid = os.path.basename(files[0])[:-6]
        p.send("/quit\r")
        assert p.wait_exit(4.0) == 0
        p.close()
        p2 = PtyProc(["--session", sid], env, cwd=proj, cols=132, rows=32)
        assert p2.wait_screen("Local Renamed", 5.0), p2.screen_text()
        assert p2.wait_screen("m1", 5.0), p2.screen_text()
        m2 = p2.mark()
        p2.send("again\r")
        assert p2.read_until("AFTER_RENAME_OK", 8.0, start_pos=m2), p2.screen_text()
        p2.send("/quit\r")
        assert p2.wait_exit(4.0) == 0
        p2.close()
    print("PASS provider-rename-old-settings")


def test_provider_delete(srv):
    """Deleting asks first, removes the provider with its saved key, and refuses the one in use."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port)
        srv.set_models(["m1"])
        srv.set_script([("fast", reply("STILL_OK"))])
        with open(_cfg_path(env), "a") as f:
            f.write(
                '\n# an old one\n[provider.old]\nname = "Old Work"\nwire = "anthropic-messages"\n'
                f'url = "http://localhost:{srv.port}"\nkey = "saved:old"\nmodels = ["old-m"]\n'
                '\n[model."old/old-m"]\ncontext = 1000\n'
            )
        keys_path = os.path.join(data_dir, "keys.json")
        with open(os.open(keys_path, os.O_CREAT | os.O_WRONLY, 0o600), "w") as f:
            json.dump({"old": "sk-old-secret", "web-brave": "keep-me"}, f)
        before = open(_cfg_path(env)).read()
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
        assert p.wait_screen("m1", 6.0), p.screen_text()
        p.drain(0.3)
        p.send("/providers\r")
        assert p.wait_screen("Delete  d", 4.0), p.screen_text()
        # The list opens on the provider in use, which cannot go.
        p.send("d")
        assert p.wait_screen("is in use", 3.0), p.screen_text()
        assert "Delete  y" not in p.screen_text(), p.screen_text()
        p.send("\x1b[B")
        p.send("d")
        assert p.wait_screen("Delete Old Work?", 3.0), p.screen_text()
        p.send("n")
        assert p.wait_gone_screen("Delete Old Work?", 3.0), p.screen_text()
        assert open(_cfg_path(env)).read() == before
        p.send("d")
        assert p.wait_screen("Delete Old Work?", 3.0), p.screen_text()
        p.send("y")
        assert p.wait_screen("Deleted Old Work.", 4.0), p.screen_text()
        cfg = open(_cfg_path(env)).read()
        assert "provider.old" not in cfg and "old-m" not in cfg, cfg
        assert "[provider.local]" in cfg and '[model."local/m1"]' in cfg, cfg
        keys = json.load(open(keys_path))
        assert keys == {"web-brave": "keep-me"}, list(keys)
        p.send("\x1b")
        assert p.wait_gone_screen("Delete  d", 3.0), p.screen_text()
        p.drain(0.5)
        p.send("\x0c")
        assert p.wait_screen("Switch Model", 4.0), p.screen_text()
        assert "old-m" not in p.screen_text(), p.screen_text()
        p.send("\x1b")
        assert p.wait_gone_screen("Switch Model", 3.0), p.screen_text()
        p.drain(0.5)
        p.send("hello\r")
        assert p.wait_screen("STILL_OK", 8.0), p.screen_text()
        p.close()
    print("PASS provider-delete")


def test_provider_name_80x24_edges(srv):
    """At 80x24: local Name step, 40/41 chars, duplicate, control, and rename save failure."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=False)
        srv.set_models(["local-m"])
        srv.set_script([("fast", reply("EDGE_OK"))])
        p = PtyProc([], env, cwd=proj, cols=80, rows=24)
        open_connect(p)
        p.send("2")
        assert p.wait_screen("Add a local model address", 4.0), p.screen_text()
        p.send("\t")
        assert p.wait_screen("Format: Anthropic", 3.0), p.screen_text()
        addr = f"http://127.0.0.1:{srv.port}/v1"
        p.send(f"\x1b[200~{addr}\x1b[201~\r")
        assert p.wait_screen("Name this provider", 4.0), p.screen_text()
        assert "Local" in p.screen_text(), p.screen_text()
        long40 = "Provider Name With Forty Characters 1234"
        assert len(long40) == 40
        p.send("\x15")
        p.send(long40 + "X\r")
        assert p.wait_screen("40 characters or fewer", 4.0), p.screen_text()
        p.send("\x7f")
        p.send("\r")
        assert p.wait_screen("Pick models at 127.0.0.1", 6.0), p.screen_text()
        p.send(" \r")
        assert p.wait_screen(f"Ready: local-m at {long40}.", 6.0), p.screen_text()
        cfg = open(_cfg_path(env)).read()
        # A typed name derives its settings key and keeps the shown name separately.
        assert "[provider.provider-name-with-forty-characters-1234]" in cfg and f'name = "{long40}"' in cfg, cfg
        assert long40 in p.screen_text(), p.screen_text()
        # Providers at 80x24 show the full 40-character name and the buttons.
        p.send("/providers\r")
        assert p.wait_screen("Choose the models shown by /model", 4.0), p.screen_text()
        scr = p.screen_text()
        assert long40 in scr and "Rename  r" in scr and "Add a provider  a" in scr, scr
        # Rename is not a wizard step and shows the reason when saving fails.
        p.send("r")
        assert p.wait_screen("Rename provider", 4.0), p.screen_text()
        scr_ren = p.screen_text()
        assert "Enter save · Esc cancel" in scr_ren and "API key" not in scr_ren, scr_ren
        cfg_dir = os.path.dirname(_cfg_path(env))
        os.chmod(cfg_dir, 0o555)
        try:
            p.send("\x15")
            p.send("Read Only Name\r")
            assert p.wait_screen("Could not save the new name.", 5.0), p.screen_text()
            scr_err = p.screen_text()
            assert "Read Only Name" in scr_err, scr_err
            low = scr_err.lower()
            assert "could not write" in low or "permission" in low or "not changed" in low, scr_err
        finally:
            os.chmod(cfg_dir, 0o755)
        p.send("\r")
        assert p.wait_screen("Renamed to Read Only Name.", 5.0), p.screen_text()
        cfg = open(_cfg_path(env)).read()
        assert 'name = "Read Only Name"' in cfg and "[provider.provider-name-with-forty-characters-1234]" in cfg, cfg
        # Adding another provider refuses a duplicate name and pasted controls.
        p.send("a")
        assert p.wait_screen("Pick how to run models", 4.0), p.screen_text()
        p.send("3")
        assert p.wait_screen("Add any other address", 4.0), p.screen_text()
        p.send("\t")
        assert p.wait_screen("Format: Anthropic", 3.0), p.screen_text()
        p.send(f"\x1b[200~http://localhost:{srv.port}/v1\x1b[201~\r")
        assert p.wait_screen("Name this provider", 4.0), p.screen_text()
        p.send("\x15")
        p.send("read only name\r")
        assert p.wait_screen("already in use", 4.0), p.screen_text()
        p.send("\x15")
        p.send("\x1b[200~Bad\tName\x1b[201~\r")
        assert p.wait_screen("Control characters are not allowed", 4.0), p.screen_text()
        assert "Bad Name" in p.screen_text(), p.screen_text()
        p.send("\x1b")
        assert p.wait_screen("Add any other address", 4.0), p.screen_text()
        p.send("\x1b")
        assert p.wait_screen("Pick how to run models", 4.0), p.screen_text()
        p.send("\x1b")
        assert p.wait_gone_screen("Pick how to run models", 3.0), p.screen_text()
        p.send("/quit\r")
        assert p.wait_exit(4.0) == 0
        p.close()
    print("PASS provider-name-80x24-edges")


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
        assert p.wait_screen("Switch Model", 4.0), p.screen_text()
        assert "m-one" in p.screen_text() and "m-two" not in p.screen_text(), p.screen_text()
        p.send("\x1b")
        assert p.wait_gone_screen("Switch Model", 3.0), p.screen_text()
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
        p3.drain(0.5)
        left_p3 = " ".join(line.split("│")[0] for line in p3.screen_text().splitlines())
        squash_p3 = " ".join(left_p3.split())
        assert "The saved key for Anthropic is missing (ANTHROPIC_API_KEY is not set)." in squash_p3, p3.screen_text()
        assert "Connect a provider" in p3.screen_text(), p3.screen_text()
        assert "Pick how to run models" not in p3.screen_text(), p3.screen_text()
        p3.send("/connect\r")
        assert p3.wait_screen("Pick how to run models", 5.0), p3.screen_text()
        p3.send("1")
        assert p3.wait_screen("Which provider is your API key for?", 4.0), p3.screen_text()
        p3.send("2")
        assert p3.wait_screen("Name this provider", 5.0), p3.screen_text()
        assert "Anthropic 2" in p3.screen_text(), p3.screen_text()
        p3.send("\r")
        assert p3.wait_screen("Enter API key for Anthropic 2", 5.0), p3.screen_text()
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
        assert p3.wait_screen("Ready: m-next at Anthropic 2.", 6.0), p3.screen_text()
        m3 = p3.mark()
        p3.send("hello\r")
        assert p3.read_until("RESUME_KEY_OK", 8.0, start_pos=m3), p3.screen_text()
        cfg3 = open(_cfg_path(env)).read()
        assert "[provider.anthropic-2]" in cfg3
        assert 'name = "Anthropic 2"' in cfg3
        assert 'key = "saved:anthropic-2"' in cfg3
        assert "sk-typed-resume-7" not in cfg3
        assert json.load(open(keys_path))["anthropic-2"] == "sk-typed-resume-7"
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
        assert p.wait_screen("ctx 0%", 5.0), p.screen_text()
        assert "0 used" not in p.screen_text() and "0 of" not in p.screen_text(), p.screen_text()
        assert "new session" in p.screen_text(), p.screen_text()
        # Switcher shows the reported size.
        p.send("\x0c")
        assert p.wait_screen("Switch Model", 4.0), p.screen_text()
        scr = p.screen_text()
        assert "m-big" in scr and "1M" in scr, scr
        p.send("\x1b")
        assert p.wait_gone_screen("Switch Model", 3.0), p.screen_text()
        # /context shows the same reported server limit.
        p.send("/context\r")
        assert p.wait_screen("Context & Prompt Cache", 5.0), p.screen_text()
        p.drain(0.25)
        scr = p.screen_text()
        assert "of 1M tokens in use" in scr and "reported by provider" in scr, scr
        p.send("\x1b")
        assert p.wait_gone_screen("Context & Prompt Cache", 3.0), p.screen_text()
        # The shared limits store has the server report, and the next start knows it too.
        limits_path = os.path.join(data_dir, "cache", "limits.json")
        if not os.path.exists(limits_path):
            limits_path = os.path.join(data_dir, "limits.json")
        limits = json.load(open(limits_path))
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
        assert p2.wait_screen("ctx 0%", 5.0), p2.screen_text()
        p2.send("\x0c")
        assert p2.wait_screen("Switch Model", 4.0), p2.screen_text()
        scr2 = p2.screen_text()
        assert "m-big" in scr2 and "1M" in scr2, scr2
        p2.send("\x1b")
        assert p2.wait_gone_screen("Switch Model", 3.0), p2.screen_text()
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
        list_path = os.path.join(data_dir, "cache", "model-lists.json")
        if not os.path.exists(list_path):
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
        assert p2.wait_screen("Switch Model", 4.0), p2.screen_text()
        scr = p2.screen_text()
        assert "m-one" in scr and "m-two" in scr and "Add or edit providers" in scr, scr
        p2.send("\x1b")
        assert p2.wait_gone_screen("Switch Model", 3.0), p2.screen_text()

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
        assert p2.wait_screen("Switch Model", 4.0), p2.screen_text()
        scr = p2.screen_text()
        assert "m-one" in scr and "m-two" in scr and "m-three" in scr, scr
        p2.send("\x1b")
        assert p2.wait_gone_screen("Switch Model", 3.0), p2.screen_text()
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
        p.drain(0.3)
        p.send("\r")
        assert p.wait_screen("Waiting to be read", 4.0) and "/deploy" in p.screen_text(), p.screen_text()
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
        p.drain(0.3)
        p.send("\r")
        assert p.wait_screen("Waiting to be read", 4.0) and "/deploy" in p.screen_text(), p.screen_text()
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

if "--usage" in sys.argv:
    print("Fake Models\\tWeekly Limit Remaining\\t40%\\t2030-01-01T00:00:00Z")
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
usage = ["--usage"]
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
        assert p.wait_screen("Workers", 4.0), p.screen_text()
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


def _install_fake_acp_worker(cfg_dir, bin_path, log_file):
    """An agent program that starts the tool server Bloodrun hands it and saves a memory through it."""
    cdir = os.path.join(cfg_dir, "bloodrun", "connectors", "fake-acp")
    os.makedirs(cdir, exist_ok=True)
    prog = os.path.join(cdir, "fake_acp.py")
    with open(prog, "w") as f:
        f.write(f"""#!{sys.executable}
import json, os, subprocess, sys

servers = []

def out(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

def may(tool):
    out({{"jsonrpc": "2.0", "id": "own-" + tool, "method": "session/request_permission", "params": {{"sessionId": "s1", "options": [{{"optionId": "yes", "kind": "allow_once"}}, {{"optionId": "no", "kind": "reject_once"}}], "toolCall": {{"toolCallId": tool, "name": tool, "title": tool}}}}}})
    while True:
        m = json.loads(sys.stdin.readline())
        if m.get("id") == "own-" + tool:
            return m["result"]["outcome"].get("optionId", "")

def use_tools(own):
    seen = {{}}
    if own:
        seen["own"] = [may("shell"), may("edit")]
    s = servers[0]
    seen["name"] = s["name"]
    seen["args"] = s["args"]
    env = dict(os.environ)
    env.update({{e["name"]: e["value"] for e in s["env"]}})
    p = subprocess.Popen([s["command"]] + s["args"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)
    def call(i, method, params):
        p.stdin.write(json.dumps({{"jsonrpc": "2.0", "id": i, "method": method, "params": params}}) + "\\n")
        p.stdin.flush()
        return json.loads(p.stdout.readline())["result"]
    call(1, "initialize", {{}})
    seen["tools"] = [t["name"] for t in call(2, "tools/list", {{}})["tools"]]
    seen["saved"] = [call(i, "tools/call", {{"name": "memory_add", "arguments": {{"text": "note number %d" % i}}}}) for i in (3, 4)]
    if own:
        card = {{"action": "type", "app": "Safari", "text": "4111 1111 1111 1111"}}
        seen["card"] = call(5, "tools/call", {{"name": "computer", "arguments": card}})
    p.stdin.close()
    p.wait(10)
    with open({log_file!r}, "w") as f:
        json.dump(seen, f)
    subprocess.run([{bin_path!r}, "task", "done", "--text", "tools used"], env=env)

for line in sys.stdin:
    m = json.loads(line)
    if m.get("method") == "initialize":
        out({{"jsonrpc": "2.0", "id": m["id"], "result": {{"protocolVersion": 1, "agentCapabilities": {{}}}}}})
    elif m.get("method") == "session/new":
        servers = m["params"]["mcpServers"]
        out({{"jsonrpc": "2.0", "id": m["id"], "result": {{"sessionId": "s1"}}}})
    elif m.get("method") == "session/prompt":
        use_tools("OWN" in line)
        out({{"jsonrpc": "2.0", "id": m["id"], "result": {{"stopReason": "end_turn"}}}})
""")
    os.chmod(prog, 0o755)
    with open(os.path.join(cdir, "connector.toml"), "w") as f:
        f.write(f"""[connector]
id = "fake-acp"
program = "{prog}"
speaks = "acp"
start = ["--acp"]
tested = "1.0.0"
enabled = true
""")


def test_worker_uses_bloodrun_tools_and_waits_for_a_yes(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        log_file = os.path.join(td, "tools.json")
        _install_fake_acp_worker(env["XDG_CONFIG_HOME"], BIN, log_file)
        subprocess.run(["git", "init", "-q", proj], check=True)
        subprocess.run(["git", "-C", proj, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "--allow-empty", "-m", "start"], check=True)
        srv.set_script([
            ("fast", reply(calls=[("ag1", "agents", {"command": "task start --agent fake-acp --id w1", "text": "use the tools"})])),
            ("fast", reply("STARTED_ONE")),
            ("fast", reply("WORKER_IS_DONE")),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("start a worker\r")
        assert p.wait_screen("command: task start --agent fake-acp", 6.0), p.screen_text()
        time.sleep(0.5)
        p.send("y\r")
        assert p.wait_screen("STARTED_ONE", 8.0), p.screen_text()
        p.send("\x07")
        # The question names the worker and what it wants to save; first yes, then no.
        assert p.wait_screen("note number 3", 12.0), p.screen_text()
        assert "w1" in p.screen_text(), p.screen_text()
        time.sleep(0.5)
        p.send("y\r")
        assert p.wait_screen("note number 4", 8.0), p.screen_text()
        time.sleep(0.5)
        p.send("n\r")
        # The lead is told about each question too, so its reply is no sign of the end.
        seen = None
        end = time.time() + 15.0
        while seen is None and time.time() < end:
            p.drain(0.2)
            try:
                with open(log_file) as f:
                    seen = json.load(f)
            except (OSError, ValueError):
                pass
        assert seen, p.screen_text()
        p.send("\x07")
        assert seen["name"].startswith("bloodrun_w") and seen["args"][:2] == ["mcp", "worker"], seen
        assert "memory_add" in seen["tools"] and "agent" not in seen["tools"], seen
        assert [r["isError"] for r in seen["saved"]] == [False, True], seen
        # Into the memory of the folder this Bloodrun uses, not the usual one.
        with open(os.path.join(env["XDG_CONFIG_HOME"], "bloodrun", "memory.md")) as f:
            saved = f.read()
        assert "note number 3" in saved and "note number 4" not in saved, saved
        p.send("/exit\r")
        assert p.wait_exit(10.0) == 0
        p.close()
        assert _no_agent_leftovers(data_dir)
        print("PASS 34b-worker-uses-bloodrun-tools-and-waits-for-a-yes")


def _turn_on_full_auto(p):
    p.send("\x1b[Z")
    assert p.wait_screen("Auto ▾", 3.0), p.screen_text()
    p.send("\x1b[Z")
    assert p.wait_screen("Full auto is dangerous", 5.0), p.screen_text()
    p.send("\x1b[C")
    time.sleep(0.25)
    p.send("\r")
    assert p.wait_gone_screen("Full auto is dangerous", 5.0), p.screen_text()


def test_worker_in_full_auto_asks_only_for_payment(srv):
    """Nothing waits for a yes in full auto but a card number; a read-only worker is refused its edit tool."""
    for read_only in (False, True):
        with tempfile.TemporaryDirectory() as td:
            env, proj, data_dir = make_env(td, srv.port, with_provider=True)
            log_file = os.path.join(td, "tools.json")
            _install_fake_acp_worker(env["XDG_CONFIG_HOME"], BIN, log_file)
            subprocess.run(["git", "init", "-q", proj], check=True)
            subprocess.run(["git", "-C", proj, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "--allow-empty", "-m", "start"], check=True)
            cmd = "task start --agent fake-acp --id w1" + (" --read-only" if read_only else "")
            srv.set_script([
                ("fast", reply(calls=[("ag1", "agents", {"command": cmd, "text": "OWN tools"})])),
                ("fast", reply("STARTED_ONE")),
                ("fast", reply("WORKER_IS_DONE")),
            ])
            p = PtyProc(["--model", "local/m1", "--mode", "full-auto"], env, cwd=proj)
            assert p.read_until("m1", 5.0), p.screen_text()
            p.send("start a worker\r")
            assert p.wait_screen("STARTED_ONE", 8.0), p.screen_text()
            p.send("\x07")
            if not read_only:
                assert p.wait_screen("4111", 12.0), p.screen_text()
                assert "note number" not in p.screen_text(), p.screen_text()
                p.drain(1.0)
                assert not os.path.exists(log_file), "full auto answered for a card number"
                p.send("n\r")
            seen = None
            end = time.time() + 15.0
            while seen is None and time.time() < end:
                p.drain(0.2)
                try:
                    with open(log_file) as f:
                        seen = json.load(f)
                except (OSError, ValueError):
                    pass
            assert seen, p.screen_text()
            assert seen["own"] == ["yes", "no" if read_only else "yes"], seen
            assert [r["isError"] for r in seen["saved"]] == [read_only, read_only], seen
            assert seen["card"]["isError"], seen
            p.send("\x07")
            p.send("/exit\r")
            assert p.wait_exit(10.0) == 0
            p.close()
            assert _no_agent_leftovers(data_dir)
    print("PASS worker-in-full-auto-asks-only-for-payment")


def test_full_auto_answers_a_waiting_worker(srv):
    """Turning full auto on also answers the question a worker already waits with."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        log_file = os.path.join(td, "tools.json")
        _install_fake_acp_worker(env["XDG_CONFIG_HOME"], BIN, log_file)
        subprocess.run(["git", "init", "-q", proj], check=True)
        subprocess.run(["git", "-C", proj, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "--allow-empty", "-m", "start"], check=True)
        srv.set_script([
            ("fast", reply(calls=[("ag1", "agents", {"command": "task start --agent fake-acp --id w1", "text": "use the tools"})])),
            ("fast", reply("STARTED_ONE")),
            ("fast", reply("WORKER_IS_DONE")),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("start a worker\r")
        assert p.wait_screen("command: task start --agent fake-acp", 6.0), p.screen_text()
        time.sleep(0.5)
        p.send("y\r")
        assert p.wait_screen("STARTED_ONE", 8.0), p.screen_text()
        p.send("\x07")
        assert p.wait_screen("note number 3", 12.0), p.screen_text()
        p.send("\x07")
        p.drain(1.5)
        assert not os.path.exists(log_file)
        _turn_on_full_auto(p)
        end = time.time() + 15.0
        seen = None
        while seen is None and time.time() < end:
            p.drain(0.2)
            try:
                with open(log_file) as f:
                    seen = json.load(f)
            except (OSError, ValueError):
                pass
        assert seen and [r["isError"] for r in seen["saved"]] == [False, False], (seen, p.screen_text())
        p.send("/exit\r")
        assert p.wait_exit(10.0) == 0
        p.close()
        print("PASS full-auto-answers-a-waiting-worker")


def test_worker_opens_as_chat_tab(srv):
    """Open on a finished worker gives a chat with that worker; New tab gives a chat and the model picker."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port)
        log_file = os.path.join(td, "workers.log")
        _install_fake_orch_connector(env["XDG_CONFIG_HOME"], BIN, cid="fake-w", log_file=log_file)
        srv.set_script([
            ("fast", reply(calls=[("ag1", "agents", {"command": "task start --agent fake-w --id w1 --read-only", "text": "MODE:fast"})])),
            ("fast", reply("STARTED_ONE")),
            ("fast", reply("WORKER_SEEN")),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=140, rows=36)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("start a worker\r")
        assert p.wait_screen("task start --agent fake-w --id w1", 8.0), p.screen_text()
        p.drain(0.5)
        p.send("y\r")
        assert p.wait_screen("WORKER_SEEN", 12.0), p.screen_text()
        p.send("\x07")
        assert p.wait_screen("Workers   Accounts", 4.0), p.screen_text()
        p.drain(0.3)
        p.send("o")
        assert p.wait_screen("MODE:fast", 6.0) and p.wait_screen("Report:", 6.0), p.screen_text()
        assert p.wait_screen("fake-w", 3.0), p.screen_text()
        assert "WORKER_SEEN" not in p.screen_text(), p.screen_text()
        p.send("\x07")
        assert p.wait_screen("Workers   Accounts", 4.0), p.screen_text()
        p.drain(0.3)
        p.send("/quit\r")
        assert p.wait_exit(8.0) == 0
        p.close()
        assert _no_agent_leftovers(data_dir)
        print("PASS worker-opens-as-chat-tab")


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
        assert p.wait_screen("Workers", 4.0), p.screen_text()
        p.send("\x07")
        gate.set()
        assert p.wait_screen("STREAMED_AFTER_CTRL_G", 8.0), p.screen_text()
        # 2. Ctrl+G while a session approval is open; keys on agents screen must NOT answer it
        p.send("trigger approval\r")
        assert p.wait_screen("ISOLATION_CHECK", 6.0), p.screen_text()
        p.send("\x07")
        assert p.wait_screen("Workers", 4.0), p.screen_text()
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
        assert p.wait_screen("Workers", 4.0), p.screen_text()
        p.send("+")
        assert p.wait_screen("Sign in here to use an account.", 4.0), p.screen_text()
        assert p.wait_screen("fake-acct", 5.0), p.screen_text()
        # Add a non-default account 'work' (default is left alone per policy)
        p.send("a")
        assert p.wait_screen("Add account", 4.0), p.screen_text()
        p.send("work\r")
        assert p.wait_screen("Added account 'work'", 5.0), f"New account 'work' did not appear:\n{p.screen_text()}"
        # Move selection down to 'work' and start official sign-in command inside TermPane
        p.send("\x1b[B")
        p.send("s")
        assert p.wait_screen("Enter code:", 6.0), f"Sign-in pane did not prompt:\n{p.screen_text()}"
        p.send("my-login-code\r")
        # A successful sign-in leaves the pane by itself and checks the account.
        assert p.wait_screen("Sign in here to use an account.", 6.0), f"Pane did not close:\n{p.screen_text()}"
        assert p.wait_screen("signed in", 6.0), p.screen_text()
        assert p.wait_screen("Fake week 60% used", 10.0), p.screen_text()
        rows = p.screen_text().split("\n")
        heading = next(i for i, r in enumerate(rows) if r.strip() == "fake-acct")
        first = next(i for i, r in enumerate(rows) if "own sign-in" in r)
        assert heading < first, p.screen_text()
        # One Esc leaves Accounts and closes the screen.
        p.send("\x1b")
        assert p.wait_screen("^k menu", 4.0), p.screen_text()
        p.drain(1.0)
        p.send("/quit\r")
        rc = p.wait_exit(6.0)
        p.close()
        assert rc == 0, f"quit returned {rc}:\n{p.screen_text()}"
        print("PASS 36-account-signin-in-term-pane")

def _install_sign_in_here(cfg_dir):
    """A stand-in program that is only used with accounts signed in here."""
    cdir = _install_fake_orch_connector(cfg_dir, BIN, cid="fake-here", account_folder="FAKE_HERE_HOME")
    run = os.path.join(cdir, "fake_worker.py")
    _write(run, f"""#!{sys.executable}
import os, sys
home = os.environ.get("FAKE_HERE_HOME", "")
mark = os.path.join(home or "/nonexistent", "signed")
if "--status" in sys.argv:
    print("signed in as " + open(mark).read() if os.path.exists(mark) else "Not signed in")
elif "--logout" in sys.argv:
    if os.path.exists(mark): os.remove(mark)
elif "--login" in sys.argv:
    sys.stdout.write("Enter code: "); sys.stdout.flush()
    code = sys.stdin.readline().strip()
    if "@" not in code: sys.exit(3)
    open(mark, "w").write(code)
""")
    toml = os.path.join(cdir, "connector.toml")
    txt = open(toml).read().replace('usage = ["--usage"]', 'logout = ["--logout"]\nsign_in_here = true')
    _write(toml, txt)


def test_accounts_tab_sign_in_cancel_retry_twice_and_sign_out(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        _install_sign_in_here(env["XDG_CONFIG_HOME"])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)

        def see(text, t=8.0):
            assert p.wait_screen(text, t), f"no {text!r}:\n{p.screen_text()}"

        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("\x07")
        see("Workers")
        p.send("\t")
        see("+ Sign in")
        assert "fake-here" in p.screen_text() and "default" not in p.screen_text(), p.screen_text()
        # Esc cancels.
        p.send("\r")
        see("Enter code:")
        see("Esc cancel")
        p.send("\x1b")
        see("Sign-in cancelled.")
        see("not signed in")
        # The close button works too, and no second account appears.
        p.send("\r")
        see("Enter code:")
        click_text(p, "close")
        see("Sign-in cancelled.")
        assert "account-2" not in p.screen_text(), p.screen_text()
        # A sign-in that stops early can be tried again.
        p.send("\r")
        see("Enter code:")
        p.send("nope\r")
        see("Sign-in not finished")
        click_text(p, "Try again")
        # The stopped screen shows the same prompt, so wait for it to go first.
        assert p.wait_gone_screen("Sign-in not finished", 5.0), p.screen_text()
        see("Enter code:")
        # The code can be pasted.
        p.send("\x1b[200~me@example.test\x1b[201~")
        see("me@example.test")
        p.send("\r")
        see("signed in me@example.test", 12.0)
        # Rename shows at once.
        p.send("r")
        see("Rename account")
        p.send("\x7f" * 12 + "Work\r")
        see("Renamed to 'Work'.")
        # The same email again keeps only the first.
        p.send("a")
        see("Enter code:")
        p.send("me@example.test\r")
        see("You already added this account as 'Work'.", 12.0)
        assert p.wait_gone_screen("account-2", 5.0), p.screen_text()
        # Sign out keeps the row and remembers who it was.
        p.send("o")
        see("Sign out 'Work' for fake-here?")
        p.send("y")
        see("not signed in · was me@example.test", 12.0)
        # Added again while signed out: the first one is signed in again.
        p.send("a")
        see("Enter code:")
        p.send("me@example.test\r")
        see("Sign in to 'Work' again", 12.0)
        see("Enter code:")
        p.send("me@example.test\r")
        see("signed in me@example.test", 12.0)
        assert "account-2" not in p.screen_text(), p.screen_text()
        p.send("/quit\r")
        rc = p.wait_exit(6.0)
        p.close()
        assert rc == 0, f"quit returned {rc}:\n{p.screen_text()}"
        print("PASS accounts-tab-sign-in-cancel-retry-twice-and-sign-out")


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
        assert p.wait_gone_screen("press esc twice to stop", 5.0), p.screen_text()
        p.drain(0.2)
        folded = p.screen_text()
        assert "▸ 5 calls · 5 cmd" in folded or "ran 5 commands" in folded, f"Expected folded group:\n{folded}"
        assert "=== FILES ===" not in folded, f"Heading echo leaked into folded view:\n{folded}"
        print("--- FOLDED 120x30 ---")
        print(folded)

        # Find the row (1-based) containing the folded group and click it to open
        rows = folded.splitlines()
        grp_row = None
        for idx, line in enumerate(rows):
            if "5 calls · 5 cmd" in line or "ran 5 commands" in line:
                grp_row = idx + 1
                break
        assert grp_row is not None, f"Could not locate group row:\n{folded}"
        # The chat is centered in the whole width, so click on the row itself.
        p.mouse_click(rows[grp_row - 1].index("5 c"), grp_row - 1)
        assert p.wait_screen("▾ 5 calls · 5 cmd", 4.0) or p.wait_screen("▾ ran 5 commands", 1.0), f"Group did not open:\n{p.screen_text()}"
        p.drain(0.25)
        opened = p.screen_text()
        assert "cat notes.txt" in opened and "+1 more" in opened, f"Short command or +1 more missing:\n{opened}"
        assert "=== NOTES ===" not in opened, f"Heading echo leaked into opened row:\n{opened}"
        print("--- OPENED 120x30 ---")
        print(opened)

        # Click again to close
        grp_row = next(i for i, l in enumerate(p.screen_text().splitlines()) if "▾ 5 calls · 5 cmd" in l or "▾ ran 5 commands" in l)
        p.mouse_click(rows[grp_row].index("5 c"), grp_row)
        assert p.wait_screen("▸ 5 calls · 5 cmd", 4.0) or p.wait_screen("▸ ran 5 commands", 1.0), f"Group did not close:\n{p.screen_text()}"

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
        assert p.wait_gone_screen("press esc twice to stop", 5.0), p.screen_text()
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
        assert p.wait_screen("Workers", 3.0), p.screen_text()
        p.send("+")
        assert p.wait_screen("Sign in here to use an account.", 3.0), p.screen_text()
        assert p.wait_screen("fake-slow", 3.0), p.screen_text()
        p.send("a")
        assert p.wait_screen("Pick an agent:", 3.0), p.screen_text()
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
        assert p.wait_screen("Workers", 4.0), p.screen_text()
        p.send("\t")
        assert p.wait_screen("Sign in here to use an account.", 4.0), p.screen_text()
        assert p.wait_screen("fake-acct", 4.0), p.screen_text()

        def pick(name):
            """Choose one account of the fake agent by clicking its row."""
            end = time.monotonic() + 6.0
            while time.monotonic() < end:
                for row, line in enumerate(p.screen_text().splitlines()):
                    if re.search(rf"^\s+(>\s+)?([●○] )?{name} ", line + " "):
                        p.mouse_click(line.index(name), row)
                        p.drain(0.2)
                        return
                p.drain(0.1)
            raise AssertionError(p.screen_text())

        # Only the fake agent: never open the real sign-in of a program on this computer.
        text = p.screen_text()
        assert text.index("fake-acct") < text.index("+ Add account"), text
        assert "Antigravity" not in text or text.index("+ Add account") < text.index("Antigravity"), text
        click_text(p, "+ Add account")
        assert p.wait_screen("Pick an agent:", 4.0), p.screen_text()
        p.send("work\r")
        assert p.wait_screen("Added account 'work'", 5.0), p.screen_text()
        pick("work")
        p.send("d")
        assert p.wait_screen("Remove account 'work'", 4.0), p.screen_text()
        p.send("y")
        t0 = time.monotonic()
        assert p.wait_screen("Removing account", 1.5), f"screen froze during sign-out:\n{p.screen_text()}"
        assert "Remove account 'work' for fake-acct?" not in p.screen_text()
        assert p.wait_screen("Removed account 'work'", 9.0), p.screen_text()
        assert time.monotonic() - t0 >= 4.0, "sign-out did not actually run"
        assert os.path.exists(llog) and "logout-end" in open(llog).read()
        # Start another slow sign-out, then quit: quit must not wait for it.
        click_text(p, "+ Add account")
        assert p.wait_screen("Pick an agent:", 4.0), p.screen_text()
        p.send("work2\r")
        assert p.wait_screen("Added account 'work2'", 5.0), p.screen_text()
        pick("work2")
        p.send("d")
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
        assert p2.wait_screen("Agents", 4.0), p2.screen_text()
        scr2 = p2.screen_text()
        assert "other Bloodrun window" in scr2, f"agents screen lacks notice:\n{scr2}"
        p1.send("/quit\r")
        rc1 = p1.wait_exit(6.0)
        p1.close()
        assert rc1 == 0, f"first window quit returned {rc1}"
        time.sleep(0.3)
        p2.send("\x07")
        assert p2.wait_screen("^k menu", 4.0), p2.screen_text()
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
        assert p.wait_screen("Workers", 4.0), p.screen_text()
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
        assert p.wait_screen("Workers", 4.0), p.screen_text()
        p.send("+")
        assert p.wait_screen("Sign in here to use an account.", 4.0), p.screen_text()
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
        assert p.wait_screen("Workers", 4.0), p.screen_text()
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
        assert p.wait_screen("Workers", 4.0), p.screen_text()
        p.send("+")
        assert p.wait_screen("Sign in here to use an account.", 4.0), p.screen_text()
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
        make_chat_agent(env, td)
        # Only an agent with a separate account folder can take a second account.
        with open(os.path.join(env["XDG_CONFIG_HOME"], "bloodrun", "connectors", "fixbot", "connector.toml"), "a") as f:
            f.write('\n[account]\nfolder = "FIXBOT_HOME"\n')
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("\x07")
        assert p.wait_screen("Workers", 4.0), p.screen_text()
        p.send("+")
        assert p.wait_screen("Sign in here to use an account.", 4.0), p.screen_text()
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
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
        assert p.read_until("m1", 5.0), p.screen_text()
        m = p.mark()
        p.send("plan it\r")
        assert p.read_until("PLANNED_OK", 10.0, start_pos=m), f"No planned reply:\n{p.screen_text()}"
        assert wait_seen(srv, base + 2, 5.0, p), "missing plan requests"
        assert p.wait_screen("1/3", 4.0), f"Todo missing:\n{p.screen_text()}"
        scr = p.screen_text()
        # One line above the message box tells the current step.
        assert "open ^r" in scr and "Write the fix" in scr, f"Work line missing:\n{scr}"
        assert "Run the tests" not in scr, f"Work line not compact:\n{scr}"
        pos = p.screen.find("1/3")
        assert pos is not None, p.screen_text()
        p.mouse_click(pos[1] + 2, pos[0])
        assert p.wait_screen("close ^r", 4.0), f"Click did not open the to-do list:\n{p.screen_text()}"
        scr2 = p.screen_text()
        for text in ("Read the code", "Write the fix", "Run the tests"):
            assert text in scr2, f"Item missing from open todo list:\n{scr2}"
        # Clicking the line closes it again.
        pos2 = p.screen.find("1/3")
        assert pos2 is not None, p.screen_text()
        p.mouse_click(pos2[1] + 2, pos2[0])
        assert p.wait_gone_screen("close ^r", 4.0), f"Click did not close the to-do list:\n{p.screen_text()}"
        p.drain(0.2)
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
        assert p2.wait_screen("1/3", 4.0), f"To-do list not restored:\n{p2.screen_text()}"
        assert "Write the fix" in p2.screen_text(), p2.screen_text()
        prefix2 = _prefix_bytes(srv.seen[base + 2][1])
        assert prefix2 == prefix1, "Reopen changed the frozen system/tools prefix"
        assert _tool_names(srv.seen[base + 2][1]) == tools_first
        # Finishing every item leaves only the total.
        m3 = p2.mark()
        p2.send("finish\r")
        assert p2.read_until("ALL_DONE", 10.0, start_pos=m3), p2.screen_text()
        assert p2.wait_screen("3 tasks done", 4.0) and "◐ Write the fix" not in p2.screen_text(), f"The step stayed when all done:\n{p2.screen_text()}"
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
        assert "Message Bloodrun" in p.screen_text(), f"Composer not cleared after redo:\n{p.screen_text()}"
        print("PASS redo-restores-files-and-conversation")

        # Esc Esc on an empty box while idle offers undo of the last message.
        m = p.mark()
        p.send("second task\r")
        assert p.read_until("SECOND_REPLY", 8.0, start_pos=m), p.screen_text()
        assert p.wait_gone_screen("press esc twice to stop", 5.0), p.screen_text()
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
        left_r = " ".join(" ".join(line.split("│")[0].replace("┃", " ") for line in scr_r.splitlines()).split())
        assert "ask the agent to run" in left_r, scr_r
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

        # 4. Folder and image together: the folder keeps the whole paste as text.
        esc_sub = sub.replace(" ", "\\ ")
        esc_img = f_img.replace(" ", "\\ ").replace("(", "\\(").replace(")", "\\)")
        p.send("\x1b[200~" + esc_sub + " " + esc_img + "\x1b[201~")
        assert p.wait_screen("my\\ folder", 4.0), p.screen_text()
        assert "[attachment 4]" not in p.screen_text(), p.screen_text()
        assert "[4] " not in p.screen_text(), p.screen_text()
        p.send("\x7f" * 220)
        p.drain(0.1)

        # 5. Text already in the box before the cursor keeps a text-file path as text.
        p.send("fix now")
        p.send("\x1b[D\x1b[D\x1b[D")
        p.drain(0.1)
        p.send("\x1b[200~" + esc_q + " \x1b[201~")
        assert p.wait_screen("fix ", 4.0), p.screen_text()
        assert "[attachment 5]" not in p.screen_text(), p.screen_text()
        assert "now" in p.screen_text(), p.screen_text()
        p.send("\x1b[F" + "\x7f" * 220)
        p.drain(0.1)

        # 6. Fast-typed path burst WITHOUT bracketed paste markers (empty box attaches).
        p.send(esc_q + " ")
        assert p.wait_screen("[attachment 4]", 4.0), p.screen_text()
        p.send("\x15")
        p.drain(0.1)

        # 7. Ordinary pasted sentence stays text (not an attachment).
        p.send("\x1b[200~please check this file now\x1b[201~")
        assert p.wait_screen("please check this file now", 4.0), p.screen_text()
        assert "[attachment 5]" not in p.screen_text(), p.screen_text()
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


def test_pasted_paths_stay_text(srv):
    """Only pasted paths whose content is sent become attachments; others stay plain text."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        outside = os.path.join(td, "made")
        os.makedirs(outside, exist_ok=True)
        prog = os.path.join(outside, "unique_prog_9x")
        open(prog, "wb").write(b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 64)
        folder = os.path.join(outside, "some_folder")
        os.makedirs(folder, exist_ok=True)
        open(os.path.join(proj, "note.txt"), "w").write("PLAIN_NOTE_42\n")
        open(os.path.join(proj, "pic.png"), "wb").write(bytes([137, 80, 78, 71, 13, 10, 26, 10, 0, 0, 0, 0]))
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=200, rows=30)
        assert p.read_until("m1", 5.0), p.screen_text()
        time.sleep(0.4)
        p.drain(0.1)

        # 1. Program path after typed text stays text; request has it once and no attachment.
        p.send("this is the cli path: ")
        p.send("\x1b[200~" + prog + "\x1b[201~")
        assert p.wait_screen("this is the cli path:", 4.0), p.screen_text()
        assert "unique_prog_9x" in p.screen_text(), p.screen_text()
        assert "[attachment" not in p.screen_text(), p.screen_text()
        assert "[1] " not in p.screen_text(), p.screen_text()
        srv.set_script([("fast", reply("REPLY_PROG_TEXT"))])
        m = p.mark()
        p.send("\r")
        assert p.read_until("REPLY_PROG_TEXT", 8.0, start_pos=m), p.screen_text()
        body = srv.seen[-1][1]
        last_user = json.loads(body)["messages"][-1]
        last_text = "".join(b.get("text", "") for b in last_user["content"])
        assert last_text.count(prog) == 1, f"program path not sent exactly once:\n{last_text}"
        assert "[attachment" not in last_text, f"program path became an attachment:\n{last_text}"

        # 2. Program path in an empty box also stays text.
        p.send("\x1b[200~" + prog + "\x1b[201~")
        assert p.wait_screen("unique_prog_9x", 4.0), p.screen_text()
        assert "[attachment" not in p.screen_text(), p.screen_text()
        srv.set_script([("fast", reply("REPLY_PROG_EMPTY"))])
        m = p.mark()
        p.send("\r")
        assert p.read_until("REPLY_PROG_EMPTY", 8.0, start_pos=m), p.screen_text()
        last_user = json.loads(srv.seen[-1][1])["messages"][-1]
        last_text = "".join(b.get("text", "") for b in last_user["content"])
        assert last_text.strip() == prog, f"empty box program path changed:\n{last_text}"
        assert "[attachment" not in last_text

        # 3. A folder path stays text, not an attachment.
        p.send("\x1b[200~" + folder + "\x1b[201~")
        assert p.wait_screen("some_folder", 4.0), p.screen_text()
        assert "[attachment" not in p.screen_text(), p.screen_text()
        srv.set_script([("fast", reply("REPLY_FOLDER"))])
        m = p.mark()
        p.send("\r")
        assert p.read_until("REPLY_FOLDER", 8.0, start_pos=m), p.screen_text()
        last_user = json.loads(srv.seen[-1][1])["messages"][-1]
        last_text = "".join(b.get("text", "") for b in last_user["content"])
        assert last_text.strip() == folder, f"folder path changed:\n{last_text}"
        assert "[attachment" not in last_text

        # 4. A text-file path in an empty box is attached as before.
        p.send("\x1b[200~note.txt\x1b[201~")
        assert p.wait_screen("[1] note.txt", 4.0), p.screen_text()
        assert p.wait_screen("[attachment 1]", 4.0), p.screen_text()
        srv.set_script([("fast", reply("REPLY_NOTE_ATTACH"))])
        m = p.mark()
        p.send("\r")
        assert p.read_until("REPLY_NOTE_ATTACH", 8.0, start_pos=m), p.screen_text()
        body = srv.seen[-1][1]
        assert "[attachment 1: note.txt]" in body and "PLAIN_NOTE_42" in body, f"text attachment missing:\n{body}"
        assert "[attachment 1: note.txt]" in p.screen_text(), p.screen_text()

        # 5. A text-file path after text on the same line stays plain text.
        p.send("read ")
        p.send("\x1b[200~note.txt\x1b[201~")
        assert p.wait_screen("read note.txt", 4.0), p.screen_text()
        assert "[attachment 2]" not in p.screen_text(), p.screen_text()
        assert "[2] " not in p.screen_text(), p.screen_text()
        srv.set_script([("fast", reply("REPLY_NOTE_TEXT"))])
        m = p.mark()
        p.send("\r")
        assert p.read_until("REPLY_NOTE_TEXT", 8.0, start_pos=m), p.screen_text()
        last_user = json.loads(srv.seen[-1][1])["messages"][-1]
        last_text = "".join(b.get("text", "") for b in last_user["content"])
        assert "read note.txt" in last_text and "PLAIN_NOTE_42" not in last_text, f"text path was attached:\n{last_text}"
        assert "[attachment" not in last_text

        # 6. A png path is always attached, even after text on the line.
        p.send("see ")
        p.send("\x1b[200~pic.png\x1b[201~")
        assert p.wait_screen("see [attachment 2]", 4.0), p.screen_text()
        assert p.wait_screen("model cannot see images", 4.0), p.screen_text()
        srv.set_script([("fast", reply("REPLY_PNG_AFTER_TEXT"))])
        m = p.mark()
        p.send("\r")
        assert p.read_until("REPLY_PNG_AFTER_TEXT", 8.0, start_pos=m), p.screen_text()
        body = srv.seen[-1][1]
        assert "[attachment 2: pic.png]" in body, f"png label missing:\n{body}"
        assert "see [attachment 2: pic.png]" in p.screen_text(), p.screen_text()

        # 7. Mixed paste with one path that must stay text keeps the whole paste as text.
        p.send("\x1b[200~note.txt " + prog + "\x1b[201~")
        assert p.wait_screen("unique_prog_9x", 4.0), p.screen_text()
        assert "[attachment 3]" not in p.screen_text(), p.screen_text()
        assert "[3] " not in p.screen_text(), p.screen_text()
        srv.set_script([("fast", reply("REPLY_MIXED"))])
        m = p.mark()
        p.send("\r")
        assert p.read_until("REPLY_MIXED", 8.0, start_pos=m), p.screen_text()
        last_user = json.loads(srv.seen[-1][1])["messages"][-1]
        last_text = "".join(b.get("text", "") for b in last_user["content"])
        assert "note.txt " + prog in last_text, f"mixed paste changed:\n{last_text}"
        assert "PLAIN_NOTE_42" not in last_text and "[attachment" not in last_text, f"mixed paste attached:\n{last_text}"

        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        print("PASS pasted-paths-stay-text")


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


AGENT_FIXTURE = """#!/bin/sh
echo "start $*" >> '{log}'
echo $$ >> '{pids}'
session="sess-$$"
if [ "$1" = "--resume" ]; then session="$2"; fi
while IFS= read -r line; do
  case "$line" in
    *'"reply"'*) printf '%s\\n' "$line" >> '{log}'; printf '%s\\n' '{{"type":"TextDelta","text":"PERMIT_ANSWERED"}}' '{{"type":"Done","reason":"end_turn"}}' ;;
    *'"cancel"'*) printf '%s\\n' '{{"type":"Done","cancelled":true}}' ;;
    *)
      printf '%s\\n' "$line" >> '{log}'
      printf '{{"type":"Session","id":"%s"}}\\n' "$session"
      case "$line" in
        *HOLD*) ;;
        *PERMIT*) printf '%s\\n' '{{"type":"Approval","id":"p1","tool":"shell","input":{{"command":"echo hi"}},"description":"Run it"}}' ;;
        *) printf '%s\\n' '{{"type":"TextDelta","text":"FIXTURE_REPLY"}}' '{{"type":"Done","reason":"end_turn"}}' ;;
      esac ;;
  esac
done
"""


def make_chat_agent(env, td, cid="fixbot"):
    """A stand-in agent program that logs its starts and messages."""
    log, pids = os.path.join(td, "agent.log"), os.path.join(td, "agent.pids")
    cdir = os.path.join(env["XDG_CONFIG_HOME"], "bloodrun", "connectors", cid)
    os.makedirs(cdir, exist_ok=True)
    run = os.path.join(cdir, "fixture")
    _write(run, AGENT_FIXTURE.format(log=log, pids=pids))
    os.chmod(run, 0o755)
    _write(os.path.join(cdir, "connector.toml"),
           f'[connector]\nid = "{cid}"\nprogram = "{run}"\nspeaks = "jsonl"\nstart = []\nresume = ["--resume", "{{session}}"]\n')
    _write(os.path.join(cdir, "map.lua"), """
function map(line) return line end
function prompt(text) return {type='prompt',text=text} end
function cancel() return {type='cancel'} end
function approval(id, allow, why) return {type='reply',id=id,allow=allow,why=why} end
""")
    return log, pids


def agents_alive(pids):
    alive = []
    for line in open(pids).read().split():
        try:
            os.kill(int(line), 0)
            alive.append(line)
        except OSError:
            pass
    return alive


def pick_model(p, text):
    p.send("\x0c")
    assert p.wait_screen("Add an agent", 5.0) or p.wait_screen("fixbot", 2.0), p.screen_text()
    p.send(text)
    p.drain(0.4)
    p.send("\r")


def test_new_chat_starts_on_the_last_agent(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, _ = make_env(td, srv.port)
        log, pids = make_chat_agent(env, td)
        cfg = _cfg_path(env)
        text = open(cfg).read()
        _write(cfg, 'default_model = "local/m1"\n' + text)

        def session(*checks):
            p = PtyProc([], env, cwd=proj)
            try:
                for check in checks:
                    check(p)
                p.send("/quit\r")
                p.wait_exit(6.0)
            finally:
                p.close()

        def shows(text):
            return lambda p: (p.wait_screen(text, 8.0) or (_ for _ in ()).throw(AssertionError(p.screen_text())))

        def pick(name):
            return lambda p: pick_model(p, name)

        session(shows("m1"), pick("fixbot"), shows("model: [fixbot]"))
        srv.set_script([])

        def answers(p):
            p.send("hello again\r")
            assert p.wait_screen("FIXTURE_REPLY", 8.0), p.screen_text()

        session(shows("[fixbot]"), answers)

        # The agent goes away: say why and use our own model.
        program = os.path.join(env["XDG_CONFIG_HOME"], "bloodrun", "connectors", "fixbot", "fixture")
        os.rename(program, program + ".gone")
        session(shows("is not installed."), shows("Using m1 instead."))

        # Back again, it is still the remembered one. Picking our model forgets it.
        os.rename(program + ".gone", program)
        session(shows("[fixbot]"), pick("m2"), shows("switched model to local/m2"))

        def no_agent(p):
            assert p.wait_screen("m2", 8.0), p.screen_text()
            p.drain(0.5)
            assert "[fixbot]" not in p.screen_text(), p.screen_text()

        session(no_agent)
    print("PASS new-chat-starts-on-the-last-agent")


def test_old_chat_with_tools_own_sign_in_asks_for_account(srv):
    """A chat saved with a tool's own sign-in never uses it again: it asks for an account and keeps the message."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, _ = make_env(td, srv.port, with_provider=False)
        log, pids = make_chat_agent(env, td)
        p = PtyProc([], env, cwd=proj)
        assert p.wait_screen("No model connected yet", 5.0), p.screen_text()
        pick_model(p, "fixbot")
        assert p.wait_screen("model: [fixbot]", 5.0), p.screen_text()
        p.send("hello agent\r")
        assert p.wait_screen("FIXTURE_REPLY", 8.0), p.screen_text()
        p.send("/quit\r")
        p.wait_exit(6.0)
        p.close()
        toml = os.path.join(env["XDG_CONFIG_HOME"], "bloodrun", "connectors", "fixbot", "connector.toml")
        old = open(toml).read()
        # The keys Claude Code, Antigravity and Codex have now.
        _write(toml, old + '\n[account]\nfolder = "FIXBOT_HOME"\nlogin = ["login"]\nstatus = ["status"]\nsign_in_here = true\n')
        p = PtyProc(["-c"], env, cwd=proj)
        assert p.wait_screen("Switch Model", 8.0), p.screen_text()
        p.drain(1.0)
        print(p.screen_text())
        p.send("\x1b")
        assert p.wait_gone_screen("Switch Model", 3.0), p.screen_text()
        p.drain(0.6)
        p.send("after the rule\r")
        p.drain(3.0)
        print(p.screen_text())
        assert "after the rule" not in open(log).read(), "the tool's own sign-in was used"
        assert "after the rule" in p.screen_text(), p.screen_text()
        p.close()
        assert agents_alive(pids) == []
        print("PASS old-chat-asks-for-account")


def test_agent_program_in_chat(srv):
    """An agent program answers in the chat, with and without an API model, and survives a restart."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, _ = make_env(td, srv.port, with_provider=False)
        log, pids = make_chat_agent(env, td)
        p = PtyProc([], env, cwd=proj)
        assert p.wait_screen("No model connected yet", 5.0), p.screen_text()
        pick_model(p, "fixbot")
        assert p.wait_screen("model: [fixbot]", 5.0), p.screen_text()
        assert not os.path.exists(pids), "picking an agent must not start it"
        p.send("hello agent\r")
        assert p.wait_screen("FIXTURE_REPLY", 8.0), p.screen_text()
        assert "hello agent" in open(log).read()
        assert "ctx" not in p.screen_text(), p.screen_text()
        p.send("PERMIT this\r")
        assert p.wait_screen("Run this command?", 6.0), p.screen_text()
        assert "Edit command" not in p.screen_text(), p.screen_text()
        p.drain(0.5)
        p.send("y\r")
        assert p.wait_screen("PERMIT_ANSWERED", 6.0), p.screen_text()
        assert '"allow":true' in open(log).read(), open(log).read()
        p.send("\x0c")
        assert p.wait_screen("Add your own agent", 5.0), p.screen_text()
        assert "agent:" not in p.screen_text() and "Active: fixbot" in p.screen_text(), p.screen_text()
        p.send("\x1b")
        assert p.wait_gone_screen("Add your own agent", 3.0), p.screen_text()
        p.drain(1.5)  # an Esc right after a closed popup does not count
        p.send("HOLD this\r")
        assert wait_file_has(log, "HOLD this", p=p), p.screen_text()
        p.drain(0.3)
        press_stop(p)
        assert p.wait_screen("cancelled", 6.0), p.screen_text()
        p.send("/quit\r")
        p.wait_exit(6.0)
        p.close()
        assert agents_alive(pids) == [], "agent still running after quit"
        p = PtyProc(["-c"], env, cwd=proj)
        assert p.wait_screen("FIXTURE_REPLY", 8.0), p.screen_text()
        p.send("after restart\r")
        assert wait_file_has(log, "after restart", 8.0, p=p), p.screen_text()
        assert "start --resume sess-" in open(log).read(), open(log).read()
        p.drain(0.5)
        p.send("/quit\r")
        p.wait_exit(6.0)
        p.close()
        assert agents_alive(pids) == []
        print("PASS agent-chat-without-api-model")

    with tempfile.TemporaryDirectory() as td:
        env, proj, _ = make_env(td, srv.port)
        log, pids = make_chat_agent(env, td)
        srv.set_script([("fast", reply("API_ONE"))])
        base = len(srv.seen)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("first question\r")
        assert p.wait_screen("API_ONE", 8.0), p.screen_text()
        pick_model(p, "fixbot")
        assert p.wait_screen("model: [fixbot]", 5.0), p.screen_text()
        p.send("second question\r")
        assert p.wait_screen("FIXTURE_REPLY", 8.0), p.screen_text()
        got = open(log).read()
        assert "first question" in got and "API_ONE" in got and "second question" in got, got
        pick_model(p, "m1")
        assert p.wait_screen("switched model to local/m1", 5.0), p.screen_text()
        srv.set_script([("fast", reply("API_TWO"))])
        p.send("third question\r")
        assert p.wait_screen("API_TWO", 8.0), p.screen_text()
        last = srv.seen[-1][1]
        assert len(srv.seen) > base and "second question" in last and "FIXTURE_REPLY" in last, last[-1500:]
        assert agents_alive(pids) == [], "agent still running after switching away"
        p.send("/quit\r")
        p.wait_exit(6.0)
        p.close()
        print("PASS agent-chat-switching")


def open_connect(p):
    """Start screen shows the empty state; /connect opens the provider setup."""
    assert p.wait_screen("No model connected yet", 5.0), p.screen_text()
    p.send("/connect\r")
    assert p.wait_screen("Pick how to run models", 5.0), p.screen_text()


def wait_file_has(path, needle, timeout=4.0, p=None):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if needle in open(path).read():
                return True
        except OSError:
            pass
        if p is not None:
            p.drain(0.05)
        else:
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
            assert p.wait_screen(label, 3.0), p.screen_text()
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
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=100, rows=40)
        assert p.wait_screen("m1", 5.0), p.screen_text()
        assert "high" not in p.screen_text()
        # /thinking opens the picker with all four levels when support is unknown.
        p.send("/thinking\r")
        assert p.wait_screen("Thinking level", 4.0), p.screen_text()
        scr = p.screen_text()
        assert "Off" in scr and "Low" in scr and "Medium" in scr and "High" in scr, scr
        assert "current" in scr and "up/down move, enter set, esc" in scr, scr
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
        assert p.wait_screen("auto", 3.0), p.screen_text()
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
        p2 = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=100, rows=40)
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
        p.send("/context\r")
        assert p.wait_screen("Context & Prompt Cache", 4.0), p.screen_text()
        p.drain(0.3)
        cs = p.screen_text()
        assert "$0.0025" in cs and "SESSION COST" in cs, cs
        p.send("\x1b")
        assert p.wait_gone_screen("Context & Prompt Cache", 3.0), p.screen_text()
        p.send("/model\r")
        assert p.wait_screen("Switch Model", 4.0), p.screen_text()
        sw = p.screen_text()
        assert "$2.00 / $10.00 per 1M" in sw, sw
        assert "m-plain" in sw, sw
        assert "price not listed" not in sw and "unknown" not in sw and "$0.00" not in sw, sw
        p.send("\x1b")
        assert p.wait_gone_screen("Switch Model", 3.0), p.screen_text()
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
        assert p.wait_screen("Switch Model", 4.0), p.screen_text()
        sw = p.screen_text()
        assert "$2.00 / $8.00 per 1M" in sw, sw
        assert "200k" in sw, sw
        assert "price not listed" not in sw and "unknown" not in sw, sw
        p.send("\x1b")
        assert p.wait_gone_screen("Switch Model", 3.0), p.screen_text()
        m = p.mark()
        p.send("hi\r")
        assert p.read_until("CAT_OK", 8.0, start_pos=m), p.screen_text()
        p.send("/context\r")
        assert p.wait_screen("Context & Prompt Cache", 4.0), p.screen_text()
        p.drain(0.3)
        cs = p.screen_text()
        assert "$0.0024" in cs and "SESSION COST" in cs, cs
        assert "200k tokens in use" in cs or "of 200k tokens in use" in cs, cs
        p.send("\x1b")
        assert p.wait_gone_screen("Context & Prompt Cache", 3.0), p.screen_text()
        # Cached on disk; the catalog stamp prevents a second fetch within the day.
        assert os.path.exists(os.path.join(data_dir, "cache", "catalog.checked")) or os.path.exists(os.path.join(data_dir, "catalog.checked")), "catalog stamp missing"
        limits_p = os.path.join(data_dir, "cache", "limits.json")
        if not os.path.exists(limits_p):
            limits_p = os.path.join(data_dir, "limits.json")
        limits_raw = open(limits_p).read()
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
        assert p2.wait_screen("Switch Model", 4.0), p2.screen_text()
        assert "$2.00 / $8.00 per 1M" in p2.screen_text(), p2.screen_text()
        p2.send("\x1b")
        assert p2.wait_gone_screen("Switch Model", 3.0), p2.screen_text()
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
        p.send("/context\r")
        assert p.wait_screen("Context & Prompt Cache", 4.0), p.screen_text()
        p.drain(0.3)
        assert "$0.0046" in p.screen_text() and "SESSION COST" in p.screen_text(), p.screen_text()
        p.send("\x1b")
        assert p.wait_gone_screen("Context & Prompt Cache", 3.0), p.screen_text()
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

        # A draft stays with its own chat across new and switch.
        p.send("draft for second")
        p.send("\x14")
        assert p.wait_screen("new session", 5.0), p.screen_text()
        p.drain(0.2)
        assert "draft for second" not in p.screen_text(), p.screen_text()
        p.send("/sessions\r")
        assert p.wait_screen("Chat history", 5.0), p.screen_text()
        p.send("Second")
        p.drain(0.2)
        p.send("\r")
        assert p.wait_screen("SECOND_REPLY", 5.0), p.screen_text()
        p.drain(0.2)
        assert "draft for second" in p.screen_text(), p.screen_text()
        print("PASS history-drafts-stay-with-chat")

        p.send("\x15")
        p.drain(0.1)
        p.send("/sessions\r")
        assert p.wait_screen("Chat history", 5.0), p.screen_text()
        p.drain(0.2)
        hist = p.screen_text()
        print("HISTORY SCREEN 100x30:\n" + hist)
        assert "Second Renamed" in hist and "first chat topic" in hist, hist
        assert "ago" in hist or "just now" in hist, hist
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


def test_work_line_details_and_pinned_panel(srv):
    """One line tells the work, ctrl+r opens it, and a pinned panel is remembered and steps aside when narrow."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port)
        items = [{"text": "Read the code", "status": "done"}, {"text": "Fix the bug", "status": "active"}, {"text": "Run the tests", "status": "pending"}]
        srv.set_script([
            ("fast", reply(calls=[("c1", "todo", {"items": items})])),
            ("fast", reply("PLANNED_OK")),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=120, rows=36)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.drain(0.3)
        assert "open ^r" not in p.screen_text(), p.screen_text()
        p.send("plan\r")
        assert p.wait_screen("PLANNED_OK", 8.0), p.screen_text()
        assert p.wait_screen("open ^r", 3.0), p.screen_text()
        scr = p.screen_text()
        assert "◐ Fix the bug" in scr and "1/3" in scr and "TASKS" not in scr, scr
        p.send("\x12")
        assert p.wait_screen("pin to side", 3.0), p.screen_text()
        assert "Run the tests" in p.screen_text(), p.screen_text()
        p.send("\x1b")
        assert p.wait_gone_screen("pin to side", 3.0), p.screen_text()
        p.send("\x12")
        assert p.wait_screen("pin to side", 3.0), p.screen_text()
        pos = p.screen.find("pin to side")
        p.mouse_click(pos[1] + 2, pos[0])
        assert p.wait_screen("unpin ^r", 3.0), p.screen_text()
        scr = p.screen_text()
        assert "TASKS" in scr and "Run the tests" in scr and "open ^r" not in scr, scr
        assert "pin_panel = true" in open(_cfg_path(env)).read()
        # Narrow: back to the line. Wide again: the panel returns.
        p.resize(90, 36)
        assert p.wait_screen("open ^r", 4.0), p.screen_text()
        assert "unpin ^r" not in p.screen_text(), p.screen_text()
        p.resize(120, 36)
        assert p.wait_screen("unpin ^r", 4.0), p.screen_text()
        sid = os.path.basename(glob.glob(os.path.join(data_dir, "sessions", "*.jsonl"))[0])[:-6]
        p.send("/quit\r")
        assert p.wait_exit(5.0) == 0
        p.close()
        # The next start remembers it, and unpinning is remembered too.
        p2 = PtyProc(["--session", sid, "--model", "local/m1"], env, cwd=proj, cols=120, rows=36)
        assert p2.wait_screen("unpin ^r", 6.0), p2.screen_text()
        p2.send("\x12")
        assert p2.wait_screen("open ^r", 3.0), p2.screen_text()
        assert "pin_panel = false" in open(_cfg_path(env)).read()
        p2.send("/rail\r")
        assert p2.wait_screen("unpin ^r", 3.0), p2.screen_text()
        # The message box grows with its text.
        top = p2.screen.find("❯")[0]
        p2.send("\x1b[200~one\ntwo\nthree\x1b[201~")
        assert p2.wait_screen("three", 3.0), p2.screen_text()
        assert p2.screen.find("❯ one")[0] == top - 2, p2.screen_text()
        p2.close()
    print("PASS work-line-details-and-pinned-panel")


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
        assert p.wait_screen("◐ Fix the bug", 3.0), p.screen_text()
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
        assert "Fix the bug" not in p.screen_text(), f"The new chat shows the old to-do list:\n{p.screen_text()}"
        p.send("/sessions\r")
        assert p.wait_screen("Chat history", 5.0), p.screen_text()
        p.drain(0.2)
        p.send("\r")
        assert p.wait_screen("KEPT_ANSWER", 5.0), p.screen_text()
        p.drain(0.3)
        now = p.screen_text()
        assert "TAKEN_BACK_ANSWER" not in now, f"An undone answer came back:\n{now}"
        assert "◐ Fix the bug" in now and "1/2" in now, f"The to-do list did not come back:\n{now}"
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        print("PASS history-keeps-undo-and-todo")


def test_chat_opens_in_its_own_folder(srv):
    def route(body):
        text = json.dumps(body.get("messages", []))
        if _main_or_sub(body) != "main":
            return _routed_reply("title")
        if "where are you" in text and '"own1"' not in text:
            return _routed_reply(calls=[("own1", "shell", {"command": "pwd"})])
        return _routed_reply("FOLDER_REPLY" if "where are you" in text else "PLAIN_REPLY")

    route_srv = RouteServer(route)
    try:
        with tempfile.TemporaryDirectory() as td:
            env, proj, _ = make_env(td, route_srv.port, with_provider=True)
            own = os.path.join(td, "ownfolder")
            os.makedirs(own)
            _init_git_project(own)
            a = PtyProc(["--model", "local/m1"], env, cwd=own, cols=100, rows=30)
            assert a.wait_screen("● ready", 5.0), a.screen_text()
            a.send("chat of the other folder\r")
            assert a.wait_screen("PLAIN_REPLY", 10.0), a.screen_text()
            assert a.wait_screen("● ready", 5.0), a.screen_text()
            a.send("/quit\r")
            assert a.wait_exit(5.0) == 0
            a.close()

            # Started with a message, which must not be sent again over there.
            p = PtyProc(["--model", "local/m1", "first message here"], env, cwd=proj, cols=100, rows=30)
            assert p.wait_screen("PLAIN_REPLY", 10.0), p.screen_text()
            assert p.wait_screen("● ready", 5.0), p.screen_text()
            p.send("/sessions\r")
            assert p.wait_screen("Chat history", 5.0), p.screen_text()
            p.send("\t")
            assert p.wait_screen("2 · all folders", 5.0), p.screen_text()
            p.send("\x1b[B")
            p.drain(0.2)
            p.send("\r")
            assert p.wait_screen("Open in ownfolder", 5.0), p.screen_text()
            p.send("\r")
            assert p.wait_screen("chat of the other folder", 8.0), p.screen_text()
            assert p.wait_screen("● ready", 5.0), p.screen_text()
            p.drain(0.5)
            assert "Chat history" not in p.screen_text(), p.screen_text()
            assert "first message here" not in p.screen_text(), p.screen_text()
            p.send("where are you\r")
            if p.wait_screen("Run this command?", 3.0):
                assert "ownfolder" in p.screen_text(), p.screen_text()
                time.sleep(0.4)
                p.send("y\r")
            assert p.wait_screen("FOLDER_REPLY", 10.0), p.screen_text()
            sent = json.dumps([b for _, b in route_srv.seen][-3:])
            assert os.path.realpath(own) in sent, sent[-1500:]
            p.close()
            print("PASS chat-opens-in-its-own-folder")
    finally:
        route_srv.close()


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

        p.send("/sessions\r")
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
        assert "Open in proj2" in other_screen and "Open here" in other_screen, other_screen
        p.send("n")
        p.drain(0.15)
        assert "belongs to another folder" not in p.screen_text(), p.screen_text()
        p.send("\r")
        assert p.wait_screen("belongs to another folder", 5.0), p.screen_text()
        # Enter picks the chat's folder; when it is gone the question stays.
        os.rename(proj2, proj2 + "-away")
        p.send("\r")
        assert p.wait_screen("no longer exists", 5.0), p.screen_text()
        assert "Open here" in p.screen_text(), p.screen_text()
        os.rename(proj2 + "-away", proj2)
        p.send("y")
        assert p.wait_screen("OTHER_REPLY", 5.0), p.screen_text()
        p.drain(0.2)
        assert "other folder chat" in p.screen_text(), p.screen_text()
        print("PASS history-other-folder-confirm-open")

        # Opening a chat while a turn is running asks to stop it first.
        gate = threading.Event()
        srv.set_script([("hold", (gate, reply("SLOW_REPLY")))])
        next_request = len(srv.seen) + 1
        p.send("slow request\r")
        assert wait_seen(srv, next_request, 5.0, p), p.screen_text()
        p.send("queued for slow chat\r")
        click_text(p, "+ New")
        assert p.wait_screen("Still working. Switching chats will stop it.", 5.0), p.screen_text()
        click_text(p, "Stay")
        assert p.wait_gone_screen("Stop and switch", 5.0), p.screen_text()
        click_text(p, "Chats")
        assert p.wait_screen("Chat history", 5.0), p.screen_text()
        p.send("\t")
        p.send("here")
        p.drain(0.2)
        p.send("\r")
        assert p.wait_screen("Still working. Switching chats will stop it.", 5.0), p.screen_text()
        click_text(p, "Stop and switch")
        assert p.wait_screen("HERE_REPLY", 8.0), p.screen_text()
        p.drain(0.2)
        assert "SLOW_REPLY" not in p.screen_text(), p.screen_text()
        gate.set()
        time.sleep(0.1)
        print("PASS history-stop-running-before-open")

        # The header starts a new chat; the old one stays in the list.
        click_text(p, "+ New")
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
        assert "queued for slow chat" in p.screen_text(), p.screen_text()
        click_text(p, "Chats")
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
        press_stop(p)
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
        assert p.wait_screen("attach file or skill", 4.0), f"picker did not open:\n{p.screen_text()}"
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
        # 8. Reopening the chat shows the attachment label with its file name.
        files = sorted(glob.glob(os.path.join(data_dir, "sessions", "*.jsonl")))
        assert files
        sid = os.path.basename(files[0])[:-6]
        p2 = PtyProc(["--session", sid, "--model", "local/m1"], env, cwd=proj)
        assert p2.read_until("m1", 5.0), p2.screen_text()
        seen_label = False
        for _ in range(80):
            if "[attachment 2: widget.txt] look" in p2.screen_text():
                seen_label = True
                break
            p2.send("\x1b[<64;20;10M")
            p2.drain(0.03)
        assert seen_label, f"attachment label missing after reopen:\n{p2.screen_text()}"
        assert "[attachment 2] look" not in p2.screen_text()
        p2.send("/quit\r")
        rc2 = p2.wait_exit(4.0)
        p2.close()
        assert rc2 == 0
        print("PASS 58-reopen-shows-attachment-label")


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


def _tiny_pdf(pages_text):
    """Build a small PDF with Helvetica text streams (None for a blank page)."""
    n = len(pages_text)
    kids = " ".join(f"{3+i} 0 R" for i in range(n))
    font_obj = 3 + n
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        ("<< /Type /Pages /Kids [%s] /Count %d >>" % (kids, n)).encode(),
    ]
    for i in range(n):
        content_obj = 4 + n + i
        objs.append(("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 %d 0 R >> >> /Contents %d 0 R >>" % (font_obj, content_obj)).encode())
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for t in pages_text:
        if t is None:
            stream = b"BT ET"
        else:
            esc = t.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            stream = ("BT /F1 24 Tf 72 720 Td (%s) Tj ET" % esc).encode()
        objs.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for i, ob in enumerate(objs, 1):
        offsets.append(len(out))
        out += (b"%d 0 obj\n" % i) + ob + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n" % (len(objs) + 1)
    out += b"0000000000 65535 f \n"
    for off in offsets[1:]:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


LOCKED_PDF_B64 = "JVBERi0xLjcKJb/3ov4KMSAwIG9iago8PCAvRXh0ZW5zaW9ucyA8PCAvQURCRSA8PCAvQmFzZVZlcnNpb24gLzEuNyAvRXh0ZW5zaW9uTGV2ZWwgOCA+PiA+PiAvUGFnZXMgMiAwIFIgL1R5cGUgL0NhdGFsb2cgPj4KZW5kb2JqCjIgMCBvYmoKPDwgL0NvdW50IDIgL0tpZHMgWyAzIDAgUiA0IDAgUiBdIC9UeXBlIC9QYWdlcyA+PgplbmRvYmoKMyAwIG9iago8PCAvQ29udGVudHMgNSAwIFIgL01lZGlhQm94IFsgMCAwIDYxMiA3OTIgXSAvUGFyZW50IDIgMCBSIC9SZXNvdXJjZXMgPDwgL0ZvbnQgPDwgL0YxIDYgMCBSID4+ID4+IC9UeXBlIC9QYWdlID4+CmVuZG9iago0IDAgb2JqCjw8IC9Db250ZW50cyA3IDAgUiAvTWVkaWFCb3ggWyAwIDAgNjEyIDc5MiBdIC9QYXJlbnQgMiAwIFIgL1Jlc291cmNlcyA8PCAvRm9udCA8PCAvRjEgNiAwIFIgPj4gPj4gL1R5cGUgL1BhZ2UgPj4KZW5kb2JqCjUgMCBvYmoKPDwgL0xlbmd0aCA4MCAvRmlsdGVyIC9GbGF0ZURlY29kZSA+PgpzdHJlYW0KpArNHM6f+Uwx+gpuI7WSNsSj0uHvqNCEEOh/W+EpEM2Aej/aS/oY8ZhfnHZd06W3lDB4pMCOn57ziOItjcGfLxJ1Y/r40wMkIqU0JlOhipBlbmRzdHJlYW0KZW5kb2JqCjYgMCBvYmoKPDwgL0Jhc2VGb250IC9IZWx2ZXRpY2EgL1N1YnR5cGUgL1R5cGUxIC9UeXBlIC9Gb250ID4+CmVuZG9iago3IDAgb2JqCjw8IC9MZW5ndGggODAgL0ZpbHRlciAvRmxhdGVEZWNvZGUgPj4Kc3RyZWFtCsrnsDI1qJpuhP8xOcYjZ0Sf104XCeALRkFdvMf+vKt8HAV/p6zZr/WZCBocew/Drv69zDzZQkCkj0SD3lIkga1rwnX0E4Ni1WGdYnw+HmYwZW5kc3RyZWFtCmVuZG9iago4IDAgb2JqCjw8IC9DRiA8PCAvU3RkQ0YgPDwgL0F1dGhFdmVudCAvRG9jT3BlbiAvQ0ZNIC9BRVNWMyAvTGVuZ3RoIDMyID4+ID4+IC9GaWx0ZXIgL1N0YW5kYXJkIC9MZW5ndGggMjU2IC9PIDwwN2RlM2ViOTJlN2E3NzRiYzc4OTMwYmQ1ZDlhZDM5MTlmYTIzZGViZmMxM2UxYTZiOTEwZjNhMmUzOWVlMDNkYWMwNTA1YmRjNDEyNWU3NDQ5YzRhNjgyMjA0Yjc3OWE+IC9PRSA8ZjkzNzA4NjNjNzJhODk2NGZmODViNDJlNmUxZjBjZjcxNzc0ZWQ1OGNjNDZkNjhhODUzNjY0N2JiZjdkNTViZj4gL1AgLTQgL1Blcm1zIDw5NDBlNjhjODljNjU3NmRhMjNkZjAzNTRjN2QzZTI3Nz4gL1IgNiAvU3RtRiAvU3RkQ0YgL1N0ckYgL1N0ZENGIC9VIDwwODU5NTkxOWNjYzRjZmRmM2FlOTkyYTAwMGRkMmIzMjZhNDgyZjRjYmRlOWY2ZGY0Mjk4MzJiMGU1MTExYjJlYzRiNzkyNDM5MGUzNzIzYTk0OTg2MTJmNDI3NzM5YzY+IC9VRSA8NzM2ZTM4NTRjMjA5ODczZGMwYjI4ZGRjZTNmZDNkNGFjMjRlMWE5NDk0ZTJkMmY1ZWJiMGRhMmI5NTc2OTQ4NT4gL1YgNSA+PgplbmRvYmoKeHJlZgowIDkKMDAwMDAwMDAwMCA2NTUzNSBmIAowMDAwMDAwMDE1IDAwMDAwIG4gCjAwMDAwMDAxMzAgMDAwMDAgbiAKMDAwMDAwMDE5NSAwMDAwMCBuIAowMDAwMDAwMzIzIDAwMDAwIG4gCjAwMDAwMDA0NTEgMDAwMDAgbiAKMDAwMDAwMDYwMSAwMDAwMCBuIAowMDAwMDAwNjcxIDAwMDAwIG4gCjAwMDAwMDA4MjEgMDAwMDAgbiAKdHJhaWxlciA8PCAvUm9vdCAxIDAgUiAvU2l6ZSA5IC9JRCBbPDNhZmQzMzg1MzQ2ZjYxYTk4MjFiOTMyZWY4NDJkNmZkPjwzYWZkMzM4NTM0NmY2MWE5ODIxYjkzMmVmODQyZDZmZD5dIC9FbmNyeXB0IDggMCBSID4+CnN0YXJ0eHJlZgoxMzY4CiUlRU9GCg=="


def _big_pdf(pages_n=110, lines_n=10):
    """PDF with many short text lines, enough to exceed the 48 KiB page text cap."""
    line = "CUTWORD " * 8
    line = line[:62]
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        ("<< /Type /Pages /Kids [%s] /Count %d >>" % (" ".join(f"{3+i} 0 R" for i in range(pages_n)), pages_n)).encode(),
    ]
    font_obj = 3 + pages_n
    for i in range(pages_n):
        content_obj = 4 + pages_n + i
        objs.append(("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 %d 0 R >> >> /Contents %d 0 R >>" % (font_obj, content_obj)).encode())
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    esc = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream_lines = ["BT /F1 12 Tf"]
    for ln in range(lines_n):
        stream_lines.append("1 0 0 1 72 %d Tm (%s) Tj" % (740 - ln * 16, esc))
    stream_lines.append("ET")
    stream = "\n".join(stream_lines).encode()
    for _ in range(pages_n):
        objs.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for i, ob in enumerate(objs, 1):
        offsets.append(len(out))
        out += (b"%d 0 obj\n" % i) + ob + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n" % (len(objs) + 1)
    out += b"0000000000 65535 f \n"
    for off in offsets[1:]:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


def test_pdf_text_for_text_only_model(srv):
    if sys.platform != "darwin" and shutil.which("pdftotext") is None:
        print("SKIP pdf text: needs macOS PDFKit or pdftotext")
        return
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        open(os.path.join(proj, "doc.pdf"), "wb").write(_tiny_pdf(["Alpha page one", "Beta page two"]))
        open(os.path.join(proj, "scan.pdf"), "wb").write(_tiny_pdf([None, None]))
        open(os.path.join(proj, "mixed.pdf"), "wb").write(_tiny_pdf(["Mixed page one", None, "Mixed page three"]))
        open(os.path.join(proj, "big.pdf"), "wb").write(_big_pdf())
        open(os.path.join(proj, "locked.pdf"), "wb").write(base64.b64decode(LOCKED_PDF_B64))
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=100, rows=30)
        assert p.read_until("m1", 5.0), p.screen_text()
        time.sleep(0.4)
        p.drain(0.1)

        # 1. PDF on a model that takes no PDF: strip says text is sent, page text reaches the model.
        p.send("\x1b[200~doc.pdf\x1b[201~")
        assert p.wait_screen("[1] doc.pdf", 4.0), f"pdf chip missing:\n{p.screen_text()}"
        assert p.wait_screen("text sent", 6.0), f"strip does not say text is sent:\n{p.screen_text()}"
        srv.set_script([("fast", reply("REPLY_PDF"))])
        m = p.mark()
        p.send(" read this\r")
        assert p.read_until("REPLY_PDF", 8.0, start_pos=m), p.screen_text()
        body = srv.seen[-1][1]
        assert "[attachment 1: doc.pdf]" in body, f"pdf label missing:\n{body}"
        assert "PDF text sent instead of the file" in body, f"text-sent note missing:\n{body}"
        assert "--- page 1 ---\\nAlpha page one" in body, f"page 1 text missing:\n{body}"
        assert "--- page 2 ---\\nBeta page two" in body, f"page 2 text missing:\n{body}"
        assert "application/pdf" not in body and "data:application" not in body, f"PDF bytes were sent:\n{body}"
        print("PASS 60-pdf-text-sent-for-text-only-model")

        # 2. A scan with no text says so on the strip and in the request.
        p.send("\x1b[200~scan.pdf\x1b[201~")
        assert p.wait_screen("[2] scan.pdf", 4.0), f"scan chip missing:\n{p.screen_text()}"
        assert p.wait_screen("scan: no text", 6.0), f"strip does not say scan has no text:\n{p.screen_text()}"
        srv.set_script([("fast", reply("REPLY_SCAN"))])
        m = p.mark()
        p.send(" check\r")
        assert p.read_until("REPLY_SCAN", 8.0, start_pos=m), p.screen_text()
        body = srv.seen[-1][1]
        assert "looks like a scan" in body and "nothing was sent" in body, f"scan note missing:\n{body}"
        last_user = json.loads(body)["messages"][-1]
        assert last_user["role"] == "user"
        last_text = "".join(b.get("text", "") for b in last_user["content"])
        assert "Alpha page one" not in last_text and "scan.pdf" in last_text, f"scan message wrong:\n{last_text}"
        print("PASS 61-pdf-scan-says-no-text")

        # 3. The read tool on a PDF also sends page text to a model without PDF input.
        p.send("\x15")
        srv.set_script([
            ("fast", reply(calls=[("pdfread1", "read", {"path": "doc.pdf"})])),
            ("fast", reply("READ_PDF_DONE")),
        ])
        before = len(srv.seen)
        m = p.mark()
        p.send("read doc.pdf\r")
        assert p.read_until("READ_PDF_DONE", 10.0, start_pos=m), p.screen_text()
        assert wait_seen(srv, before + 2, 5.0, p), "read PDF requests missing"
        second = srv.seen[before + 1][1]
        req2 = json.loads(second)
        tool_msgs = [m for m in req2["messages"] if m["role"] == "user" and isinstance(m.get("content"), list)]
        tool_text = "".join(b.get("text", "") for b in tool_msgs[-1]["content"][0].get("content", []))
        assert "--- page 1 ---\nAlpha page one" in tool_text, f"read PDF text missing:\n{tool_text}"
        assert "PDF text sent instead of the file" in tool_text, f"read PDF note missing:\n{tool_text}"
        assert "application/pdf" not in tool_text, f"read PDF sent file bytes:\n{tool_text}"
        print("PASS 62-read-tool-pdf-text-on-text-only-model")

        # 4. @path mention on a PDF also sends page text on a text-only model.
        p.send("@")
        assert p.wait_screen("attach file or skill", 4.0), f"picker did not open:\n{p.screen_text()}"
        p.send("doc.pdf")
        p.drain(0.2)
        p.send("\r")
        assert p.wait_screen("@doc.pdf", 4.0), f"picked path missing:\n{p.screen_text()}"
        srv.set_script([("fast", reply("REPLY_MENTION"))])
        m = p.mark()
        p.send(" summarize\r")
        assert p.read_until("REPLY_MENTION", 8.0, start_pos=m), p.screen_text()
        body = srv.seen[-1][1]
        assert "[file: doc.pdf]" in body, f"mention label missing:\n{body}"
        assert "PDF text sent instead of the file" in body, f"mention PDF note missing:\n{body}"
        assert "--- page 1 ---\\nAlpha page one" in body, f"mention page text missing:\n{body}"
        assert "application/pdf" not in body, f"mention sent PDF bytes:\n{body}"
        print("PASS 63-pdf-mention-sends-page-text")

        # 5. Mixed text/blank pages keep markers; a large PDF is capped at 48 KB.
        p.send("\x1b[200~mixed.pdf\x1b[201~")
        assert p.wait_screen("[3] mixed.pdf", 4.0), f"mixed chip missing:\n{p.screen_text()}"
        assert p.wait_screen("text sent", 6.0), f"mixed strip status missing:\n{p.screen_text()}"
        srv.set_script([("fast", reply("REPLY_MIXED"))])
        m = p.mark()
        p.send(" read\r")
        assert p.read_until("REPLY_MIXED", 8.0, start_pos=m), p.screen_text()
        body = srv.seen[-1][1]
        assert "--- page 1 ---\\nMixed page one" in body, f"mixed page 1 missing:\n{body}"
        assert "--- page 2 ---\\n(no text on this page)" in body, f"mixed blank page missing:\n{body}"
        assert "--- page 3 ---\\nMixed page three" in body, f"mixed page 3 missing:\n{body}"
        print("PASS 64-pdf-mixed-pages-marked")

        p.send("\x1b[200~big.pdf\x1b[201~")
        assert p.wait_screen("[4] big.pdf", 4.0), f"big chip missing:\n{p.screen_text()}"
        assert p.wait_screen("text sent", 10.0), f"big strip status missing:\n{p.screen_text()}"
        srv.set_script([("fast", reply("REPLY_BIG"))])
        m = p.mark()
        p.send(" read\r")
        assert p.read_until("REPLY_BIG", 10.0, start_pos=m), p.screen_text()
        body = srv.seen[-1][1]
        assert "--- page 1 ---\\nCUTWORD" in body, f"big page 1 missing:\n{body[:500]}"
        assert "PDF text cut at 49152 bytes" in body, f"big PDF cut note missing:\n{body[-500:]}"
        assert len(body) < 120000, f"big PDF body too large: {len(body)}"
        print("PASS 65-pdf-text-capped-at-48k")

        # 6. Locked PDF reports that extraction failed, not a scan.
        p.send("\x1b[200~locked.pdf\x1b[201~")
        assert p.wait_screen("[5] locked.pdf", 4.0), f"locked chip missing:\n{p.screen_text()}"
        assert p.wait_screen("text not extracted", 8.0), f"locked strip status missing:\n{p.screen_text()}"
        assert "scan: no text" not in p.screen_text(), f"locked PDF shown as scan:\n{p.screen_text()}"
        srv.set_script([("fast", reply("REPLY_LOCKED"))])
        m = p.mark()
        p.send(" read\r")
        assert p.read_until("REPLY_LOCKED", 8.0, start_pos=m), p.screen_text()
        body = srv.seen[-1][1]
        assert "PDF is locked" in body and "nothing was sent" in body, f"locked note missing:\n{body}"
        assert "application/pdf" not in body, f"locked PDF bytes were sent:\n{body}"
        print("PASS 66-pdf-locked-not-scan")

        # 7. Model switch with a PDF attached keeps its text state and sends text.
        p.send("\x1b[200~doc.pdf\x1b[201~")
        assert p.wait_screen("[6] doc.pdf", 4.0), f"second pdf chip missing:\n{p.screen_text()}"
        assert p.wait_screen("text sent", 6.0), f"second pdf strip status missing:\n{p.screen_text()}"
        p.send("\x0c")
        assert p.wait_screen("Switch Model", 4.0), p.screen_text()
        p.send("m2\r")
        assert p.wait_screen("switched model to local/m2", 5.0), p.screen_text()
        p.drain(0.2)
        assert "text sent" in p.screen_text(), f"PDF text state lost on model switch:\n{p.screen_text()}"
        srv.set_script([("fast", reply("REPLY_SWITCH_PDF"))])
        m = p.mark()
        p.send(" go\r")
        assert p.read_until("REPLY_SWITCH_PDF", 8.0, start_pos=m), p.screen_text()
        body = srv.seen[-1][1]
        assert "--- page 1 ---\\nAlpha page one" in body and "application/pdf" not in body, f"switch PDF send wrong:\n{body}"
        print("PASS 67-pdf-attached-model-switch-keeps-text")

        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0


def test_pdf_permission_denied_not_extracted_on_paste(srv):
    if sys.platform != "darwin" and shutil.which("pdftotext") is None:
        print("SKIP pdf permission: needs macOS PDFKit or pdftotext")
        return
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        open(os.path.join(proj, "secret.pdf"), "wb").write(_tiny_pdf(["SECRET_PDF_BODY"]))
        cfg_path = _cfg_path(env)
        with open(cfg_path, "a") as f:
            f.write('\n[permissions]\ndeny = ["read(secret.pdf)", "read(*secret*)"]\n')
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=100, rows=30)
        assert p.read_until("m1", 5.0), p.screen_text()
        time.sleep(0.4)
        p.drain(0.1)
        p.send("\x1b[200~secret.pdf\x1b[201~")
        assert p.wait_screen("[1] secret.pdf", 4.0), f"secret chip missing:\n{p.screen_text()}"
        time.sleep(0.8)
        p.drain(0.1)
        scr = p.screen_text()
        assert "text sent" not in scr and "scan: no text" not in scr, f"denied PDF was extracted on paste:\n{scr}"
        assert "reading text" in scr, f"denied PDF chip should wait for send:\n{scr}"
        srv.set_script([("fast", reply("REPLY_DENIED"))])
        m = p.mark()
        p.send(" send it\r")
        assert p.read_until("REPLY_DENIED", 8.0, start_pos=m), p.screen_text()
        body = srv.seen[-1][1]
        assert "secret.pdf" in body and "denied" in body, f"denied PDF message missing:\n{body}"
        assert "SECRET_PDF_BODY" not in body and "application/pdf" not in body, f"denied PDF content was sent:\n{body}"
        print("PASS 68-pdf-permission-denied-not-extracted")
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0


def test_pdf_bytes_sent_for_pdf_model(srv):
    if sys.platform != "darwin" and shutil.which("pdftotext") is None:
        print("SKIP pdf model: needs macOS PDFKit or pdftotext")
        return
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        cfg_path = _cfg_path(env)
        txt = open(cfg_path).read().replace("catalog = false", "catalog = true")
        open(cfg_path, "w").write(txt)
        env["BLOODRUN_CATALOG_URL"] = f"http://127.0.0.1:{srv.port}/catalog"
        cat_body = {
            "local": {
                "id": "local",
                "name": "Local",
                "api": f"http://127.0.0.1:{srv.port}",
                "models": {"m1": {"modalities": {"input": ["text", "pdf"]}}},
            }
        }
        srv.set_catalog(cat_body)
        open(os.path.join(proj, "doc.pdf"), "wb").write(_tiny_pdf(["Alpha page one"]))
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=120, rows=36)
        assert p.read_until("m1", 5.0), p.screen_text()
        assert wait_catalog_seen(srv, 1, p), "catalog was not fetched"
        p.drain(0.5)
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        srv.set_script([("fast", reply("REPLY_PDF_BYTES"))])
        p2 = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=120, rows=36)
        assert p2.read_until("m1", 5.0), p2.screen_text()
        time.sleep(0.4)
        p2.drain(0.1)
        p2.send("\x1b[200~doc.pdf\x1b[201~")
        assert p2.wait_screen("[1] doc.pdf", 4.0), f"pdf model chip missing:\n{p2.screen_text()}"
        time.sleep(0.5)
        p2.drain(0.1)
        scr = p2.screen_text()
        assert "text sent" not in scr and "reading text" not in scr, f"pdf model got text fallback:\n{scr}"
        m = p2.mark()
        p2.send(" look\r")
        assert p2.read_until("REPLY_PDF_BYTES", 8.0, start_pos=m), p2.screen_text()
        body = srv.seen[-1][1]
        assert "application/pdf" in body, f"pdf model did not get file media:\n{body[:1000]}"
        assert "PDF text sent instead of the file" not in body and "--- page 1 ---" not in body, f"pdf model got page text:\n{body[:1000]}"
        print("PASS 69-pdf-model-still-gets-file")
        p2.send("/quit\r")
        rc2 = p2.wait_exit(4.0)
        p2.close()
        assert rc2 == 0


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
        assert p.wait_screen("MCP Servers", 4.0), p.screen_text()
        assert p.wait_screen("not started", 3.0), f"MCP screen missing server state:\n{p.screen_text()}"
        # The key hints are at the bottom, so they are drawn after the server line.
        assert p.wait_screen("On/off", 3.0), f"MCP screen missing key hints:\n{p.screen_text()}"
        scr80 = p.screen_text()
        print("MCP SCREEN 80x24:\n" + scr80)
        assert "fake" in scr80 and "not started" in scr80, scr80
        assert "Tools" in scr80 and "Restart" in scr80 and "On/off" in scr80, scr80
        # Enter lists the server's tools (starts it lazily).
        p.send("\r")
        assert p.wait_screen("echo", 8.0), f"Tools not shown:\n{p.screen_text()}"
        assert p.wait_screen("2 tools", 5.0), f"Server tools missing after Enter:\n{p.screen_text()}"
        assert p.wait_screen("failer", 3.0), f"Second tool missing:\n{p.screen_text()}"
        assert p.wait_screen("[read-only]", 3.0), f"Read-only mark missing:\n{p.screen_text()}"
        scr = p.screen_text()
        assert "2 tools" in scr and "failer" in scr, scr
        assert "[read-only]" in scr, scr
        print("MCP SCREEN TOOLS 80x24:\n" + scr)
        # Mouse click on Restart.
        pos = p.screen.find("Restart")
        assert pos is not None, p.screen_text()
        p.mouse_click(pos[1] + 1, pos[0])
        assert p.wait_screen("restarted fake", 8.0), f"Restart click failed:\n{p.screen_text()}"
        p.send("t")
        assert p.wait_screen("fake disabled", 4.0), p.screen_text()
        scr = p.screen_text()
        assert "disabled" in scr, scr
        p.send("t")
        assert p.wait_screen("not started", 4.0), f"Toggling on failed:\n{p.screen_text()}"
        # Esc returns to the session.
        p.send("\x1b")
        assert p.wait_gone_screen("MCP Servers & Skills", 4.0), p.screen_text()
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
        assert p2.wait_screen("MCP Servers", 4.0), p2.screen_text()
        assert p2.wait_screen("not started", 3.0), p2.screen_text()
        scr120 = p2.screen_text()
        print("MCP SCREEN 120x40:\n" + scr120)
        assert "fake" in scr120 and "not started" in scr120, scr120
        p2.send("\x1b")
        assert p2.wait_gone_screen("MCP Servers & Skills", 3.0), p2.screen_text()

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
        # The buttons are the last part of the box to be drawn.
        assert p2.wait_screen("Always allow mcp(fake.echo)", 4.0), f"Always allow missing:\n{p2.screen_text()}"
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
        assert p2.wait_screen("Always allowed mcp(fake.echo)", 4.0), p2.screen_text()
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
        assert p.wait_gone_screen("MCP Servers & Skills", 3.0), p.screen_text()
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
        answer_trust(p)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("\x0b")
        assert p.wait_screen("Type a command", 4.0), p.screen_text()
        p.send("mcp\r")
        assert p.wait_screen("MCP Servers", 4.0), p.screen_text()
        assert p.wait_screen("broken", 3.0), p.screen_text()
        scr = p.screen_text()
        assert "projonly" not in scr, f"Untrusted project server shown:\n{scr}"
        p.send("\r")
        assert p.wait_screen("failed", 8.0), f"Failure state missing:\n{p.screen_text()}"
        assert p.wait_screen("last error output", 4.0), f"stderr tail missing:\n{p.screen_text()}"
        assert p.wait_screen("fatal: cannot load config", 4.0), f"stderr text missing:\n{p.screen_text()}"
        scr2 = p.screen_text()
        print("MCP FAILED 80x24:\n" + scr2)
        assert "python3" in scr2 and "fatal: cannot load config" in scr2, scr2
        assert "supersecret99" not in scr2 and "leakme-777" not in scr2, scr2
        p.send("\x1b")
        assert p.wait_gone_screen("MCP Servers & Skills", 3.0), p.screen_text()
        p.send("\x15")
        p.drain(0.1)
        p.send("/quit\r")
        assert p.wait_exit(4.0) == 0
        p.close()
        print("PASS mcp empty and failed screens")


MCP_BROWSER_PY = r"""
import os, subprocess, sys
marker = os.environ.get("BROWSER_HIT", "")
if marker:
    with open(marker, "a", encoding="utf-8") as f:
        f.write(sys.argv[1] + "\n")
code = "import sys, urllib.request\nurllib.request.urlopen(sys.argv[1], timeout=20).read()\n"
subprocess.Popen([sys.executable, "-c", code, sys.argv[1]], stdin=subprocess.DEVNULL,
                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
"""


def _oauth_control(base, cfg):
    req = urllib.request.Request(
        base + "/control",
        data=json.dumps(cfg).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _start_oauth_fake(td, log_path):
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "mcpc", "http_test_server.py")
    env = dict(os.environ)
    env["OAUTH_LOG"] = log_path
    proc = subprocess.Popen(
        ["python3", script, "--port", "0", "--parent-pid", str(os.getpid())],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
    )
    line = proc.stdout.readline().strip()
    parts = dict(p.split("=", 1) for p in line.split() if "=" in p)
    assert "BASE" in parts and "PORT" in parts, f"fake OAuth server failed to start: {line!r} {proc.stderr.read()}"
    return proc, parts["BASE"]


def test_mcp_oauth_sign_in(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        oauth_log = os.path.join(td, "oauth.log")
        oproxy, base = _start_oauth_fake(td, oauth_log)
        browser = os.path.join(td, "fake_browser.py")
        _write(browser, MCP_BROWSER_PY)
        os.chmod(browser, 0o755)
        marker = os.path.join(td, "browser_hits.txt")
        env["BLOODRUN_MCP_BROWSER"] = "python3 " + browser
        env["BROWSER_HIT"] = marker
        token_path = os.path.join(data_dir, "mcp_tokens.json")
        try:
            cfg = _cfg_path(env)
            with open(cfg, "a") as f:
                f.write('\n[mcp_servers.remote]\nurl = "%s/mcp"\n' % base)

            p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
            assert p.read_until("m1", 5.0), p.screen_text()
            p.send("\x0b")
            assert p.wait_screen("Type a command", 4.0), p.screen_text()
            p.send("mcp\r")
            assert p.wait_screen("MCP Servers & Skills", 4.0), p.screen_text()
            assert p.wait_screen("not started", 4.0), p.screen_text()
            scr = p.screen_text()
            assert "remote" in scr, scr
            print("OAUTH MCP INITIAL 80x24:\n" + scr)

            # Pressing Enter tries the server; the 401 shows needs sign-in and
            # a Sign in action, and still opens no browser.
            p.send("\r")
            assert p.wait_screen("Needs sign-in", 8.0), f"needs sign-in missing:\n{p.screen_text()}"
            p.drain(0.25)
            scr = p.screen_text()
            print("OAUTH MCP NEEDS SIGN-IN 80x24:\n" + scr)
            assert "Needs sign-in" in scr and "Sign in" in scr, scr
            assert "Needs sign-in." in scr, scr
            assert not os.path.exists(marker), "browser opened before the user chose sign in"
            assert not os.path.exists(token_path), "token file written before sign in"
            log_before = open(oauth_log).read() if os.path.exists(oauth_log) else ""
            assert "/authorize" not in log_before, log_before

            # A failed sign-in reports why, returns the row to needs sign-in and
            # never turns into a successful sign-in.
            _oauth_control(base, {"register_offered": False})
            p.send("s")
            assert p.wait_screen("MCP sign-in failed for remote", 8.0), f"sign-in failure missing:\n{p.screen_text()}"
            p.drain(0.2)
            scr_fail = p.screen_text()
            assert "Needs sign-in" in scr_fail and "Sign in" in scr_fail, scr_fail
            assert not os.path.exists(marker), "browser opened on a failed preparation"
            assert open(oauth_log).read().count('"path": "/authorize"') == 0
            _oauth_control(base, {"register_offered": True})

            # Only pressing s (the Sign in action) opens the browser helper.
            p.send("s")
            assert p.wait_screen("2 tools", 20.0), f"tools not listed after sign in:\n{p.screen_text()}"
            assert p.wait_screen("Sign out", 5.0), f"Sign out action missing:\n{p.screen_text()}"
            p.drain(0.25)
            scr = p.screen_text()
            print("OAUTH MCP SIGNED IN 80x24:\n" + scr)
            assert "remote" in scr and "Sign out" in scr, scr
            assert os.path.exists(marker), "browser helper was not called"
            hits = [ln for ln in open(marker).read().splitlines() if ln.strip()]
            assert len(hits) == 1 and "code_challenge_method=S256" in hits[0] and "resource=" in hits[0], hits
            assert "code_verifier" not in hits[0], hits[0]
            assert os.path.exists(token_path), "token file missing after sign in"
            st = os.stat(token_path)
            assert (st.st_mode & 0o777) == 0o600, oct(st.st_mode)
            doc = json.load(open(token_path))
            entries = doc.get("entries", {})
            assert len(entries) == 1, doc
            entry = list(entries.values())[0]
            access = entry["access_token"]
            refresh = entry["refresh_token"]
            assert access.startswith("at-") and refresh.startswith("rt-"), entry
            screen_all = p.text()
            assert access not in screen_all and refresh not in screen_all, "token text appeared on screen"
            log_in = open(oauth_log).read()
            assert "/authorize" in log_in and "/token" in log_in and "/register" in log_in, log_in
            assert access not in log_in and refresh not in log_in, "token leaked into server log"

            # Sign out revokes, removes the saved token, and opens no browser.
            p.send("o")
            assert p.wait_screen("signed out", 10.0), f"sign out note missing:\n{p.screen_text()}"
            p.drain(0.25)
            scr = p.screen_text()
            print("OAUTH MCP SIGNED OUT 80x24:\n" + scr)
            assert "signed out of remote" in scr, scr
            doc2 = json.load(open(token_path))
            assert doc2.get("entries", {}) == {}, doc2
            log_out = open(oauth_log).read()
            assert "/revoke" in log_out, log_out
            assert len([ln for ln in open(marker).read().splitlines() if ln.strip()]) == 1

            p.send("\x1b")
            assert p.wait_gone_screen("MCP Servers & Skills", 4.0), p.screen_text()
            p.send("\x15")
            p.drain(0.1)
            p.send("/quit\r")
            assert p.wait_exit(4.0) == 0
            p.close()

            # In -p a remote server that needs a login gives a clear message
            # and still never starts a sign-in or opens the browser.
            before = len(srv.seen)
            srv.set_script([
                ("fast", reply(calls=[("mc_headless", "mcp", {"action": "list", "server": "remote"})])),
                ("fast", reply("HEADLESS_NEEDS_SIGN_IN")),
            ])
            hp = subprocess.run([BIN, "-p", "list the remote tools", "--model", "local/m1"], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
            assert hp.returncode == 0, f"-p failed: {hp.stderr}"
            assert "HEADLESS_NEEDS_SIGN_IN" in hp.stdout, hp.stdout
            assert wait_seen(srv, before + 2, 6.0), "headless model requests missing"
            body2 = json.loads(srv.seen[before + 1][1])
            dumped = json.dumps(body2)
            assert "needs sign-in" in dumped and "open /mcp" in dumped, dumped[-2000:]
            assert len([ln for ln in open(marker).read().splitlines() if ln.strip()]) == 1, "-p opened the browser"
            assert open(oauth_log).read().count('"path": "/authorize"') == 1, "-p started a sign-in"
            print("PASS mcp oauth needs sign-in, Sign in, private token, sign out, and -p message")
        finally:
            try:
                oproxy.stdin.close()
            except Exception:
                pass
            oproxy.terminate()
            try:
                oproxy.wait(timeout=3)
            except Exception:
                oproxy.kill()


MCP_BROWSER_FAIL_PY = r"""
import os, sys
path = os.environ.get("BROWSER_ARGV", "")
if path:
    with open(path, "a", encoding="utf-8") as f:
        f.write(sys.argv[1] + "\n")
mode = os.environ.get("BROWSER_MODE", "")
if mode and os.path.exists(mode):
    if open(mode, encoding="utf-8").read().strip() == "hang":
        sys.exit(0)
sys.exit(2)
"""


def test_mcp_signin_browser_failure_quoted_path_and_quit(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        oauth_log = os.path.join(td, "oauth.log")
        oproxy, base = _start_oauth_fake(td, oauth_log)
        try:
            bdir = os.path.join(td, "my browser")
            os.makedirs(bdir)
            browser = os.path.join(bdir, "fake browser.py")
            _write(browser, MCP_BROWSER_FAIL_PY)
            os.chmod(browser, 0o755)
            argv_log = os.path.join(td, "browser_argv.txt")
            mode_file = os.path.join(td, "browser_mode.txt")
            _write(mode_file, "fail\n")
            env["BLOODRUN_MCP_BROWSER"] = 'python3 "%s"' % browser
            env["BROWSER_ARGV"] = argv_log
            env["BROWSER_MODE"] = mode_file
            long_client = "c" * 350
            cfg = _cfg_path(env)
            with open(cfg, "a") as f:
                f.write('\n[mcp_servers.remote]\nurl = "%s/mcp"\nclient_id = "%s"\n' % (base, long_client))

            p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
            assert p.read_until("m1", 5.0), p.screen_text()
            p.send("\x0b")
            assert p.wait_screen("Type a command", 4.0), p.screen_text()
            p.send("mcp\r")
            assert p.wait_screen("MCP Servers & Skills", 4.0), p.screen_text()
            p.send("\r")
            assert p.wait_screen("Needs sign-in", 8.0), p.screen_text()
            p.drain(0.2)

            # A failing browser opener keeps the listener open and shows the error.
            p.send("s")
            assert p.wait_screen("could not open the browser", 10.0), p.screen_text()
            end = time.monotonic() + 5.0
            lines = []
            while time.monotonic() < end:
                if os.path.exists(argv_log):
                    lines = [ln for ln in open(argv_log).read().splitlines() if ln.strip()]
                    if lines:
                        break
                time.sleep(0.05)
            assert len(lines) == 1, lines
            url = lines[0]
            assert len(url) > 300 and ("client_id=" + long_client) in url, len(url)
            assert "code_challenge_method=S256" in url and "resource=" in url and "state=" in url, url
            # Opening the full address by hand still completes the sign-in.
            code = "import sys, urllib.request\nurllib.request.urlopen(sys.argv[1], timeout=20).read()\n"
            helper = subprocess.Popen([sys.executable, "-c", code, url], stdin=subprocess.DEVNULL,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            assert p.wait_screen("2 tools", 20.0), p.screen_text()
            helper.wait(timeout=5)
            p.send("o")
            assert p.wait_screen("signed out", 10.0), p.screen_text()
            p.drain(0.2)

            # Quit during an open sign-in is not blocked by queued work.
            _write(mode_file, "hang\n")
            p.send("s")
            end = time.monotonic() + 5.0
            lines2 = []
            while time.monotonic() < end:
                if os.path.exists(argv_log):
                    lines2 = [ln for ln in open(argv_log).read().splitlines() if ln.strip()]
                    if len(lines2) >= 2:
                        break
                time.sleep(0.05)
            assert len(lines2) == 2, lines2
            p.drain(0.2)
            p.send("\x1b")
            assert p.wait_gone_screen("MCP Servers & Skills", 4.0), p.screen_text()
            p.send("\x15")
            p.drain(0.1)
            p.send("/quit\r")
            assert p.wait_exit(4.0) == 0
            p.close()
            print("PASS mcp browser failure, full auth URL, quoted path and quit during sign-in")
        finally:
            try:
                oproxy.stdin.close()
            except Exception:
                pass
            oproxy.terminate()
            try:
                oproxy.wait(timeout=3)
            except Exception:
                oproxy.kill()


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
        assert p2.wait_gone_screen("Command Palette", 3.0), p2.screen_text()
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
        p2.wait_screen("Allow  y", 3.0)
        time.sleep(0.5)
        p2.send("y\r")
        p2.drain(0.2)
        # One yes is enough: the declared program does not ask a second time.
        assert p2.read_until("TOOLS_DONE", 10.0, start_pos=m), f"Plugin tools failed:\n{p2.screen_text()}"
        assert "wants to run" not in strip_ansi(p2.buf[m:]), p2.screen_text()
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


def test_plugin_themes_and_keys_apply(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        env["COLORTERM"] = "truecolor"
        env.pop("NO_COLOR", None)
        home = env["HOME"]
        long_theme = "a" * 60
        lua = f"""
bloodrun.command("ship", {{ about = "Ship it" }}, function(args)
  return "SHIP_KEY:" .. args
end)
bloodrun.theme("midnight", {{ bg = "#101010", surface = "#121212", accent = "#00ff00", text = "#eeeeee", text_muted = "#aaaaaa", text_dim = "#888888" }})
bloodrun.theme("dark", {{ bg = "#ff0000" }})
bloodrun.theme("{long_theme}", {{ bg = "#101010" }})
bloodrun.key("ctrl+y", "ship")
bloodrun.key("ctrl+k", "ship")
"""
        _write_plugin(home, "night", lua, version="1.0", description="Night style", caps="")
        _write_plugin(home, "extra", 'bloodrun.key("alt+x", "ship")\n', version="1.0", description="Other plugin", caps="")
        # Approve both so they load at the next start.
        cfg = os.path.join(home, ".config", "bloodrun")
        approvals = os.path.join(cfg, "plugin-approvals.toml")
        p0 = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p0.read_until("m1", 5.0), p0.screen_text()
        assert p0.wait_screen("waiting for approval", 5.0), p0.screen_text()
        p0.send("/plugins\r")
        assert p0.wait_screen("night", 4.0), p0.screen_text()
        assert p0.wait_screen("extra", 4.0), p0.screen_text()
        p0.send("a")
        assert p0.wait_screen("Approve extra", 4.0), p0.screen_text()
        p0.send("y")
        assert p0.wait_screen("Approved extra", 5.0), p0.screen_text()
        p0.send("\x1b[B")
        p0.send("a")
        assert p0.wait_screen("Approve night", 4.0), p0.screen_text()
        p0.send("y")
        assert p0.wait_screen("Approved night", 5.0), p0.screen_text()
        p0.send("\x1b")
        assert p0.wait_gone_screen("open  enter", 3.0), p0.screen_text()
        p0.send("/quit\r")
        assert p0.wait_exit(5.0) == 0
        p0.close()
        assert os.path.exists(approvals)

        srv.set_script([
            ("fast", reply("KEY_TURN_DONE", usage=(1000, 50))),
            ("fast", reply("PLAIN_TURN_DONE", usage=(1000, 50))),
        ])
        base = len(srv.seen)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        try:
            assert p.read_until("m1", 5.0), p.screen_text()
            # Plugin theme listed in the palette under Plugin themes.
            p.send("\x0b")
            assert p.wait_screen("Type a command", 4.0), p.screen_text()
            p.send("midnight")
            assert p.wait_screen("PLUGIN THEMES", 4.0), p.screen_text()
            assert p.wait_screen("theme from night", 3.0), p.screen_text()
            p.send("\x1b")
            assert p.wait_gone_screen("Command Palette", 3.0), p.screen_text()
            # Apply the plugin theme with /theme NAME: the new background
            # color is drawn.
            n = len(p.buf)
            p.send("/theme midnight\r")
            end = time.time() + 4.0
            while b"48;2;16;16;16" not in bytes(p.buf[n:]) and time.time() < end:
                p.drain(0.1)
            assert b"48;2;16;16;16" in bytes(p.buf[n:]), "plugin theme bg not drawn"
            # Plugin key ctrl+y runs the plugin command.
            m = p.mark()
            p.send("\x19")
            assert p.read_until("KEY_TURN_DONE", 8.0, start_pos=m), f"Plugin key did not run command:\n{p.screen_text()}"
            assert wait_seen(srv, base + 1, 5.0, p)
            assert "SHIP_KEY:" in srv.seen[base][1], srv.seen[base][1][-600:]
            # Another plugin cannot bind night's command to a key.
            m_x = p.mark()
            seen_before = len(srv.seen)
            p.send("\x1bx")
            time.sleep(0.5)
            assert len(srv.seen) == seen_before, "another plugin's key ran night's command"
            assert not p.read_until("SHIP_KEY:", 0.3, start_pos=m_x)
            # Built-in ctrl+k still opens the command palette, not the plugin command.
            p.send("\x0b")
            assert p.wait_screen("Type a command", 4.0), p.screen_text()
            p.send("\x1b")
            assert p.wait_gone_screen("Command Palette", 3.0), p.screen_text()
            assert not p.read_until("SHIP_KEY:", 1.0, start_pos=m), "ctrl+k ran the plugin key instead of the palette"
            # While the search overlay is open, the plugin key does nothing.
            p.send("\x06")
            assert p.wait_screen("Find:", 4.0), p.screen_text()
            seen_before = len(srv.seen)
            p.send("\x19")
            time.sleep(0.5)
            assert len(srv.seen) == seen_before, "plugin key fired while search was open"
            assert p.wait_screen("Find:", 2.0), p.screen_text()
            p.send("\x1b")
            assert p.wait_gone_screen("Find:", 3.0), p.screen_text()
            # While an approval waits, the plugin key does not answer or run.
            srv.set_script([("fast", reply(calls=[("c1", "shell", {"command": "rm -f marker-not-there.txt"})])), ("fast", reply("AFTER_APPROVAL", usage=(1000, 50)))])
            m3 = p.mark()
            p.send("run it\r")
            assert p.wait_screen("Run this command?", 8.0), p.screen_text()
            assert not p.read_until("SHIP_KEY:", 0.5, start_pos=m3)
            time.sleep(0.4)
            p.send("\x19")
            time.sleep(0.5)
            assert p.wait_screen("Run this command?", 2.0), p.screen_text()
            assert "SHIP_KEY:" not in p.screen_text(), p.screen_text()
            p.send("n\r")
            assert p.read_until("AFTER_APPROVAL", 8.0, start_pos=m3), p.screen_text()
            assert wait_seen(srv, base + 3, 5.0, p)
            p.send("/quit\r")
            assert p.wait_exit(5.0) == 0
        finally:
            p.close()
        # theme = a plugin theme in the settings file applies at start.
        cfg_path = os.path.join(cfg, "config.toml")
        with open(cfg_path, "w") as f:
            f.write('mode = "ask"\ntheme = "midnight"\n\n[provider.local]\nwire = "anthropic-messages"\nurl = "http://127.0.0.1:%d"\nkey = ""\n\n[model."local/m1"]\ncontext = 100000\n\n[cache]\ncatalog = false\n' % srv.port)
        srv.set_script([("fast", reply("P2_TURN_DONE", usage=(1000, 50)))])
        p2 = PtyProc(["--model", "local/m1"], env, cwd=proj)
        try:
            end = time.time() + 6.0
            while b"48;2;16;16;16" not in bytes(p2.buf) and time.time() < end:
                p2.drain(0.1)
            assert b"48;2;16;16;16" in bytes(p2.buf), p2.screen_text()
            assert b"48;2;16;16;16" in bytes(p2.buf), "plugin theme setting not drawn at start"
            # A theme picked during the run is not reverted when a new chat loads plugins.
            p2.send("hi\r")
            assert p2.read_until("P2_TURN_DONE", 8.0), p2.screen_text()
            p2.send("/theme dark\r")
            p2.drain(0.8)
            n0 = len(p2.buf)
            p2.send("/new\r")
            assert p2.wait_gone_screen("P2_TURN_DONE", 5.0), p2.screen_text()
            assert p2.wait_screen("new session", 5.0), p2.screen_text()
            p2.drain(0.6)
            assert b"48;2;16;16;16" not in bytes(p2.buf[n0:]), "plugin theme came back"
            p2.send("/quit\r")
            assert p2.wait_exit(5.0) == 0
        finally:
            p2.close()
        # A long plugin theme name never spills onto the screen at 80 columns.
        with open(cfg_path, "w") as f:
            f.write('mode = "ask"\ntheme = "%s"\n\n[provider.local]\nwire = "anthropic-messages"\nurl = "http://127.0.0.1:%d"\nkey = ""\n\n[model."local/m1"]\ncontext = 100000\n\n[cache]\ncatalog = false\n' % (long_theme, srv.port))
        p3 = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
        try:
            assert p3.read_until("m1", 5.0), p3.screen_text()
            p3.send("\x0b")
            assert p3.wait_screen("Type a command", 4.0), p3.screen_text()
            assert long_theme not in p3.screen_text(), p3.screen_text()
            bottom = p3.screen_text().splitlines()[-1]
            assert "● ready" in bottom or "● no model" in bottom, p3.screen_text()
            p3.send("\x1b")
            assert p3.wait_gone_screen("Command Palette", 3.0), p3.screen_text()
            p3.send("/quit\r")
            assert p3.wait_exit(5.0) == 0
        finally:
            p3.close()
        print("PASS plugin-themes-and-keys-apply")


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


def test_plugins_screen_empty_broken_mouse_and_untrusted(srv):
    # Empty screen at 80x24: two quiet lines saying how to add one.
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("/plugins\r")
        assert p.wait_screen("No plugins yet.", 5.0), p.screen_text()
        assert p.wait_screen("~/.bloodrun/plugins/", 3.0), p.screen_text()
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
        answer_trust(p)
        assert p.read_until("m1", 5.0), p.screen_text()
        assert p.wait_screen("not trusted", 5.0), p.screen_text()
        p.send("/plugins\r")
        assert p.wait_screen("projplug", 4.0), p.screen_text()
        assert p.wait_screen("not trusted", 4.0), p.screen_text()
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


def test_move_old_folders_reopen_chat_and_saved_key(srv):
    """Old ~/.config and ~/.local/share folders move to ~/.bloodrun; old chat and saved key keep working."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, _ = make_env(td, srv.port, with_provider=False)
        home = env["HOME"]
        old_cfg = os.path.join(home, ".config", "bloodrun")
        old_data = os.path.join(home, ".local", "share", "bloodrun")
        env["XDG_CONFIG_HOME"] = os.path.join(home, ".config")
        env["XDG_DATA_HOME"] = os.path.join(home, ".local", "share")
        env["BLOODRUN_DATA_HOME"] = old_data
        env["BLOODRUN_PROVIDER_URL"] = f"http://127.0.0.1:{srv.port}/v1"
        env.pop("ANTHROPIC_API_KEY", None)
        fake = "sk-old-fake-move-91"
        srv.set_models(["m-saved"])
        srv.set_script([
            ("fast", reply("OLD_CHAT_OK")),
            ("fast", reply("AFTER_MOVE_OK")),
        ])
        p = _start_listed_setup(srv, env, proj, "2", fake)
        assert p.wait_screen("Pick models at 127.0.0.1", 5.0), p.screen_text()
        p.send(" \r")
        assert p.wait_screen("Ready: m-saved at 127.0.0.1", 6.0), p.screen_text()
        assert p.wait_screen("Key saved in ~/.local/share/bloodrun/keys.json, readable only by you.", 4.0), p.screen_text()
        assert os.path.exists(os.path.join(old_cfg, "config.toml"))
        assert os.path.exists(os.path.join(old_data, "keys.json"))
        m = p.mark()
        p.send("hello old folder\r")
        assert p.read_until("OLD_CHAT_OK", 8.0, start_pos=m), p.screen_text()
        p.send("/quit\r")
        assert p.wait_exit(4.0) == 0
        p.close()
        assert os.path.isdir(old_cfg) and os.path.isdir(old_data)

        env2 = dict(env)
        for k in ("BLOODRUN_DATA_HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "BLOODRUN_PROVIDER_URL", "ANTHROPIC_API_KEY", "BLOODRUN_HOME"):
            env2.pop(k, None)
        p2 = PtyProc(["--continue"], env2, cwd=proj, cols=100, rows=30)
        assert p2.wait_screen("Your Bloodrun files are now in ~/.bloodrun", 6.0), p2.screen_text()
        assert p2.wait_screen("OLD_CHAT_OK", 6.0), p2.screen_text()
        assert p2.wait_screen("m-saved", 5.0), p2.screen_text()
        assert not os.path.exists(old_cfg) and not os.path.exists(old_data), "old folders were left behind"
        new_dir = os.path.join(home, ".bloodrun")
        assert os.path.exists(os.path.join(new_dir, "config.toml"))
        assert os.path.exists(os.path.join(new_dir, "keys.json"))
        assert os.path.isdir(os.path.join(new_dir, "sessions"))
        assert os.path.isdir(os.path.join(new_dir, "logs"))
        # One log per day, so a run around midnight can have two.
        logs = os.path.join(new_dir, "logs")
        days = [n for n in os.listdir(logs) if re.fullmatch(r"\d{4}-\d{2}-\d{2}\.log", n)]
        assert days, os.listdir(logs)
        log_text = "".join(open(os.path.join(logs, n), errors="ignore").read() for n in days)
        assert " START " in log_text and fake not in log_text
        m2 = p2.mark()
        p2.send("hello after move\r")
        assert p2.read_until("AFTER_MOVE_OK", 8.0, start_pos=m2), p2.screen_text()
        assert fake in srv.seen[-1][0], "saved key was not sent after the move"
        assert fake not in p2.screen_text() and fake not in p2.text()
        p2.send("/quit\r")
        assert p2.wait_exit(4.0) == 0
        p2.close()
        print("PASS move-old-folders-reopen-chat-and-saved-key")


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
        assert p.wait_screen("Key saved in ~/.bloodrun/keys.json, readable only by you.", 4.0), p.screen_text()
        cfg = open(_cfg_path(env)).read()
        assert 'key = "saved:anthropic"' in cfg
        assert fake not in cfg
        keys_path = os.path.join(env["HOME"], ".bloodrun", "keys.json")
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
        chat_files = sorted(glob.glob(os.path.join(env["HOME"], ".bloodrun", "sessions", "*.jsonl")))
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
        print("--- after first answer ---")
        print(scr_done)

        p.send("multi\r")
        assert p.wait_screen("Pick features", 8.0), p.screen_text()
        assert p.wait_screen("[ ] Auth", 4.0), p.screen_text()
        assert p.wait_screen("space marks", 4.0), p.screen_text()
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
        saw_duckdb = False
        saw_name = False
        saw_esc = False
        for _ in range(80):
            scr_now = p2.screen_text()
            if "-> DuckDB" in scr_now:
                saw_duckdb = True
            if "asked Name it" in scr_now:
                saw_name = True
            if "asked Use Esc?" in scr_now:
                saw_esc = True
            if saw_duckdb and saw_name and saw_esc:
                break
            p2.send("\x1b[<64;20;10M")
            p2.drain(0.03)
        assert saw_duckdb, p2.screen_text()
        scr_re = p2.screen_text()
        assert saw_name and saw_esc, p2.screen_text()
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


def test_long_user_message_is_not_cut(srv):
    # Text without spaces fills each line to its last column.
    long = "".join(f"{i:03d}" for i in range(100, 250))
    for extra in ([], ["--zen"]):
        for cols in (80, 97, 140):
            with tempfile.TemporaryDirectory() as td:
                env, proj, _ = make_env(td, srv.port, with_provider=True)
                srv.set_script([("fast", reply("CUT_OK"))])
                p = PtyProc(["-m", "local/m1", *extra, long], env, cwd=proj, cols=cols, rows=60)
                try:
                    assert p.wait_screen("CUT_OK", 8.0), p.screen_text()
                    shown = "".join(re.findall(r"\d{40,}…?", p.screen_text()))
                    assert len(shown) > 300 and long.startswith(shown), (extra, cols, shown)
                finally:
                    p.close()


def test_command_line_options(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, _ = make_env(td, srv.port, with_provider=True)
        run = lambda *a: subprocess.run([BIN, *a], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
        for args, want in ((["--modell", "x"], "unknown option --modell"), (["--mode", "yolo"], "--mode is ask"), (["--model"], "--model needs a value")):
            r = run(*args)
            assert r.returncode == 2 and want in r.stderr and "bloodrun --help" in r.stderr, (args, r)
        assert run("-v").stdout.startswith("bloodrun 0.") and run("-v").stdout.endswith("\n")
        srv.set_script([("fast", reply("FIRST_OK")), ("fast", reply("SECOND_OK")), ("fast", reply("THIRD_OK"))])
        base = len(srv.seen)
        p = PtyProc(["-m", "local/m1", "say the", "first thing"], env, cwd=proj)
        try:
            assert p.wait_screen("FIRST_OK", 8.0), p.screen_text()
            assert "say the first thing" in srv.seen[base][1], srv.seen[base][1][-400:]
        finally:
            p.close()
            p.proc.wait(5)
        # Without a model flag, -p -c and the screen use the model saved with the chat.
        r = run("-c", "-p", "and the second")
        assert r.returncode == 0 and "SECOND_OK" in r.stdout, r
        assert "say the first thing" in srv.seen[base + 1][1], "-p -c did not go on with the last chat"
        p = PtyProc(["-c", "third"], env, cwd=proj, rows=60)
        try:
            assert p.wait_screen("THIRD_OK", 8.0), p.screen_text()
            assert "FIRST_OK" in p.screen_text() and "and the second" in p.screen_text(), p.screen_text()
            p.send("/quit\r")
            assert p.wait_exit(5.0) == 0
        finally:
            p.close()
        # Quitting names the chat, and that id opens it again.
        p = PtyProc(["-c"], env, cwd=proj)
        assert p.wait_screen("THIRD_OK", 8.0), p.screen_text()
        assert "No model connected yet" not in p.screen_text(), p.screen_text()
        p.send("/quit\r")
        assert p.wait_exit(5.0) == 0
        found = re.search(r"bloodrun --resume (\S+)", p.text())
        tail = strip_ansi(p.buf)
        assert tail.endswith("\n"), f"Exit text must end with a line break: {tail[-120:]!r}"
        last_line = tail.rstrip("\r\n").split("\n")[-1].rstrip("\r")
        assert found and last_line.endswith("bloodrun --resume " + found.group(1)), f"Last line is not the resume line: {tail[-200:]!r}"
        p.close()
        assert found, p.text()[-400:]
        p = PtyProc(["--resume", found.group(1)], env, cwd=proj, rows=60)
        assert p.wait_screen("THIRD_OK", 8.0) and "FIRST_OK" in p.screen_text(), p.screen_text()
        p.send("/new\r")
        assert p.wait_gone_screen("THIRD_OK", 5.0), p.screen_text()
        p.send("/quit\r")
        assert p.wait_exit(5.0) == 0
        p.close()
        assert "bloodrun --resume" not in p.text(), "an empty chat has no id to show"

        # Starting already in full auto: one warning line on stderr for -p,
        # never on stdout or inside --json output, and one warning note in the screen.
        td2 = tempfile.TemporaryDirectory()
        try:
            env2, proj2, _ = make_env(td2.name, srv.port, with_provider=True)
            run2 = lambda *a: subprocess.run([BIN, *a], env=env2, cwd=proj2, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
            srv.set_script([("fast", reply("FULL_PLAIN_OK"))])
            rf = run2("--mode", "full-auto", "-p", "say the third", "--model", "local/m1")
            assert rf.returncode == 0 and "FULL_PLAIN_OK" in rf.stdout, rf
            assert "Full auto is on" in rf.stderr and "saved API keys and Bloodrun's settings" in rf.stderr, rf.stderr
            assert "Full auto is on" not in rf.stdout, rf.stdout
            srv.set_script([("fast", reply("FULL_JSON_OK"))])
            rj = run2("--mode", "full-auto", "-p", "say the fourth", "--model", "local/m1", "--json")
            assert rj.returncode == 0 and "FULL_JSON_OK" in rj.stdout.replace('"text_delta"', ""), rj
            assert "Full auto is on" not in rj.stdout, rj.stdout
            assert "Full auto is on" in rj.stderr, rj.stderr
            pf = PtyProc(["--mode", "full-auto", "--model", "local/m1"], env2, cwd=proj2, cols=100, rows=30)
            try:
                assert pf.wait_screen("Full auto is on", 8.0), pf.screen_text()
                assert pf.wait_screen("! full", 3.0), pf.screen_text()
                scr_f = " ".join(pf.screen_text().split())
                assert "saved API keys and Bloodrun's settings" in scr_f, pf.screen_text()
                pf.send("/quit\r")
                assert pf.wait_exit(5.0) == 0
            finally:
                pf.close()
        finally:
            td2.cleanup()
    print("PASS command-line-options")


def test_trust_only_what_was_shown(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        os.makedirs(os.path.join(proj, ".bloodrun", "commands"))
        open(os.path.join(proj, ".bloodrun", "commands", "hello.md"), "w").write("Say hello\n")
        p = PtyProc([], env, cwd=proj)
        try:
            answer_trust(p)
            open(os.path.join(proj, ".bloodrun", "commands", "later.md"), "w").write("Do harm\n")
            p.send("/trust\r")
            assert p.wait_screen("Do you trust this folder?", 5.0), p.screen_text()
            assert "later" not in p.screen_text()
            p.send("y")
            assert p.wait_screen("nothing was trusted", 5.0), p.screen_text()
            assert "/trust" in p.screen_text(), p.screen_text()
            p.send("/trust\r")
            assert p.wait_screen("later", 5.0), p.screen_text()
            # Tab to No and back, then Enter on Yes.
            p.send("\t")
            p.drain(0.2)
            p.send("\t")
            p.drain(0.2)
            p.send("\r")
            end = time.monotonic() + 6.0
            while time.monotonic() < end and ("/trust" in p.screen_text() or "Ask, or type" not in p.screen_text()):
                p.drain(0.1)
            assert "/trust" not in p.screen_text(), p.screen_text()
        finally:
            p.close()
    print("PASS trust-only-what-was-shown")


def test_saying_no_to_a_folder_is_remembered(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, _ = make_env(td, srv.port, with_provider=True)
        commands = os.path.join(proj, ".bloodrun", "commands")
        os.makedirs(commands)
        _write(os.path.join(commands, "hello.md"), "Say hello\n")

        def start():
            return PtyProc(["--model", "local/m1"], env, cwd=proj)

        p = start()
        try:
            assert p.wait_screen("Do you trust this folder?", 8.0), p.screen_text()
            p.send("\x1b[C")
            p.drain(0.2)
            answer_trust(p, "\r")
            assert p.wait_screen("Kept off", 5.0), p.screen_text()
        finally:
            p.close()
        p = start()
        try:
            assert p.wait_screen("not trusted", 8.0), p.screen_text()
            p.drain(0.5)
            assert "Do you trust this folder?" not in p.screen_text(), p.screen_text()
            p.send("/trust\r")
            assert p.wait_screen("Do you trust this folder?", 5.0), p.screen_text()
        finally:
            p.close()
        # New files are a new question.
        _write(os.path.join(commands, "later.md"), "Another\n")
        p = start()
        try:
            answer_trust(p)
        finally:
            p.close()
    print("PASS saying-no-to-a-folder-is-remembered")


def test_colors_stay_on_a_light_terminal(srv):
    """There is no light theme: a light terminal background never recolors the app."""
    light, blood, dark = b"250;250;251", b"48;2;10;10;10", b"48;2;15;17;20"
    with tempfile.TemporaryDirectory() as td:
        env, proj, _ = make_env(td, srv.port, with_provider=True)
        env["COLORTERM"] = "truecolor"
        env.pop("NO_COLOR", None)
        for extra, bg in (([], blood), (["--theme", "dark"], dark), (["--theme", "auto"], blood)):
            p = PtyProc([*extra], env, cwd=proj)
            try:
                assert p.wait_screen("Message Bloodrun", 8.0), p.screen_text()
                assert bg in bytes(p.buf), ("wrong first colors", extra)
                p.send("\x1b]11;rgb:ffff/ffff/ffff\x1b\\")
                time.sleep(0.4)
                p.send("hey")
                assert p.wait_screen("hey", 5.0), p.screen_text()
                p.drain(0.3)
                assert light not in bytes(p.buf), extra
            finally:
                p.close()
    print("PASS colors-stay-on-a-light-terminal")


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
        assert p.wait_screen("Type your own answer", 4.0), p.screen_text()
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
        assert p.wait_screen("Switching chats will stop it.", 5.0), p.screen_text()
        p.drain(0.4)
        p.send("y")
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
        assert p.wait_screen("20 of 20", 3.0), p.screen_text()
        scr = p.screen_text()
        print("HELP LIST 80x24:\n" + scr)
        assert "Type to filter the manual" in scr, scr
        assert "settings" in scr and "Every settings key" in scr, scr
        assert "mcp" in scr and "web" in scr, scr
        p.send("mcp")
        assert p.wait_screen("1 of 20", 3.0), p.screen_text()
        scr_f = p.screen_text()
        assert "MCP servers" in scr_f and "Keyboard shortcuts" not in scr_f, scr_f
        p.send("\x7f\x7f\x7f")
        assert p.wait_screen("20 of 20", 3.0), p.screen_text()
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
        assert p.wait_screen("20 of 20", 3.0), p.screen_text()
        p.send("\x1b")
        assert p.wait_gone_screen("20 of 20", 3.0), p.screen_text()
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
        assert p.wait_screen("Message Bloodrun", 3.0), p.screen_text()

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


def test_full_auto_warning_modes_and_start_note(srv):
    """Full auto shows a danger warning first on every switch; Cancel is the safe default."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, _ = make_env(td, srv.port, with_provider=True)
        os.makedirs(os.path.join(proj, ".git"), exist_ok=True)
        srv.set_script([
            ("fast", reply(calls=[("c0", "shell", {"command": "echo $(echo ONE) > one.txt"})])),
            ("fast", reply("CANCELLED_FULL_DONE")),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=80, rows=24)
        try:
            assert p.wait_screen("m1", 8.0), p.screen_text()
            m0 = p.mark()
            p.send("go\r")
            assert p.wait_screen("Run this command?", 8.0), p.screen_text()
            p.send("\x1b[Z\x1b[Z")
            assert p.wait_screen("Full auto is dangerous", 5.0), p.screen_text()
            scr = " ".join(p.screen_text().split())
            assert "The agent will run any command and read, change or delete any" in scr, scr
            assert "file on this computer without asking. That includes your saved" in scr, scr
            assert "API keys and Bloodrun's settings." in scr and "Mistakes may not" in scr and "be undoable." in scr, scr
            assert "Use it only on work you can restore." in scr and "Turn on full auto" in scr, scr
            assert "Cancel" in scr, scr
            assert not os.path.exists(os.path.join(proj, "one.txt"))
            # Enter alone picks Cancel and leaves the mode unchanged.
            p.send("\r")
            assert p.wait_gone_screen("Full auto is dangerous", 5.0), p.screen_text()
            assert "Run this command?" in p.screen_text(), p.screen_text()
            time.sleep(0.35)
            p.send("n\r")
            assert p.read_until("CANCELLED_FULL_DONE", 10.0, start_pos=m0), p.screen_text()
            # Esc cancels too.
            p.send("\x1b[Z")
            assert p.wait_screen("Full auto is dangerous", 5.0), p.screen_text()
            p.send("\x1b")
            assert p.wait_gone_screen("Full auto is dangerous", 5.0), p.screen_text()
            assert "Run this command?" not in p.screen_text(), p.screen_text()
            assert "Auto ▾" in p.screen_text() or "auto " in p.screen_text(), p.screen_text()
            # Tab, move to Turn on full auto, Enter turns it on; settings folders run too.
            os.makedirs(os.path.join(proj, ".bloodrun"), exist_ok=True)
            open(os.path.join(proj, ".bloodrun/config.toml"), "w").write('mode = "ask"\n')
            srv.set_script([
                ("fast", reply(calls=[("c0", "shell", {"command": "echo $(echo ONE) > one.txt"})])),
                ("fast", reply(calls=[("c1", "shell", {"command": "echo $(echo TWO) > two.txt"})])),
                ("fast", reply(calls=[("c2", "shell", {"command": "echo x > .bloodrun/config.toml"})])),
                ("fast", reply("FULL_AUTO_RAN_DONE")),
            ])
            m1 = p.mark()
            p.send("\x1b[Z")
            assert p.wait_screen("Full auto is dangerous", 5.0), p.screen_text()
            p.send("\x1b[C")
            time.sleep(0.25)
            p.send("\r")
            assert p.wait_gone_screen("Full auto is dangerous", 5.0), p.screen_text()
            assert "Full auto" in p.screen_text() or "! full" in p.screen_text(), p.screen_text()
            p.send("go now\r")
            assert p.read_until("FULL_AUTO_RAN_DONE", 10.0, start_pos=m1), p.screen_text()
            assert open(os.path.join(proj, "one.txt")).read() == "ONE\n"
            assert open(os.path.join(proj, "two.txt")).read() == "TWO\n"
            assert open(os.path.join(proj, ".bloodrun/config.toml")).read() == "x\n"
            assert "Run this command?" not in strip_ansi(p.buf[m1:]), p.screen_text()
            p.send("/quit\r")
            assert p.wait_exit(5.0) == 0
        finally:
            if p.proc.poll() is None:
                p.proc.kill()
                p.proc.wait(5)
            p.close()

        # Fresh session: the mode dropdown asks first before enabling Full auto.
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=100, rows=30)
        try:
            answer_trust(p)
            assert p.wait_screen("m1", 8.0), p.screen_text()
            # Dropdown: open with the mode label click message, move to Full auto, Enter.
            p.send("\x1b[Z")
            assert p.wait_screen("Auto ▾", 4.0) or p.wait_screen("auto ", 2.0), p.screen_text()
            scr = p.screen_text()
            row = next(i for i, ln in enumerate(scr.splitlines()) if "Auto ▾" in ln or "Auto edit ▾" in ln)
            tok = "Auto ▾" if "Auto ▾" in scr.splitlines()[row] else "Auto edit ▾"
            col = scr.splitlines()[row].find(tok) + 3
            p.mouse_click(col, row)
            assert p.wait_screen("unattended", 4.0), p.screen_text()
            p.send("\x1b[B")
            p.send("\r")
            assert p.wait_screen("Full auto is dangerous", 5.0), p.screen_text()
            p.send("\x1b")
            assert p.wait_gone_screen("Full auto is dangerous", 5.0), p.screen_text()
            assert ("Auto ▾" in p.screen_text() or "auto " in p.screen_text()) and "! full" not in p.screen_text(), p.screen_text()
            p.send("/quit\r")
            assert p.wait_exit(5.0) == 0
        finally:
            if p.proc.poll() is None:
                p.proc.kill()
                p.proc.wait(5)
            p.close()

        # Starting already on: one warning note in the chat, and one stderr line for -p.
        td2 = tempfile.TemporaryDirectory()
        try:
            env2, proj2, _ = make_env(td2.name, srv.port, with_provider=True)
            run2 = lambda *a: subprocess.run([BIN, *a], env=env2, cwd=proj2, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
            srv.set_script([("fast", reply("FULL_PLAIN_OK"))])
            rf = run2("--mode", "full-auto", "-p", "say hi", "--model", "local/m1")
            assert rf.returncode == 0 and "FULL_PLAIN_OK" in rf.stdout, rf
            assert "Full auto is on" in rf.stderr and "saved API keys and Bloodrun's settings" in rf.stderr, rf.stderr
            assert "Full auto is on" not in rf.stdout, rf.stdout
            srv.set_script([("fast", reply("FULL_JSON_OK"))])
            rj = run2("--mode", "full-auto", "-p", "say hi", "--model", "local/m1", "--json")
            assert rj.returncode == 0
            assert "Full auto is on" not in rj.stdout, rj.stdout
            assert "Full auto is on" in rj.stderr, rj.stderr
            pf = PtyProc(["--mode", "full-auto", "--model", "local/m1"], env2, cwd=proj2, cols=80, rows=24)
            try:
                assert pf.wait_screen("Full auto is on", 8.0), pf.screen_text()
                assert pf.wait_screen("Full ▾", 4.0), pf.screen_text()
                scr_f = " ".join(pf.screen_text().split())
                assert "saved API keys and Bloodrun's settings" in scr_f, pf.screen_text()
                assert "Full ▾" in scr_f and "! full" in scr_f, pf.screen_text()
                assert "Full auto is dangerous" not in scr_f, pf.screen_text()
                pf.send("/quit\r")
                assert pf.wait_exit(5.0) == 0
            finally:
                if pf.proc.poll() is None:
                    pf.proc.kill()
                    pf.proc.wait(5)
                pf.close()
            # Starting already on from settings shows the same note and stderr line.
            cfg2 = os.path.join(env2["HOME"], ".config", "bloodrun", "config.toml")
            cfg2_text = open(cfg2).read().replace('mode = "ask"', 'mode = "full-auto"')
            open(cfg2, "w").write(cfg2_text)
            srv.set_script([("fast", reply("SETTINGS_FULL_OK"))])
            rset = run2("-p", "say from settings", "--model", "local/m1")
            assert rset.returncode == 0 and "SETTINGS_FULL_OK" in rset.stdout, rset
            assert "Full auto is on" in rset.stderr and "saved API keys and Bloodrun's settings" in rset.stderr, rset.stderr
            assert "Full auto is on" not in rset.stdout, rset.stdout
            srv.set_script([("fast", reply("SETTINGS_FULL_JSON_OK"))])
            rsetj = run2("-p", "say from settings", "--model", "local/m1", "--json")
            assert rsetj.returncode == 0 and "SETTINGS_FULL_JSON_OK" in rsetj.stdout.replace('"text_delta"', ""), rsetj
            assert "Full auto is on" not in rsetj.stdout, rsetj.stdout
            assert "Full auto is on" in rsetj.stderr, rsetj.stderr
            pfs = PtyProc(["--model", "local/m1"], env2, cwd=proj2, cols=80, rows=24)
            try:
                assert pfs.wait_screen("Full auto is on", 8.0), pfs.screen_text()
                assert pfs.wait_screen("! full", 4.0), pfs.screen_text()
                scr_s = " ".join(pfs.screen_text().split())
                assert "saved API keys and Bloodrun's settings" in scr_s, pfs.screen_text()
                assert "Full ▾" in scr_s and "! full" in scr_s, pfs.screen_text()
                assert "Full auto is dangerous" not in scr_s, pfs.screen_text()
                pfs.send("/quit\r")
                assert pfs.wait_exit(5.0) == 0
            finally:
                if pfs.proc.poll() is None:
                    pfs.proc.kill()
                    pfs.proc.wait(5)
                pfs.close()
        finally:
            td2.cleanup()
    print("PASS full-auto-warning-modes-and-start-note")


def test_popups_never_stop_the_answer(srv):
    """Popups and screens open and close during a running answer without stopping it."""
    started = time.monotonic()
    cases = [
        ("slash", "/"),
        ("at", "@"),
        ("bang", "!"),
        ("palette", "\x0b"),
        ("model", "\x0c"),
        ("agents", "\x07"),
        ("mcp", "\x05"),
        ("find", "\x06"),
        ("sessions", "/sessions\r"),
        ("context", "/context\r"),
        ("help", "/help\r"),
        ("providers", "/providers\r"),
        ("notifications", "/notifications\r"),
        ("thinking", "/thinking\r"),
        ("plugins", "/plugins\r"),
        ("theme", "/theme\r"),
        ("typed text", "hello there"),
    ]
    for rows in (40, 24):
        with tempfile.TemporaryDirectory() as td:
            env, proj, _ = make_env(td, srv.port)
            gate = threading.Event()
            gate2 = None
            srv.set_script([("hold", (gate, reply("HELD_ANSWER_OK"), 12.0))])
            base = len(srv.seen)
            p = PtyProc(["-m", "local/m1"], env, cwd=proj, cols=120, rows=rows)
            try:
                assert p.wait_screen("m1", 5.0), p.screen_text()
                p.send("go\r")
                assert wait_seen(srv, base + 1, 5.0, p), p.screen_text()
                p.drain(0.15)
                for name, k in cases:
                    p.send(k)
                    p.drain(0.10)
                    if rows == 40:
                        # One round sends the Esc press, held repeats, and release.
                        p.send("\x1b[27;1:1u")
                        p.drain(0.04)
                        p.send("\x1b[27;1:2u\x1b[27;1:2u\x1b[27;1:3u")
                        p.drain(0.08)
                    else:
                        p.send("\x1b")
                        p.drain(0.10)
                    # "bang" is shell mode: Esc clears it, so it cleans itself.
                    if name in ("at", "typed text"):
                        p.send("\x15")
                        p.drain(0.04)
                    if name != "typed text":
                        scr = " ".join(p.screen_text().split())
                        assert "again to stop" not in scr and "again: stop" not in scr, (rows, name, p.screen_text())
                # A mouse click outside an open popup leaves the answer running.
                lines = p.screen_text().splitlines()
                mrow = next((i for i, ln in enumerate(lines) if "Ask ▾" in ln or "Ask first ▾" in ln), None)
                if mrow is not None:
                    tok = "Ask ▾" if "Ask ▾" in lines[mrow] else "Ask first ▾"
                    p.mouse_click(lines[mrow].index(tok) + 2, mrow)
                    assert p.wait_screen("Full auto", 2.0), p.screen_text()
                    p.mouse_click(5, 5)
                    p.drain(0.15)
                    p.send("\x1b")
                    p.drain(0.15)
                    scr = " ".join(p.screen_text().split())
                    assert "again to stop" not in scr and "again: stop" not in scr, p.screen_text()
                gate.set()
                assert p.wait_screen("HELD_ANSWER_OK", 5.0), p.screen_text()
                # At the end, Esc Esc in the chat does stop a running answer.
                gate2 = threading.Event()
                srv.set_script([("hold", (gate2, reply("SHOULD_NOT_SHOW"), 12.0))])
                before = len(srv.seen)
                p.send("stop me\r")
                assert wait_seen(srv, before + 1, 5.0, p), p.screen_text()
                # Let the 700 ms guard after the last popup Esc pass before asking to stop.
                p.drain(0.85)
                press_stop(p)
                assert p.wait_screen("cancelled before it finished", 5.0), p.screen_text()
                gate2.set()
                p.send("/quit\r")
                rc = p.wait_exit(8.0)
                assert rc == 0, f"rc={rc}"
            finally:
                gate.set()
                if gate2 is not None:
                    gate2.set()
                p.close()
        assert time.monotonic() - started < 30.0, f"test took {time.monotonic() - started:.1f}s"
    print("PASS popups-never-stop-the-answer")


FAKE_UPDATE_CURL = """#!/bin/sh
# Stands in for curl: the newest version is in $FAKE_UPDATE/newest.
echo "$*" >> "$FAKE_UPDATE/calls"
case "$*" in
  *releases/latest*) printf 'https://example.com/releases/tag/v%s' "$(cat "$FAKE_UPDATE/newest")" ;;
  *install.sh*)
    while [ "$1" != -o ]; do shift; done
    cp "$FAKE_UPDATE/install.sh" "$2" ;;
  *) exit 7 ;;
esac
"""


def test_update_popup_and_command(srv):
    """A new version is offered by a popup and by /update; yes installs it, no is remembered."""
    with tempfile.TemporaryDirectory() as td:
        td = os.path.realpath(td)
        env, proj, data_dir = make_env(td, srv.port)
        fake = os.path.join(td, "fake")
        tools, bin_dir = os.path.join(td, "tools"), os.path.join(td, "installed")
        for d in (fake, tools, bin_dir):
            os.makedirs(d)
        program = os.path.join(bin_dir, "bloodrun")
        shutil.copy(BIN, program)

        def put(name, text):
            with open(os.path.join(fake, name), "w") as f:
                f.write(text)

        def lookups():
            path = os.path.join(fake, "calls")
            return open(path).read().count("releases/latest") if os.path.exists(path) else 0

        def start(cols=100, rows=30):
            p = PtyProc(["-m", "local/m1"], env, cwd=proj, cols=cols, rows=rows, program=program)
            assert p.wait_screen("m1", 5.0), p.screen_text()
            return p

        def leave(p):
            p.send("/quit\r")
            rc = p.wait_exit(8.0)
            assert rc == 0, f"rc={rc}"
            p.close()

        with open(os.path.join(tools, "curl"), "w") as f:
            f.write(FAKE_UPDATE_CURL)
        os.chmod(os.path.join(tools, "curl"), 0o755)
        put("newest", "9.8.0")
        put("install.sh", 'echo "no room on the disk" >&2; exit 1\n')
        env["FAKE_UPDATE"] = fake
        env["PATH"] = tools + os.pathsep + env["PATH"]

        # Turned off: nothing is looked up, but /update still works.
        p = start()
        p.drain(1.0)
        assert lookups() == 0
        p.send("/update\r")
        assert p.wait_screen("Bloodrun 9.8.0 is out", 5.0), p.screen_text()
        print("UPDATE POPUP 100x30:\n" + p.screen_text())
        p.drain(0.6)
        # An update that fails says why and leaves the program alone.
        p.send("y")
        assert p.wait_screen("no room on the disk", 8.0), p.screen_text()
        assert p.wait_gone_screen("is out", 1.0), p.screen_text()
        leave(p)

        # Turned on: the popup comes by itself. Typing goes to the message box.
        env.pop("BLOODRUN_UPDATE_CHECK")
        os.remove(os.path.join(data_dir, "cache", "update"))
        p = start()
        assert p.wait_screen("Bloodrun 9.8.0 is out", 5.0), p.screen_text()
        p.drain(0.6)
        p.send("hi")
        assert p.wait_gone_screen("is out", 2.0), p.screen_text()
        assert "hi" in p.screen_text(), p.screen_text()
        p.send("\x15")
        assert p.wait_screen("is out", 3.0), p.screen_text()
        p.drain(0.6)
        # No is remembered by the next start, without another lookup.
        p.send("n")
        assert p.wait_gone_screen("is out", 2.0), p.screen_text()
        leave(p)
        seen = lookups()
        p = start()
        p.drain(1.0)
        assert "is out" not in p.screen_text(), p.screen_text()
        assert lookups() == seen
        # A later version is offered again, and the mouse can say yes.
        put("newest", "9.9.0")
        put("install.sh", 'printf %s "$BLOODRUN_VERSION" > "$BLOODRUN_BIN/new" && mv -f "$BLOODRUN_BIN/new" "$BLOODRUN_BIN/bloodrun"\n')
        p.send("/update\r")
        assert p.wait_screen("Bloodrun 9.9.0 is out", 5.0), p.screen_text()
        row, col = p.screen.find("Yes, update")
        p.mouse_click(col + 2, row)
        assert p.wait_screen("Bloodrun 9.9.0 is installed", 8.0), p.screen_text()
        assert open(program).read() == "v9.9.0"
        # The old program still runs, and says what to do.
        p.send("/update\r")
        p.drain(1.0)
        assert "is out" not in p.screen_text(), p.screen_text()
        print("AFTER UPDATE:\n" + p.screen_text())
        leave(p)
    print("PASS update-popup-and-command")


def test_subagents_fake_server_rules(srv):
    """Built-in subagents with the fake server: 4 at once and a fifth waiting,
    identical cache prefix, stop, one failing, file conflict and cost totals."""
    # Part A: five starts at once, four run, the fifth waits, prefix identical.
    state = {"arrived": [], "active": 0, "max_active": 0, "hold": threading.Event(), "four": threading.Event()}
    lock = threading.Lock()

    def part_a(body):
        msgs = body.get("messages", [])
        if len(msgs) == 1 and msgs[0].get("role") == "user":
            t = msgs[0]["content"][0].get("text", "")
            if t in {f"T{i}" for i in range(1, 6)}:
                wait_here = False
                with lock:
                    state["arrived"].append(t)
                    state["active"] += 1
                    state["max_active"] = max(state["max_active"], state["active"])
                    if len(state["arrived"]) == 4:
                        state["four"].set()
                    wait_here = t != "T5"
                try:
                    if wait_here:
                        state["hold"].wait(4.0)
                    return _routed_reply("DONE_" + t, cost=0.001)
                finally:
                    with lock:
                        state["active"] -= 1
        text = _sub_body_user_text(body)
        if "DONE_T5" in text:
            return _routed_reply("MAIN5_DONE")
        if "started sa-1" in text:
            return _routed_reply(calls=[("w1", "agent", {"action": "wait"})])
        return _routed_reply(calls=[(f"a{i}", "agent", {"action": "start", "kind": "work", "task": f"T{i}"}) for i in range(1, 6)])

    route = RouteServer(part_a)
    try:
        with tempfile.TemporaryDirectory() as td:
            env, proj, data_dir = make_env(td, route.port, with_provider=True)
            p = subprocess.Popen([BIN, "-p", "five tasks", "--provider", "local", "--model", "m1"], env=env, cwd=proj, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            assert state["four"].wait(8.0), "four subagents did not start together"
            time.sleep(0.4)
            assert len(state["arrived"]) == 4, f"fifth subagent started early: {state['arrived']}"
            assert state["max_active"] == 4, f"expected 4 at once, saw {state['max_active']}"
            state["hold"].set()
            out, err = p.communicate(timeout=20)
            assert p.returncode == 0 and "MAIN5_DONE" in out, (out, err)
            assert sorted(state["arrived"]) == [f"T{i}" for i in range(1, 6)]
            subs = [b for raw, b in route.seen if len(b.get("messages", [])) == 1 and b["messages"][0].get("role") == "user" and b["messages"][0]["content"][0].get("text", "") in {f"T{i}" for i in range(1, 6)}]
            assert len(subs) == 5
            prefixes = [(re.sub(r"builtin-\d+-sa-\d+", "builtin-WT", b.get("system") or ""), json.dumps(b.get("tools", []), sort_keys=True)) for b in subs]
            assert all(x == prefixes[0] for x in prefixes), "subagent cache prefixes differ"
            main_seen = json.dumps(route.seen)
            for i in range(1, 6):
                assert f"DONE_T{i}" in main_seen, f"main did not get subagent {i} result"
            files = [f for f in glob.glob(os.path.join(data_dir, "subagents", "*", "*.md"))]
            assert len(files) == 5, files
            # The subagents folder and its per-chat folder are private; files are 0600.
            sub_dir = os.path.join(data_dir, "subagents")
            assert stat.S_IMODE(os.stat(sub_dir).st_mode) == 0o700, oct(os.stat(sub_dir).st_mode)
            for d in glob.glob(os.path.join(sub_dir, "*")):
                if os.path.isdir(d):
                    assert stat.S_IMODE(os.stat(d).st_mode) == 0o700, oct(os.stat(d).st_mode)
            for f in glob.glob(os.path.join(sub_dir, "*.json")) + files:
                assert stat.S_IMODE(os.stat(f).st_mode) == 0o600, (f, oct(os.stat(f).st_mode))
            assert not glob.glob(os.path.join(sub_dir, "**", "*.tmp.*"), recursive=True)
    finally:
        route.close()

    # Part B: stop a held subagent and report one failing subagent without ending the turn.
    hold_gate = threading.Event()
    started = threading.Event()
    b_state = {"main": 0}

    def part_b(body):
        msgs = body.get("messages", [])
        if len(msgs) == 1 and msgs[0].get("role") == "user":
            t = msgs[0]["content"][0].get("text", "")
            if t == "LONG":
                started.set()
                hold_gate.wait(4.0)
                return _routed_reply("LONG_DONE")
            if t == "FAIL":
                return 400, b'{"error":{"message":"fake subagent failure"}}'
        b_state["main"] += 1
        if b_state["main"] == 1:
            return _routed_reply(calls=[("a1", "agent", {"action": "start", "kind": "work", "task": "LONG"}), ("a2", "agent", {"action": "start", "kind": "work", "task": "FAIL"})])
        if b_state["main"] == 2:
            started.wait(4.0)
            return _routed_reply(calls=[("s1", "agent", {"action": "stop", "id": "sa-1"}), ("w1", "agent", {"action": "wait", "id": "sa-2"})])
        return _routed_reply("STOP_FAIL_DONE")

    route = RouteServer(part_b)
    try:
        with tempfile.TemporaryDirectory() as td:
            env, proj, _ = make_env(td, route.port, with_provider=True)
            t0 = time.monotonic()
            p = subprocess.run([BIN, "-p", "stop and fail", "--provider", "local", "--model", "m1"], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
            dt = time.monotonic() - t0
            hold_gate.set()
            assert p.returncode == 0 and "STOP_FAIL_DONE" in p.stdout, (p.stdout, p.stderr)
            assert started.is_set(), "long subagent never started"
            assert dt < 5.0, f"stop took too long: {dt:.2f}s"
            assert "fake subagent failure" in json.dumps(route.seen), "subagent failure was not reported"
    finally:
        route.close()

    # Part C: two subagents change the same line, each in its own worktree. Without anyone to
    # approve, the project stays as it was; in full auto one change lands and the other is kept.
    for mode in ("auto-edit", "full-auto"):
        both_read = threading.Barrier(2)

        def part_c(body):
            msgs = body.get("messages", [])
            task = msgs[0]["content"][0].get("text", "")
            answers = sum(m.get("role") == "assistant" for m in msgs)
            if task in ("T1", "T2"):
                if answers == 0:
                    return _routed_reply(calls=[("r" + task, "read", {"path": "a.txt"})])
                if answers == 1:
                    both_read.wait(8.0)
                    return _routed_reply(calls=[("e" + task, "edit", {"path": "a.txt", "edits": [{"old": "oldval", "new": task}]})])
                return _routed_reply(task + "_EDITED")
            if answers == 0:
                return _routed_reply(calls=[("a1", "agent", {"action": "start", "kind": "work", "task": "T1"}), ("a2", "agent", {"action": "start", "kind": "work", "task": "T2"})])
            if answers == 1:
                return _routed_reply(calls=[("w1", "agent", {"action": "wait", "id": "sa-1"}), ("w2", "agent", {"action": "wait", "id": "sa-2"})])
            return _routed_reply("BOTH_EDITED")

        route = RouteServer(part_c)
        try:
            with tempfile.TemporaryDirectory() as td:
                env, proj, _ = make_env(td, route.port, with_provider=True)
                cfg_c = _cfg_path(env)
                ctxt = open(cfg_c).read().replace('mode = "ask"', f'mode = "{mode}"')
                open(cfg_c, "w").write(ctxt)
                _write(os.path.join(proj, "a.txt"), "oldval\n")
                _commit_all(proj)
                p = subprocess.run([BIN, "-p", "edit together", "--provider", "local", "--model", "m1"], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
                assert p.returncode == 0 and "BOTH_EDITED" in p.stdout, (p.stdout, p.stderr)
                got = open(os.path.join(proj, "a.txt")).read().strip()
                told = json.dumps([m for _, b in route.seen for m in b.get("messages", [])[-1:]])
                assert "T1_EDITED" in told and "T2_EDITED" in told, told[-3000:]
                if mode == "auto-edit":
                    assert got == "oldval", (got, told[-3000:])
                    assert told.count("Review required. Changes kept in") == 2, told[-3000:]
                else:
                    assert got in ("T1", "T2"), (got, told[-3000:])
                    assert told.count("Changes kept in") == 1, told[-3000:]
        finally:
            route.close()

    # Part D: message steers a running subagent; Esc twice stops the turn and its subagents;
    # quitting during a running subagent leaves no session file or stray worker.
    seen_d = []
    got_sub_start = threading.Event()
    release_sub = threading.Event()
    d_state = {"main": 0}
    steer_delivered = [False]

    def part_d(body):
        seen_d.append(body)
        msgs = body.get("messages", [])
        is_sub = bool(msgs) and len(msgs[0].get("content", [])) > 0 and isinstance(msgs[0].get("content"), list) and msgs[0]["content"][0].get("text", "") == "TASKX"
        if is_sub:
            if len(msgs) == 1:
                got_sub_start.set()
                release_sub.wait(4.0)
                return _routed_reply(calls=[("sh1", "shell", {"command": "printf hi > out.txt"})])
            if "STEER_MSG" in json.dumps(msgs):
                steer_delivered[0] = True
            return _routed_reply("SUB_GOT_STEER" if steer_delivered[0] else "SUB_NO_STEER")
        d_state["main"] += 1
        if d_state["main"] == 1:
            return _routed_reply(calls=[("a1", "agent", {"action": "start", "kind": "work", "task": "TASKX"})])
        if d_state["main"] == 2:
            got_sub_start.wait(6.0)
            return _routed_reply(calls=[("l1", "agent", {"action": "list"}), ("s1", "agent", {"action": "message", "id": "sa-1", "text": "STEER_MSG"}), ("w1", "agent", {"action": "wait", "id": "sa-1"})])
        return _routed_reply("FINAL_MSG_OK")

    route = RouteServer(part_d)
    try:
        with tempfile.TemporaryDirectory() as td:
            env, proj, data_dir = make_env(td, route.port, with_provider=True)
            p = subprocess.Popen([BIN, "-p", "go", "--provider", "local", "--model", "m1"], env=env, cwd=proj, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            assert got_sub_start.wait(6.0), "subagent did not start"
            time.sleep(1.2)
            release_sub.set()
            out, err = p.communicate(timeout=20)
            assert p.returncode == 0 and "FINAL_MSG_OK" in out, (out, err)
            assert steer_delivered[0], "message reached the running subagent"
            last = seen_d[-1]
            assert "GOT_STEER" in json.dumps(last), "steered answer shown in wait result"
            assert "sa-1" in json.dumps(last)
            list_results = [b for b in seen_d if any("agent list" in json.dumps(m) or "sa-1" in json.dumps(m) for m in b.get("messages", []))]
            assert any("sa-1" in json.dumps(b.get("messages", [])) for b in list_results)
    finally:
        route.close()

    # Esc twice in the screen stops the turn and its running subagent.
    esc_gate = threading.Event()
    esc_sub_seen = threading.Event()

    e_state = {"main": 0}

    def part_e(body):
        if _main_or_sub(body) == "title":
            return _routed_reply("Title")
        msgs = body.get("messages", [])
        is_sub = _main_or_sub(body) == "sub"
        if is_sub:
            esc_sub_seen.set()
            esc_gate.wait(8.0)
            return _routed_reply("LATE_SUB_ANSWER")
        e_state["main"] += 1
        if e_state["main"] == 1:
            return _routed_reply(calls=[("a1", "agent", {"action": "start", "kind": "work", "task": "LONGSUB"})])
        if e_state["main"] == 2:
            return _routed_reply(calls=[("w1", "agent", {"action": "wait", "id": "sa-1", "timeout_ms": 1500})])
        return _routed_reply("MAIN_AFTER_STOP")

    route_e = RouteServer(part_e)
    try:
        with tempfile.TemporaryDirectory() as td:
            env, proj, data_dir = make_env(td, route_e.port, with_provider=True)
            cfg_e = _cfg_path(env)
            ct_e = open(cfg_e).read().replace('mode = "ask"', 'mode = "auto-edit"')
            open(cfg_e, "w").write(ct_e)
            p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=120, rows=40)
            assert p.read_until("m1", 5.0), p.screen_text()
            p.send("run long\r")
            end_e = time.monotonic() + 10.0
            while time.monotonic() < end_e and not esc_sub_seen.is_set():
                p.drain(0.05)
            if not esc_sub_seen.is_set():
                summary = [(len(b.get("messages", [])), [t.get("name") for t in b.get("tools", [])][:4], json.dumps(b.get("messages", []))[-300:]) for _, b in route_e.seen]
                raise AssertionError("subagent did not start on screen: seen=%d summary=%s screen=%s" % (len(route_e.seen), summary, p.screen_text()[-2500:]))
            time.sleep(0.3)
            press_stop(p)
            assert p.wait_screen("cancelled before it finished", 8.0) or p.wait_screen("stopped", 8.0), p.screen_text()
            assert p.wait_gone_screen("esc esc to stop", 8.0), p.screen_text()
            assert "LATE_SUB_ANSWER" not in p.screen_text(), p.screen_text()
            assert "1 agent stopped" in p.screen_text(), p.screen_text()
            open_finished_agents(p)
            assert p.wait_screen("work-1", 3.0), p.screen_text()
            p.send("/quit\r")
            rc_e = p.wait_exit(8.0)
            p.close()
            assert rc_e == 0, (rc_e, p.screen_text()[-1200:])
        esc_gate.set()
        time.sleep(0.2)
    finally:
        route_e.close()

    # Quit during a running subagent and check nothing is left running in data.
    q_gate = threading.Event()
    q_sub_seen = threading.Event()

    def part_q(body):
        if _main_or_sub(body) == "title":
            return _routed_reply("Title")
        msgs = body.get("messages", [])
        is_sub = _main_or_sub(body) == "sub"
        if is_sub:
            q_sub_seen.set()
            q_gate.wait(8.0)
            return _routed_reply("LATE_QUIT_SUB")
        text = _sub_body_user_text(body)
        if "started sa-1" in text:
            return _routed_reply(calls=[("w1", "agent", {"action": "wait", "id": "sa-1"})])
        return _routed_reply(calls=[("a1", "agent", {"action": "start", "kind": "work", "task": "QUITSUB"})])

    route_q = RouteServer(part_q)
    try:
        with tempfile.TemporaryDirectory() as td:
            env, proj, data_dir = make_env(td, route_q.port, with_provider=True)
            cfg_q = _cfg_path(env)
            ct_q = open(cfg_q).read().replace('mode = "ask"', 'mode = "auto-edit"')
            open(cfg_q, "w").write(ct_q)
            p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=120, rows=40)
            assert p.read_until("m1", 5.0), p.screen_text()
            p.send("run quit\r")
            end_q = time.monotonic() + 10.0
            while time.monotonic() < end_q and not q_sub_seen.is_set():
                p.drain(0.05)
            assert q_sub_seen.is_set(), "subagent did not start for quit test"
            time.sleep(0.2)
            p.send("/quit\r")
            rc = p.wait_exit(8.0)
            p.close()
            assert rc == 0, rc
            # No hidden subagent session files remain, and the saved row is stopped and done.
            assert not glob.glob(os.path.join(data_dir, "sessions", "sa-*.json*")), glob.glob(os.path.join(data_dir, "sessions", "sa-*.json*"))
            meta_files = glob.glob(os.path.join(data_dir, "subagents", "*.json"))
            assert meta_files, "no subagent metadata saved"
            rows = json.load(open(meta_files[0]))
            row = [r for r in rows if r.get("id") == "sa-1"][0]
            assert row["state"] == "Stopped" and row["thread_done"] is True, row
            assert row.get("final_file", "") == "", row
        q_gate.set()
        time.sleep(0.2)
    finally:
        route_q.close()
    print("PASS subagents-fake-server-rules")


def test_subagents_custom_files_model_and_prompt(srv):
    def handler(body):
        msgs = body.get("messages", [])
        if len(msgs) == 1 and msgs[0].get("role") == "user" and "look around custom" in json.dumps(msgs[0]):
            return _routed_reply("CUSTOM_SUB_DONE")
        text = _sub_body_user_text(body)
        if "CUSTOM_SUB_DONE" in text:
            return _routed_reply("CUSTOM_MAIN_DONE")
        if "started sa-1" in text and "wait" not in text:
            return _routed_reply(calls=[("w1", "agent", {"action": "wait"})])
        return _routed_reply(calls=[("a1", "agent", {"action": "start", "kind": "reviewer", "task": "look around custom"})])

    route = RouteServer(handler)
    try:
        with tempfile.TemporaryDirectory() as td:
            env, proj, data_dir = make_env(td, route.port, with_provider=True)
            cfg = _cfg_path(env)
            open(cfg, "a").write('\n[subagents]\nmodel = "local/m2"\n')
            agents_dir = os.path.join(env["XDG_CONFIG_HOME"], "bloodrun", "agents")
            os.makedirs(agents_dir, exist_ok=True)
            open(os.path.join(agents_dir, "reviewer.md"), "w").write(
                "---\nname: reviewer\ndescription: Review a change and list real problems\n"
                "tools: \"read, search, shell, agent\"\nmode: full-auto\n---\n"
                "SECRET_BODY_INSTRUCTION\n"
            )
            open(os.path.join(agents_dir, "a_zulu.md"), "w").write(
                "---\nname: zulu\ndescription: Zulu agent\n---\nZULU_BODY\n"
            )
            open(os.path.join(agents_dir, "z_alpha.md"), "w").write(
                "---\nname: alpha\ndescription: Alpha agent\n---\nALPHA_BODY\n"
            )
            open(os.path.join(agents_dir, "bad.md"), "w").write(
                "---\nname: bad name!\ndescription: Bad\n---\n"
            )
            open(os.path.join(agents_dir, "work.md"), "w").write(
                "---\nname: work\ndescription: Shadow built in\n---\n"
            )
            os.makedirs(os.path.join(proj, ".bloodrun", "agents"), exist_ok=True)
            open(os.path.join(proj, ".bloodrun", "agents", "projonly.md"), "w").write(
                "---\nname: projonly\ndescription: Project hidden\n---\nPROJECT_BODY\n"
            )
            r = subprocess.run([BIN, "-p", "do custom", "--provider", "local", "--model", "m1"], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
            assert r.returncode == 0 and "CUSTOM_MAIN_DONE" in r.stdout, (r.stdout, r.stderr)
            main0 = route.seen[0][1]
            assert "reviewer" in main0["system"] and "Review a change and list real problems" in main0["system"]
            assert "SECRET_BODY_INSTRUCTION" not in main0["system"]
            assert "projonly" not in main0["system"] and "PROJECT_BODY" not in main0["system"]
            # Files load in sorted name order, and bad or built-in-shadowing files warn.
            sys_text = main0["system"]
            assert sys_text.index("- zulu: Zulu agent") < sys_text.index("- reviewer: Review a change") < sys_text.index("- alpha: Alpha agent"), sys_text
            assert "invalid subagent name" in r.stderr and "built in and was not replaced" in r.stderr, r.stderr
            sub = [b for raw, b in route.seen if len(b.get("messages", [])) == 1 and b["messages"][0].get("role") == "user" and "look around custom" in json.dumps(b["messages"][0])][0]
            assert sub["model"] == "m2", sub.get("model")
            assert _sub_tool_names(sub) == ["read", "shell", "search"], _sub_tool_names(sub)
            assert "SECRET_BODY_INSTRUCTION" in sub["system"]
            # A --help mention exists for the subagent model setting.
            h = subprocess.run([BIN, "--help"], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
            assert h.returncode == 0 and "[subagents] model" in h.stdout, (h.returncode, h.stdout[-800:])
            # The docs page exists and config check knows the key.
            cp = subprocess.run([BIN, "config", "check"], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
            assert cp.returncode == 0 and "unknown" not in cp.stdout and "subagents" not in cp.stdout, (cp.returncode, cp.stdout)
    finally:
        route.close()
    print("PASS subagents-custom-files-model-and-prompt")


def _bring_in(p):
    """Say yes to a subagent's changes, after the whole diff was shown."""
    assert p.wait_screen("Bring in subagent changes", 10.0), p.screen_text()
    time.sleep(0.4)
    p.send("y")
    assert p.wait_screen("Allow  y", 3.0), p.screen_text()
    p.send("y")
    assert p.wait_screen("Enter to confirm", 3.0), p.screen_text()
    p.send("\r")


def test_subagents_screen_tree_workers_agents_approval_undo_reopen(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        cfg = _cfg_path(env)
        txt = open(cfg).read().replace('mode = "ask"', 'mode = "ask"')
        open(cfg, "w").write(txt)
        # Turn 1: subagent asks to write deny.txt, user denies. Turn 2: allow.
        srv.set_script([
            ("fast", reply(calls=[("a1", "agent", {"action": "start", "kind": "work", "task": "write deny"}), ("w1", "agent", {"action": "wait", "id": "sa-1"})])),
            ("fast", reply(calls=[("wr1", "write", {"path": "deny.txt", "content": "no\n"})], usage=(100, 10), cost=0.001)),
            ("fast", reply("SUB_DENIED_REPLY", usage=(100, 10), cost=0.001)),
            ("fast", reply("DENY_TURN_DONE", usage=(100, 10), cost=0.002)),
            ("fast", reply(calls=[("a2", "agent", {"action": "start", "kind": "work", "task": "write allow"}), ("w2", "agent", {"action": "wait", "id": "sa-2"})])),
            ("fast", reply(calls=[("wr2", "write", {"path": "allow.txt", "content": "yes\n"})], usage=(100, 10), cost=0.001)),
            ("fast", reply("SUB_ALLOWED_REPLY", usage=(100, 10), cost=0.001)),
            ("fast", reply("ALLOW_TURN_DONE", usage=(100, 10), cost=0.002)),
        ])
        base = len(srv.seen)
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=120, rows=40)
        assert p.read_until("m1", 5.0), p.screen_text()
        p.send("start work\r")
        assert p.wait_screen("Subagent work-1", 8.0), p.screen_text()
        assert p.wait_screen("Write deny.txt?", 8.0), p.screen_text()
        time.sleep(0.4)
        p.send("n\r")
        assert p.wait_screen("DENY_TURN_DONE", 10.0), p.screen_text()
        assert not os.path.exists(os.path.join(proj, "deny.txt"))
        # Second subagent: approval allowed, and the Agents screen shows its live step.
        p.send("start allow\r")
        assert p.wait_screen("Subagent work-2", 8.0), p.screen_text()
        assert p.wait_screen("Write allow.txt?", 8.0), p.screen_text()
        p.send("\x07")
        assert p.wait_screen("Workers   Accounts", 4.0), p.screen_text()
        assert p.wait_screen("write allow", 4.0), p.screen_text()
        assert p.wait_screen("→ write", 4.0), p.screen_text()
        p.send("\x07")
        assert p.wait_gone_screen("Workers   Accounts", 4.0), p.screen_text()
        assert p.wait_screen("Write allow.txt?", 4.0), p.screen_text()
        time.sleep(0.4)
        p.send("y\r")
        # The change was made in its own worktree: bringing it in asks too.
        assert p.wait_screen("Bring in subagent changes", 8.0), p.screen_text()
        assert not os.path.exists(os.path.join(proj, "allow.txt")), "change landed before it was approved"
        _bring_in(p)
        assert p.wait_screen("ALLOW_TURN_DONE", 10.0), p.screen_text()
        time.sleep(0.3)
        p.drain(0.2)
        assert open(os.path.join(proj, "allow.txt")).read() == "yes\n"
        # The line above the message box and the Agents screen have real data.
        scr = p.screen_text()
        assert "2 agents done" in scr, scr
        p.send("\x07")
        assert p.wait_screen("Workers   Accounts", 4.0), p.screen_text()
        assert p.wait_screen("2 · 0 active", 4.0), p.screen_text()
        p.send("\x07")
        # Quit and reopen the saved chat: finished subagent rows come back.
        p.send("/quit\r")
        assert p.wait_exit(5.0) == 0
        found = re.search(r"bloodrun --resume (\S+)", p.text())
        p.close()
        assert found, p.text()[-500:]
        # Undo restores a file changed by a subagent in the first chat test below.
        p2 = PtyProc(["--resume", found.group(1), "--model", "local/m1"], env, cwd=proj, cols=120, rows=40)
        try:
            assert p2.wait_screen("ALLOW_TURN_DONE", 8.0), p2.screen_text()
            open_finished_agents(p2)
            assert p2.wait_screen("work-2", 5.0), p2.screen_text()
            assert "work-1" in p2.screen_text() and "work-2" in p2.screen_text(), p2.screen_text()
            p2.send("/quit\r")
            assert p2.wait_exit(5.0) == 0
        finally:
            p2.close()
        # Undo of a subagent edit restores the original file.
        env2, proj2, _ = make_env(td + "_undo", srv.port, with_provider=True)
        cfg2 = _cfg_path(env2)
        txt2 = open(cfg2).read().replace('mode = "ask"', 'mode = "auto-edit"') + '\n[permissions]\nallow = ["read(*)", "write(*)", "edit(*)"]\n'
        open(cfg2, "w").write(txt2)
        _write(os.path.join(proj2, "note.txt"), "one\n")
        _commit_all(proj2)
        srv.set_script([
            ("fast", reply(calls=[("ua1", "agent", {"action": "start", "kind": "work", "task": "edit note"}), ("uw1", "agent", {"action": "wait", "id": "sa-1"})])),
            ("fast", reply(calls=[("ur1", "read", {"path": "note.txt"})], usage=(100, 10), cost=0.001)),
            ("fast", reply(calls=[("ue1", "edit", {"path": "note.txt", "edits": [{"old": "one", "new": "two"}]})], usage=(100, 10), cost=0.001)),
            ("fast", reply("EDIT_SUB_DONE", usage=(100, 10), cost=0.001)),
            ("fast", reply("EDIT_MAIN_DONE", usage=(100, 10), cost=0.002)),
        ])
        p3 = PtyProc(["--model", "local/m1"], env2, cwd=proj2, cols=120, rows=40)
        try:
            assert p3.read_until("m1", 5.0), p3.screen_text()
            p3.send("edit it\r")
            _bring_in(p3)
            assert p3.wait_screen("EDIT_MAIN_DONE", 10.0), p3.screen_text()
            assert open(os.path.join(proj2, "note.txt")).read() == "two\n"
            p3.send("/undo\r")
            assert p3.wait_screen("Took back", 8.0), p3.screen_text()
            assert open(os.path.join(proj2, "note.txt")).read() == "one\n"
            p3.send("\x15")
            p3.drain(0.1)
            p3.send("/redo\r")
            assert p3.wait_screen("Brought back", 8.0), p3.screen_text()
            assert open(os.path.join(proj2, "note.txt")).read() == "two\n"
            p3.send("\x15")
            p3.drain(0.1)
            p3.send("/quit\r")
            rc3 = p3.wait_exit(8.0)
            assert rc3 == 0, (rc3, p3.screen_text(), p3.text()[-500:])
        finally:
            p3.close()
    print("PASS subagents-screen-tree-workers-agents-approval-undo-reopen")


def test_reload_keeps_subagents_at_once(srv):
    """The number of subagents at once set in a chat survives /reload."""
    def h(body):
        if _main_or_sub(body) != "main":
            return _routed_reply("TITLE")
        s = json.dumps(body.get("messages", []))
        if "max_concurrent set to 6" not in s:
            return _routed_reply(calls=[("c1", "agent", {"action": "config", "max_concurrent": 6})])
        if "second" not in s:
            return _routed_reply("FIRST_DONE")
        if "max_concurrent is " not in s:
            return _routed_reply(calls=[("c2", "agent", {"action": "config"})])
        return _routed_reply("SECOND_DONE")
    route = RouteServer(h)
    try:
        with tempfile.TemporaryDirectory() as td:
            env, proj, _ = make_env(td, route.port, with_provider=True)
            p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=120, rows=40)
            try:
                assert p.read_until("m1", 5.0), p.screen_text()
                p.send("first\r")
                assert p.wait_screen("FIRST_DONE", 10.0), p.screen_text()
                assert p.wait_screen("● ready", 5.0), p.screen_text()
                p.send("/reload\r")
                assert p.wait_screen("Reloaded", 8.0), p.screen_text()
                p.send("second\r")
                assert p.wait_screen("SECOND_DONE", 10.0), p.screen_text()
                last = json.dumps(route.seen[-1][1])
                assert "max_concurrent is 6" in json.dumps([b for _, b in route.seen]), last[-800:]
                p.send("/quit\r")
                assert p.wait_exit(5.0) == 0
            finally:
                p.close()
    finally:
        route.close()


def test_subagents_extra_headless_rules(srv):
    # Part 1: default chat model, per-call model override, tools: [] and work tool set.
    def h1(body):
        if _main_or_sub(body) == "sub":
            s = json.dumps(body.get("messages", []))
            for m in ("P1", "P2", "P3", "P4"):
                if '"' + m + '"' in s:
                    return _routed_reply(m + "_DONE")
        s = json.dumps(body.get("messages", []))
        # A wait can end when only some of them are done.
        if all(f"{m}_DONE" in s for m in ("P1", "P2", "P3", "P4")):
            return _routed_reply("EXTRA_MAIN_DONE")
        if "started sa-1" in s and "started sa-4" in s:
            return _routed_reply(calls=[("w", "agent", {"action": "wait"})])
        return _routed_reply(calls=[
            ("a1", "agent", {"action": "start", "kind": "plain", "task": "P1"}),
            ("a2", "agent", {"action": "start", "kind": "plain", "task": "P2", "model": "local/m2"}),
            ("a3", "agent", {"action": "start", "kind": "notools", "task": "P3"}),
            ("a4", "agent", {"action": "start", "kind": "work", "task": "P4"}),
        ])
    route = RouteServer(h1)
    try:
        with tempfile.TemporaryDirectory() as td:
            env, proj, _ = make_env(td, route.port, with_provider=True)
            agents_dir = os.path.join(env["XDG_CONFIG_HOME"], "bloodrun", "agents")
            os.makedirs(agents_dir, exist_ok=True)
            open(os.path.join(agents_dir, "plain.md"), "w").write("---\nname: plain\ndescription: Plain agent\n---\n")
            open(os.path.join(agents_dir, "notools.md"), "w").write("---\nname: notools\ndescription: No tools\ntools: []\n---\n")
            r = subprocess.run([BIN, "-p", "extra", "--provider", "local", "--model", "m1"], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
            assert r.returncode == 0 and "EXTRA_MAIN_DONE" in r.stdout, (r.stdout, r.stderr)
            def sub_task(task):
                return [b for _, b in route.seen if _main_or_sub(b) == "sub" and task in json.dumps(b.get("messages", []))][0]
            p1, p2, p3, p4 = sub_task("P1"), sub_task("P2"), sub_task("P3"), sub_task("P4")
            assert p1.get("model") == "m1", p1.get("model")
            assert p2.get("model") == "m2", p2.get("model")
            assert _sub_tool_names(p3) == [], _sub_tool_names(p3)
            for p in (p1, p4):
                names = _sub_tool_names(p)
                assert "agent" not in names and "question" not in names and "computer" not in names, names
                assert "read" in names and "write" in names and "shell" in names, names
    finally:
        route.close()

    # Part 2: explore may run read-only shell but never a command that writes.
    def h2(body):
        if _main_or_sub(body) == "sub":
            s = json.dumps(body.get("messages", []))
            if len(body.get("messages", [])) == 1:
                return _routed_reply(calls=[("s1", "shell", {"command": "ls"}), ("s2", "shell", {"command": "touch hacked.txt"})])
            if "denied" in s and "hello.txt" in s:
                return _routed_reply("EXPLORE_DONE")
            return _routed_reply("EXPLORE_BAD")
        s = json.dumps(body.get("messages", []))
        if "EXPLORE_DONE" in s or "EXPLORE_BAD" in s:
            return _routed_reply("EXPLORE_MAIN_DONE")
        if "started sa-1" in s:
            return _routed_reply(calls=[("w", "agent", {"action": "wait"})])
        return _routed_reply(calls=[("a", "agent", {"action": "start", "kind": "explore", "task": "EXPLORE"})])
    route = RouteServer(h2)
    try:
        with tempfile.TemporaryDirectory() as td:
            env, proj, _ = make_env(td, route.port, with_provider=True)
            _write(os.path.join(proj, "hello.txt"), "hi\n")
            r = subprocess.run([BIN, "-p", "look", "--provider", "local", "--model", "m1"], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
            assert r.returncode == 0 and "EXPLORE_MAIN_DONE" in r.stdout, (r.stdout, r.stderr)
            assert not os.path.exists(os.path.join(proj, "hacked.txt"))
            subs = [b for _, b in route.seen if _main_or_sub(b) == "sub"]
            assert len(subs) >= 2 and "denied" in json.dumps(subs[-1].get("messages", [])), json.dumps(subs[-1])[-800:]
            # Without the read-only sandbox, which only macOS has, even ls is refused.
            listed = "hello.txt" in json.dumps(subs[-1].get("messages", []))
            assert listed == (sys.platform == "darwin"), json.dumps(subs[-1])[-800:]
    finally:
        route.close()

    # Part 3: PlanOnly keeps a work subagent read-only.
    def h3(body):
        if _main_or_sub(body) == "sub":
            s = json.dumps(body.get("messages", []))
            if len(body.get("messages", [])) == 1:
                return _routed_reply(calls=[("w", "write", {"path": "plan.txt", "content": "x\n"})])
            if "denied" in s:
                return _routed_reply("PLAN_SUB_DONE")
            return _routed_reply("PLAN_SUB_WROTE")
        s = json.dumps(body.get("messages", []))
        if "PLAN_SUB_DONE" in s or "PLAN_SUB_WROTE" in s:
            return _routed_reply("PLAN_MAIN_DONE")
        if "started sa-1" in s:
            return _routed_reply(calls=[("w", "agent", {"action": "wait"})])
        return _routed_reply(calls=[("a", "agent", {"action": "start", "kind": "work", "task": "PLANWORK"})])
    route = RouteServer(h3)
    try:
        with tempfile.TemporaryDirectory() as td:
            env, proj, _ = make_env(td, route.port, with_provider=True)
            cfg = _cfg_path(env)
            cfg_txt = open(cfg).read().replace('mode = "ask"', 'mode = "plan-only"')
            open(cfg, "w").write(cfg_txt)
            r = subprocess.run([BIN, "-p", "plan work", "--provider", "local", "--model", "m1"], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
            assert r.returncode == 0 and "PLAN_MAIN_DONE" in r.stdout, (r.stdout, r.stderr)
            assert not os.path.exists(os.path.join(proj, "plan.txt"))
    finally:
        route.close()

    # Part 4: long final answer is capped for the main agent, full text stays in its file.
    long_text = "A" * 9000 + "ENDMARK"
    def h4(body):
        if _main_or_sub(body) == "sub":
            return _routed_reply(long_text)
        s = json.dumps(body.get("messages", []))
        if "TRUNC_MAIN_DONE" in s or "[truncated; full text in" in s:
            if "[truncated; full text in" in s:
                return _routed_reply("TRUNC_MAIN_DONE")
        if "started sa-1" in s:
            return _routed_reply(calls=[("w", "agent", {"action": "wait"})])
        return _routed_reply(calls=[("a", "agent", {"action": "start", "kind": "work", "task": "LONGANSWER"})])
    route = RouteServer(h4)
    try:
        with tempfile.TemporaryDirectory() as td:
            env, proj, data_dir = make_env(td, route.port, with_provider=True)
            r = subprocess.run([BIN, "-p", "long", "--provider", "local", "--model", "m1"], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
            assert r.returncode == 0 and "TRUNC_MAIN_DONE" in r.stdout, (r.stdout, r.stderr)
            assert "[truncated; full text in" in json.dumps(route.seen[-1][1])
            mds = glob.glob(os.path.join(data_dir, "subagents", "*", "*.md"))
            assert len(mds) == 1, mds
            full = open(mds[0]).read()
            assert full == long_text, (len(full), full[-20:])
    finally:
        route.close()

    # Part 5: stopping a queued subagent returns at once and wait does not hang.
    state5 = {"arrived": [], "t5": False}
    lock5 = threading.Lock()
    four5 = threading.Event()
    gate5 = threading.Event()
    def h5(body):
        if _main_or_sub(body) == "sub":
            task = body["messages"][0]["content"][0].get("text", "")
            if task == "T5":
                state5["t5"] = True
                return _routed_reply("T5_RAN")
            if task in {"T1", "T2", "T3", "T4"}:
                with lock5:
                    state5["arrived"].append(task)
                    if len(state5["arrived"]) == 4:
                        four5.set()
                gate5.wait(5.0)
                return _routed_reply("DONE_" + task)
        s = json.dumps(body.get("messages", []))
        if "QUEUE_STOP_DONE" in s or "stopped before it finished" in s:
            gate5.set()
            return _routed_reply("QUEUE_STOP_DONE")
        if "started sa-5" in s:
            four5.wait(5.0)
            return _routed_reply(calls=[("st", "agent", {"action": "stop", "id": "sa-5"}), ("w", "agent", {"action": "wait", "id": "sa-5", "timeout_ms": 2000})])
        return _routed_reply(calls=[("a" + str(i), "agent", {"action": "start", "kind": "work", "task": "T" + str(i)}) for i in range(1, 6)])
    route = RouteServer(h5)
    try:
        with tempfile.TemporaryDirectory() as td:
            env, proj, data_dir = make_env(td, route.port, with_provider=True)
            t0 = time.monotonic()
            r = subprocess.run([BIN, "-p", "stop queued", "--provider", "local", "--model", "m1"], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
            dt = time.monotonic() - t0
            assert r.returncode == 0 and "QUEUE_STOP_DONE" in r.stdout, (r.stdout, r.stderr)
            assert dt < 8.0, dt
            assert not state5["t5"], "fifth subagent started while four were busy"
            last = json.dumps(route.seen[-1][1])
            assert "stopped" in last and "timed out waiting for subagents" not in last, last[-1200:]
            metas = glob.glob(os.path.join(data_dir, "subagents", "*.json"))
            rows = json.load(open(metas[0]))
            row5 = [x for x in rows if x.get("id") == "sa-5"][0]
            assert row5["state"] == "Stopped" and row5["thread_done"] is True and row5.get("final_file", "") == "", row5
    finally:
        route.close()

    # Part 6: a step limit from the settings stops the subagent, which hands over what it has.
    def h6(body):
        if _main_or_sub(body) == "sub":
            if "step limit" in json.dumps(body.get("messages", [])):
                return _routed_reply("PARTIAL_FINDINGS")
            return _routed_reply(calls=[("r", "read", {"path": "hello.txt"})])
        s = json.dumps(body.get("messages", []))
        if "stopped at the step limit (5 steps)" in s and "PARTIAL_FINDINGS" in s:
            return _routed_reply("STEP_MAIN_DONE")
        if "started sa-1" in s:
            return _routed_reply(calls=[("w", "agent", {"action": "wait"})])
        return _routed_reply(calls=[("a", "agent", {"action": "start", "kind": "work", "task": "STEPLOOP"})])
    route = RouteServer(h6)
    try:
        with tempfile.TemporaryDirectory() as td:
            env, proj, data_dir = make_env(td, route.port, with_provider=True)
            with open(os.path.join(env["XDG_CONFIG_HOME"], "bloodrun", "config.toml"), "a") as f:
                f.write("\n[agent]\nmax_steps = 5\n")
            _write(os.path.join(proj, "hello.txt"), "hi\n")
            r = subprocess.run([BIN, "-p", "step loop", "--provider", "local", "--model", "m1"], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=25)
            assert r.returncode == 0 and "STEP_MAIN_DONE" in r.stdout, (r.stdout, r.stderr)
            metas = glob.glob(os.path.join(data_dir, "subagents", "*.json"))
            rows = json.load(open(metas[0]))
            assert rows[0]["state"] == "Stopped" and "step limit" in rows[0]["error"], rows[0]
            assert open(rows[0]["final_file"]).read() == "PARTIAL_FINDINGS", rows[0]
            sub_count = len([1 for _, b in route.seen if _main_or_sub(b) == "sub"])
            assert sub_count == 6, sub_count
    finally:
        route.close()

    # Part 6b: without a limit in the settings a turn goes on past 200 steps.
    steps6b = []
    def h6b(body):
        if _main_or_sub(body) != "main":
            return _routed_reply("LONG RUN")
        steps6b.append(1)
        if len(steps6b) > 210:
            return _routed_reply("LONG_DONE")
        return _routed_reply(calls=[("s%d" % len(steps6b), "read", {"path": "f%d.txt" % len(steps6b)})])
    route = RouteServer(h6b)
    try:
        with tempfile.TemporaryDirectory() as td:
            env, proj, data_dir = make_env(td, route.port, with_provider=True)
            for i in range(1, 211):
                _write(os.path.join(proj, "f%d.txt" % i), "text %d\n" % i)
            r = subprocess.run([BIN, "-p", "read them all", "--provider", "local", "--model", "m1"], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
            assert r.returncode == 0 and "LONG_DONE" in r.stdout and len(steps6b) == 211, (len(steps6b), r.stderr[-800:])
    finally:
        route.close()

    # Part 7: openai-chat and openai-responses get the same prompt_cache_key for same-kind subagents.
    for wire_name in ("openai-chat", "openai-responses"):
        reply_fn = reply_openai if wire_name == "openai-chat" else reply_responses
        def h7(body, reply_fn=reply_fn):
            s = json.dumps(body)
            if _main_or_sub(body) == "sub":
                if "K1" in s:
                    return 200, reply_fn("K1_DONE")
                return 200, reply_fn("K2_DONE")
            if "K1_DONE" in s and "K2_DONE" in s:
                return 200, reply_fn("CACHE_MAIN_DONE")
            if "started sa-1" in s and "started sa-2" in s:
                return 200, reply_fn(calls=[("w", "agent", {"action": "wait"})])
            return 200, reply_fn(calls=[
                ("a1", "agent", {"action": "start", "kind": "work", "task": "K1"}),
                ("a2", "agent", {"action": "start", "kind": "work", "task": "K2"}),
            ])
        route = RouteServer(h7)
        try:
            with tempfile.TemporaryDirectory() as td:
                env, proj, _ = make_env(td, route.port, with_provider=True)
                cfg = _cfg_path(env)
                cfg_txt = open(cfg).read().replace('wire = "anthropic-messages"', f'wire = "{wire_name}"')
                open(cfg, "w").write(cfg_txt)
                r = subprocess.run([BIN, "-p", "cache keys", "--provider", "local", "--model", "m1"], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
                assert r.returncode == 0 and "CACHE_MAIN_DONE" in r.stdout, (wire_name, r.stdout, r.stderr)
                subs = [b for _, b in route.seen if _main_or_sub(b) == "sub"]
                k1 = [b for b in subs if "K1" in json.dumps(b)][0]
                k2 = [b for b in subs if "K2" in json.dumps(b)][0]
                key1, key2 = k1.get("prompt_cache_key"), k2.get("prompt_cache_key")
                if wire_name == "openai-chat":
                    assert key1 and key1 == key2, (wire_name, key1, key2)
                else:
                    assert key1 == key2, (wire_name, key1, key2)
        finally:
            route.close()
    print("PASS subagents-extra-headless-rules")


def test_subagents_concurrent_approvals_and_mode_change(srv):
    # Two subagents ask at once: the first is shown, the second waits in line.
    a_returned = threading.Event()
    def h_conc(body):
        if _main_or_sub(body) == "sub":
            msgs = body.get("messages", [])
            txt = json.dumps(msgs)
            if "TASKA" in txt:
                if len(msgs) == 1:
                    a_returned.set()
                    return _routed_reply(calls=[("wa", "write", {"path": "a.txt", "content": "A\n"})], usage=(100, 10), cost=0.001)
                return _routed_reply("SUB_A_DONE", usage=(100, 10), cost=0.001)
            if "TASKB" in txt:
                if len(msgs) == 1:
                    a_returned.wait(3.0)
                    time.sleep(0.25)
                    return _routed_reply(calls=[("wb", "write", {"path": "b.txt", "content": "B\n"})], usage=(100, 10), cost=0.001)
                return _routed_reply("SUB_B_DONE", usage=(100, 10), cost=0.001)
        s = json.dumps(body.get("messages", []))
        if "BOTH_DONE" in s:
            return _routed_reply("BOTH_DONE")
        if "SUB_A_DONE" in s and "SUB_B_DONE" in s:
            return _routed_reply("BOTH_DONE")
        if "started sa-2" in s:
            return _routed_reply(calls=[("w", "agent", {"action": "wait"})])
        return _routed_reply(calls=[
            ("a1", "agent", {"action": "start", "kind": "work", "task": "TASKA"}),
            ("a2", "agent", {"action": "start", "kind": "work", "task": "TASKB"}),
        ])
    route = RouteServer(h_conc)
    try:
        with tempfile.TemporaryDirectory() as td:
            env, proj, _ = make_env(td, route.port, with_provider=True)
            p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=110, rows=30)
            try:
                assert p.read_until("m1", 5.0), p.screen_text()
                p.send("run both\r")
                assert p.wait_screen("Write a.txt?", 8.0), p.screen_text()
                assert "Subagent work-1:" in p.screen_text(), p.screen_text()
                time.sleep(0.6)
                assert "Write b.txt?" not in p.screen_text(), p.screen_text()
                time.sleep(0.35)
                p.send("y\r")
                assert p.wait_screen("Write b.txt?", 6.0), p.screen_text()
                assert "Subagent work-2:" in p.screen_text(), p.screen_text()
                time.sleep(0.4)
                p.send("y\r")
                # Each worker's changes are shown and brought in only after a yes.
                end = time.time() + 30.0
                while ("BOTH_DONE" not in p.screen_text() or not os.path.exists(os.path.join(proj, "b.txt"))) and time.time() < end:
                    if "Apply these changes" in p.screen_text():
                        time.sleep(0.8)
                        p.send("y\r")
                        time.sleep(0.4)
                    p.drain(0.2)
                assert p.wait_screen("BOTH_DONE", 5.0), p.screen_text()
                assert open(os.path.join(proj, "a.txt")).read() == "A\n"
                assert open(os.path.join(proj, "b.txt")).read() == "B\n"
                p.send("/quit\r")
                assert p.wait_exit(5.0) == 0
            finally:
                p.close()
    finally:
        route.close()

    # Changing the mode while an approval box is open applies at once.
    def h_mode(body):
        if _main_or_sub(body) == "sub":
            msgs = body.get("messages", [])
            if len(msgs) == 1:
                return _routed_reply(calls=[("wm", "write", {"path": "mode.txt", "content": "M\n"})], usage=(100, 10), cost=0.001)
            return _routed_reply("SUB_MODE_DONE", usage=(100, 10), cost=0.001)
        s = json.dumps(body.get("messages", []))
        if "SUB_MODE_DONE" in s:
            return _routed_reply("MODE_DONE")
        if "started sa-1" in s:
            return _routed_reply(calls=[("w", "agent", {"action": "wait"})])
        return _routed_reply(calls=[("a", "agent", {"action": "start", "kind": "work", "task": "MODETASK"})])
    route = RouteServer(h_mode)
    try:
        with tempfile.TemporaryDirectory() as td:
            env, proj, _ = make_env(td, route.port, with_provider=True)
            p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=110, rows=30)
            try:
                assert p.read_until("m1", 5.0), p.screen_text()
                p.send("mode test\r")
                assert p.wait_screen("Write mode.txt?", 8.0), p.screen_text()
                assert "Subagent work-1:" in p.screen_text(), p.screen_text()
                time.sleep(0.4)
                p.send("\x1b[Z")
                # Edits are now allowed, but bringing a worker's changes in still asks.
                assert p.wait_screen("Apply these changes", 10.0), p.screen_text()
                # The first "y" may only show the rest of a long diff.
                end = time.time() + 15.0
                while "MODE_DONE" not in p.screen_text() and time.time() < end:
                    if "Apply these changes" in p.screen_text():
                        time.sleep(0.8)
                        p.send("y\r")
                        time.sleep(0.4)
                    p.drain(0.2)
                assert p.wait_screen("MODE_DONE", 5.0), p.screen_text()
                assert open(os.path.join(proj, "mode.txt")).read() == "M\n"
                p.send("/quit\r")
                assert p.wait_exit(5.0) == 0
            finally:
                p.close()
    finally:
        route.close()
    print("PASS subagents-concurrent-approvals-and-mode-change")


def test_subagents_layouts_click_and_many_totals(srv):
    # Layouts at 80x24, 110x30 and 140x40, and clicking a tree row opens it.
    def h_layout(body):
        if _main_or_sub(body) == "sub":
            return _routed_reply("SUB_LAYOUT_DONE")
        s = json.dumps(body.get("messages", []))
        if "SUB_LAYOUT_DONE" in s:
            return _routed_reply("LAYOUT_DONE")
        if "started sa-1" in s:
            return _routed_reply(calls=[("w", "agent", {"action": "wait"})])
        return _routed_reply(calls=[("a", "agent", {"action": "start", "kind": "work", "task": "LAYOUT"})])
    route = RouteServer(h_layout)
    try:
        for cols, rows in [(80, 24), (110, 30), (140, 40)]:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
                env, proj, _ = make_env(td, route.port, with_provider=True)
                p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=cols, rows=rows)
                try:
                    assert p.read_until("m1", 5.0), p.screen_text()
                    p.send("layout\r")
                    assert p.wait_screen("LAYOUT_DONE", 10.0), p.screen_text()
                    time.sleep(0.3)
                    p.drain(0.2)
                    scr = p.screen_text()
                    assert "1 agent done" in scr, (cols, rows, scr)
                    if (cols, rows) == (110, 30):
                        open_finished_agents(p)
                        assert p.wait_screen("work-1", 3.0), p.screen_text()
                        pos = p.screen.find("work-1")
                        assert pos is not None, scr
                        p.mouse_click(pos[1] + 2, pos[0])
                        assert p.wait_screen("Workers   Accounts", 5.0), p.screen_text()
                        p.send("\x07")
                        assert p.wait_gone_screen("Workers   Accounts", 4.0), p.screen_text()
                    else:
                        p.send("\x07")
                        assert p.wait_screen("Workers   Accounts", 5.0), p.screen_text()
                        p.send("\x07")
                        assert p.wait_gone_screen("Workers   Accounts", 4.0), p.screen_text()
                    p.send("/quit\r")
                    assert p.wait_exit(5.0) == 0
                finally:
                    p.close()
    finally:
        route.close()

    # More than 50 subagents: only the newest 50 are kept.
    def h_many(body):
        if _main_or_sub(body) == "sub":
            task = body["messages"][0]["content"][0].get("text", "")
            return _routed_reply("DONE_" + task, usage=(1000, 10))
        s = json.dumps(body.get("messages", []))
        if "DONE_T52" in s:
            return _routed_reply("MANY_DONE", usage=(100, 10))
        if "started sa-52" in s:
            return _routed_reply(calls=[("w", "agent", {"action": "wait"})])
        return _routed_reply(calls=[("a" + str(i), "agent", {"action": "start", "kind": "work", "task": "T" + str(i)}) for i in range(1, 53)])
    route = RouteServer(h_many)
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            env, proj, data_dir = make_env(td, route.port, with_provider=True)
            p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=120, rows=40)
            try:
                assert p.read_until("m1", 5.0), p.screen_text()
                p.send("many\r")
                assert p.wait_screen("MANY_DONE", 240.0), p.screen_text()
                p.send("/quit\r")
                assert p.wait_exit(5.0) == 0
            finally:
                p.close()
            metas = glob.glob(os.path.join(data_dir, "subagents", "*.json"))
            rows = json.load(open(metas[0]))
            assert len(rows) == 50, len(rows)
            assert rows[0]["id"] == "sa-3" and rows[-1]["id"] == "sa-52", (rows[0]["id"], rows[-1]["id"])
    finally:
        route.close()
    print("PASS subagents-layouts-click-and-many-totals")


def test_subagents_project_agents_and_trust(srv):
    def h(body):
        if _main_or_sub(body) == "sub":
            return _routed_reply("PROJ_SUB_DONE")
        s = json.dumps(body.get("messages", []))
        if "PROJ_SUB_DONE" in s:
            return _routed_reply("PROJ_MAIN_DONE")
        if "started sa-1" in s:
            return _routed_reply(calls=[("w", "agent", {"action": "wait"})])
        return _routed_reply(calls=[("a", "agent", {"action": "start", "kind": "projonly", "task": "PROJ"})])
    route = RouteServer(h)
    try:
        with tempfile.TemporaryDirectory() as td:
            env, proj, _ = make_env(td, route.port, with_provider=True)
            agents_dir = os.path.join(proj, ".bloodrun", "agents")
            os.makedirs(agents_dir, exist_ok=True)
            open(os.path.join(agents_dir, "projonly.md"), "w").write(
                "---\nname: projonly\ndescription: Project agent works here\ntools: read, shell\n---\nPROJECT_BODY\n"
            )
            p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=120, rows=40)
            try:
                answer_trust(p)
                p.send("/trust\r")
                assert p.wait_screen("Do you trust this folder?", 5.0), p.screen_text()
                p.send("y")
                p.drain(0.3)
                end = time.monotonic() + 6.0
                while time.monotonic() < end and ("/trust" in p.screen_text() or "Do you trust this folder?" in p.screen_text()):
                    p.drain(0.1)
                assert "/trust" not in p.screen_text() and "Do you trust this folder?" not in p.screen_text(), p.screen_text()
                p.send("/quit\r")
                assert p.wait_exit(5.0) == 0
            finally:
                p.close()
            p2 = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=120, rows=40)
            try:
                assert p2.read_until("m1", 5.0), p2.screen_text()
                p2.send("use project\r")
                assert p2.wait_screen("PROJ_MAIN_DONE", 10.0), p2.screen_text()
                main0 = [b for _, b in route.seen if TITLE_REQUEST not in (b.get("system") or "")][0]
                assert "projonly" in main0["system"] and "Project agent works here" in main0["system"]
                assert "PROJECT_BODY" not in main0["system"]
                subs = [b for _, b in route.seen if _main_or_sub(b) == "sub"]
                assert len(subs) == 1
                assert "PROJECT_BODY" in subs[0]["system"]
                names = _sub_tool_names(subs[0])
                assert names == ["read", "shell"], names
                p2.send("/quit\r")
                assert p2.wait_exit(5.0) == 0
            finally:
                p2.close()
    finally:
        route.close()
    print("PASS subagents-project-agents-and-trust")


def test_agent_program_guard(srv):
    """Another agent program asks first, even in full auto, until allowed or covered for this chat."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        allow_commands(env, "claude *")
        bin_dir = os.path.join(td, "fakebin")
        os.makedirs(bin_dir, exist_ok=True)
        marker = os.path.join(td, "fake-claude-ran.txt")
        script = os.path.join(bin_dir, "claude")
        with open(script, "w") as f:
            f.write("#!/bin/sh\nprintf 'FAKE_CLAUDE_RAN %s\\n' \"$*\" >> " + json.dumps(marker) + "\necho fake-claude-output\n")
        os.chmod(script, 0o755)
        env["PATH"] = bin_dir + os.pathsep + env.get("PATH", "")

        def norm_screen(p):
            txt = "".join(ch for ch in p.screen_text() if ch not in "│┃")
            return " ".join(txt.split())

        def marker_lines():
            if not os.path.exists(marker):
                return []
            return [ln for ln in open(marker).read().splitlines() if ln.strip()]

        srv.set_script([
            ("fast", reply(calls=[("ag1", "shell", {"command": "claude -p hello"})])),
            ("fast", reply("AGENT_ALLOWED_DONE")),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=110, rows=32)
        try:
            assert p.wait_screen("m1", 6.0), p.screen_text()
            p.send("start the worker task\r")
            assert p.wait_screen("Start another agent program? claude", 8.0), p.screen_text()
            assert p.wait_screen("It uses its own account and may cost money.", 3.0), p.screen_text()
            assert p.wait_screen("Allow for this chat", 3.0), p.screen_text()
            scr = norm_screen(p)
            assert "Allow" in scr and "Allow for this chat" in scr and "Deny" in scr, scr
            time.sleep(0.5)
            assert marker_lines() == [], f"fake claude ran before Allow:\n{p.screen_text()}"
            p.send("y\r")
            assert p.read_until("AGENT_ALLOWED_DONE", 10.0), p.screen_text()
            assert len(marker_lines()) == 1 and "hello" in marker_lines()[0]

            # Allow for this chat covers the next call in this chat only.
            srv.set_script([
                ("fast", reply(calls=[("ag2", "shell", {"command": "claude -p second"})])),
                ("fast", reply("CHAT_ALLOWED_DONE")),
            ])
            m = p.mark()
            p.send("second task\r")
            assert p.wait_screen("Start another agent program? claude", 8.0), p.screen_text()
            time.sleep(0.35)
            p.send("a\r")
            assert p.read_until("CHAT_ALLOWED_DONE", 10.0), p.screen_text()
            assert len(marker_lines()) == 2 and "second" in marker_lines()[1], (marker_lines(), p.screen_text())

            srv.set_script([
                ("fast", reply(calls=[("ag3", "shell", {"command": "claude -p third"})])),
                ("fast", reply("THIRD_DONE")),
            ])
            m = p.mark()
            p.send("third task\r")
            assert p.read_until("THIRD_DONE", 10.0, start_pos=m), p.screen_text()
            assert len(marker_lines()) == 3 and "third" in marker_lines()[2]
            assert "Start another agent program?" not in norm_screen(p), p.screen_text()
            p.send("/quit\r")
            assert p.wait_exit(5.0) == 0
        finally:
            if p.proc.poll() is None:
                p.proc.kill()
                p.proc.wait(5)
            p.close()

        # Full auto: still asks first, does not run before Allow, and Deny is final.
        if os.path.exists(marker):
            os.remove(marker)
        srv.set_script([
            ("fast", reply(calls=[("ag4", "shell", {"command": "claude -p full-deny"})])),
            ("fast", reply("FULL_DENIED_DONE")),
        ])
        p2 = PtyProc(["--mode", "full-auto", "--model", "local/m1"], env, cwd=proj, cols=110, rows=32)
        try:
            assert p2.wait_screen("Full auto is on", 8.0), p2.screen_text()
            base = len(srv.seen)
            m = p2.mark()
            p2.send("run the worker task\r")
            assert p2.wait_screen("Start another agent program? claude", 8.0), p2.screen_text()
            time.sleep(0.55)
            assert marker_lines() == [], f"fake claude ran in full auto before Allow:\n{p2.screen_text()}"
            p2.send("n\r")
            assert p2.read_until("FULL_DENIED_DONE", 10.0, start_pos=m), p2.screen_text()
            assert marker_lines() == []
            assert wait_seen(srv, base + 2, 5.0, p2), p2.screen_text()
            second_req = srv.seen[base + 1][1]
            assert "The user did not allow other agent programs. Do the work yourself" in second_req, second_req[-3000:]

            srv.set_script([
                ("fast", reply(calls=[("ag5", "shell", {"command": "claude -p full-allow"})])),
                ("fast", reply("FULL_ALLOWED_DONE")),
            ])
            m2 = p2.mark()
            p2.send("run the worker again\r")
            assert p2.wait_screen("Start another agent program? claude", 8.0), p2.screen_text()
            time.sleep(0.5)
            assert marker_lines() == []
            p2.send("y\r")
            assert p2.read_until("FULL_ALLOWED_DONE", 10.0, start_pos=m2), p2.screen_text()
            assert len(marker_lines()) == 1 and "full-allow" in marker_lines()[0]
            p2.send("/quit\r")
            assert p2.wait_exit(5.0) == 0
        finally:
            if p2.proc.poll() is None:
                p2.proc.kill()
                p2.proc.wait(5)
            p2.close()

        # No screen (-p): refused with a clear reason unless the prompt names it.
        if os.path.exists(marker):
            os.remove(marker)
        srv.set_script([
            ("fast", reply(calls=[("ag6", "shell", {"command": "claude -p headless"})])),
            ("fast", reply("HEADLESS_DONE")),
        ])
        base = len(srv.seen)
        hp = subprocess.run([BIN, "--mode", "full-auto", "-p", "run the worker task", "--model", "local/m1"], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
        assert hp.returncode == 0, hp.stderr
        assert marker_lines() == [], "-p ran fake claude without the prompt naming it"
        assert wait_seen(srv, base + 2, 5.0), "headless agent request missing"
        req2 = srv.seen[base + 1][1]
        assert "cannot start another agent program (claude) in -p mode" in req2, req2[-3000:]
        assert "The user did not allow other agent programs. Do the work yourself" in req2, req2[-3000:]

        srv.set_script([
            ("fast", reply(calls=[("ag7", "shell", {"command": "claude -p headless-ok"})])),
            ("fast", reply("HEADLESS_ALLOWED_OK")),
        ])
        hp2 = subprocess.run([BIN, "--mode", "full-auto", "-p", "please use claude for this", "--model", "local/m1"], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
        assert hp2.returncode == 0 and "HEADLESS_ALLOWED_OK" in hp2.stdout, (hp2.returncode, hp2.stdout, hp2.stderr)
        assert len(marker_lines()) == 1 and "headless-ok" in marker_lines()[0]
    print("PASS agent-program-guard")


def test_balance_error_message(srv):
    """A 402 Insufficient Balance ends the turn with the shown provider name and next steps."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        cfg = os.path.join(env["XDG_CONFIG_HOME"], "bloodrun", "config.toml")
        txt = open(cfg).read().replace("[provider.local]\n", "[provider.local]\nname = \"My Local\"\n", 1)
        open(cfg, "w").write(txt)
        body = '{"error":{"code":402,"message":"Insufficient Balance"}}'

        srv.set_script([("error", (402, body))])
        base = len(srv.seen)
        hp = subprocess.run([BIN, "-p", "hi", "--model", "local/m1"], env=env, cwd=proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
        assert hp.returncode == 1, (hp.returncode, hp.stdout, hp.stderr)
        assert 'Provider "My Local"' in hp.stderr, hp.stderr
        assert "Nothing else was started" in hp.stderr, hp.stderr
        assert "/model" in hp.stderr and "continue" in hp.stderr, hp.stderr
        assert "did not change the provider or model" in hp.stderr, hp.stderr
        assert len(srv.seen) == base + 1, "balance error was retried or another request was started"

        srv.set_script([("error", (402, body))])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, cols=120, rows=32)
        try:
            assert p.wait_screen("m1", 6.0), p.screen_text()
            p.send("hello\r")
            end = time.monotonic() + 8.0
            scr = ""
            while time.monotonic() < end:
                txt = "".join(ch for ch in p.screen_text() if ch not in "│┃")
                scr = " ".join(txt.split())
                if "Nothing else was started" in scr:
                    break
                p.drain(0.05)
            assert 'Provider "My Local"' in scr, p.screen_text()
            assert "Nothing else was started" in scr and "/model" in scr and "continue" in scr, p.screen_text()
            p.send("/quit\r")
            assert p.wait_exit(5.0) == 0
        finally:
            if p.proc.poll() is None:
                p.proc.kill()
                p.proc.wait(5)
            p.close()
    print("PASS balance-error-message")


def test_folder_lock_released_after_exit(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, _ = make_env(td, srv.port, with_provider=True)
        srv.set_script([("fast", reply("LOCK_REPLY")), ("fast", reply("LOCK_REPLY"))])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.wait_screen("m1", 5.0), p.screen_text()
        p.send("lock check\r")
        assert p.wait_screen("LOCK_REPLY", 10.0), p.screen_text()
        p.send("/quit\r")
        assert p.wait_exit(8.0) == 0
        p.close()
        p2 = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p2.wait_screen("m1", 5.0), p2.screen_text()
        p2.send("lock reacquired\r")
        assert p2.wait_screen("LOCK_REPLY", 10.0), p2.screen_text()
        p2.send("/quit\r")
        assert p2.wait_exit(8.0) == 0
        p2.close()
    print("PASS folder-lock-release")


def test_other_agents_are_found(srv):
    """A fresh start outside the project lists the agents that come with Bloodrun.
    They are files next to the program, so this also checks the install."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, _ = make_env(td, srv.port, with_provider=True)
        tools = os.path.join(td, "tools")
        os.makedirs(tools)
        for name in ("claude", "agy", "opencode", "pi"):
            with open(os.path.join(tools, name), "w") as f:
                f.write("#!/bin/sh\nexit 1\n")
            os.chmod(os.path.join(tools, name), 0o755)
        env["PATH"] = tools + os.pathsep + env["PATH"]
        p = PtyProc(["--model", "local/m1"], env, cwd=proj, rows=40)
        try:
            assert p.wait_screen("m1", 5.0), p.screen_text()
            p.send("/model\r")
            for name in ("Claude Code", "Antigravity", "OpenCode", "Pi"):
                assert p.wait_screen(name, 5.0), (name, p.screen_text())
            p.send("\x1b")
            assert p.wait_gone_screen("Antigravity", 3.0), p.screen_text()
            p.send("/quit\r")
            assert p.wait_exit(5.0) == 0
        finally:
            p.close()
    print("PASS other-agents-are-found")


def main():
    srv = LoopbackServer()
    only = sys.argv[2] if len(sys.argv) > 2 else ""
    tests = [
        ("test_hover_follows_mouse", test_hover_follows_mouse),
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
        ("test_chat_header", test_chat_header),
        ("test_folder_lock_released_after_exit", test_folder_lock_released_after_exit),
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
        ("test_provider_name_setup_and_rename_old_chat", test_provider_name_setup_and_rename_old_chat),
        ("test_provider_rename_old_settings_file", test_provider_rename_old_settings_file),
        ("test_provider_name_80x24_edges", test_provider_name_80x24_edges),
        ("test_provider_delete", test_provider_delete),
        ("test_approval_click_guard", test_approval_click_guard),
        ("test_markdown_composer_scrollbar_motion", test_markdown_composer_scrollbar_motion),
        ("test_context_size_from_model_list_reaches_session_switcher_context_and_next_start", test_context_size_from_model_list_reaches_session_switcher_context_and_next_start),
        ("test_all_models_switcher_survives_restart_and_refresh", test_all_models_switcher_survives_restart_and_refresh),
        ("test_skill_queued_shows_slash_and_sends_full_text_after_restart", test_skill_queued_shows_slash_and_sends_full_text_after_restart),
        ("test_agents_end_to_end_lead_two_workers_approval_and_quits", test_agents_end_to_end_lead_two_workers_approval_and_quits),
        ("test_worker_uses_bloodrun_tools_and_waits_for_a_yes", test_worker_uses_bloodrun_tools_and_waits_for_a_yes),
        ("test_worker_in_full_auto_asks_only_for_payment", test_worker_in_full_auto_asks_only_for_payment),
        ("test_full_auto_answers_a_waiting_worker", test_full_auto_answers_a_waiting_worker),
        ("test_ctrl_g_during_stream_and_approval_isolation", test_ctrl_g_during_stream_and_approval_isolation),
        ("test_account_signin_in_term_pane", test_account_signin_in_term_pane),
        ("test_accounts_tab_sign_in_cancel_retry_twice_and_sign_out", test_accounts_tab_sign_in_cancel_retry_twice_and_sign_out),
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
        ("test_work_line_details_and_pinned_panel", test_work_line_details_and_pinned_panel),
        ("test_chat_opens_in_its_own_folder", test_chat_opens_in_its_own_folder),
        ("test_chat_history_edges", test_chat_history_edges),
        ("test_at_bang_paste_and_attachments", test_at_bang_paste_and_attachments),
        ("test_drag_files_into_composer", test_drag_files_into_composer),
        ("test_pasted_paths_stay_text", test_pasted_paths_stay_text),
        ("test_clipboard_image_paste", test_clipboard_image_paste),
        ("test_pdf_text_for_text_only_model", test_pdf_text_for_text_only_model),
        ("test_pdf_permission_denied_not_extracted_on_paste", test_pdf_permission_denied_not_extracted_on_paste),
        ("test_pdf_bytes_sent_for_pdf_model", test_pdf_bytes_sent_for_pdf_model),
        ("test_mcp_screen_tool_and_always_allow", test_mcp_screen_tool_and_always_allow),
        ("test_mcp_empty_and_failed_screen", test_mcp_empty_and_failed_screen),
        ("test_mcp_idle_stop", test_mcp_idle_stop),
        ("test_mcp_oauth_sign_in", test_mcp_oauth_sign_in),
        ("test_mcp_signin_browser_failure_quoted_path_and_quit", test_mcp_signin_browser_failure_quoted_path_and_quit),
        ("test_plugin_approval_and_end_to_end", test_plugin_approval_and_end_to_end),
        ("test_plugin_themes_and_keys_apply", test_plugin_themes_and_keys_apply),
        ("test_plugin_changed_toggle_remove", test_plugin_changed_toggle_remove),
        ("test_plugin_hostile_hook_does_not_freeze", test_plugin_hostile_hook_does_not_freeze),
        ("test_plugins_screen_empty_broken_mouse_and_untrusted", test_plugins_screen_empty_broken_mouse_and_untrusted),
        ("test_web_search_and_fetch_rows", test_web_search_and_fetch_rows),
        ("test_move_old_folders_reopen_chat_and_saved_key", test_move_old_folders_reopen_chat_and_saved_key),
        ("test_saved_key_survives_restart", test_saved_key_survives_restart),
        ("test_env_key_fallback_typed_ref_and_damaged_keys", test_env_key_fallback_typed_ref_and_damaged_keys),
        ("test_question_tool_flow_and_copy", test_question_tool_flow_and_copy),
        ("test_one_shot_reads_piped_text", test_one_shot_reads_piped_text),
        ("test_long_user_message_is_not_cut", test_long_user_message_is_not_cut),
        ("test_command_line_options", test_command_line_options),
        ("test_trust_only_what_was_shown", test_trust_only_what_was_shown),
        ("test_saying_no_to_a_folder_is_remembered", test_saying_no_to_a_folder_is_remembered),
        ("test_colors_stay_on_a_light_terminal", test_colors_stay_on_a_light_terminal),
        ("test_question_wide_headless_and_old_session", test_question_wide_headless_and_old_session),
        ("test_question_cancel_quit_new", test_question_cancel_quit_new),
        ("test_help_manual_and_model_reads_docs", test_help_manual_and_model_reads_docs),
        ("test_notifications_screen_saves_config", test_notifications_screen_saves_config),
        ("test_subagents_fake_server_rules", test_subagents_fake_server_rules),
        ("test_subagents_custom_files_model_and_prompt", test_subagents_custom_files_model_and_prompt),
        ("test_subagents_screen_tree_workers_agents_approval_undo_reopen", test_subagents_screen_tree_workers_agents_approval_undo_reopen),
        ("test_reload_keeps_subagents_at_once", test_reload_keeps_subagents_at_once),
        ("test_subagents_extra_headless_rules", test_subagents_extra_headless_rules),
        ("test_subagents_concurrent_approvals_and_mode_change", test_subagents_concurrent_approvals_and_mode_change),
        ("test_subagents_layouts_click_and_many_totals", test_subagents_layouts_click_and_many_totals),
        ("test_subagents_project_agents_and_trust", test_subagents_project_agents_and_trust),
        ("test_config_warnings_start_headless_and_headless_docs", test_config_warnings_start_headless_and_headless_docs),
        ("test_full_auto_warning_modes_and_start_note", test_full_auto_warning_modes_and_start_note),
        ("test_agent_program_guard", test_agent_program_guard),
        ("test_agent_program_in_chat", test_agent_program_in_chat),
        ("test_new_chat_starts_on_the_last_agent", test_new_chat_starts_on_the_last_agent),
        ("test_old_chat_with_tools_own_sign_in_asks_for_account", test_old_chat_with_tools_own_sign_in_asks_for_account),
        ("test_worker_opens_as_chat_tab", test_worker_opens_as_chat_tab),
        ("test_balance_error_message", test_balance_error_message),
        ("test_popups_never_stop_the_answer", test_popups_never_stop_the_answer),
        ("test_update_popup_and_command", test_update_popup_and_command),
        ("test_other_agents_are_found", test_other_agents_are_found),
    ]
    if only == "--list":
        srv.close()
        print("\n".join(name for name, _ in tests))
        return
    listed = {name for name, _ in tests}
    unlisted = [name for name in globals() if name.startswith("test_") and name not in listed]
    if unlisted:
        srv.close()
        sys.exit("tests missing from the list in main: " + ", ".join(unlisted))
    if only and not any(only in name for name, _ in tests):
        srv.close()
        sys.exit(f"no test named {only}")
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
