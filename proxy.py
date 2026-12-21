# proxy.py
"""
EX2 - Caching proxy

        client  <--TCP-->  proxy  <--TCP-->  server

Run:
    python proxy.py --listen-port 5554 --server-port 5555 --cache-size 64
    python client.py --host 127.0.0.1 --port 5554 --mode calc --expr "sqrt(16)"

The proxy speaks the SAME application protocol as the server (protocol.md),
so the client cannot tell them apart. Simply copying bytes in both directions
would not be enough: the proxy would then have no idea where one request ends
and the next begins, so it could never answer from a cache. The proxy:
    1. reads ONE complete request from the client (framing),
    2. looks it up in its cache,
    3. on a HIT  answers the client itself, and the server is never contacted,
    4. on a MISS sends the request to the server, stores the answer, replies,
    5. keeps working (for cached requests!) when the server is down.

What was GIVEN in the skeleton:
    argument parsing, the listening socket, one thread per client connection,
    the overall shape of handle_client().

What we completed:
    recv_line()       framing, same contract as in server.py
    cache_key()       mode + data, keys sorted; options are NOT part of the key
    ProxyCache        LRU (OrderedDict) with a lock and hit / miss counters
    ServerConnection  ONE persistent connection to the server per client,
                      reconnecting once if the server was restarted
                      (replaces the skeleton's forward_to_server())
    handle_client()   hit / miss / server-down logic, many requests per connection

Every answer the proxy sends carries meta.served_by:
    "proxy"   - answered from the proxy cache, the server was not contacted
    "server"  - sent on to the server and answered by it
This makes a cache hit visible both in the client output and in Wireshark.
"""
import argparse
import collections
import copy
import json
import socket
import threading
import time
from typing import Any, Dict, Optional, Tuple

# A real GPT call on the server can take several seconds.
SERVER_TIMEOUT = 30.0


# ======================================================================
# Framing and small helpers
# ======================================================================
def recv_line(sock: socket.socket, buffer: bytes) -> Tuple[Optional[bytes], bytes]:
    """
    Read ONE complete message (one line) from the socket.
    Same contract as server.recv_line().

    Args:
        sock: the socket to read from.
        buffer: bytes left over from the previous call (b"" the first time).
    Returns:
        (line, leftover):
        line     - one message without the "\\n", or None if the other side
                   closed the connection first.
        leftover - bytes already received that belong to the next message.
    """
    while b"\n" not in buffer:
        chunk = sock.recv(4096)
        if not chunk:
            return None, buffer
        buffer += chunk
    line, leftover = buffer.split(b"\n", 1)
    return line, leftover


def send_json(sock: socket.socket, message: Dict[str, Any]) -> None:
    """
    Send one message: the object as JSON, followed by "\\n".

    Args:
        sock: the socket to write to.
        message: the dict to send.
    """
    sock.sendall((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))


def make_error(message: str) -> Dict[str, Any]:
    """
    Build an error that the proxy itself produces (the server never saw
    the request).

    Args:
        message: what went wrong.
    Returns:
        {"ok": False, "error": message, "meta": {"served_by": "proxy"}}
    """
    return {"ok": False, "error": message, "meta": {"served_by": "proxy"}}


def _elapsed_ms(started: float) -> int:
    """
    Args:
        started: a time.time() value taken earlier.
    Returns:
        How many whole milliseconds have passed since then.
    """
    return int((time.time() - started) * 1000)


# ======================================================================
# Cache
# ======================================================================
def cache_key(request: Dict[str, Any]) -> str:
    """
    Build the cache key of a request.

    Two requests are "the same request" when they have the same mode and the
    same data. Decisions (documented in protocol.md):
        * options are NOT in the key: options.cache only says whether the cache
          may be used, it does not change the answer itself.
        * sort_keys=True, so {"a":1,"b":2} and {"b":2,"a":1} give the same key.
        * The expression text is not normalised: "1+2" and "1 + 2" are
          different keys. Removing spaces is not safe in general ("1 2" is a
          syntax error but "12" is a number), and a second miss only costs one
          extra round trip to the server.
    Whether options.cache == false skips the cache is decided in
    _cache_allowed(), not here.

    Args:
        request: the parsed request dict.
    Returns:
        A JSON string made of mode and data only.
    """
    return json.dumps({"mode": request.get("mode"), "data": request.get("data")},
                      sort_keys=True, ensure_ascii=False, separators=(",", ":"))


class ProxyCache:
    """
    LRU cache of responses, keyed by cache_key().

    How LRU works here: an OrderedDict keeps the keys in usage order. get()
    moves a key to the end (most recently used); put() adds at the end and,
    when the cache is over capacity, removes the FIRST key, which is the one
    used least recently. Both operations are O(1).

    Why LRU: a request that was asked recently is likely to be asked again,
    and LRU needs no bookkeeping beyond the order of the dict.

    Several client threads share one cache, so every access takes the lock.
    Values are deep-copied in and out, so a caller that edits the returned
    response (e.g. to set meta.served_by) cannot change what is stored.
    """

    def __init__(self, capacity: int):
        """
        Args:
            capacity: the maximum number of responses to keep (0 = no caching).
        """
        self.capacity = capacity
        self.hits = 0
        self.misses = 0
        self._lock = threading.Lock()
        self._entries: "collections.OrderedDict[str, Dict[str, Any]]" = collections.OrderedDict()

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        """
        Look up a key, count a hit or a miss, and mark the key as used just now.

        Args:
            key: a cache_key() string.
        Returns:
            A copy of the stored response, or None if the key is not cached.
        """
        with self._lock:
            if key not in self._entries:
                self.misses += 1
                return None
            self._entries.move_to_end(key)
            self.hits += 1
            return copy.deepcopy(self._entries[key])

    def put(self, key: str, response: Dict[str, Any]) -> None:
        """
        Store a copy of a response. If the cache becomes too big, drop the
        least recently used entry.

        Args:
            key:      a cache_key() string.
            response: the server's response to remember.
        """
        if self.capacity <= 0:
            return
        with self._lock:
            self._entries[key] = copy.deepcopy(response)
            self._entries.move_to_end(key)
            if len(self._entries) > self.capacity:
                self._entries.popitem(last=False)

    def __len__(self) -> int:
        """Return how many responses are stored right now."""
        return len(self._entries)


# ======================================================================
# Connection to the real server
# ======================================================================
class ServerConnection:
    """
    ONE persistent TCP connection from the proxy to the server. It is opened
    on the first cache miss of a client and kept for that client's whole
    session.

    Why persistent: a new connection per request would cost a 3-way
    handshake and a FIN exchange for every miss (easy to see in Wireshark).
    With one connection per client, all misses of that client travel on one
    TCP stream, just like the client-to-proxy side.

    If the server was restarted, the old connection is dead. The first send
    or recv on it fails, so we reconnect ONCE and send again. Sending again
    is safe because calc and gpt requests do not change anything on the
    server. If the new connection fails too, the server is really down.
    """

    def __init__(self, host: str, port: int, timeout: float = SERVER_TIMEOUT):
        """
        Only stores the settings. The connection is opened on the first forward().

        Args:
            host, port: the server's address.
            timeout:    seconds to wait for the server before giving up.
        """
        self.host = host
        self.port = port
        self.timeout = timeout
        self.sock: Optional[socket.socket] = None
        self.buffer = b""
        self.last_error = ""

    def _send_and_receive(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """
        Open the connection if it is not open yet, send one request and wait
        for its one response.

        Args:
            request: the request dict to send.
        Returns:
            The server's response dict.
        Raises:
            OSError / ValueError if the connection fails or the answer is not JSON.
        """
        if self.sock is None:
            self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
            self.buffer = b""
        send_json(self.sock, request)
        line, self.buffer = recv_line(self.sock, self.buffer)
        if line is None:
            raise ConnectionError("server closed the connection")
        return json.loads(line.decode("utf-8"))

    def forward(self, request: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """
        Send a request to the server and return its response.

            try at most twice:
                was_open = is a connection from an earlier request already open?
                send the request and wait for the answer -> on success return it
                if the server did not answer in time:
                    give up now (trying again would double the wait)
                if any other error (refused, reset, closed, bad JSON):
                    close the connection
                    if it was a NEW connection: the server is down -> give up
                    if it was an OLD one: it may be stale after a server
                    restart -> try once more on a new connection

        Args:
            request: the request dict to send.
        Returns:
            The server's response, or None if the server is unavailable.
            The reason is kept in self.last_error.
        """
        for _attempt in range(2):
            was_open = self.sock is not None
            try:
                return self._send_and_receive(request)
            except socket.timeout:
                self.close()
                self.last_error = f"no response within {self.timeout:.0f} seconds"
                return None
            except (OSError, ValueError) as error:
                self.close()
                self.last_error = str(error) or type(error).__name__
                if not was_open:
                    return None
        return None

    def close(self) -> None:
        """Close the connection, if one is open. Safe to call more than once."""
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None
        self.buffer = b""


# ======================================================================
# Answering one request
# ======================================================================
def _parse_request(line: bytes) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """
    Parse one line from the client. Garbage is answered by the proxy itself,
    because sending it to the server would only waste a round trip.

    Args:
        line: one message, without the "\\n".
    Returns:
        (request, None) if the line is a JSON object,
        (None, error_response) otherwise.
    """
    try:
        request = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        return None, make_error(f"Malformed JSON: {error}")
    if not isinstance(request, dict):
        return None, make_error("Bad request: expected a JSON object")
    return request, None


def _cache_allowed(request: Dict[str, Any]) -> bool:
    """
    Args:
        request: the parsed request dict.
    Returns:
        False only if the request says options.cache = false.
    """
    options = request.get("options")
    return not isinstance(options, dict) or bool(options.get("cache", True))


def _mark_as_cache_hit(response: Dict[str, Any], started: float) -> Dict[str, Any]:
    """
    Set the meta fields of an answer that comes from the proxy cache.

    Args:
        response: a copy of the cached response.
        started:  when the proxy received the request.
    Returns:
        The same response with from_cache=true, served_by="proxy" and took_ms.
    """
    meta = response.setdefault("meta", {})
    meta["from_cache"] = True
    meta["served_by"] = "proxy"
    meta["took_ms"] = _elapsed_ms(started)
    return response


def _mark_as_from_server(response: Any) -> Any:
    """
    Add served_by="server" to the meta of a response that came from the server.

    Args:
        response: whatever the server sent (normally a dict).
    Returns:
        The same response, with meta.served_by set if it is a dict.
    """
    if isinstance(response, dict):
        meta = response.get("meta") if isinstance(response.get("meta"), dict) else {}
        meta["served_by"] = "server"
        response["meta"] = meta
    return response


def _answer_request(request: Dict[str, Any], cache: ProxyCache,
                    server: ServerConnection, started: float) -> Dict[str, Any]:
    """
    Decide how to answer one request: from the cache, or from the server.

        use_cache = the request did not say options.cache = false
        if use_cache and the key is in the cache:
            HIT  -> answer from the cache, the server is not contacted
        else:
            MISS -> send the request to the server
                server unavailable -> error from the proxy
                                      (cached requests keep working)
                ok=true and use_cache -> store the response
                ok=false              -> do not store: the server may be fixed,
                                         or the request corrected
                answer with served_by = "server"

    Args:
        request: the parsed request dict.
        cache:   the proxy's shared cache.
        server:  this client's connection to the server.
        started: when the proxy received the request.
    Returns:
        The response dict to send to the client.
    """
    use_cache = _cache_allowed(request)
    key = cache_key(request)

    if use_cache:
        cached = cache.get(key)
        if cached is not None:
            print(f"[proxy] HIT  {key}  (hits={cache.hits}, misses={cache.misses})")
            return _mark_as_cache_hit(cached, started)

    response = server.forward(request)
    if response is None:
        print(f"[proxy] MISS {key}  -> server unavailable: {server.last_error}")
        return make_error(f"Server unavailable: {server.last_error}")

    if use_cache and isinstance(response, dict) and response.get("ok") is True:
        cache.put(key, response)
    print(f"[proxy] MISS {key}  -> server  (hits={cache.hits}, misses={cache.misses})")
    return _mark_as_from_server(response)


# ======================================================================
# Per-client loop
# ======================================================================
def handle_client(conn: socket.socket, addr, cache: ProxyCache,
                  server_host: str, server_port: int) -> None:
    """
    Serve ONE client connection: read a request, send its one response, and
    repeat until the client disconnects. Each client gets its own connection
    to the server, closed when the client leaves.

    Args:
        conn:        the connected client socket.
        addr:        the client's (ip, port), used in log lines.
        cache:       the proxy's shared cache.
        server_host, server_port: where the real server listens.
    """
    print(f"[proxy] + connection from {addr}")
    server = ServerConnection(server_host, server_port)
    buffer = b""
    with conn:
        try:
            while True:
                line, buffer = recv_line(conn, buffer)
                if line is None:
                    if buffer:
                        print(f"[proxy] ! {addr} disconnected mid-message ({len(buffer)} trailing bytes)")
                    break
                started = time.time()

                request, error_response = _parse_request(line)
                if error_response is not None:
                    send_json(conn, error_response)
                    continue
                send_json(conn, _answer_request(request, cache, server, started))
        except OSError as error:
            print(f"[proxy] ! socket error with {addr}: {error}")
        finally:
            server.close()
    print(f"[proxy] - connection from {addr} closed  (hits={cache.hits}, misses={cache.misses})")


# ======================================================================
# Accept loop
# ======================================================================
def serve(listen_host: str, listen_port: int, server_host: str, server_port: int,
          cache_size: int) -> None:
    """
    Listen for clients and serve each one in its own thread, until Ctrl+C.

    Args:
        listen_host, listen_port: the address the proxy listens on.
        server_host, server_port: the address of the real server.
        cache_size:               how many responses the shared cache keeps.
    """
    cache = ProxyCache(cache_size)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((listen_host, listen_port))
        listener.listen(16)
        print(f"[proxy] {listen_host}:{listen_port} -> {server_host}:{server_port} (cache size={cache_size})")
        try:
            while True:
                conn, addr = listener.accept()
                threading.Thread(target=handle_client,
                                 args=(conn, addr, cache, server_host, server_port),
                                 daemon=True).start()
        except KeyboardInterrupt:
            print(f"\n[proxy] shutting down (hits={cache.hits}, misses={cache.misses})")


def main() -> None:
    """Read the command-line arguments and start the proxy."""
    parser = argparse.ArgumentParser(description="EX2 caching proxy")
    parser.add_argument("--listen-host", default="127.0.0.1")
    parser.add_argument("--listen-port", type=int, default=5554)
    parser.add_argument("--server-host", default="127.0.0.1")
    parser.add_argument("--server-port", type=int, default=5555)
    parser.add_argument("--cache-size", type=int, default=64)
    args = parser.parse_args()
    serve(args.listen_host, args.listen_port, args.server_host, args.server_port, args.cache_size)


if __name__ == "__main__":
    main()
