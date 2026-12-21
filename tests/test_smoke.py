# tests/test_smoke.py
"""
Smoke tests for EX2: start the server and the proxy in background threads and
talk to them with the client's own helpers.

Run (from the project root):
    python -m pytest tests/          # pip install pytest
or
    python tests/test_smoke.py

The tests FAIL until you complete the TODOs - use them as a checklist, not as
proof of correctness (they do not cover everything the assignment asks for).
If you renamed things in client.py, update the imports / calls below.
Scenario 3 (server shut down, proxy still answers from cache) is not covered
here - it needs a real shutdown; do it by hand and capture it with Wireshark.
"""
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import client   # noqa: E402
import proxy    # noqa: E402
import server   # noqa: E402

HOST = "127.0.0.1"
SERVER_PORT = 5599
PROXY_PORT = 5598

_started = False


def _start_system_once() -> None:
    """Start server + proxy once per test session (daemon threads)."""
    global _started
    if _started:
        return
    threading.Thread(target=server.serve, args=(HOST, SERVER_PORT, 16), daemon=True).start()
    threading.Thread(target=proxy.serve, args=(HOST, PROXY_PORT, HOST, SERVER_PORT, 16),
                     daemon=True).start()
    time.sleep(0.4)
    _started = True


# ---------------------------------------------------------------- server ----
def test_calc_arithmetic_direct():
    _start_system_once()
    with client.Connection(HOST, SERVER_PORT) as connection:
        response = connection.request(client.build_calc_request("1+2*3"))
    assert response is not None and response["ok"] is True
    assert abs(response["result"] - 7) < 1e-9


def test_persistent_connection_and_server_cache():
    """Two requests on the SAME socket; the second one must be a server cache hit."""
    _start_system_once()
    with client.Connection(HOST, SERVER_PORT) as connection:
        first = connection.request(client.build_calc_request("sin(0)"))
        repeated = connection.request(client.build_calc_request("sin(0)"))
        different = connection.request(client.build_calc_request("cos(0)"))
    assert first["ok"] and abs(first["result"]) < 1e-9
    assert repeated["ok"] and repeated["meta"]["from_cache"] is True
    assert different["ok"] and abs(different["result"] - 1.0) < 1e-9


def test_boolean_expression():
    """Booleans travel as JSON true / false (see protocol.md), over a real socket."""
    _start_system_once()
    with client.Connection(HOST, SERVER_PORT) as connection:
        response = connection.request(client.build_calc_request("1 < 2 and not (3 > 4)"))
        false_response = connection.request(client.build_calc_request("1 < 2 < 1"))
    assert response["ok"] is True and response["result"] is True
    assert false_response["ok"] is True and false_response["result"] is False


def test_gpt_stub():
    _start_system_once()
    with client.Connection(HOST, SERVER_PORT) as connection:
        response = connection.request(client.build_gpt_request("Summarize Newton in 3 bullet points"))
    assert response["ok"] is True and isinstance(response["result"], str) and response["result"]


def test_bad_requests_get_error_responses():
    _start_system_once()
    with client.Connection(HOST, SERVER_PORT) as connection:
        unknown = connection.request({"mode": "banana", "data": {}})
        bad_expr = connection.request(client.build_calc_request("import os"))
        missing = connection.request({"mode": "calc", "data": {}})
    for response in (unknown, bad_expr, missing):
        assert response is not None and response["ok"] is False and response["error"]


def test_malformed_json_does_not_kill_the_server():
    """Raw bytes that are not JSON. The server must answer with an error
    (and must still accept a new, valid connection afterwards)."""
    _start_system_once()
    with client.Connection(HOST, SERVER_PORT) as connection:
        connection.sock.sendall(b"{this is not json\n")
        line, connection.buffer = client.recv_line(connection.sock, connection.buffer)
    assert line is not None
    assert json.loads(line)["ok"] is False

    with client.Connection(HOST, SERVER_PORT) as connection:
        response = connection.request(client.build_calc_request("2+2"))
    assert response["ok"] and abs(response["result"] - 4) < 1e-9


# ----------------------------------------------------------------- proxy ----
def test_proxy_forwards_and_caches():
    """Same request twice through the proxy, real server behind it.
    A proxy hit is marked with meta.served_by == "proxy" (see protocol.md).
    More proxy tests (server down, LRU, options.cache=false): tests/test_proxy.py"""
    _start_system_once()
    with client.Connection(HOST, PROXY_PORT) as connection:
        first = connection.request(client.build_calc_request("sqrt(16)"))
        repeated = connection.request(client.build_calc_request("sqrt(16)"))
        different = connection.request(client.build_calc_request("sqrt(25)"))
    assert first["ok"] and abs(first["result"] - 4) < 1e-9
    assert first["meta"]["served_by"] == "server"
    assert repeated["ok"] and abs(repeated["result"] - 4) < 1e-9
    assert repeated["meta"]["served_by"] == "proxy" and repeated["meta"]["from_cache"] is True
    assert different["ok"] and abs(different["result"] - 5) < 1e-9
    assert different["meta"]["served_by"] == "server"


if __name__ == "__main__":
    for name, test_function in list(globals().items()):
        if name.startswith("test_") and callable(test_function):
            test_function()
            print(f"PASS {name}")
    print("OK")
