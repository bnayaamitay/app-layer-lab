# tests/test_proxy.py
"""
Tests for proxy.py.

Socket tests put the proxy in front of a small FAKE server that counts how
many requests actually reach it and can be shut down on demand. That is how
we prove "a cache hit does not contact the server" (scenario 2) and
"cached requests still work when the server is down" (scenario 3).

Run (from the project root):
    python -m pytest tests/
"""
import json
import os
import socket
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import client  # noqa: E402
import proxy   # noqa: E402

HOST = "127.0.0.1"


# ---------------------------------------------------------------- helpers ---
def free_port() -> int:
    """Return a TCP port that nothing is listening on right now."""
    with socket.socket() as s:
        s.bind((HOST, 0))
        return s.getsockname()[1]


class FakeServer:
    """Speaks our protocol. Answers calc with the expression as the result,
    or with an error when the expression is "bad". Counts requests."""

    def __init__(self):
        self.port = free_port()
        self.requests = 0
        self._conns = []
        self._srv = socket.socket()
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind((HOST, self.port))
        self._srv.listen(8)
        threading.Thread(target=self._accept_loop, daemon=True).start()

    def _accept_loop(self):
        """Accept connections and serve each one in its own thread."""
        while True:
            try:
                conn, _ = self._srv.accept()
            except OSError:
                return
            self._conns.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        """Answer every request on one connection until it closes."""
        buf = b""
        try:
            while True:
                line, buf = client.recv_line(conn, buf)
                if line is None:
                    return
                self.requests += 1
                req = json.loads(line)
                expr = req["data"].get("expr")
                if expr == "bad":
                    resp = {"ok": False, "error": "Bad expression"}
                else:
                    resp = {"ok": True, "result": expr,
                            "meta": {"from_cache": False, "took_ms": 0}}
                conn.sendall((json.dumps(resp) + "\n").encode())
        except OSError:
            return

    def stop(self):
        """Simulate shutting the server down: no listener, all connections cut."""
        self._srv.close()
        for c in self._conns:
            try:
                c.shutdown(socket.SHUT_RDWR)
                c.close()
            except OSError:
                pass


def start_proxy(server_port: int, cache_size: int = 16) -> int:
    """Start a real proxy in front of `server_port`; return the port it listens on."""
    port = free_port()
    threading.Thread(target=proxy.serve, args=(HOST, port, HOST, server_port, cache_size),
                     daemon=True).start()
    for _ in range(50):  # wait until the proxy is listening
        try:
            socket.create_connection((HOST, port), timeout=0.1).close()
            return port
        except OSError:
            time.sleep(0.02)
    raise RuntimeError("proxy did not start")


# ---------------------------------------------------------------- cache_key -
def test_cache_key_ignores_key_order():
    a = {"mode": "calc", "data": {"expr": "1+2"}}
    b = {"data": {"expr": "1+2"}, "mode": "calc"}
    assert proxy.cache_key(a) == proxy.cache_key(b)


def test_cache_key_ignores_options():
    a = {"mode": "calc", "data": {"expr": "1+2"}, "options": {"cache": True}}
    b = {"mode": "calc", "data": {"expr": "1+2"}}
    assert proxy.cache_key(a) == proxy.cache_key(b)


def test_cache_key_differs_by_mode_and_data():
    keys = {
        proxy.cache_key({"mode": "calc", "data": {"expr": "1+2"}}),
        proxy.cache_key({"mode": "calc", "data": {"expr": "1+3"}}),
        proxy.cache_key({"mode": "gpt", "data": {"expr": "1+2"}}),
    }
    assert len(keys) == 3


# --------------------------------------------------------------- ProxyCache -
def test_cache_counts_hits_and_misses():
    c = proxy.ProxyCache(4)
    assert c.get("k") is None
    c.put("k", {"ok": True, "result": 1})
    assert c.get("k") == {"ok": True, "result": 1}
    assert (c.hits, c.misses) == (1, 1)


def test_cache_evicts_least_recently_used():
    c = proxy.ProxyCache(2)
    c.put("a", {"r": 1})
    c.put("b", {"r": 2})
    c.get("a")             # "a" is now the most recently used
    c.put("c", {"r": 3})   # so "b" is the one evicted
    assert c.get("b") is None
    assert c.get("a") is not None and c.get("c") is not None


def test_cache_returns_a_copy_that_callers_cannot_corrupt():
    c = proxy.ProxyCache(2)
    c.put("k", {"ok": True, "meta": {"from_cache": False}})
    c.get("k")["meta"]["from_cache"] = "changed"
    assert c.get("k")["meta"]["from_cache"] is False


# ------------------------------------------------------- proxy over sockets -
def test_miss_then_hit_and_hit_does_not_contact_server():
    srv = FakeServer()
    port = start_proxy(srv.port)
    with client.Connection(HOST, port) as c:
        r1 = c.request(client.build_calc_request("1+2"))
        r2 = c.request(client.build_calc_request("1+2"))
        r3 = c.request(client.build_calc_request("2+2"))
    assert r1["ok"] and r1["meta"]["served_by"] == "server" and r1["meta"]["from_cache"] is False
    assert r2["ok"] and r2["meta"]["served_by"] == "proxy" and r2["meta"]["from_cache"] is True
    assert r2["result"] == r1["result"]
    assert r3["meta"]["served_by"] == "server"
    assert srv.requests == 2          # the repeated request never reached the server


def test_cache_is_shared_between_client_connections():
    srv = FakeServer()
    port = start_proxy(srv.port)
    with client.Connection(HOST, port) as c:
        c.request(client.build_calc_request("5*5"))
    with client.Connection(HOST, port) as c:
        r = c.request(client.build_calc_request("5*5"))
    assert r["meta"]["served_by"] == "proxy" and srv.requests == 1


def test_cache_false_always_goes_to_server_and_is_not_stored():
    srv = FakeServer()
    port = start_proxy(srv.port)
    with client.Connection(HOST, port) as c:
        c.request(client.build_calc_request("7", use_cache=False))
        r = c.request(client.build_calc_request("7", use_cache=False))
        after = c.request(client.build_calc_request("7"))
    assert r["meta"]["served_by"] == "server"
    assert after["meta"]["served_by"] == "server"   # nothing was stored
    assert srv.requests == 3


def test_error_responses_are_not_cached():
    srv = FakeServer()
    port = start_proxy(srv.port)
    with client.Connection(HOST, port) as c:
        e1 = c.request(client.build_calc_request("bad"))
        e2 = c.request(client.build_calc_request("bad"))
    assert e1["ok"] is False and e2["ok"] is False
    assert srv.requests == 2


def test_malformed_json_is_answered_by_proxy_and_connection_stays_open():
    srv = FakeServer()
    port = start_proxy(srv.port)
    with client.Connection(HOST, port) as c:
        c.sock.sendall(b"{not json\n")
        line, c.buf = client.recv_line(c.sock, c.buf)
        ok = c.request(client.build_calc_request("3"))
    assert json.loads(line)["ok"] is False
    assert ok["ok"] is True
    assert srv.requests == 1          # the garbage never reached the server


def test_server_down_cached_still_served_uncached_gets_error():
    """Scenario 3: the cache keeps working, a miss gets a clean error."""
    srv = FakeServer()
    port = start_proxy(srv.port)
    with client.Connection(HOST, port) as c:
        c.request(client.build_calc_request("1+1"))
        srv.stop()
        cached = c.request(client.build_calc_request("1+1"))
        missed = c.request(client.build_calc_request("9+9"))
        again = c.request(client.build_calc_request("1+1"))   # connection still alive
    assert cached["ok"] is True and cached["meta"]["served_by"] == "proxy"
    assert missed is not None and missed["ok"] is False and missed["error"]
    assert again["ok"] is True


def test_server_restart_is_picked_up_on_next_miss():
    """The persistent upstream connection breaks when the server restarts;
    the proxy must reconnect instead of failing forever."""
    srv = FakeServer()
    port = start_proxy(srv.port)
    with client.Connection(HOST, port) as c:
        c.request(client.build_calc_request("1"))
        for conn in srv._conns:           # cut the upstream connection only
            conn.shutdown(socket.SHUT_RDWR)
            conn.close()
        r = c.request(client.build_calc_request("2"))
    assert r["ok"] is True and r["result"] == "2"
