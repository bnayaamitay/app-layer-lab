# framing.py
"""
EX2 - Message framing, shared by the server, the proxy and the client.

TCP delivers a stream of bytes, not messages: one send() on one side can
arrive as several recv() calls on the other side, and several short messages
can arrive in one recv(). Our protocol (protocol.md) marks the end of every
message with "\\n":

    one message = ONE JSON object on ONE line, UTF-8, followed by "\\n"

json.dumps never writes a raw newline (a newline inside a string becomes the
two characters backslash and n), so "\\n" cannot appear inside a message.

The skeleton had its own copy of recv_line() in server.py, client.py and
proxy.py, all with the same contract. Keeping ONE copy here means a fix is
made once and the three programs can never frame messages differently.
"""
import json
import socket
from typing import Any, Dict, Optional, Tuple

# A message longer than this is refused. Our longest messages are GPT answers
# of a few KB, so 1 MiB leaves plenty of room, and a peer that sends bytes
# without ever sending "\n" cannot make the buffer grow until memory runs out.
MAX_MESSAGE_BYTES = 1024 * 1024


class MessageTooLong(Exception):
    """The other side sent more than MAX_MESSAGE_BYTES without a "\\n"."""


def send_json(sock: socket.socket, message: Dict[str, Any]) -> None:
    """
    Send one message: the object as JSON, followed by "\\n".

    Args:
        sock:    the socket to write to.
        message: the dict to send.
    """
    sock.sendall((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))


def recv_line(sock: socket.socket, buffer: bytes) -> Tuple[Optional[bytes], bytes]:
    """
    Read ONE complete message (one line) from the socket.

        while there is no "\\n" in the buffer:
            read up to 4096 more bytes and add them to the buffer
            the other side closed the connection -> return None
            the buffer is too big                -> MessageTooLong
        cut at the first "\\n": before it is the message,
        after it is the start of the NEXT message (leftover)

    Args:
        sock:   the socket to read from.
        buffer: bytes left over from the previous call (b"" the first time).
    Returns:
        (line, leftover):
        line     - one message without the "\\n" at the end, or None if the
                   other side closed the connection before a full message came.
        leftover - bytes already received that belong to the NEXT message.
                   Pass them back in as `buffer` on the next call.
    Raises:
        MessageTooLong: more than MAX_MESSAGE_BYTES arrived without a "\\n".
    """
    while b"\n" not in buffer:
        if len(buffer) > MAX_MESSAGE_BYTES:
            raise MessageTooLong(f"message is longer than {MAX_MESSAGE_BYTES} bytes")
        chunk = sock.recv(4096)
        if not chunk:
            return None, buffer
        buffer += chunk
    line, leftover = buffer.split(b"\n", 1)
    if len(line) > MAX_MESSAGE_BYTES:
        raise MessageTooLong(f"message is longer than {MAX_MESSAGE_BYTES} bytes")
    return line, leftover
