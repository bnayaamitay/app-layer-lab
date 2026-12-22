# app-layer-lab

A client, a caching proxy and a server that talk over TCP using a small JSON protocol of their own. The server evaluates expressions (`calc`) and answers language-model prompts (`gpt`). The proxy sits between the client and the server and keeps an LRU cache of answers. The full protocol, with the reasoning behind each decision, is in [protocol.md](protocol.md).

Requires Python 3.10 or newer.

## Installation

```bash
pip install -r requirements.txt
```

The system also runs without it. The server and the client use only the standard library, and the GPT component answers with a stub when there is no API key.

## Running

Each component runs in its own terminal.

**Server only:**

```bash
# terminal 1
python server.py --host 127.0.0.1 --port 5555 --cache-size 128

# terminal 2: one request and exit
python client.py --host 127.0.0.1 --port 5555 --mode calc --expr "1+2*3"
python client.py --host 127.0.0.1 --port 5555 --mode calc --expr "1 < 2 and not (3 > 4)"
python client.py --host 127.0.0.1 --port 5555 --mode gpt --prompt "Count to 10"

# or interactive mode: a menu, many requests over one connection
python client.py --host 127.0.0.1 --port 5555
```

**With the proxy:** the client only changes the port.

```bash
# terminal 3
python proxy.py --listen-port 5554 --server-port 5555 --cache-size 64

python client.py --host 127.0.0.1 --port 5554 --mode calc --expr "sqrt(16)"
python client.py --host 127.0.0.1 --port 5554
```

Stop the server or the proxy with Ctrl+C in its own window (this works on Windows too). Stopping the server while the proxy keeps running shows the proxy answering cached requests on its own.

## Command-line options

| Component | Option | Default | Meaning |
|-----------|--------|---------|---------|
| server | `--host`, `--port` | `127.0.0.1`, `5555` | Address the server listens on |
| server | `--cache-size` | `128` | Size of the server cache |
| proxy | `--listen-host`, `--listen-port` | `127.0.0.1`, `5554` | Address the proxy listens on |
| proxy | `--server-host`, `--server-port` | `127.0.0.1`, `5555` | Address of the server |
| proxy | `--cache-size` | `64` | Size of the proxy cache |
| client | `--host`, `--port` | `127.0.0.1`, `5555` | Server or proxy |
| client | `--mode` | none | `calc` or `gpt` for a single request. Without it the menu opens |
| client | `--expr`, `--prompt` | none | The expression or the prompt, depending on `--mode` |
| client | `--no-cache` | off | Sends `options.cache = false` |

## Reading the output

When going through the proxy, every response carries `meta.served_by`. The value `proxy` means the answer came from the proxy cache and the server was not contacted. The value `server` means the request went on to the server. The proxy prints `HIT` or `MISS` for every request, together with the hit and miss counters.

## Project layout

| File | Role |
|------|------|
| `server.py` | Safe expression evaluator (`ast`, never `eval`), Gemini client, server cache, one thread per client |
| `proxy.py` | LRU cache, one persistent connection to the server per client, clean errors when the server is down |
| `client.py` | One-shot and interactive modes over a single connection |
| `framing.py` | Message framing (`send_json`, `recv_line`) shared by all three programs, with a 1 MB message limit |
| `tests/` | pytest suite. The proxy tests run against a fake server that counts the requests reaching it |

## Tests

```bash
python -m pytest tests/
```

The tests also cover the server going down behind the proxy, using a fake server that can be shut down on demand. They never call Gemini, even when a key is set.

## Capturing with Wireshark

On Windows, pick the `Adapter for loopback traffic capture` interface. Useful filters:

- `tcp.port == 5555`: traffic to and from the server.
- `tcp.port == 5554`: traffic between the client and the proxy.
- `tcp.len > 0`: only packets that carry data.

Every message ends with the byte `0a` (`\n`), so the end of each message is easy to spot in the packet bytes.

## Connecting to Gemini

The GPT component answers with Gemini when there is a key, and with a stub when there is not.

1. Copy `.example.env` to a file named `.env` in the same folder as `server.py`.
2. Paste the key after `GEMINI_API_KEY=`, with no quotes and no spaces.
3. Restart the server. It reads `.env` only at startup.

Never put keys in the code or in git. `.env` is listed in `.gitignore`. The tests do not call Gemini even when a key is present, because `tests/conftest.py` disables it.
