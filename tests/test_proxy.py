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
    with socket.socket() as probe:
        probe.bind((HOST, 0))
        return probe.getsockname()[1]


class FakeServer:
    """Speaks our protocol. Answers calc with the expression as the result,
    or with an error when the expression is "bad". Counts requests."""

    def __init__(self):
        self.port = free_port()
        self.requests = 0
        self._conns = []
        self._listener = socket.socket()
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind((HOST, self.port))
        self._listener.listen(8)
        threading.Thread(target=self._accept_loop, daemon=True).start()

    def _accept_loop(self):
        """Accept connections and serve each one in its own thread."""
        while True:
            try:
                conn, _ = self._listener.accept()
            except OSError:
                return
            self._conns.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        """Answer every request on one connection until it closes."""
        buffer = b""
        try:
            while True:
                line, buffer = client.recv_line(conn, buffer)
                if line is None:
                    return
                self.requests += 1
                request = json.loads(line)
                expr = request["data"].get("expr")
                if expr == "bad":
                    response = {"ok": False, "error": "Bad expression"}
                else:
                    response = {"ok": True, "result": expr,
                            "meta": {"from_cache": False, "took_ms": 0}}
                conn.sendall((json.dumps(response) + "\n").encode())
        except OSError:
            return

    def stop(self):
        """Simulate shutting the server down: no listener, all connections cut."""
        self._listener.close()
        for conn in self._conns:
            try:
                conn.shutdown(socket.SHUT_RDWR)
                conn.close()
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
    request_a = {"mode": "calc", "data": {"expr": "1+2"}}
    request_b = {"data": {"expr": "1+2"}, "mode": "calc"}
    assert proxy.cache_key(request_a) == proxy.cache_key(request_b)


def test_cache_key_ignores_options():
    request_a = {"mode": "calc", "data": {"expr": "1+2"}, "options": {"cache": True}}
    request_b = {"mode": "calc", "data": {"expr": "1+2"}}
    assert proxy.cache_key(request_a) == proxy.cache_key(request_b)


def test_cache_key_differs_by_mode_and_data():
    keys = {
        proxy.cache_key({"mode": "calc", "data": {"expr": "1+2"}}),
        proxy.cache_key({"mode": "calc", "data": {"expr": "1+3"}}),
        proxy.cache_key({"mode": "gpt", "data": {"expr": "1+2"}}),
    }
    assert len(keys) == 3


# --------------------------------------------------------------- ProxyCache -
def test_cache_counts_hits_and_misses():
    cache = proxy.ProxyCache(4)
    assert cache.get("k") is None
    cache.put("k", {"ok": True, "result": 1})
    assert cache.get("k") == {"ok": True, "result": 1}
    assert (cache.hits, cache.misses) == (1, 1)


def test_cache_evicts_least_recently_used():
    cache = proxy.ProxyCache(2)
    cache.put("a", {"r": 1})
    cache.put("b", {"r": 2})
    cache.get("a")             # "a" is now the most recently used
    cache.put("c", {"r": 3})   # so "b" is the one evicted
    assert cache.get("b") is None
    assert cache.get("a") is not None and cache.get("c") is not None


def test_cache_returns_a_copy_that_callers_cannot_corrupt():
    cache = proxy.ProxyCache(2)
    cache.put("k", {"ok": True, "meta": {"from_cache": False}})
    cache.get("k")["meta"]["from_cache"] = "changed"
    assert cache.get("k")["meta"]["from_cache"] is False


# ------------------------------------------------------- proxy over sockets -
def test_miss_then_hit_and_hit_does_not_contact_server():
    fake_server = FakeServer()
    port = start_proxy(fake_server.port)
    with client.Connection(HOST, port) as connection:
        first = connection.request(client.build_calc_request("1+2"))
        repeated = connection.request(client.build_calc_request("1+2"))
        different = connection.request(client.build_calc_request("2+2"))
    assert first["ok"] and first["meta"]["served_by"] == "server" and first["meta"]["from_cache"] is False
    assert repeated["ok"] and repeated["meta"]["served_by"] == "proxy" and repeated["meta"]["from_cache"] is True
    assert repeated["result"] == first["result"]
    assert different["meta"]["served_by"] == "server"
    assert fake_server.requests == 2          # the repeated request never reached the server


def test_cache_is_shared_between_client_connections():
    fake_server = FakeServer()
    port = start_proxy(fake_server.port)
    with client.Connection(HOST, port) as connection:
        connection.request(client.build_calc_request("5*5"))
    with client.Connection(HOST, port) as connection:
        response = connection.request(client.build_calc_request("5*5"))
    assert response["meta"]["served_by"] == "proxy" and fake_server.requests == 1


def test_cache_false_always_goes_to_server_and_is_not_stored():
    fake_server = FakeServer()
    port = start_proxy(fake_server.port)
    with client.Connection(HOST, port) as connection:
        connection.request(client.build_calc_request("7", use_cache=False))
        response = connection.request(client.build_calc_request("7", use_cache=False))
        after = connection.request(client.build_calc_request("7"))
    assert response["meta"]["served_by"] == "server"
    assert after["meta"]["served_by"] == "server"   # nothing was stored
    assert fake_server.requests == 3


def test_error_responses_are_not_cached():
    fake_server = FakeServer()
    port = start_proxy(fake_server.port)
    with client.Connection(HOST, port) as connection:
        first_error = connection.request(client.build_calc_request("bad"))
        second_error = connection.request(client.build_calc_request("bad"))
    assert first_error["ok"] is False and second_error["ok"] is False
    assert fake_server.requests == 2


def test_malformed_json_is_answered_by_proxy_and_connection_stays_open():
    fake_server = FakeServer()
    port = start_proxy(fake_server.port)
    with client.Connection(HOST, port) as connection:
        connection.sock.sendall(b"{not json\n")
        line, connection.buffer = client.recv_line(connection.sock, connection.buffer)
        valid_response = connection.request(client.build_calc_request("3"))
    assert json.loads(line)["ok"] is False
    assert valid_response["ok"] is True
    assert fake_server.requests == 1          # the garbage never reached the server


def test_server_down_cached_still_served_uncached_gets_error():
    """Scenario 3: the cache keeps working, a miss gets a clean error."""
    fake_server = FakeServer()
    port = start_proxy(fake_server.port)
    with client.Connection(HOST, port) as connection:
        connection.request(client.build_calc_request("1+1"))
        fake_server.stop()
        cached = connection.request(client.build_calc_request("1+1"))
        missed = connection.request(client.build_calc_request("9+9"))
        again = connection.request(client.build_calc_request("1+1"))   # connection still alive
    assert cached["ok"] is True and cached["meta"]["served_by"] == "proxy"
    assert missed is not None and missed["ok"] is False and missed["error"]
    assert again["ok"] is True


def test_server_restart_is_picked_up_on_next_miss():
    """The persistent upstream connection breaks when the server restarts;
    the proxy must reconnect instead of failing forever."""
    fake_server = FakeServer()
    port = start_proxy(fake_server.port)
    with client.Connection(HOST, port) as connection:
        connection.request(client.build_calc_request("1"))
        for conn in fake_server._conns:           # cut the upstream connection only
            conn.shutdown(socket.SHUT_RDWR)
            conn.close()
        response = connection.request(client.build_calc_request("2"))
    assert response["ok"] is True and response["result"] == "2"
