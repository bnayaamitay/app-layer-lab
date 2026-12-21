# server.py
"""
EX2 - Application-layer lab: JSON-over-TCP server

Run:
    python server.py --host 127.0.0.1 --port 5555 --cache-size 128

The server accepts TCP connections. Each message is ONE JSON object on ONE
line, ending with "\\n". For every request the server sends back exactly one
JSON response. Two kinds of requests are supported: mode="calc" (evaluate a
math or logic expression) and mode="gpt" (ask a language model). The full
message format is described in protocol.md.

What is GIVEN (came ready in the skeleton):
    LRUCache        - small LRU cache based on OrderedDict (server-side cache).
    safe_eval_expr  - safe ARITHMETIC evaluation using the `ast` module. No eval()!
    call_gpt        - stub that answers without any API key.
    handle_request  - checks a parsed request and sends it to calc / gpt.
    send_json       - turns a response into JSON and writes it to the socket.
    serve           - accept loop, one thread per client connection.

What YOU must complete (all done):
    DONE 1  recv_line()      framing: read ONE complete message from the byte stream.
    DONE 2  handle_client()  persistent connection + error handling.
    DONE 3  _eval_node()     comparisons (< <= == != > >=) and and / or / not.
    DONE 4  safe_eval_expr() booleans as JSON true/false, ints stay ints, size limits.
    DONE 5  call_gpt()       real answers from Google Gemini. The key is in .env,
                             NEVER in git or in the ZIP.

Enabling real GPT calls:
    1. pip install -r requirements.txt
    2. copy .example.env to .env and put your key there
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
# LRU cache
# ======================================================================
class LRUCache:
    """
    A small cache that remembers the most recently used answers.

    It is built on OrderedDict, which keeps keys in the order they were used:
      * get() moves the key to the end ("used just now").
      * set() adds the key at the end. When the cache is full, it removes
        the key at the front, which is the one used least recently.

    Several client threads share one cache, so every access takes a lock.
    """

    def __init__(self, capacity: int = 128):
        """
        Args:
            capacity: the maximum number of answers to keep.
        """
        self.capacity = capacity
        self._entries: "collections.OrderedDict[str, Any]" = collections.OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> Optional[Any]:
        """
        Look up a key and mark it as used just now.

        Args:
            key: the cache key of a request.
        Returns:
            The stored value, or None if the key is not in the cache.
        """
        with self._lock:
            if key not in self._entries:
                return None
            self._entries.move_to_end(key)
            return self._entries[key]

    def set(self, key: str, value: Any) -> None:
        """
        Store a value. If the cache becomes too big, drop the least recently
        used entry.

        Args:
            key:   the cache key of a request.
            value: the answer to remember.
        """
        with self._lock:
            self._entries[key] = value
            self._entries.move_to_end(key)
            if len(self._entries) > self.capacity:
                self._entries.popitem(last=False)

    def __len__(self) -> int:
        """Return how many entries are stored right now."""
        return len(self._entries)


# ======================================================================
# Safe expression evaluation
# ======================================================================
# We never call eval(). The expression is parsed into a tree (an AST) and
# only the node types, operators and functions listed below are allowed.
# Anything else raises ValueError, which handle_request turns into an error
# response.

_ALLOWED_FUNCS = {
    "sin": math.sin, "cos": math.cos, "tan": math.tan, "sqrt": math.sqrt,
    "log": math.log, "exp": math.exp, "max": max, "min": min, "abs": abs,
}
_ALLOWED_CONSTS = {"pi": math.pi, "e": math.e}

# Arithmetic operators: with two sides (BinOp) or one side (UnaryOp).
_ALLOWED_OPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
    ast.Pow: operator.pow, ast.USub: operator.neg, ast.UAdd: operator.pos,
    # `not x` always gives a real bool (True / False), like the comparisons.
    ast.Not: lambda value: not value,
}

# Comparison operators. Python can also parse `in`, `not in`, `is` and
# `is not` inside a comparison, but we reject them as illegal.
_ALLOWED_CMP_OPS: Dict[type, Any] = {
    ast.Lt: operator.lt, ast.LtE: operator.le,
    ast.Eq: operator.eq, ast.NotEq: operator.ne,
    ast.Gt: operator.gt, ast.GtE: operator.ge,
}

# Limits that keep one request from freezing or crashing the server.
MAX_EXPR_LEN = 1000      # characters; longer expressions are refused before parsing
MAX_INT_BITS = 10_000    # about 3000 decimal digits; bigger integers are refused


def _check_int_size(value: Any) -> Any:
    """
    Refuse integers that are too big to compute quickly or to send as JSON.

    Args:
        value: any result of a calculation.
    Returns:
        The same value, unchanged, if it is not a huge integer.
    Raises:
        ValueError: if it is an integer with more than MAX_INT_BITS bits.
    """
    if isinstance(value, int) and value.bit_length() > MAX_INT_BITS:
        raise ValueError("result is too large")
    return value


def _safe_pow(base: Any, exponent: Any) -> Any:
    """
    The `**` operator, but it refuses huge integer powers BEFORE computing them.

    Without this check, `9**9**9` keeps the CPU busy for a very long time and
    the whole server stops answering. The number of bits in the result is
    about bit_length(base) * exponent, which is cheap to compute.

    Args:
        base, exponent: the two sides of `base ** exponent`.
    Returns:
        base ** exponent.
    Raises:
        ValueError: if the result would be too large.
    """
    if isinstance(base, int) and isinstance(exponent, int) and exponent > 0 and abs(base) > 1:
        if base.bit_length() * exponent > MAX_INT_BITS:
            raise ValueError("result is too large")
    return operator.pow(base, exponent)


_ALLOWED_OPS[ast.Pow] = _safe_pow


def _eval_constant(node: ast.Constant) -> Any:
    """
    Evaluate a number written in the expression, like 7 or 3.5.

    bool is a kind of int in Python, so `True` and `False` pass too. We allow
    them on purpose: `not True` and `True and 1 < 2` are fine logical
    expressions. Strings and other constants are refused.

    Args:
        node: a Constant node from the tree.
    Returns:
        The number (int, float or bool).
    """
    if isinstance(node.value, (int, float)):
        return node.value
    raise ValueError("illegal constant type")


def _eval_name(node: ast.Name) -> float:
    """
    Evaluate a named constant: `pi` or `e`.

    Args:
        node: a Name node from the tree.
    Returns:
        The value of the constant.
    """
    if node.id in _ALLOWED_CONSTS:
        return _ALLOWED_CONSTS[node.id]
    raise ValueError(f"unknown symbol {node.id!r}")


def _eval_call(node: ast.Call) -> Any:
    """
    Evaluate a call to one of the allowed functions, like sqrt(16).

    Args:
        node: a Call node from the tree.
    Returns:
        The function's result.
    """
    if not isinstance(node.func, ast.Name) or node.func.id not in _ALLOWED_FUNCS:
        raise ValueError("illegal function call")
    arguments = [_eval_node(argument) for argument in node.args]
    return _ALLOWED_FUNCS[node.func.id](*arguments)


def _eval_compare(node: ast.Compare) -> bool:
    """
    Evaluate a comparison, including chains like `1 < 2 < 3`.

    `1 < 2 < 3` is ONE Compare node: left=1, ops=[Lt, Lt], comparators=[2, 3].
    It means (1 < 2) and (2 < 3). Like Python, we stop at the first pair that
    is false, and every operand is evaluated at most once.

        left = value of the first operand
        for each (operator, next operand):
            right = value of the next operand
            if "left operator right" is false: return False
            left = right            # the next pair starts from here
        return True

    Args:
        node: a Compare node from the tree.
    Returns:
        True or False.
    """
    left = _eval_node(node.left)
    for comparison_op, right_node in zip(node.ops, node.comparators):
        if type(comparison_op) not in _ALLOWED_CMP_OPS:
            raise ValueError("illegal comparison operator")
        right = _eval_node(right_node)
        if not _ALLOWED_CMP_OPS[type(comparison_op)](left, right):
            return False
        left = right
    return True


def _eval_bool_op(node: ast.BoolOp) -> bool:
    """
    Evaluate `and` / `or`, like `a and b and c`.

    `a and b and c` is ONE BoolOp node with values=[a, b, c].
    Protocol decision (see protocol.md): stop early like Python does, but
    always return a bool. In Python `1 and 2` gives 2; here it gives True.
    Stopping early means `0 and 1/0` is False and never divides by zero.

    Args:
        node: a BoolOp node from the tree.
    Returns:
        True or False.
    """
    if isinstance(node.op, ast.And):
        return all(bool(_eval_node(value)) for value in node.values)
    if isinstance(node.op, ast.Or):
        return any(bool(_eval_node(value)) for value in node.values)
    raise ValueError("illegal boolean operator")


def _eval_node(node: ast.AST) -> Any:
    """
    Evaluate one node of the expression tree, and everything below it.

    This function only looks at the node type and hands the work to the
    matching _eval_* helper. The helpers call _eval_node again for the parts
    inside, so the whole tree is evaluated recursively.

    Args:
        node: any node of the parsed expression.
    Returns:
        The value of that part of the expression.
    Raises:
        ValueError: if the node is not one of the allowed kinds.
    """
    if isinstance(node, ast.Constant):
        return _eval_constant(node)

    if isinstance(node, ast.Name):
        return _eval_name(node)

    # Every integer result is size-checked, so a chain like
    # `10**3000 * 10**3000` is stopped before it grows any further.
    if isinstance(node, ast.UnaryOp) and type(node.op) in _ALLOWED_OPS:
        apply_operator = _ALLOWED_OPS[type(node.op)]
        return _check_int_size(apply_operator(_eval_node(node.operand)))

    if isinstance(node, ast.BinOp) and type(node.op) in _ALLOWED_OPS:
        apply_operator = _ALLOWED_OPS[type(node.op)]
        return _check_int_size(apply_operator(_eval_node(node.left), _eval_node(node.right)))

    if isinstance(node, ast.Call):
        return _eval_call(node)

    if isinstance(node, ast.Compare):
        return _eval_compare(node)

    if isinstance(node, ast.BoolOp):
        return _eval_bool_op(node)

    raise ValueError("illegal expression")


def safe_eval_expr(expr: str):
    """
    Evaluate a math or logic expression safely, without eval().

    Result types (documented in protocol.md):
        bool   comparisons, and / or / not  -> JSON true / false
        int    integer arithmetic (1+2*3)    -> JSON 7, not 7.0
        float  anything else (7/2, sqrt(16)) -> JSON 3.5, 4.0

    Refused with ValueError: expressions longer than MAX_EXPR_LEN characters,
    integers bigger than MAX_INT_BITS bits (e.g. 9**9**9), and results that
    are inf or NaN. inf and NaN must be refused because json.dumps would write
    `Infinity` / `NaN`, which is not valid JSON, so the client could not read it.

    Args:
        expr: the expression text, e.g. "sqrt(16) + 2**10 % 7".
    Returns:
        The result as bool, int or float.
    Raises:
        SyntaxError: the text is not a valid expression.
        ValueError:  the expression is valid Python but not allowed here.
        Both are turned into an error response by handle_request().
    """
    if len(expr) > MAX_EXPR_LEN:
        raise ValueError(f"expression is longer than {MAX_EXPR_LEN} characters")
    tree = ast.parse(expr, mode="eval")
    result = _eval_node(tree.body)
    if isinstance(result, float) and not math.isfinite(result):
        raise ValueError("result is not a finite number")
    return result


# ======================================================================
# GPT component (Google Gemini, with a stub when there is no key)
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
    """
    Build a new Gemini client. It is a separate function so tests can
    replace it with a fake one.

    Args:
        api_key: the Gemini API key.
    Returns:
        A google.genai Client with our timeout.
    """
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
    """
    Return the shared Gemini client. Build it on first use, or again if the
    key has changed since it was built.

    Args:
        api_key: the current Gemini API key.
    Returns:
        The shared client.
    """
    global _gemini_client, _gemini_client_key
    with _gemini_lock:
        if _gemini_client is None or _gemini_client_key != api_key:
            _gemini_client = _make_gemini_client(api_key)
            _gemini_client_key = api_key
        return _gemini_client


def call_gpt(prompt: str) -> str:
    """
    Answer a prompt with Google Gemini, or with a stub when there is no key.

        no GEMINI_API_KEY (or empty)  -> stub answer, so the whole system
                                         runs without any key.
        key is set                    -> real call to Gemini.
        the call fails / empty answer -> GPTError. handle_request turns it into
                                         an error response. Errors are not
                                         cached, so the next try calls the model
                                         again (a stub answer marked ok=true
                                         WOULD be cached).

    Only the prompt the user typed is sent, no personal data.

    Args:
        prompt: the text the user typed.
    Returns:
        The model's answer as text.
    Raises:
        GPTError: if the model could not give an answer.
    """
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return f"[GPT-STUB] Received a prompt of {len(prompt)} characters."

    model = os.environ.get("GEMINI_MODEL", "").strip() or DEFAULT_GEMINI_MODEL
    try:
        response = _get_gemini_client(api_key).models.generate_content(
            model=model, contents=prompt)
    except Exception as error:  # network, bad key, quota, unknown model, SDK missing ...
        raise GPTError(f"{type(error).__name__}: {error}") from error
    if not response.text:
        raise GPTError("the model returned an empty answer")
    return response.text


# ======================================================================
# Request handling
# ======================================================================
class BadRequest(Exception):
    """The request is missing a field or has a field of the wrong type."""


def make_error(message: str) -> Dict[str, Any]:
    """
    Build an error response in the shape described in protocol.md.

    Args:
        message: what went wrong.
    Returns:
        {"ok": False, "error": message}
    """
    return {"ok": False, "error": message}


def _elapsed_ms(started: float) -> int:
    """
    Args:
        started: a time.time() value taken earlier.
    Returns:
        How many whole milliseconds have passed since then.
    """
    return int((time.time() - started) * 1000)


def _read_request_fields(request: Any) -> Tuple[Any, Dict[str, Any], Dict[str, Any]]:
    """
    Check the outer shape of a request and pull out its three fields.

    Without these checks a string or a list in `data` or `options` crashed
    the client thread: the client got no answer and its connection was dropped.

    Args:
        request: the parsed JSON message.
    Returns:
        (mode, data, options). A missing data or options becomes {}.
    Raises:
        BadRequest: if the request, data or options is not a JSON object.
    """
    if not isinstance(request, dict):
        raise BadRequest("Bad request: expected a JSON object")
    mode = request.get("mode")
    data = request.get("data") or {}
    options = request.get("options") or {}
    if not isinstance(data, dict):
        raise BadRequest("Bad request: 'data' must be a JSON object")
    if not isinstance(options, dict):
        raise BadRequest("Bad request: 'options' must be a JSON object")
    return mode, data, options


def _run_mode(mode: Any, data: Dict[str, Any]) -> Any:
    """
    Do the actual work of a request: calculate, or ask the model.

    Args:
        mode: "calc" or "gpt".
        data: {"expr": ...} for calc, {"prompt": ...} for gpt.
    Returns:
        The result: a number or bool for calc, text for gpt.
    Raises:
        BadRequest: unknown mode, or the needed field is missing.
        Anything safe_eval_expr or call_gpt raises.
    """
    if mode == "calc":
        expr = data.get("expr")
        if not expr or not isinstance(expr, str):
            raise BadRequest("Bad request: 'expr' is required (string)")
        return safe_eval_expr(expr)

    if mode == "gpt":
        prompt = data.get("prompt")
        if not prompt or not isinstance(prompt, str):
            raise BadRequest("Bad request: 'prompt' is required (string)")
        return call_gpt(prompt)

    raise BadRequest(f"Bad request: unknown mode {mode!r}")


def handle_request(request: Dict[str, Any], cache: LRUCache) -> Dict[str, Any]:
    """
    Answer ONE parsed request. No sockets here, which makes it easy to test.

        check the shape of the request          (error if bad)
        if caching is allowed and the request is in the cache:
            return the cached result, from_cache = true
        compute the result                      (error if it fails)
        if caching is allowed: store the result
        return the result, from_cache = false

    Args:
        request: the parsed JSON message from the client.
        cache:   the server's shared cache.
    Returns:
        The response dict: {"ok": True, "result": ..., "meta": {...}}
        or an error from make_error().
    """
    try:
        mode, data, options = _read_request_fields(request)
    except BadRequest as error:
        return make_error(str(error))
    use_cache = bool(options.get("cache", True))

    started = time.time()
    # This key includes `options` as well. The proxy uses only mode + data
    # (see cache_key() in proxy.py and protocol.md).
    key = json.dumps(request, sort_keys=True)

    if use_cache:
        cached_result = cache.get(key)
        if cached_result is not None:
            return {"ok": True, "result": cached_result,
                    "meta": {"from_cache": True, "took_ms": _elapsed_ms(started)}}

    try:
        result = _run_mode(mode, data)
    except BadRequest as error:
        return make_error(str(error))
    except NotImplementedError as error:
        return make_error(f"Not implemented: {error}")
    except GPTError as error:
        return make_error(f"GPT error: {error}")
    except (SyntaxError, ValueError, ZeroDivisionError, OverflowError, TypeError,
            RecursionError, MemoryError) as error:
        return make_error(f"Bad expression: {error}")

    took_ms = _elapsed_ms(started)
    if use_cache:
        cache.set(key, result)
    return {"ok": True, "result": result, "meta": {"from_cache": False, "took_ms": took_ms}}


# ======================================================================
# Framing and the per-connection loop
# ======================================================================
def send_json(conn: socket.socket, message: Dict[str, Any]) -> None:
    """
    Send one message: the object as JSON, followed by "\\n".
    json.dumps never writes a raw newline, so "\\n" cannot appear inside a
    message and safely marks where it ends.

    Args:
        conn: the socket to write to.
        message: the response dict to send.
    """
    conn.sendall((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))


def recv_line(conn: socket.socket, buffer: bytes) -> Tuple[Optional[bytes], bytes]:
    """
    Read ONE complete message (one line) from the socket.

    Args:
        conn: the socket to read from.
        buffer: bytes left over from the previous call (b"" the first time).
    Returns:
        (line, leftover):
        line     - one message without the "\\n" at the end, or None if the
                   other side closed the connection before a full message came.
        leftover - bytes already received that belong to the NEXT message.
                   Pass them back in as `buffer` on the next call.
    """
    while b"\n" not in buffer:
        chunk = conn.recv(4096)
        if not chunk:
            return None, buffer
        buffer += chunk
    line, leftover = buffer.split(b"\n", 1)
    return line, leftover


def _answer_line(line: bytes, cache: LRUCache) -> Dict[str, Any]:
    """
    Turn one received line into the response to send back.

    Args:
        line:  one message, without the "\\n".
        cache: the server's shared cache.
    Returns:
        The response dict (an error if the line is not valid JSON).
    """
    try:
        request = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        return make_error(f"Malformed JSON: {error}")
    return handle_request(request, cache)


def handle_client(conn: socket.socket, addr, cache: LRUCache) -> None:
    """
    Serve ONE client for as long as its connection stays open: read a
    request, send its response, and repeat until the client disconnects.

    Args:
        conn:  the connected client socket.
        addr:  the client's (ip, port), used in log lines.
        cache: the server's shared cache.
    """
    print(f"[server] + connection from {addr}")
    buffer = b""
    with conn:
        try:
            while True:
                line, buffer = recv_line(conn, buffer)
                if line is None:
                    if buffer:
                        print(f"[server] ! {addr} disconnected mid-message ({len(buffer)} trailing bytes)")
                    break  # the client closed the connection
                send_json(conn, _answer_line(line, cache))
        except OSError as error:
            print(f"[server] ! socket error with {addr}: {error}")
    print(f"[server] - connection from {addr} closed")


# ======================================================================
# Accept loop
# ======================================================================
def serve(host: str, port: int, cache_size: int) -> None:
    """
    Listen for clients and serve each one in its own thread, until Ctrl+C.

    Args:
        host, port: the address to listen on.
        cache_size: how many answers the shared cache keeps.
    """
    cache = LRUCache(cache_size)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((host, port))
        listener.listen(16)
        print(f"[server] listening on {host}:{port} (cache size={cache_size})")
        try:
            while True:
                conn, addr = listener.accept()
                threading.Thread(target=handle_client, args=(conn, addr, cache), daemon=True).start()
        except KeyboardInterrupt:
            # Scenario 3 in the assignment shuts the server down while the
            # proxy keeps running. Ctrl+C here is enough.
            print("\n[server] shutting down")


def main() -> None:
    """Read the command-line arguments and start the server."""
    parser = argparse.ArgumentParser(description="EX2 JSON-over-TCP server (calc / gpt)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=5555)
    parser.add_argument("--cache-size", type=int, default=128)
    args = parser.parse_args()
    serve(args.host, args.port, args.cache_size)


if __name__ == "__main__":
    main()
