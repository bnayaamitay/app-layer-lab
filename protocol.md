# Communication protocol: client, proxy, server

The system takes a calculation request (`calc`) or a language-model prompt (`gpt`) from the client and returns exactly one response per request. It has three components: a client, a server that does the work, and a caching proxy that sits between them. All of them speak the same protocol, so the client does not know, and does not need to know, whether the address it was given belongs to the server or to the proxy. From its point of view the only difference is the port.

## 1. Overview

The protocol runs over TCP and IPv4 (`AF_INET`, `SOCK_STREAM`). It is a custom JSON-based application-layer protocol, not HTTP. The pattern is request and response over a persistent connection: the client sends one request, waits for one response, and can keep sending on the same connection.

```
Client  ──TCP──>  Proxy (5554)  ──TCP──>  Server (5555)
Client  ──TCP──────────────────────────>  Server (5555)     (without the proxy)
```

## 2. Message framing

### 2.1 End-of-message marker

Every message, request or response, is a single JSON object on a single line, followed by a newline character `\n` (the byte `0x0a`). The receiving side reads bytes until it meets `\n`, and everything before it is one complete message.

### 2.2 Why TCP needs framing

TCP carries a stream of bytes, not messages. What was sent in one `send` can arrive over several `recv` calls, and several short messages can arrive together in a single call. So `recv` may return half a message, a whole message, or a message and a half. Without an agreed marker the receiver cannot tell where one message ends and the next begins.

The function `recv_line` handles this. It lives in `framing.py`, together with `send_json`, and all three components use the same code, so a fix is made in one place and the server, the client and the proxy can never frame messages differently:

1. As long as there is no `\n` in the buffer, it reads up to 4096 more bytes and appends them to the buffer.
2. When a `\n` appears, it cuts at the first one and returns the message without it.
3. Whatever follows the `\n` is the start of the next message. It is returned separately (`leftover`), and the caller passes it into the next call so no bytes are lost.

### 2.3 Why this mechanism

The character `\n` cannot appear inside a message. `json.dumps` never writes a real newline: a newline inside a string is written as the two characters `\n` (backslash and letter), and between fields there are only spaces. So the delimiter is unambiguous.

The usual alternative is a length prefix: before each message, send a few bytes that state its length. We did not choose it because the implementation is more involved (read a fixed-size header, then exactly N bytes), and because with our approach the end of a message is easy to see in Wireshark: the last byte of every data packet is `0a`.

### 2.4 Encoding

Messages are encoded as UTF-8, and `json.dumps` is called with `ensure_ascii=False`. That way a non-ASCII prompt (Hebrew, for example) travels as is and stays readable in Wireshark, instead of a run of `\u05db` escapes. In UTF-8 every byte of a multi-byte character is above `0x7f`, so no part of a non-ASCII character can be mistaken for `\n`.

### 2.5 Disconnect in the middle of a message

If the other side closes the connection (`recv` returns `b""`) before a `\n` has arrived, `recv_line` returns `None` together with the bytes that were left. The server and the proxy log how many bytes were left, drop them because there is no complete message to answer, and close the connection without crashing. Other clients are not affected, since each client is handled in its own thread.

### 2.6 Maximum message size

A message can be up to 1 MB long (`MAX_MESSAGE_BYTES` in `framing.py`). Without a limit, a peer that sends bytes without `\n` would make the buffer grow until memory runs out. Our longest messages are GPT answers of a few KB, so there is plenty of room. If more than 1 MB arrives without a `\n`, the server or the proxy answers with a `Message too long` error and closes the connection. The connection cannot go on, because without the `\n` there is no way to know where the next message starts.

## 3. Request format

### 3.1 Common fields

| Field | Type | Required | Default | Meaning |
|-------|------|----------|---------|---------|
| `mode` | string | yes | none | The request type: `calc` or `gpt`. Any other value returns an error |
| `data` | object | yes | none | The request content. Its fields depend on `mode` |
| `options` | object | no | `{}` | Settings that do not change the answer itself |
| `options.cache` | boolean | no | `true` | Whether the cache may be used (see section 8.2) |

If `data` or `options` is not an object (a string or a list, for example), an error is returned and the connection stays open.

### 3.2 Calculation request (`calc`)

| Field | Type | Required | Meaning |
|-------|------|----------|---------|
| `data.expr` | non-empty string | yes | The expression to evaluate, up to 1000 characters. The rules are in section 5 |

Example:

```json
{"mode": "calc", "data": {"expr": "sin(2+3*4)"}, "options": {"cache": true}}
```

### 3.3 GPT request (`gpt`)

| Field | Type | Required | Meaning |
|-------|------|----------|---------|
| `data.prompt` | non-empty string | yes | The text sent to the model |

Example:

```json
{"mode": "gpt", "data": {"prompt": "Write a short summary about computer networks"}, "options": {"cache": true}}
```

## 4. Response format

The field `ok` is present in every response, and it tells the client how to read the rest.

### 4.1 Success response

| Field | Type | Meaning |
|-------|------|---------|
| `ok` | boolean | Always `true` |
| `result` | number, boolean or string | The calculation result (sections 5.3 and 5.4) or the GPT answer |
| `meta.from_cache` | boolean | `true` if the answer came from a cache (the server's or the proxy's) and was not computed again |
| `meta.took_ms` | integer | Time spent handling the request by whoever answered, in milliseconds |
| `meta.served_by` | string | Present only when going through the proxy: `proxy` or `server` (section 9) |

Example (directly against the server):

```json
{"ok": true, "result": 7, "meta": {"from_cache": false, "took_ms": 0}}
```

### 4.2 Error response

| Field | Type | Meaning |
|-------|------|---------|
| `ok` | boolean | Always `false` |
| `error` | string | A readable description of the error. It starts with a fixed prefix (section 4.3) |
| `meta.served_by` | string | Present only when going through the proxy: who produced the error |

Example:

```json
{"ok": false, "error": "Bad expression: division by zero"}
```

### 4.3 Error types

There is no separate `code` field. The prefix of `error` is fixed and enough to identify the error type, and the rest of the message gives the details.

| Message prefix | Returned by | When |
|----------------|-------------|------|
| `Malformed JSON: ...` | server or proxy | The received line is not valid JSON or not valid UTF-8 |
| `Message too long: ...` | server or proxy | More than 1 MB arrived without `\n` (section 2.6). The connection is closed after the error |
| `Bad request: expected a JSON object` | server or proxy | Valid JSON that is not an object, for example `[1, 2]` |
| `Bad request: 'data' must be a JSON object` | server | `data` is not an object |
| `Bad request: 'options' must be a JSON object` | server | `options` is not an object |
| `Bad request: unknown mode '...'` | server | `mode` is missing or is not `calc` or `gpt` |
| `Bad request: 'expr' is required (string)` | server | A `calc` request has no `expr`, or it is empty or not a string |
| `Bad request: 'prompt' is required (string)` | server | A `gpt` request has no `prompt`, or it is empty or not a string |
| `Bad expression: ...` | server | The expression is invalid or cannot be evaluated (section 5.5) |
| `GPT error: ...` | server | The call to Gemini failed or returned an empty answer (section 6) |
| `Server unavailable: ...` | proxy | Cache miss and the server is unreachable (section 8.6) |

## 5. Calculation semantics (`calc`)

The server never calls `eval`. It parses the expression into a syntax tree with the `ast` module and evaluates only node types that are explicitly allowed. Anything else, such as a call to `__import__`, variable access or strings, returns `Bad expression`.

### 5.1 What an expression may contain

- **Numbers:** integers and floats, including scientific notation (`1e3`).
- **Arithmetic operators:** `+ - * / // % **`, and unary `+` or `-`.
- **Functions:** `sin cos tan sqrt log exp max min abs`.
- **Constants:** `pi`, `e`, and also `True` and `False`.
- **Parentheses** to set the order of operations.

### 5.2 Comparisons and logical operators

- **Comparisons:** `< <= == != > >=`. Chained comparisons work as in Python: `1 < 2 < 3` means `(1 < 2) and (2 < 3)`, and each operand is evaluated at most once. The operators `in` and `is` are not allowed.
- **Logic:** `and`, `or`, `not`.

### 5.3 How a boolean result is returned

Comparisons, `not`, `and` and `or` always return a boolean, which travels in JSON as `true` or `false`:

```json
{"ok": true, "result": false, "meta": {"from_cache": false, "took_ms": 0}}
```

`and` and `or` behave like Python in one respect: they stop as soon as the result is known (short-circuit). So `0 and 1/0` returns `false` without a division-by-zero error. In another respect they differ from Python: the result is always a boolean and never one of the operands. In Python `1 and 2` is `2`; here it is `true`. We chose this so that a logical expression always returns a logical value, and the client never has to guess whether `2` is a numeric result or "true".

### 5.4 Integers and floats

The result type is preserved. Arithmetic on integers returns an integer: `1+2*3` returns `7`, not `7.0`. Division `/` and functions such as `sqrt` always return a float: `7/2` returns `3.5`, and `sqrt(16)` returns `4.0`. Floor division `//` on integers returns an integer.

### 5.5 Edge cases

| Expression | Response | Why |
|------------|----------|-----|
| `1/0` | `Bad expression: division by zero` | |
| `sqrt(-1)`, `log(0)` | `Bad expression: math domain error` | No real result |
| `9**9**9`, `2**100000` | `Bad expression: result is too large` | Such a computation ties up the CPU for a long time. The server estimates the size of the result before computing it and refuses integers above 10,000 bits (about 3,000 digits) |
| `10**3000 * 10**3000` | `Bad expression: result is too large` | The same check runs after every operation, so a chain of multiplications is stopped too |
| `1e308 * 10`, `exp(1000)` | `Bad expression: ...` | The result is infinite. `json.dumps` would write `Infinity`, which is not valid JSON |
| `""` (empty) | `Bad request: 'expr' is required (string)` | |
| `"   "` (spaces only) | `Bad expression: ...` | Nothing to evaluate |
| An expression over 1000 characters | `Bad expression: expression is longer than 1000 characters` | Checked before parsing, so a huge expression does not load the parser |
| Deeply nested parentheses | `Bad expression: ...` | Python's parser limits the depth, and the server catches the error |

## 6. The GPT component

The server is connected to Google's Gemini model through the `google-genai` library. The request goes through exactly the same protocol as a calculation request, including the caches in the server and in the proxy. The client does not know which model answers, and does not need to.

| Situation | What comes back |
|-----------|-----------------|
| No key, or the line `GEMINI_API_KEY=` is empty | A stub answer, so the system runs without a key |
| A key is set | The prompt is sent to Gemini, and the returned text is `result` |
| The call failed (network, wrong key, quota, unknown model) or returned an empty answer | An error response starting with `GPT error:` |

Stub example:

```json
{"ok": true, "result": "[GPT-STUB] Received a prompt of 45 characters.", "meta": {"from_cache": false, "took_ms": 0}}
```

When the call fails the server returns an error and not a stub, for two reasons. First, the user sees why it failed and can fix it. Second, a stub answer is `ok: true`, so it would be stored in the server and proxy caches, and the same prompt would keep getting the stub even after the problem is gone. An error is not cached, so the next attempt goes to the model again.

The key is kept in a `.env` file in the project folder. The file is listed in `.gitignore`; the repository holds only `.example.env`, with no key. A different model can be chosen with the `GEMINI_MODEL` variable. The default is `gemini-3.5-flash-lite`. Only the text the user typed is sent to the model, with no personal information.

A real model call takes time, so the timeouts are staggered. The server waits for Gemini up to 25 seconds, the proxy waits for the server up to 30, and the client waits up to 35. That way the error always comes from the component closest to the problem, and not from a client that simply got tired of waiting.

## 7. Connection lifecycle

### 7.1 Persistent connection

The server does not close the connection after a response. It goes back to waiting for the next message from the same client, until the client disconnects. In interactive mode (no `--mode`) the client opens one connection and sends every request from the menu over it. In one-shot mode (`--mode calc` or `--mode gpt`) it opens a connection, sends one request and closes.

The server and the proxy handle each client in a separate thread, so several clients can work at the same time. The cache is shared by all of them and protected by a lock.

### 7.2 Closing a connection

The client finishes with `shutdown(SHUT_RDWR)` followed by `close`. In Wireshark this shows up as a `FIN` packet from the client. On the server `recv` returns `b""`, the loop for that client ends, and the server closes its side. The client waits for a response up to 35 seconds (section 6). If none arrives, it shows a local error, closes the connection and exits. It must not continue on the same connection: the late response might still arrive, and the client would read it as the response to its next request. The same happens after a network error.

### 7.3 Behavior on errors

An error in one request does not close the connection. On malformed JSON, an unknown `mode` or an invalid expression, the server sends an error response and goes on waiting for the next request. This follows from the framing: after a `\n` the stream is back in a clean state, so one bad message does not corrupt the following ones. The connection is closed only when the client closes it, on a socket error, or when a message is too long (section 2.6).

## 8. The proxy and the cache

### 8.1 The cache key

The key is `mode` and `data` only, serialized as JSON with `sort_keys=True`:

```
{"data":{"expr":"sqrt(16)"},"mode":"calc"}
```

- **`sort_keys`:** the order of keys in a JSON object does not matter, so `{"mode": ..., "data": ...}` and `{"data": ..., "mode": ...}` are the same request and the same key.
- **`options` is not in the key:** `options.cache` only decides whether the cache may be used; it does not change the answer. If it were part of the key, the same request with and without `options` would be stored twice.
- **No whitespace normalization:** `"1+2"` and `"1 + 2"` are different keys. Removing spaces is not safe in general: `"1 2"` is a syntax error, but `"12"` is a number. The cost of this decision is at most one extra request to the server.

The server has an LRU cache of its own, separate from the proxy's. Its key is the whole request, including `options`.

### 8.2 What `options.cache = false` means

Neither read from the cache nor write to it. The request always goes to the server, and the response goes back to the client without entering the cache. This lets a client ask for a fresh answer without affecting other requests.

### 8.3 Eviction policy

LRU (Least Recently Used). The cache is built on `OrderedDict`, which keeps keys in order of use. Every hit moves the key to the end, and every store adds it at the end. When the cache is over capacity, the first key is removed: the one that has gone unused the longest. Both operations take constant time. The size is set with `--cache-size` (default 64 in the proxy, 128 in the server).

We chose LRU because a request that came back recently is likely to come back again, and the implementation needs no tracking beyond the order of the keys. Values are stored and returned as copies, so editing a response before sending it to the client does not change what is stored.

### 8.4 Cache hit

The proxy answers the client itself from the cache, and the server receives nothing. In the response `from_cache` is `true`, `served_by` is `proxy`, and `took_ms` is the time the proxy took:

```json
{"ok": true, "result": 4.0, "meta": {"from_cache": true, "took_ms": 0, "served_by": "proxy"}}
```

In Wireshark there is a request and a response on the client connection (port 5554), and at that moment not a single packet on the proxy-to-server connection (port 5555).

### 8.5 Cache miss

The proxy forwards the request to the server unchanged, gets the response, stores it in the cache and sends it to the client with `served_by: "server"`. Only `ok: true` responses are stored. Errors are not, because the server may be fixed or the problem may be temporary, and computing an error again is cheap anyway.

```json
{"ok": true, "result": 4.0, "meta": {"from_cache": false, "took_ms": 0, "served_by": "server"}}
```

### 8.6 Cache miss while the server is down

The client gets a clean error response from the proxy, and its connection stays open. Requests that are already cached keep coming back as usual.

```json
{"ok": false, "error": "Server unavailable: [WinError 10061] No connection could be made because the target machine actively refused it", "meta": {"served_by": "proxy"}}
```

### 8.7 The connection between the proxy and the server

Each client gets one persistent connection from the proxy to the server. It is opened on the client's first cache miss and closed when the client disconnects. We chose this because a new connection per request costs a 3-way handshake and a FIN teardown on every miss, and the difference is easy to see in Wireshark. This way all the misses of one client travel over a single stream, just like on the client side.

If the server was restarted, the old connection is dead, and the first send or receive on it fails. In that case the proxy opens a new connection once and sends again. Resending is safe because `calc` and `gpt` requests do not change any state on the server. If the new connection fails too, the server really is down, and the client gets the error from section 8.6. The proxy waits for the server's response up to 30 seconds, since a real GPT call can take a while.

The proxy itself answers malformed JSON and JSON that is not an object, and does not forward them to the server. There is no point spending a request on a message that has no cache key.

## 9. Added fields

| Field | Where | Why it is needed |
|-------|-------|------------------|
| `meta.served_by` | Every response that goes through the proxy, errors included | Shows who actually answered: `proxy` (from the cache, or an error the proxy produced) or `server`. Without it a hit in the proxy cache cannot be told apart from a hit in the server cache, since `from_cache` is `true` in both. It also makes a cache hit easy to spot in the bytes in Wireshark |

## 10. A full conversation

One client, one connection through the proxy. The output comes from a real run (`C` is the client, `P` is the proxy): the same request twice, different requests, failing requests, and finally malformed JSON. The GPT prompt is in Hebrew on purpose, to show non-ASCII text going through as UTF-8:

```
C -> P: {"mode": "calc", "data": {"expr": "sqrt(16)"}, "options": {"cache": true}}
P -> C: {"ok": true, "result": 4.0, "meta": {"from_cache": false, "took_ms": 0, "served_by": "server"}}

C -> P: {"mode": "calc", "data": {"expr": "sqrt(16)"}, "options": {"cache": true}}
P -> C: {"ok": true, "result": 4.0, "meta": {"from_cache": true, "took_ms": 0, "served_by": "proxy"}}

C -> P: {"mode": "calc", "data": {"expr": "1 < 2 and 3 > 4"}, "options": {"cache": true}}
P -> C: {"ok": true, "result": false, "meta": {"from_cache": false, "took_ms": 0, "served_by": "server"}}

C -> P: {"mode": "calc", "data": {"expr": "1+2*3"}, "options": {"cache": true}}
P -> C: {"ok": true, "result": 7, "meta": {"from_cache": false, "took_ms": 0, "served_by": "server"}}

C -> P: {"mode": "gpt", "data": {"prompt": "כתוב תקציר קצר על רשת מחשבים"}, "options": {"cache": true}}
P -> C: {"ok": true, "result": "[GPT-STUB] Received a prompt of 28 characters.", "meta": {"from_cache": false, "took_ms": 0, "served_by": "server"}}

C -> P: {"mode": "calc", "data": {"expr": "1/0"}, "options": {"cache": true}}
P -> C: {"ok": false, "error": "Bad expression: division by zero", "meta": {"served_by": "server"}}

C -> P: {"mode": "banana", "data": {}}
P -> C: {"ok": false, "error": "Bad request: unknown mode 'banana'", "meta": {"served_by": "server"}}

C -> P: {"mode": "calc", "data": {"expr": "9**9**9"}, "options": {"cache": true}}
P -> C: {"ok": false, "error": "Bad expression: result is too large", "meta": {"served_by": "server"}}

C -> P: {oops
P -> C: {"ok": false, "error": "Malformed JSON: Expecting property name enclosed in double quotes: line 1 column 2 (char 1)", "meta": {"served_by": "proxy"}}
```

The second request never reached the server. In the proxy log it shows up as `HIT`, and all the others as `MISS`. The malformed JSON was answered by the proxy itself. The connection stayed open throughout, even after the errors.
