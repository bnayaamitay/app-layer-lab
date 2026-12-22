# tests/test_framing.py
"""
Tests for framing.py (recv_line / send_json), the size limit on messages,
and the client's behaviour after a timeout.

Run (from the project root):
    python -m pytest tests/
"""
import json
import os
import socket
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import client   # noqa: E402
import framing  # noqa: E402
import server   # noqa: E402

HOST = "127.0.0.1"


# --------------------------------------------------------------- recv_line ---
def test_two_messages_in_one_recv_are_split():
    sender, receiver = socket.socketpair()
    with sender, receiver:
        sender.sendall(b'{"a": 1}\n{"b": 2}\n')
        first, leftover = framing.recv_line(receiver, b"")
        second, leftover = framing.recv_line(receiver, leftover)
    assert (first, second, leftover) == (b'{"a": 1}', b'{"b": 2}', b"")


def test_message_split_over_several_sends_is_joined():
    sender, receiver = socket.socketpair()
    with sender, receiver:
        sender.sendall(b'{"mode": "ca')
        sender.sendall(b'lc"}\n')
        line, leftover = framing.recv_line(receiver, b"")
    assert (line, leftover) == (b'{"mode": "calc"}', b"")


def test_closed_mid_message_returns_none_and_the_partial_bytes():
    sender, receiver = socket.socketpair()
    with receiver:
        sender.sendall(b'{"half')
        sender.close()
        line, leftover = framing.recv_line(receiver, b"")
    assert (line, leftover) == (None, b'{"half')


def test_too_long_message_is_refused(monkeypatch):
    monkeypatch.setattr(framing, "MAX_MESSAGE_BYTES", 100)
    sender, receiver = socket.socketpair()
    with sender, receiver:
        sender.sendall(b"x" * 500)          # no "\n" at all
        with pytest.raises(framing.MessageTooLong):
            framing.recv_line(receiver, b"")


def test_server_answers_a_too_long_message_and_closes(monkeypatch):
    monkeypatch.setattr(framing, "MAX_MESSAGE_BYTES", 100)
    client_end, server_end = socket.socketpair()
    worker = threading.Thread(target=server.handle_client,
                              args=(server_end, ("test", 0), server.LRUCache(4)), daemon=True)
    worker.start()
    with client_end:
        client_end.sendall(b"x" * 500)
        line, leftover = framing.recv_line(client_end, b"")
        response = json.loads(line)
        assert response["ok"] is False
        assert response["error"].startswith("Message too long")
        # the server closed the connection after answering
        assert framing.recv_line(client_end, leftover) == (None, b"")
    worker.join(timeout=2)


# ------------------------------------------------- client after a timeout ---
class SlowServer:
    """Answers every request, but only after `delay` seconds."""

    def __init__(self, delay: float):
        self.delay = delay
        self.listener = socket.create_server((HOST, 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        conn, _ = self.listener.accept()
        buffer = b""
        with conn:
            while True:
                try:
                    line, buffer = framing.recv_line(conn, buffer)
                except OSError:
                    return
                if line is None:
                    return
                time.sleep(self.delay)
                expr = json.loads(line)["data"]["expr"]
                try:
                    framing.send_json(conn, {"ok": True, "result": expr})
                except OSError:
                    return

    def close(self):
        self.listener.close()


def test_client_closes_the_connection_after_a_timeout():
    slow = SlowServer(delay=0.5)
    try:
        conn = client.Connection(HOST, slow.port, timeout=0.2)
        first = conn.request(client.build_calc_request("first"))
        assert first["ok"] is False and "timed out" in first["error"]
        assert conn.is_open is False

        # The late answer to "first" must NOT come back as the answer to "second".
        time.sleep(0.6)
        second = conn.request(client.build_calc_request("second"))
        assert second == {"ok": False, "error": "The connection is closed"}
        conn.close()   # safe to call again
    finally:
        slow.close()
