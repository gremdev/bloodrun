# Loopback provider-stream replay

`bench.replay` is a small Blood HTTP/1.1 server with three modes. It binds only
to `127.0.0.1`; it has no remote-host or real-provider option.

```sh
# Terminal 1: a local fake SSE upstream. It exits after one request.
replay-bin fake --port 0

# Terminal 2: record one request/response exchange through the local proxy.
replay-bin record --port 0 --upstream-port FAKE_PORT --output session.json

# After the fake upstream has exited, serve the recording with no upstream.
replay-bin replay --port 0 --input session.json
```

Each mode prints `PORT=N` after binding. `--count N` handles N sequential
connections as one recorded session; the default is one. Each connection carries
one request. Requests and responses use `Content-Length` (chunked transfer
encoding is not implemented). Response bodies are streamed as they arrive.

The JSON recording contains the request, response head, response body chunks,
and each chunk's nanosecond offset from the response head. Replay sleeps for the
relative offsets before sending each chunk. It rebuilds `Content-Length` after
redaction so a shorter sanitized body is not truncated.

## Redaction

Credential-shaped header, query, and JSON field names are replaced with
`[REDACTED]`. Values learned from credential headers and query parameters are
also replaced in bodies. SSE events are joined across TCP read boundaries before
redaction, then assigned the timestamp of the read that completed each event.
This prevents a credential split between two reads from leaking into separate
recording chunks. Usage fields such as `output_tokens` are not treated as
credentials.

Redaction cannot identify an arbitrary secret in unlabelled free text; recordings
should still be reviewed before sharing. The tests use invented fake values only.

## Checks

With this package added to the workspace members:

```sh
blood check bench/replay
blood test bench/replay
blood build bench.replay.main -o /tmp/replay-bin
python3 bench/replay/integration_test.py /tmp/replay-bin "$(mktemp -d)"
```

The integration test starts only the binary's fake upstream, records a stream,
checks every planted fake secret is absent, terminates the upstream, and replays
the file offline. It checks both the recorded and replayed wall-clock delays.
Recording against a real provider has not been done.
