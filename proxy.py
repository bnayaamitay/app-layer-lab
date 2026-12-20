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
    3. on a HIT  answers the client itself - the server is never contacted,
    4. on a MISS forwards the request to the server, stores the answer, replies,
    5. keeps working (for cached requests!) when the server is down.

What was GIVEN in the skeleton:
    argument parsing, the listening socket, one thread per client connection,
    the overall shape of handle_client().

What we completed:
    recv_line()      framing - same contract as in server.py
    cache_key()      mode + data, keys sorted; options are NOT part of the key
    ProxyCache       LRU (OrderedDict) with a lock and hit / miss counters
    Upstream         ONE persistent connection to the server per client,
                     reconnecting once if the server was restarted
                     (replaces the skeleton's forward_to_server())
    handle_client()  hit / miss / server-down logic, many requests per connection

Every answer the proxy sends carries meta.served_by:
    "proxy"   - answered from the proxy cache, the server was not contacted
    "server"  - forwarded to the server and answered by it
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
UPSTREAM_TIMEOUT = 30.0


# ======================================================================
# Framing
# ======================================================================
def recv_line(sock: socket.socket, buf: bytes) -> Tuple[Optional[bytes], bytes]:
    """
    Same contract as server.recv_line(). Return (line, leftover):
        line     - ONE complete message without the trailing b"\\n",
                   or None if the peer closed the connection first.
        leftover - bytes already received that belong to the next message(s).
    """
    while b"\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            return None, buf
        buf += chunk
    line, leftover = buf.split(b"\n", 1)
    return line, leftover


def send_json(sock: socket.socket, obj: Dict[str, Any]) -> None:
    sock.sendall((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))


def make_error(message: str) -> Dict[str, Any]:
    """An error the proxy itself produces (the server never saw the request)."""
    return {"ok": False, "error": message, "meta": {"served_by": "proxy"}}


# ======================================================================
# Cache
# ======================================================================
def cache_key(request: Dict[str, Any]) -> str:
    """
    Two requests are "the same request" when they have the same mode and the
    same data. Decisions (documented in protocol.md):
        * options are NOT in the key: options.cache only says whether the cache
          may be used, it does not change the answer itself.
        * sort_keys=True, so {"a":1,"b":2} and {"b":2,"a":1} give the same key.
        * No normalisation of the expression text: "1+2" and "1 + 2" are
          different keys. Removing spaces is not safe in general ("1 2" is a
          syntax error but "12" is a number), and a second miss only costs one
          extra round trip to the server.
    Whether options.cache == false bypasses the cache is decided in
    handle_client(), not here.
    """
    return json.dumps({"mode": request.get("mode"), "data": request.get("data")},
                      sort_keys=True, ensure_ascii=False, separators=(",", ":"))


class ProxyCache:
    """
    LRU cache of responses, keyed by cache_key().

    How LRU works here: an OrderedDict keeps the keys in usage order. get()
    moves a key to the end (most recently used); put() appends at the end and,
    when the cache is over capacity, removes the FIRST key - the one that was
    used least recently. Both operations are O(1).

    Why LRU: requests that repeat recently are likely to repeat again, and
    LRU needs no extra bookkeeping beyond the order of the dict.

    Several client threads share one cache, so every access takes the lock.
    Values are deep-copied in and out, so a caller that edits the returned
    response (e.g. to set meta.served_by) cannot change what is stored.
    """

    def __init__(self, capacity: int):
        self.capacity = capacity
        self.hits = 0
        self.misses = 0
        self._lock = threading.Lock()
        self._d: "collections.OrderedDict[str, Dict[str, Any]]" = collections.OrderedDict()

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            if key not in self._d:
                self.misses += 1
                return None
            self._d.move_to_end(key)
            self.hits += 1
            return copy.deepcopy(self._d[key])

    def put(self, key: str, response: Dict[str, Any]) -> None:
        if self.capacity <= 0:
            return
        with self._lock:
            self._d[key] = copy.deepcopy(response)
            self._d.move_to_end(key)
            if len(self._d) > self.capacity:
                self._d.popitem(last=False)

    def __len__(self) -> int:
        return len(self._d)


# ======================================================================
# Upstream connection to the real server
# ======================================================================
class Upstream:
    """
    ONE persistent TCP connection from the proxy to the server, opened on the
    first cache miss of a client and kept for that client's whole session.

    Why persistent: a fresh connection per request would cost a 3-way
    handshake and a FIN exchange for every miss (easy to see in Wireshark).
    With one connection per client, all misses of that client travel on one
    TCP stream, just like the client-to-proxy side.

    If the server was restarted, the old connection is dead. The first send
    or recv on it fails, so we reconnect ONCE and resend. Resending is safe
    because calc and gpt requests do not change any state on the server.
    If the fresh connection fails too, the server is really down.
    """

    def __init__(self, host: str, port: int, timeout: float = UPSTREAM_TIMEOUT):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.sock: Optional[socket.socket] = None
        self.buf = b""
        self.last_error = ""

    def _exchange(self, request: Dict[str, Any]) -> Dict[str, Any]:
        if self.sock is None:
            self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
            self.buf = b""
        send_json(self.sock, request)
        line, self.buf = recv_line(self.sock, self.buf)
        if line is None:
            raise ConnectionError("server closed the connection")
        return json.loads(line.decode("utf-8"))

    def request(self, request: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Return the server's response, or None if the server is unavailable
        (the reason is kept in self.last_error)."""
        for _ in range(2):
            reused = self.sock is not None
            try:
                return self._exchange(request)
            except socket.timeout:
                # The server is up but too slow. Retrying would double the wait.
                self.close()
                self.last_error = f"no response within {self.timeout:.0f} seconds"
                return None
            except (OSError, ValueError) as e:  # refused / reset / closed / bad JSON
                self.close()
                self.last_error = str(e) or type(e).__name__
                if not reused:
                    return None  # a brand-new connection failed: server is down
        return None

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None
        self.buf = b""


# ======================================================================
# Per-client loop
# ======================================================================
def handle_client(conn: socket.socket, addr, cache: ProxyCache,
                  server_host: str, server_port: int) -> None:
    """
    Serve ONE client connection: many requests, one response each.

    For every complete line from the client:
        a. not valid JSON / not a JSON object -> the proxy answers with an error
           itself. Forwarding garbage to the server would only waste a round trip.
        b. options.cache is not false and the key is cached -> HIT: answer from
           the cache with from_cache=true, served_by="proxy". Server not contacted.
        c. otherwise -> MISS: forward to the server on the persistent upstream
           connection.
             - server unavailable -> clean error to the client, the client
               connection stays open (cached requests keep working)
             - ok=true and caching allowed -> store, then answer
             - ok=false -> answer but do not store (the server may be fixed, or
               the request corrected; errors are cheap to recompute anyway)
    """
    print(f"[proxy] + connection from {addr}")
    upstream = Upstream(server_host, server_port)
    buf = b""
    with conn:
        try:
            while True:
                line, buf = recv_line(conn, buf)
                if line is None:
                    if buf:
                        print(f"[proxy] ! {addr} disconnected mid-message ({len(buf)} trailing bytes)")
                    break
                started = time.time()

                try:
                    req = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as e:
                    send_json(conn, make_error(f"Malformed JSON: {e}"))
                    continue
                if not isinstance(req, dict):
                    send_json(conn, make_error("Bad request: expected a JSON object"))
                    continue

                options = req.get("options")
                use_cache = not isinstance(options, dict) or bool(options.get("cache", True))
                key = cache_key(req)

                # --- HIT ---------------------------------------------------
                if use_cache:
                    cached = cache.get(key)
                    if cached is not None:
                        meta = cached.setdefault("meta", {})
                        meta["from_cache"] = True
                        meta["served_by"] = "proxy"
                        meta["took_ms"] = int((time.time() - started) * 1000)
                        print(f"[proxy] HIT  {key}  (hits={cache.hits}, misses={cache.misses})")
                        send_json(conn, cached)
                        continue

                # --- MISS --------------------------------------------------
                resp = upstream.request(req)
                if resp is None:
                    print(f"[proxy] MISS {key}  -> server unavailable: {upstream.last_error}")
                    send_json(conn, make_error(f"Server unavailable: {upstream.last_error}"))
                    continue

                if use_cache and isinstance(resp, dict) and resp.get("ok") is True:
                    cache.put(key, resp)
                print(f"[proxy] MISS {key}  -> server  (hits={cache.hits}, misses={cache.misses})")
                if isinstance(resp, dict):
                    meta = resp.get("meta") if isinstance(resp.get("meta"), dict) else {}
                    meta["served_by"] = "server"
                    resp["meta"] = meta
                send_json(conn, resp)
        except OSError as e:
            print(f"[proxy] ! socket error with {addr}: {e}")
        finally:
            upstream.close()
    print(f"[proxy] - connection from {addr} closed  (hits={cache.hits}, misses={cache.misses})")


# ======================================================================
# Accept loop (GIVEN)
# ======================================================================
def serve(listen_host: str, listen_port: int, server_host: str, server_port: int,
          cache_size: int) -> None:
    cache = ProxyCache(cache_size)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((listen_host, listen_port))
        srv.listen(16)
        print(f"[proxy] {listen_host}:{listen_port} -> {server_host}:{server_port} (cache size={cache_size})")
        try:
            while True:
                conn, addr = srv.accept()
                threading.Thread(target=handle_client,
                                 args=(conn, addr, cache, server_host, server_port),
                                 daemon=True).start()
        except KeyboardInterrupt:
            print(f"\n[proxy] shutting down (hits={cache.hits}, misses={cache.misses})")


def main() -> None:
    ap = argparse.ArgumentParser(description="EX2 caching proxy")
    ap.add_argument("--listen-host", default="127.0.0.1")
    ap.add_argument("--listen-port", type=int, default=5554)
    ap.add_argument("--server-host", default="127.0.0.1")
    ap.add_argument("--server-port", type=int, default=5555)
    ap.add_argument("--cache-size", type=int, default=64)
    args = ap.parse_args()
    serve(args.listen_host, args.listen_port, args.server_host, args.server_port, args.cache_size)


if __name__ == "__main__":
    main()
