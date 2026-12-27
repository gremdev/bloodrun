#!/usr/bin/env python3
"""Loopback-only end-to-end test for the Blood replay server.

Usage: python3 integration_test.py /path/to/replay-bin /path/to/scratch-dir

The only upstream is the `fake` mode of the binary under test. No real provider,
credential, or paid model is contacted.
"""

import json
import os
import selectors
import socket
import subprocess
import sys
import tempfile
import time

SECRETS = [
    "fake-header-secret",
    "fake-header-key",
    "fake-query-secret",
    "fake-body-secret",
    "fake-nested-secret",
    "fake-response-header-secret",
    "fake-stream-secret",
]


def start_server(binary, processes, *args):
    process = subprocess.Popen(
        [binary, *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    processes.append(process)
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)
    if not selector.select(timeout=10):
        raise AssertionError(f"server did not announce a port: {args}")
    line = process.stdout.readline().strip()
    if not line.startswith("PORT="):
        error = process.stderr.read()
        raise AssertionError(f"server failed to start: {line!r} {error!r}")
    return process, int(line.removeprefix("PORT="))


def finish_server(process):
    stdout, stderr = process.communicate(timeout=10)
    assert process.returncode == 0, (process.args, stdout, stderr)


def send_request(port):
    body = (
        b'{"api_key":"fake-body-secret",'
        b'"nested":{"access_token":"fake-nested-secret"},'
        b'"message":"fake-header-secret"}'
    )
    head = (
        "POST /v1/messages?api_key=fake-query-secret&model=demo HTTP/1.1\r\n"
        "Host: 127.0.0.1\r\n"
        "Authorization: Bearer fake-header-secret\r\n"
        "X-Api-Key: fake-header-key\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n\r\n"
    ).encode()
    started = time.monotonic()
    times = []
    pieces = []
    with socket.create_connection(("127.0.0.1", port), timeout=5) as connection:
        connection.settimeout(5)
        connection.sendall(head + body)
        while True:
            piece = connection.recv(4096)
            if not piece:
                break
            times.append(time.monotonic())
            pieces.append(piece)
    elapsed = time.monotonic() - started
    raw = b"".join(pieces)
    head_bytes, response_body = raw.split(b"\r\n\r\n", 1)
    assert head_bytes.startswith(b"HTTP/1.1 200 "), head_bytes
    gaps = [later - earlier for earlier, later in zip(times, times[1:])]
    return {
        "head": head_bytes,
        "body": response_body,
        "elapsed": elapsed,
        "max_gap": max(gaps, default=0.0),
    }


def assert_timing(result, label):
    assert result["elapsed"] >= 0.20, (label, result["elapsed"])
    assert result["max_gap"] >= 0.10, (label, result["max_gap"])


def main():
    if len(sys.argv) != 3:
        raise SystemExit("usage: integration_test.py REPLAY_BIN SCRATCH_DIR")
    binary = os.path.abspath(sys.argv[1])
    scratch_root = os.path.abspath(sys.argv[2])
    processes = []
    with tempfile.TemporaryDirectory(dir=scratch_root) as directory:
        recording_path = os.path.join(directory, "session.json")
        try:
            fake, fake_port = start_server(binary, processes, "fake", "--port", "0")
            recorder, record_port = start_server(
                binary,
                processes,
                "record",
                "--port",
                "0",
                "--upstream-port",
                str(fake_port),
                "--output",
                recording_path,
            )
            recorded_response = send_request(record_port)
            finish_server(fake)
            finish_server(recorder)
            assert_timing(recorded_response, "record")

            with open(recording_path, encoding="utf-8") as recording_file:
                recorded_text = recording_file.read()
            for secret in SECRETS:
                assert secret not in recorded_text, f"recording leaked {secret}"
            recording = json.loads(recorded_text)
            assert recording["version"] == 1
            assert len(recording["exchanges"]) == 1
            chunks = recording["exchanges"][0]["chunks"]
            assert len(chunks) >= 2, chunks
            assert chunks[-1]["at_ns"] >= 200_000_000, chunks

            # The only upstream has exited. Replay has no upstream argument and
            # must serve the recorded file without any network destination.
            assert fake.poll() is not None
            try:
                with socket.create_connection(("127.0.0.1", fake_port), timeout=0.2):
                    raise AssertionError("fake upstream is still reachable")
            except OSError:
                pass

            replay, replay_port = start_server(
                binary,
                processes,
                "replay",
                "--port",
                "0",
                "--input",
                recording_path,
            )
            replayed_response = send_request(replay_port)
            finish_server(replay)
            assert_timing(replayed_response, "replay")

            replayed_text = replayed_response["body"].decode()
            for secret in SECRETS:
                assert secret not in replayed_text, f"replay leaked {secret}"
            assert "[REDACTED]" in replayed_text
            assert "data: [DONE]" in replayed_text
            expected_body = "".join(chunk["data"] for chunk in chunks).encode()
            assert replayed_response["body"] == expected_body
            assert b"fake-response-header-secret" not in replayed_response["head"]

            print(
                "ok: fake upstream recorded, secrets removed, offline replay "
                f"preserved timing ({len(chunks)} chunks, "
                f"record {recorded_response['elapsed']:.3f}s, "
                f"replay {replayed_response['elapsed']:.3f}s, "
                f"max gap {replayed_response['max_gap']:.3f}s)"
            )
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                process.communicate()


if __name__ == "__main__":
    main()
