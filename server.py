# server.py
"""
EX2 - Application-layer lab: JSON-over-TCP server (student skeleton)

Run:
    python server.py --host 127.0.0.1 --port 5555 --cache-size 128

The server accepts TCP connections, reads application-layer messages
(the skeleton suggests ONE JSON object per line, terminated by "\\n"),
and answers each one with a single JSON response. Two request types must
be supported: mode="calc" and mode="gpt" (see your protocol.md).

What is GIVEN (you may keep, change or rewrite it - just keep the requirements):
    LRUCache        - small LRU cache based on OrderedDict (server-side cache).
    safe_eval_expr  - safe ARITHMETIC evaluation using the `ast` module. No eval()!
    call_gpt        - stub that answers without any API key.
    handle_request  - validates a parsed request dict and dispatches to calc / gpt.
    send_json       - serialises a response dict and writes it to the socket.
    serve           - accept loop, one thread per client connection.

What YOU must complete (search the file for "TODO"):
    TODO 1  recv_line()      framing: read ONE complete message from the byte stream.
    TODO 2  handle_client()  persistent connection + error handling.
    DONE 3  _eval_node()     comparisons (< <= == != > >=) and and / or / not.
    DONE 4  safe_eval_expr() booleans as JSON true/false, ints stay ints, size limits.
    TODO 5  (optional) call_gpt() - talk to a real model. Key goes in .env, NEVER in git/ZIP.

Enabling real GPT calls (optional):
    1. pip install -r requirements.txt
    2. copy .example.env to .env and put your key there
    3. implement the real call inside call_gpt()
"""
import argparse
import ast
import collections
import json
import math
import operator
import os
import socket
import threading
import time
from typing import Any, Dict, Optional, Tuple

# ======================================================================
# LRU cache (GIVEN)
# ======================================================================
class LRUCache:
    """
    Minimal LRU cache built on OrderedDict.

    * get() moves the key to the "most recently used" end.
    * set() inserts/updates and evicts the LEAST recently used entry
      (the one at the front) when capacity is exceeded.

    You will need a cache in proxy.py as well. You may reuse this class, but
    think carefully about what the KEY should be there (see proxy.py).
    """

    def __init__(self, capacity: int = 128):
        self.capacity = capacity
        self._d: "collections.OrderedDict[str, Any]" = collections.OrderedDict()
        self._lock = threading.Lock()  # several client threads share one cache

    def get(self, key: str) -> Optional[Any]:
        with self._lock:
            if key not in self._d:
                return None
            self._d.move_to_end(key)
            return self._d[key]

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            self._d[key] = value
            self._d.move_to_end(key)
            if len(self._d) > self.capacity:
                self._d.popitem(last=False)

    def __len__(self) -> int:
        return len(self._d)


# ======================================================================
# Safe expression evaluation (GIVEN for arithmetic, TODO for booleans)
# ======================================================================
# We never call eval(). The expression is parsed into an AST and only the
# node types / operators / functions listed below are allowed. Anything
# else raises ValueError, which handle_request turns into an error response.

_ALLOWED_FUNCS = {
    "sin": math.sin, "cos": math.cos, "tan": math.tan, "sqrt": math.sqrt,
    "log": math.log, "exp": math.exp, "max": max, "min": min, "abs": abs,
}
_ALLOWED_CONSTS = {"pi": math.pi, "e": math.e}

# Arithmetic operators: binary (BinOp) and unary (UnaryOp).
_ALLOWED_OPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
    ast.Pow: operator.pow, ast.USub: operator.neg, ast.UAdd: operator.pos,
    # `not x` always yields a real bool (True / False), like the comparisons.
    ast.Not: lambda x: not x,
}

# Comparison operators. Anything else that Python can parse inside a Compare
# node (`in`, `not in`, `is`, `is not`) is rejected as an illegal expression.
_ALLOWED_CMP_OPS: Dict[type, Any] = {
    ast.Lt: operator.lt, ast.LtE: operator.le,
    ast.Eq: operator.eq, ast.NotEq: operator.ne,
    ast.Gt: operator.gt, ast.GtE: operator.ge,
}

# Limits that keep one request from freezing or crashing the server.
MAX_EXPR_LEN = 1000      # characters; longer expressions are refused before parsing
MAX_INT_BITS = 10_000    # about 3000 decimal digits; bigger integers are refused


def _check_int_size(value: Any) -> Any:
    """Refuse integers too big to compute quickly or to send as JSON."""
    if isinstance(value, int) and value.bit_length() > MAX_INT_BITS:
        raise ValueError("result is too large")
    return value


def _safe_pow(base: Any, exp: Any) -> Any:
    """
    `**` that refuses huge integer powers BEFORE computing them.
    Without this, `9**9**9` keeps the CPU busy for a very long time and the
    whole server stops answering. We estimate the size of the result from
    bit_length(base) * exp, which is cheap.
    """
    if isinstance(base, int) and isinstance(exp, int) and exp > 0 and abs(base) > 1:
        if base.bit_length() * exp > MAX_INT_BITS:
            raise ValueError("result is too large")
    return operator.pow(base, exp)


_ALLOWED_OPS[ast.Pow] = _safe_pow


def _eval_node(node: ast.AST) -> Any:
    """Recursively evaluate a restricted AST node."""
    # --- numbers --------------------------------------------------------
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (int, float)):
            return node.value
        # bool is a subclass of int, so `True` / `False` literals pass the check
        # above. We allow them on purpose: `not True` or `True and 1 < 2` are
        # reasonable logical expressions.
        raise ValueError("illegal constant type")

    # --- named constants (pi, e) ---------------------------------------
    if isinstance(node, ast.Name):
        if node.id in _ALLOWED_CONSTS:
            return _ALLOWED_CONSTS[node.id]
        raise ValueError(f"unknown symbol {node.id!r}")

    # --- unary / binary arithmetic -------------------------------------
    # Every integer result is size-checked, so a chain like
    # `10**3000 * 10**3000` is stopped before it grows any further.
    if isinstance(node, ast.UnaryOp) and type(node.op) in _ALLOWED_OPS:
        return _check_int_size(_ALLOWED_OPS[type(node.op)](_eval_node(node.operand)))

    if isinstance(node, ast.BinOp) and type(node.op) in _ALLOWED_OPS:
        return _check_int_size(
            _ALLOWED_OPS[type(node.op)](_eval_node(node.left), _eval_node(node.right)))

    # --- function calls -------------------------------------------------
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in _ALLOWED_FUNCS:
            raise ValueError("illegal function call")
        args = [_eval_node(a) for a in node.args]
        return _ALLOWED_FUNCS[node.func.id](*args)

    # --- comparisons ----------------------------------------------------
    # `1 < 2 < 3` is ONE Compare node: left=1, ops=[Lt, Lt], comparators=[2, 3].
    # It means (1 < 2) and (2 < 3). Like Python, we stop at the first pair
    # that is false, and every operand is evaluated at most once.
    if isinstance(node, ast.Compare):
        left = _eval_node(node.left)
        for op, right_node in zip(node.ops, node.comparators):
            if type(op) not in _ALLOWED_CMP_OPS:
                raise ValueError("illegal comparison operator")
            right = _eval_node(right_node)
            if not _ALLOWED_CMP_OPS[type(op)](left, right):
                return False
            left = right
        return True

    # --- and / or --------------------------------------------------------
    # `a and b and c` is ONE BoolOp node with values=[a, b, c].
    # Protocol decision (see protocol.md): short-circuit like Python, but the
    # result is always a bool. Python's `1 and 2` gives 2; ours gives True.
    # Short-circuit means `0 and 1/0` is False and never divides by zero.
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            return all(bool(_eval_node(v)) for v in node.values)
        if isinstance(node.op, ast.Or):
            return any(bool(_eval_node(v)) for v in node.values)
        raise ValueError("illegal boolean operator")

    raise ValueError("illegal expression")


def safe_eval_expr(expr: str):
    """
    Parse `expr` and evaluate it safely (no eval()).

    Raises SyntaxError (cannot parse) or ValueError (parsed, but not allowed)
    - both are turned into an error response by handle_request().

    Result types (documented in protocol.md):
        bool   comparisons, and / or / not  -> JSON true / false
        int    integer arithmetic (1+2*3)    -> JSON 7, not 7.0
        float  anything else (7/2, sqrt(16)) -> JSON 3.5, 4.0

    Edge cases: expressions over MAX_EXPR_LEN characters, integers over
    MAX_INT_BITS bits (e.g. 9**9**9) and inf / NaN results raise ValueError.
    inf / NaN must be refused because json.dumps would write `Infinity` /
    `NaN`, which is not valid JSON and the client could not parse it.
    """
    if len(expr) > MAX_EXPR_LEN:
        raise ValueError(f"expression is longer than {MAX_EXPR_LEN} characters")
    tree = ast.parse(expr, mode="eval")
    result = _eval_node(tree.body)
    if isinstance(result, float) and not math.isfinite(result):
        raise ValueError("result is not a finite number")
    return result


# ======================================================================
# GPT component (GIVEN stub, optional real implementation)
# ======================================================================
# The key lives in .env next to this file (ignored by git, never in the ZIP).
# python-dotenv is optional: without it the server still runs on the stub.
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except ImportError:
    pass

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"  # override with GEMINI_MODEL in .env
GEMINI_TIMEOUT_MS = 25_000  # below the proxy's 30 s and the client's 35 s


class GPTError(Exception):
    """The model was called but did not give a usable answer."""


def _make_gemini_client(api_key: str):
    """Build the Gemini client. A separate function so tests can replace it."""
    from google import genai
    from google.genai import types
    return genai.Client(api_key=api_key,
                        http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT_MS))


# ONE client for the whole server, shared by all client threads.
# It must stay referenced: google-genai closes its HTTP connection when the
# Client object is garbage-collected, so a temporary
# `_make_gemini_client(key).models.generate_content(...)` failed with
# "client has been closed". Reusing it also saves a new HTTPS handshake per request.
_gemini_client = None
_gemini_client_key = None
_gemini_lock = threading.Lock()


def _get_gemini_client(api_key: str):
    global _gemini_client, _gemini_client_key
    with _gemini_lock:
        if _gemini_client is None or _gemini_client_key != api_key:
            _gemini_client = _make_gemini_client(api_key)
            _gemini_client_key = api_key
        return _gemini_client


def call_gpt(prompt: str) -> str:
    """
    Answer `prompt` with Google Gemini, or with a stub when there is no key.

        GEMINI_API_KEY missing or empty -> stub answer, so the whole system
                                           runs without any key.
        key set                         -> real call to Gemini.
        the call fails / empty answer   -> GPTError, which handle_request turns
                                           into an error response. An error is
                                           not cached, so the next try calls the
                                           model again (a stub answer marked
                                           ok=true WOULD be cached).

    Only the prompt the user typed is sent - no personal data.
    """
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return f"[GPT-STUB] Received a prompt of {len(prompt)} characters."

    model = os.environ.get("GEMINI_MODEL", "").strip() or DEFAULT_GEMINI_MODEL
    try:
        response = _get_gemini_client(api_key).models.generate_content(
            model=model, contents=prompt)
    except Exception as e:  # network, bad key, quota, unknown model, SDK missing ...
        raise GPTError(f"{type(e).__name__}: {e}") from e
    if not response.text:
        raise GPTError("the model returned an empty answer")
    return response.text


# ======================================================================
# Request handling (GIVEN - adjust if you change the protocol)
# ======================================================================
def make_error(message: str) -> Dict[str, Any]:
    """Build an error response. Keep the shape consistent with protocol.md."""
    return {"ok": False, "error": message}


def handle_request(msg: Dict[str, Any], cache: LRUCache) -> Dict[str, Any]:
    """
    Take ONE parsed request dict and return ONE response dict.
    Pure application logic: no sockets here, which makes it easy to test.
    """
    if not isinstance(msg, dict):
        return make_error("Bad request: expected a JSON object")

    mode = msg.get("mode")
    data = msg.get("data") or {}
    options = msg.get("options") or {}
    # Without these checks a string or list here crashed the client thread:
    # the client got no answer at all and its connection was dropped.
    if not isinstance(data, dict):
        return make_error("Bad request: 'data' must be a JSON object")
    if not isinstance(options, dict):
        return make_error("Bad request: 'options' must be a JSON object")
    use_cache = bool(options.get("cache", True))

    started = time.time()
    # Note: this key includes `options` as well. Is that the right choice?
    # (You will face the same question in proxy.py - document your answer.)
    cache_key = json.dumps(msg, sort_keys=True)

    if use_cache:
        hit = cache.get(cache_key)
        if hit is not None:
            took = int((time.time() - started) * 1000)
            return {"ok": True, "result": hit, "meta": {"from_cache": True, "took_ms": took}}

    try:
        if mode == "calc":
            expr = data.get("expr")
            if not expr or not isinstance(expr, str):
                return make_error("Bad request: 'expr' is required (string)")
            result = safe_eval_expr(expr)
        elif mode == "gpt":
            prompt = data.get("prompt")
            if not prompt or not isinstance(prompt, str):
                return make_error("Bad request: 'prompt' is required (string)")
            result = call_gpt(prompt)
        else:
            return make_error(f"Bad request: unknown mode {mode!r}")
    except NotImplementedError as e:
        return make_error(f"Not implemented: {e}")
    except GPTError as e:
        return make_error(f"GPT error: {e}")
    except (SyntaxError, ValueError, ZeroDivisionError, OverflowError, TypeError,
            RecursionError, MemoryError) as e:
        return make_error(f"Bad expression: {e}")

    took = int((time.time() - started) * 1000)
    if use_cache:
        cache.set(cache_key, result)
    return {"ok": True, "result": result, "meta": {"from_cache": False, "took_ms": took}}


# ======================================================================
# Framing (TODO 1) and per-connection loop (TODO 2)
# ======================================================================
def send_json(conn: socket.socket, obj: Dict[str, Any]) -> None:
    """
    Serialise `obj` and write it as ONE message.
    The skeleton frames messages with a trailing "\\n" (json.dumps never emits a
    raw newline, so the delimiter cannot appear inside a message). If you choose a
    different framing (e.g. a length prefix) change send_json() AND recv_line()
    consistently in server.py, client.py and proxy.py.
    """
    conn.sendall((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))


def recv_line(conn: socket.socket, buf: bytes) -> Tuple[Optional[bytes], bytes]:
    """
    Framing helper. Return (line, leftover):
        line     - ONE complete message WITHOUT the trailing b"\\n",
                   or None if the peer closed the connection before a full
                   message arrived.
        leftover - bytes already received that belong to the NEXT message(s).
                   The caller must pass them back in as `buf` on the next call.
    """
    while b"\n" not in buf:
        chunk = conn.recv(4096)
        if not chunk:
            return None, buf
        buf += chunk
    line, leftover = buf.split(b"\n", 1)
    return line, leftover


def handle_client(conn: socket.socket, addr, cache: LRUCache) -> None:
    """
    Serve ONE client for the whole lifetime of its connection.
    """
    print(f"[server] + connection from {addr}")
    buf = b""
    with conn:
        try:
            while True:
                line, buf = recv_line(conn, buf)
                if line is None:
                    if buf:
                        print(f"[server] ! {addr} disconnected mid-message ({len(buf)} trailing bytes)")
                    break  # client closed the connection

                try:
                    msg = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as e:
                    send_json(conn, make_error(f"Malformed JSON: {e}"))
                    continue

                resp = handle_request(msg, cache)
                send_json(conn, resp)
        except OSError as e:
            print(f"[server] ! socket error with {addr}: {e}")
    print(f"[server] - connection from {addr} closed")


# ======================================================================
# Accept loop (GIVEN)
# ======================================================================
def serve(host: str, port: int, cache_size: int) -> None:
    cache = LRUCache(cache_size)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((host, port))
        srv.listen(16)
        print(f"[server] listening on {host}:{port} (cache size={cache_size})")
        try:
            while True:
                conn, addr = srv.accept()
                threading.Thread(target=handle_client, args=(conn, addr, cache), daemon=True).start()
        except KeyboardInterrupt:
            # Scenario 3 in the assignment asks you to shut the server down
            # while the proxy keeps running - Ctrl+C here is enough.
            print("\n[server] shutting down")


def main() -> None:
    ap = argparse.ArgumentParser(description="EX2 JSON-over-TCP server (calc / gpt)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=5555)
    ap.add_argument("--cache-size", type=int, default=128)
    args = ap.parse_args()
    serve(args.host, args.port, args.cache_size)


if __name__ == "__main__":
    main()
