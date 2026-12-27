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
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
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
            if w == 2 and self.c + 1 < self.cols:
                self.grid[self.r][self.c + 1] = ""
        self.c = min(self.cols - 1, self.c + w)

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
            else:
                self.grid.pop(self.bot)
                self.grid.insert(self.top, [" "] * self.cols)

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
        elif final == "J":
            if a in (2, 3):
                self.grid = [[" "] * self.cols for _ in range(self.rows)]
            elif a == 0:
                for cc in range(self.c, self.cols):
                    self.grid[self.r][cc] = " "
                for rr in range(self.r + 1, self.rows):
                    self.grid[rr] = [" "] * self.cols
        elif final == "K":
            if a == 0:
                for cc in range(self.c, self.cols):
                    self.grid[self.r][cc] = " "
            elif a == 1:
                for cc in range(0, self.c + 1):
                    self.grid[self.r][cc] = " "
            elif a == 2:
                self.grid[self.r] = [" "] * self.cols
        elif final == "X":
            for cc in range(self.c, min(self.cols, self.c + (a or 1))):
                self.grid[self.r][cc] = " "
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


def reply(text=None, calls=(), usage=(1000, 50), cache_read=0):
    out = sse(
        "message_start",
        message=dict(
            id="m",
            type="message",
            role="assistant",
            model="replay",
            content=[],
            stop_reason=None,
            usage=dict(
                input_tokens=usage[0],
                cache_creation_input_tokens=0,
                cache_read_input_tokens=cache_read,
                output_tokens=1,
            ),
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
        srv_self = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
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
                else:
                    body = payload
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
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

    def close(self):
        self.srv.shutdown()


def make_env(td, port, with_provider=True, with_project_cfg=False):
    home = os.path.join(td, "home")
    cfg_dir = os.path.join(home, ".config", "bloodrun")
    data_dir = os.path.join(td, "data")
    proj = os.path.join(td, "proj")
    os.makedirs(cfg_dir, exist_ok=True)
    os.makedirs(data_dir, exist_ok=True)
    os.makedirs(proj, exist_ok=True)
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
            )
    else:
        with open(cfg_path, "w") as f:
            f.write('mode = "ask"\n')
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
    for k in ("BLOODRUN_PROVIDER", "BLOODRUN_MODEL", "BLOODRUN_PROVIDER_URL", "BLOODRUN_PROVIDER_KEY"):
        env.pop(k, None)
    return env, proj, data_dir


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
        assert p.read_until("untrusted folder", 5.0), f"Expected untrusted folder notice:\n{p.text()}"
        print("PASS 13-untrusted-folder-notice")
        assert p.wait_screen("AGENTS.md skipped", 5.0), f"Expected AGENTS skipped notice:\n{p.screen_text()}"
        print("PASS 5a-agents-untrusted-skipped-notice")

        # 4 requests of ~1,050 tokens must NOT show 4,200
        for label, want in [("a", "ONE"), ("b", "TWO"), ("c", "THREE"), ("d", "FOUR")]:
            m = p.mark()
            p.send(f"{label}\r")
            assert p.read_until(want, 10.0, start_pos=m)
            p.drain(0.15)
        # type "/context\r" in ONE single write
        m = p.mark()
        p.send("/context\r")
        assert p.read_until("Context and cache", 5.0, start_pos=m), f"/context failed:\n{p.text()[-600:]}"
        ctx_screen = p.screen_text()
        assert ctx_screen.count("not counted") == 2, f"Expected uncounted tools/files:\n{ctx_screen}"
        assert "4k" not in ctx_screen and "4.2k" not in ctx_screen, f"Conversation tokens summed instead of current:\n{ctx_screen}"
        assert "1k of 100k tokens" in ctx_screen, f"Context used should be current 1k, not 0:\n{ctx_screen}"
        assert "0 of" not in ctx_screen and "0 used" not in ctx_screen, f"Context showed zero:\n{ctx_screen}"
        assert re.search(r"System +~", ctx_screen) and re.search(r"Conversation +~", ctx_screen), f"Estimated parts must be approximate:\n{ctx_screen}"
        assert "in use from your setting" in ctx_screen, f"Expected where the limit comes from:\n{ctx_screen}"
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
        p.drain(0.15)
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
        q_screen = strip_ansi(p.buf[m:])
        assert "echo start" in q_screen and "rm -rf ./important" in q_screen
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
        assert "Edit command" not in p.screen_text(), f"Edit offered but not supported:\n{p.screen_text()}"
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
        assert p.read_until("new content", 10.0, start_pos=m)
        assert "hello world" in strip_ansi(p.buf[m:])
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

        # mode change while working stays pending until turn finishes
        gate = threading.Event()
        srv.set_script([
            ("hold", (gate, reply(calls=[("call_0", "write", {"path": "new.txt", "content": "hello"})]))),
            ("fast", reply("MODE_DONE")),
        ])
        m = p.mark()
        p.send("write slow\r")
        p.drain(0.25)
        p.send("\x1b[Z")  # Shift+Tab / Tab cycles mode
        p.send("\t")
        assert p.read_until("after turn", 5.0, start_pos=m), f"Expected pending mode notice:\n{strip_ansi(p.buf[m:])}"
        gate.set()
        assert p.read_until("Allow this action", 10.0, start_pos=m), "Write should still ask while mode change is pending!"
        assert not os.path.exists(os.path.join(proj, "new.txt"))
        time.sleep(0.35)
        p.send("n\r")
        assert p.read_until("MODE_DONE", 10.0, start_pos=m)
        print("PASS 3-mode-applies-after-turn")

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
        env, proj, data_dir = make_env(td, srv.port, with_provider=False, with_project_cfg=False)
        srv.set_script([("fast", reply("KEY_SESSION_OK"))])
        p = PtyProc([], env, cwd=proj)
        assert p.read_until("Pick how to run models", 5.0)
        # empty connectors dir explained plainly
        assert "none found" in p.text(), p.text()
        p.send("3")
        assert p.read_until("No connector files found", 3.0), p.text()
        assert "No connector files found" in p.text(), f"Expected no-connectors note:\n{p.text()}"
        print("PASS 14-empty-connectors-note")

        # typed API key -> URL + model -> live session works, key never on disk
        p.send("1")
        assert p.wait_screen("Which provider is your API key for?", 4.0), p.screen_text()
        p.send("5")
        assert p.read_until("Held in memory for this run only", 5.0)
        # Pasted, as most people would do it.
        p.send("\x1b[200~sk-test-secret-999\x1b[201~\r")
        assert p.read_until("Enter URL and model ID", 5.0)
        p.send("\t")  # switch OpenAI -> Anthropic
        p.send(f"\x1b[200~http://127.0.0.1:{srv.port} my-live-model\n\x1b[201~\r")
        assert p.read_until("Ready: my-live-model at 127.0.0.1", 5.0), f"Provider configure failed:\n{p.text()[-600:]}"
        m = p.mark()
        p.send("hello key\r")
        assert p.read_until("KEY_SESSION_OK", 10.0, start_pos=m), f"In-memory key session failed:\n{p.text()[-800:]}"
        # The pasted address must not have gone to the message box hidden behind the setup screen.
        assert srv.seen[-1][1].count("my-live-model") == 1, "Pasted address was sent as a message!"
        # Verify secret never appears on screen or in any file under td
        assert "sk-test-secret-999" not in p.text()
        # Verify BLOODRUN_NOTIFY=off emitted no bell or OSC notification sequences
        raw_out = p.buf.decode("utf-8", "replace")
        assert "\x07" not in raw_out and "\x1b]9;" not in raw_out and "\x1b]777;notify" not in raw_out and "\x1b]99;" not in raw_out
        for root_d, _, files in os.walk(td):
            for fn in files:
                try:
                    content = open(os.path.join(root_d, fn), "r", errors="ignore").read()
                    assert "sk-test-secret-999" not in content, f"Key leaked to {fn}!"
                except OSError:
                    pass
        p.send("/quit\r")
        rc = p.wait_exit(5.0)
        p.close()
        assert rc == 0
        print("PASS 8-in-memory-api-key-session-no-leak")


def test_provider_list(srv):
    """Picking a provider fills in its address, so only the key and the model are typed."""
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=False)
        p = PtyProc([], env, cwd=proj)
        assert p.wait_screen("Pick how to run models", 5.0), p.screen_text()
        p.send("1")
        for name in ("DeepSeek", "Anthropic", "OpenAI", "OpenRouter", "Any other provider"):
            assert p.wait_screen(name, 3.0), p.screen_text()
        pos = p.screen.find("DeepSeek")
        p.mouse_click(pos[1] + 1, pos[0])
        assert p.wait_screen("Enter API key for DeepSeek", 3.0), p.screen_text()
        p.send("sk-list-secret-1\r")
        assert p.wait_screen("Type the model ID after the address.", 3.0), p.screen_text()
        assert "https://api.deepseek.com/v1" in p.screen_text() and "Format: OpenAI" in p.screen_text(), p.screen_text()
        p.send("some-model\r")
        # Nothing is sent to the provider until the first message.
        assert p.wait_screen("Ready: some-model at api.deepseek.com.", 5.0), p.screen_text()
        assert "sk-list-secret-1" not in p.buf.decode("utf-8", "replace")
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
        assert p.wait_screen("Copied", 3.0), p.screen_text()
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
        p = PtyProc([], env, cwd=proj)
        assert p.wait_screen("Pick how to run models", 5.0), p.screen_text()
        # Back click clears the typed key buffer.
        p.send("1")
        assert p.wait_screen("Which provider is your API key for?", 4.0), p.screen_text()
        p.send("5")
        assert p.wait_screen("Enter API key", 4.0), p.screen_text()
        p.send("sk-old-secret-123")
        assert p.wait_screen("•", 3.0), p.screen_text()
        pos = p.screen.find("Back  esc")
        assert pos is not None, f"No Back button:\n{p.screen_text()}"
        p.mouse_click(pos[1] + 3, pos[0])
        assert p.wait_screen("Pick how to run models", 4.0), f"Back click failed:\n{p.screen_text()}"
        p.send("1")
        assert p.wait_screen("Which provider is your API key for?", 4.0), p.screen_text()
        p.send("5")
        assert p.wait_screen("Paste API key", 4.0), p.screen_text()
        p.send("\r")
        assert p.wait_screen("Paste an API key first", 3.0), f"Old key survived Back click:\n{p.screen_text()}"
        print("PASS 4a-back-click-clears-typed-key")
        # Esc from the URL step clears the pending key; choosing another
        # address must not send the old key to it.
        p.send("\x1b")
        assert p.wait_screen("Pick how to run models", 4.0), p.screen_text()
        p.send("1")
        assert p.wait_screen("Which provider is your API key for?", 4.0), p.screen_text()
        p.send("5")
        assert p.wait_screen("Enter API key", 4.0)
        p.send("sk-old-secret-123\r")
        assert p.wait_screen("Enter URL and model ID", 4.0), p.screen_text()
        p.send("\x1b")
        assert p.wait_screen("Pick how to run models", 4.0), p.screen_text()
        p.send("4")
        assert p.wait_screen("Format:", 4.0), p.screen_text()
        if "Format: OpenAI" in p.screen_text():
            p.send("\t")
            assert p.wait_screen("Format: Anthropic", 2.0), p.screen_text()
        assert "Format: Anthropic" in p.screen_text(), f"Did not select Anthropic wire:\n{p.screen_text()}"
        srv.set_script([("fast", reply("OTHER_ENDPOINT_OK"))])
        p.send(f"http://127.0.0.1:{srv.port} m1\r")
        assert p.wait_screen("Ready: m1 at 127.0.0.1", 5.0), p.screen_text()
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


def test_ask_again_keeps_flags(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        srv.set_script([
            ("fast", reply(calls=[("call_0", "shell", {"command": "echo ASKAGAIN_MARK_555"})])),
            ("fast", reply("ASK_AFTER_DENY")),
        ])
        p = PtyProc(["--model", "local/m1"], env, cwd=proj)
        assert p.read_until("m1", 5.0)
        p.send("go\r")
        assert p.wait_screen("Run this command?", 8.0), p.screen_text()
        time.sleep(0.35)
        p.send("n\r")
        assert p.wait_screen("ASK_AFTER_DENY", 8.0), p.screen_text()
        p.drain(0.15)
        pos = p.screen.find("ask again")
        assert pos is not None, f"ask again missing:\n{p.screen_text()}"
        p.mouse_click(pos[1] + 3, pos[0])
        assert p.wait_screen("Run this command?", 4.0), f"ask again did not restore question:\n{p.screen_text()}"
        scr = p.screen_text()
        assert "Always allow" not in scr, f"ask again re-showed hidden Always allow:\n{scr}"
        assert "Allow  y" in scr, f"question missing Allow:\n{scr}"
        p.send("\x1b")  # cancel/deny the restored question
        p.drain(0.2)
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        print("PASS 8-ask-again-keeps-always-allow-hidden")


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
        long_cmd = "echo start\n" + "\n".join(f"echo L{i}" for i in range(10)) + "\necho END"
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


def test_denied_shown_once_in_order(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        srv.set_script([
            ("fast", reply(calls=[("call_0", "shell", {"command": "echo DUP_MARK_777"})])),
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
        assert "ask again" in hits[0], f"ask again not on the single row: {hits[0]!r}"
        hit_ix = lines.index(hits[0])
        later_ix = next((i for i, ln in enumerate(lines) if "later message" in ln), -1)
        assert later_ix >= 0 and hit_ix < later_ix, f"Denied row out of order:\n{scr}"
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        print("PASS 16-denied-shown-once-in-order-with-ask-again")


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
        assert p.wait_screen("untrusted folder", 5.0), p.screen_text()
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
        p.send("first run\r")
        assert p.wait_screen("Pick how to run models", 4.0), p.screen_text()
        p.send("y")
        p.send("\x1b")
        assert p.wait_gone_screen("Pick how to run models", 3.0), p.screen_text()
        assert p.wait_screen("Trusted", 3.0), p.screen_text()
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
        assert p.wait_screen("Allow this action?", 8.0), f"Memory write did not ask:\n{p.screen_text()}"
        assert p.wait_screen("- EXACT_MEMORY_TEXT", 5.0), p.screen_text()
        scr = p.screen_text()
        assert "memory.md" in scr and "- EXACT_MEMORY_TEXT" in scr, f"Memory text not shown:\n{scr}"
        assert click_until_gone(p, "Allow  y", 3.0), f"Approval click failed:\n{p.screen_text()}"
        assert p.read_until("MEMORY_WRITE_DONE", 10.0, start_pos=m), f"Memory write failed:\n{p.screen_text()}"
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
        srv.set_script([("fast", reply("CUSTOM_URL_KEY_KEPT", usage=(1000, 50)))])
        p = PtyProc([], env, cwd=proj)
        assert p.wait_screen("Pick how to run models", 5.0), p.screen_text()
        p.send("1")
        assert p.wait_screen("Which provider is your API key for?", 4.0), p.screen_text()
        p.send("5")
        assert p.wait_screen("Enter API key", 4.0), p.screen_text()
        p.send("sk-custom-keep-777\r")
        assert p.wait_screen("Enter URL and model ID", 4.0), p.screen_text()
        p.send("\t")  # Anthropic wire for the fake server
        assert p.wait_screen("Format: Anthropic", 3.0), p.screen_text()
        addr = f"http://127.0.0.1:{srv.port}"
        p.send(addr + "\r")
        assert p.wait_screen("Add a model ID", 3.0), f"Missing model ID was not explained:\n{p.screen_text()}"
        scr = p.screen_text()
        assert "Enter API key" not in scr, f"Fell back to key screen:\n{scr}"
        assert addr in scr, f"Address was not kept:\n{scr}"
        print("PASS 20a-missing-model-stays-on-address-step")
        p.send(" my-live-model\r")
        assert p.wait_screen("Ready: my-live-model at 127.0.0.1", 5.0), p.screen_text()
        m = p.mark()
        p.send("hello\r")
        assert p.read_until("CUSTOM_URL_KEY_KEPT", 8.0, start_pos=m), p.screen_text()
        assert "sk-custom-keep-777" in srv.seen[-1][0], f"Key was lost after fixing address: {srv.seen[-1][0]!r}"
        p.send("/quit\r")
        rc = p.wait_exit(4.0)
        p.close()
        assert rc == 0
        print("PASS 20b-key-kept-while-on-step-and-used-for-address")

        # A bad URL also stays on the step and keeps the address.
        p2 = PtyProc([], env, cwd=proj)
        assert p2.wait_screen("Pick how to run models", 5.0), p2.screen_text()
        p2.send("4")
        assert p2.wait_screen("Add any other address", 4.0), p2.screen_text()
        p2.send("not-a-url my-model\r")
        assert p2.wait_screen("starting with http://", 4.0), p2.screen_text()
        scr2 = p2.screen_text()
        assert "Add any other address" in scr2 and "not-a-url my-model" in scr2, scr2
        p2.send("\x1b")
        assert p2.wait_screen("Pick how to run models", 3.0), p2.screen_text()
        p2.send("\x1b")
        assert p2.wait_screen("Ask, or type", 3.0), p2.screen_text()
        p2.send("/quit\r")
        rc2 = p2.wait_exit(4.0)
        p2.close()
        assert rc2 == 0, f"rc={rc2}"
        print("PASS 20c-bad-url-stays-and-keeps-address")


def test_approval_click_guard(srv):
    with tempfile.TemporaryDirectory() as td:
        env, proj, data_dir = make_env(td, srv.port, with_provider=True)
        srv.set_script([
            ("fast", reply(calls=[("call_0", "shell", {"command": "echo CLICK_ALLOWED"})])),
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
                p.drain(0.15)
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
            ("fast", reply(calls=[("ap1", "shell", {"command": "echo KEEP_APPROVAL_VISIBLE"})])),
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


def main():
    srv = LoopbackServer()
    try:
        test_main_flows(srv)
        test_first_run_and_api_key(srv)
        test_provider_list(srv)
        test_cancel_during_tool_and_approval(srv)
        test_copy_selected_text(srv)
        test_summary_switch_failures(srv)
        test_api_key_cleanup(srv)
        test_ask_again_keeps_flags(srv)
        test_hidden_banner_compact(srv)
        test_queued_saved_and_restored(srv)
        test_denied_shown_once_in_order(srv)
        test_cli_compat(srv)
        test_skills_memory_prefix_stability(srv)
        test_skills_read_slash_and_memory_note(srv)
        test_memory_skip_warning_and_notify_config(srv)
        test_first_run_custom_url_validation(srv)
        test_approval_click_guard(srv)
        test_markdown_composer_scrollbar_motion(srv)
    finally:
        srv.close()
    print("ALL APP UI PTY TESTS PASSED")


if __name__ == "__main__":
    main()
