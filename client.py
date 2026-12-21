# client.py
"""
EX2 - JSON-over-TCP client

Two ways to use it:

  one-shot (handy for scripts and for the examples in the assignment):
      python client.py --host 127.0.0.1 --port 5555 --mode calc --expr "1+2*3"
      python client.py --host 127.0.0.1 --port 5555 --mode gpt  --prompt "count to 10"

  interactive (no --mode): a menu that sends many requests over ONE
  connection without restarting the client:
      python client.py --host 127.0.0.1 --port 5554

The client does not know (or care) whether host:port is the real server or
the proxy. That is the whole point of the proxy speaking the same protocol.

What is GIVEN (came ready in the skeleton):
    build_calc_request / build_gpt_request  - request dicts (match protocol.md!)
    PRESET_EXPRESSIONS                      - ready-made expressions for the menu
    print_response                          - pretty printer
    main                                    - argument parsing and routing

What YOU must complete (all done):
    DONE 1  recv_line()            framing, same contract as in server.py
    DONE 2  Connection.request()   send one request, wait for its ONE response
    DONE 3  Connection.close()     close the connection cleanly (FIN in Wireshark)
    DONE 4  interactive_loop()     menu: preset / typed expression / GPT prompt / quit
"""
import argparse
import json
import socket
import sys
from typing import Any, Dict, Optional, Tuple

# Ready-made expressions the user can pick from the menu.
PRESET_EXPRESSIONS = [
    "1+2*3",
    "sin(max(2, 3*4, 5) / 7) * 3",
    "sqrt(16) + 2**10 % 7",
    "1 < 2 and 3 >= 4",
    "not (pi > 3) or e < 3",
    "1 < 2 < 3",
]


# ======================================================================
# Request builders and output
# ======================================================================
def build_calc_request(expr: str, use_cache: bool = True) -> Dict[str, Any]:
    """
    Build a calc request.

    Args:
        expr:      the expression to evaluate, e.g. "1+2*3".
        use_cache: whether the server / proxy may answer from a cache.
    Returns:
        {"mode": "calc", "data": {"expr": expr}, "options": {"cache": use_cache}}
    """
    return {"mode": "calc", "data": {"expr": expr}, "options": {"cache": use_cache}}


def build_gpt_request(prompt: str, use_cache: bool = True) -> Dict[str, Any]:
    """
    Build a gpt request.

    Args:
        prompt:    the question for the model.
        use_cache: whether the server / proxy may answer from a cache.
    Returns:
        {"mode": "gpt", "data": {"prompt": prompt}, "options": {"cache": use_cache}}
    """
    return {"mode": "gpt", "data": {"prompt": prompt}, "options": {"cache": use_cache}}


def print_response(response: Optional[Dict[str, Any]]) -> None:
    """
    Print a response as indented JSON, or a note if there is none.

    Args:
        response: the response dict, or None if the connection was closed.
    """
    if response is None:
        print("!! no response (connection closed by the other side)")
        return
    print(json.dumps(response, ensure_ascii=False, indent=2))


# ======================================================================
# Framing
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


# ======================================================================
# One open connection
# ======================================================================
class Connection:
    """
    ONE TCP connection to the server or the proxy, plus the receive buffer
    that framing needs between calls. Open it once, send many requests,
    then close it. That is what "persistent connection" means.

    Can be used as `with Connection(host, port) as conn:` to close it
    automatically at the end.
    """

    def __init__(self, host: str, port: int, timeout: float = 35.0):
        """
        Open the connection.

        A real Gemini call can take many seconds. The chain of timeouts is
        Gemini 25 s < proxy->server 30 s < client 35 s, so the client always
        gets the error from the component closest to the problem.

        Args:
            host, port: the server's or the proxy's address.
            timeout:    seconds to wait for a response before giving up.
        Raises:
            ConnectionRefusedError if nothing listens on host:port.
        """
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.buffer = b""

    def request(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """
        Send one request (JSON + "\\n") and wait for its one response.

        Args:
            payload: the request dict, e.g. from build_calc_request().
        Returns:
            The response dict. Timeouts, network errors and invalid JSON are
            returned as {"ok": False, "error": ...}.
            None if the other side closed the connection before answering.
        """
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            self.sock.sendall(data)
            line, self.buffer = recv_line(self.sock, self.buffer)
        except socket.timeout:
            return {"ok": False, "error": "Request timed out waiting for server response"}
        except OSError as error:
            return {"ok": False, "error": f"Network error: {error}"}

        if line is None:
            return None

        try:
            return json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            return {"ok": False, "error": f"Invalid JSON response from server: {error}"}

    def close(self) -> None:
        """
        Close cleanly, so the other side sees a FIN (its recv returns b"").
        Safe to call more than once.
        """
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass

    def __enter__(self) -> "Connection":
        """Start of a `with` block: return the open connection."""
        return self

    def __exit__(self, *exc_info) -> None:
        """End of a `with` block: close the connection."""
        self.close()


def send_one_request(host: str, port: int, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Open a connection, send one request, and close the connection.
    Used by the one-shot mode (--mode).

    Args:
        host, port: the server's or the proxy's address.
        payload:    the request dict.
    Returns:
        The response dict, or None if the connection closed before an answer.
    """
    with Connection(host, port) as conn:
        return conn.request(payload)


# ======================================================================
# Interactive mode
# ======================================================================
MENU = """
--- EX2 client -------------------------------------------
  1) calc  - pick a preset expression
  2) calc  - type an expression (arithmetic or logical)
  3) gpt   - type a prompt
  4) toggle cache option (currently: {cache})
  q) quit
----------------------------------------------------------
> """


class UserQuit(Exception):
    """The user pressed Ctrl+C or closed the input (Ctrl+Z / Ctrl+D)."""


def ask(question: str) -> str:
    """
    Show a question and read the user's answer.

    Args:
        question: the text to show.
    Returns:
        The answer, without spaces at the start and end.
    Raises:
        UserQuit: if the user pressed Ctrl+C or the input was closed.
    """
    try:
        return input(question).strip()
    except (EOFError, KeyboardInterrupt):
        raise UserQuit()


def pick_preset() -> Optional[str]:
    """
    Show the preset expressions and let the user pick one by its number.

    Returns:
        The chosen expression, or None if the number was not valid.
    """
    for number, expr in enumerate(PRESET_EXPRESSIONS, start=1):
        print(f"  {number}) {expr}")
    answer = ask("Pick a preset number: ")
    if not answer.isdigit() or not (1 <= int(answer) <= len(PRESET_EXPRESSIONS)):
        print("Invalid preset choice.")
        return None
    return PRESET_EXPRESSIONS[int(answer) - 1]


def build_request_from_menu(choice: str, use_cache: bool) -> Optional[Dict[str, Any]]:
    """
    Ask the follow-up question for menu option 1, 2 or 3 and build the request.

    Args:
        choice:    "1" (preset), "2" (typed expression) or "3" (gpt prompt).
        use_cache: the current cache option.
    Returns:
        The request dict, or None if the choice or the answer was not valid
        (a message is printed, and the menu is shown again).
    """
    if choice == "1":
        expr = pick_preset()
        return build_calc_request(expr, use_cache) if expr else None

    if choice == "2":
        expr = ask("Expression: ")
        if not expr:
            print("Empty expression.")
            return None
        return build_calc_request(expr, use_cache)

    if choice == "3":
        prompt = ask("GPT prompt: ")
        if not prompt:
            print("Empty prompt.")
            return None
        return build_gpt_request(prompt, use_cache)

    print(f"Unknown option: {choice!r}")
    return None


def interactive_loop(conn: Connection) -> None:
    """
    Show the menu again and again, and send every request on the same open
    connection, until the user quits or the server closes the connection.

        repeat:
            show the menu and read a choice
            "q"     -> stop
            "4"     -> flip the cache option, show the menu again
            1/2/3   -> ask the follow-up question, build the request
                       send it, print the response
                       no response -> the server closed the connection -> stop

    Args:
        conn: an open Connection to the server or the proxy.
    """
    use_cache = True
    try:
        while True:
            choice = ask(MENU.format(cache=use_cache)).lower()
            if not choice:
                continue
            if choice == "q":
                return
            if choice == "4":
                use_cache = not use_cache
                print(f"Cache option set to: {use_cache}")
                continue

            payload = build_request_from_menu(choice, use_cache)
            if payload is None:
                continue

            response = conn.request(payload)
            print_response(response)
            if response is None:
                print("Server closed the connection. Exiting.")
                return
    except UserQuit:
        print("\nExiting.")


# ======================================================================
# Entry point
# ======================================================================
def build_one_shot_request(args: argparse.Namespace) -> Dict[str, Any]:
    """
    Build the request for one-shot mode from the command-line arguments.

    Args:
        args: the parsed arguments (mode, expr, prompt, no_cache).
    Returns:
        The request dict.
    Exits the program with a message if --expr or --prompt is missing.
    """
    use_cache = not args.no_cache
    if args.mode == "calc":
        if not args.expr:
            sys.exit("Missing --expr")
        return build_calc_request(args.expr, use_cache)
    if not args.prompt:
        sys.exit("Missing --prompt")
    return build_gpt_request(args.prompt, use_cache)


def main() -> None:
    """Read the command-line arguments and run one-shot or interactive mode."""
    parser = argparse.ArgumentParser(description="EX2 client (calc / gpt over JSON TCP)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=5555, help="server or proxy port")
    parser.add_argument("--mode", choices=["calc", "gpt"], help="one-shot mode; omit for the interactive menu")
    parser.add_argument("--expr", help="expression for --mode calc")
    parser.add_argument("--prompt", help="prompt for --mode gpt")
    parser.add_argument("--no-cache", action="store_true", help="send options.cache=false")
    args = parser.parse_args()

    try:
        if args.mode is None:
            with Connection(args.host, args.port) as conn:
                interactive_loop(conn)
            return
        print_response(send_one_request(args.host, args.port, build_one_shot_request(args)))
    except ConnectionRefusedError:
        sys.exit(f"Could not connect to {args.host}:{args.port} - is the server/proxy running?")


if __name__ == "__main__":
    main()
