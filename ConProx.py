#!/usr/bin/env python3
"""ConProx, a console proxy: evaluate JavaScript in the active tab of the running Firefox from a
shell or an agent, and get the result back. No marionette, no restart.

Setup: about:debugging -> This Firefox -> Load Temporary Add-on -> extension/manifest.json
(again after each Firefox restart).

  ConProx.py 'document.title'            expression, statements, or await-anything
  ConProx.py - < script.js               code from stdin
  ConProx.py --tabs                      list tabs; target one with --tab ID
  ConProx.py --world isolated '...'      extension sandbox instead of the page's JS context

Code runs in the page's own JS context whenever its CSP allows, otherwise in the extension's
sandbox, where anything handed to page code needs toPage(obj) / fnToPage(fn).
Output: the last value on stdout; console output during the command on stderr as "[level] ...".
Values persist between commands only through assignment (x = 1).
"""
import argparse
import base64
import hashlib
import json
import os
import queue
import select
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

TEST = bool(os.environ.get("CONPROX_TEST"))  # the test suite's private port, socket and timings
PORT = 9333 if TEST else 9223  # keep PORT and TOKEN in sync with extension/background.js
TOKEN = "test-token" if TEST else "4e9c59939ba253b33752c393ed673938"
SOCK = f"/tmp/ConProx{'-test' if TEST else ''}-{os.getuid()}.sock"
FIRST_CONTACT = 3 if TEST else 30  # seconds to wait for the extension to dial in
LINGER = 1.5 if TEST else 24 * 60 * 60  # seconds to stay alive after the extension is gone
GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MANIFEST = os.path.join(os.path.dirname(os.path.abspath(__file__)), "extension", "manifest.json")


def note(message):
    print(message, file=sys.stderr, flush=True)


# ---- WebSocket, server side: enough of RFC 6455 for one trusted client ----

def recv_exact(conn, n):
    data = b""
    while len(data) < n:
        chunk = conn.recv(n - len(data))
        if not chunk:
            raise ConnectionError("disconnected")
        data += chunk
    return data


def handshake(conn):
    """Read the HTTP upgrade. True only for the extension: an add-on origin that knows the token.
    A page cannot choose its Origin, so it cannot pose as the extension."""
    request = b""
    while not request.endswith(b"\r\n\r\n"):
        request += recv_exact(conn, 1)
    if not request.startswith(f"GET /{TOKEN} HTTP/1.1\r\n".encode()):
        return False
    headers = {k.strip().lower(): v.strip() for k, v in (line.split(b":", 1) for line in request.split(b"\r\n")[1:] if b":" in line)}
    if not headers.get(b"origin", b"").startswith(b"moz-extension://"):
        return False
    accept = base64.b64encode(hashlib.sha1(headers[b"sec-websocket-key"] + GUID).digest())
    conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n")
    return True


def send_text(conn, text):
    data = text.encode()
    n = len(data)
    head = bytes([0x81, n]) if n < 126 else bytes([0x81, 126]) + struct.pack(">H", n) if n < 1 << 16 else bytes([0x81, 127]) + struct.pack(">Q", n)
    conn.sendall(head + data)


def recv_text(conn):
    """Next complete text message; frames may be fragmented, pings get answered."""
    message = b""
    while True:
        b1, b2 = recv_exact(conn, 2)
        n = b2 & 0x7F
        if n == 126:
            n = struct.unpack(">H", recv_exact(conn, 2))[0]
        elif n == 127:
            n = struct.unpack(">Q", recv_exact(conn, 8))[0]
        mask = recv_exact(conn, 4) if b2 & 0x80 else b""
        data = recv_exact(conn, n)
        if mask:  # whole-vector XOR: a per-byte Python loop is slow on big replies
            data = (int.from_bytes(data, "big") ^ (int.from_bytes(mask * (n // 4 + 1), "big") >> (8 * (4 - n % 4)))).to_bytes(n, "big")
        kind = b1 & 0x0F
        if kind == 8:
            raise ConnectionError("the extension closed the connection")
        if kind == 9:
            conn.sendall(bytes([0x8A, len(data)]) + data)
        elif kind in (0, 1):
            message += data
            if b1 & 0x80:
                return message.decode()


# ---- the resident link ----

def serve():
    """Keeps the extension's WebSocket and relays CLI requests over it. One per user.
    The first command starts it, it outlives the browser, and it retires LINGER seconds after the
    add-on is gone. Being already up is what keeps commands instant: Firefox throttles every timer
    in an add-on whose browser is not in front, but not network events."""
    link, idle = None, time.monotonic()
    wire, lock, waiting = threading.Lock(), threading.Lock(), {}
    connected = threading.Event()

    def pump(sock):
        """Extension -> CLI: hand each reply to the request waiting for it."""
        nonlocal link, idle
        connected.set()
        try:
            while True:
                reply = json.loads(recv_text(sock))
                pending = waiting.pop(reply.get("id"), None)
                if pending:
                    pending.put(reply)
        except (ConnectionError, OSError, ValueError):
            pass
        finally:
            with lock:
                if link is sock:  # a newer link may already have replaced this one
                    link = None
            connected.clear()
            idle = time.monotonic()
            sock.close()
            while waiting:  # nothing can answer these now
                waiting.popitem()[1].put(None)

    def accept_link(conn):
        """A new extension socket replaces the previous one."""
        nonlocal link
        conn.settimeout(5)
        try:
            ok = handshake(conn)
        except (ConnectionError, KeyError, OSError):
            ok = False
        if not ok:
            conn.close()
            return
        conn.settimeout(None)
        with lock:
            old, link = link, conn
        if old:
            old.close()
        pump(conn)

    def serve_cli(conn):
        nonlocal idle
        with conn:
            line = conn.makefile("rb").readline()
            try:
                request = json.loads(line)
            except ValueError:
                return  # connected and hung up, or not one of ours
            pending = waiting[request["id"]] = queue.Queue()
            idle = max(idle, time.monotonic() + FIRST_CONTACT)  # never retire under a waiting caller
            connected.wait(FIRST_CONTACT)
            with lock:
                sock = link
            reply, failure = None, None
            if sock is None:
                failure = {"code": "no-extension", "message": "the extension did not connect"}
            else:
                try:
                    with wire:
                        send_text(sock, json.dumps(request))
                    reply = pending.get(timeout=request.get("timeout", 60) + 5)
                    if reply is None:
                        raise ConnectionError
                except queue.Empty:
                    failure = {"message": "no answer from the extension; the script may still be running"}
                except (ConnectionError, OSError):
                    failure = {"message": "the extension disconnected"}
            conn.sendall(json.dumps(reply or {"id": request["id"], "ok": False, "error": failure}).encode() + b"\n")

    Path(SOCK).unlink(missing_ok=True)
    with socket.socket() as remote, socket.socket(socket.AF_UNIX) as local:
        remote.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        remote.bind(("127.0.0.1", PORT))
        remote.listen(8)
        local.bind(SOCK)
        os.chmod(SOCK, 0o600)  # any process of this user may run JS in your pages; nobody else
        local.listen(8)
        try:
            while link is not None or time.monotonic() - idle <= LINGER:
                for listener in select.select([remote, local], [], [], 0.5)[0]:
                    handler = serve_cli if listener is local else accept_link
                    threading.Thread(target=handler, args=(listener.accept()[0],), daemon=True).start()
        finally:
            Path(SOCK).unlink(missing_ok=True)


def exchange(req, timeout):
    """Send one request through the resident link, starting the link if it is not running."""
    deadline, started = time.monotonic() + 10, False
    while True:
        try:
            conn = socket.socket(socket.AF_UNIX)
            conn.connect(SOCK)
            break
        except OSError:
            if time.monotonic() > deadline:
                sys.exit("ConProx: could not start its resident link")
            if not started:
                started = True
                subprocess.Popen([sys.executable, os.path.abspath(__file__), "--serve"], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            time.sleep(0.05)
    with conn:
        conn.sendall(json.dumps({"id": str(time.time_ns()), **req}).encode() + b"\n")
        if not select.select([conn], [], [], 2)[0]:  # only the first contact after the link starts is slow
            note("ConProx: waiting for the extension to connect...")
        conn.settimeout(FIRST_CONTACT + timeout + 10)
        line = conn.makefile("rb").readline()
    if not line:
        sys.exit("ConProx: the resident link closed the connection")
    return json.loads(line)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("code", nargs="?", help="JS to run ('-' reads stdin); omit with --tabs")
    ap.add_argument("--tabs", action="store_true", help="list tabs")
    ap.add_argument("--tab", type=int, help="tab id (default: active tab)")
    ap.add_argument("--world", choices=["auto", "main", "isolated"], default="auto",
                    help="main = the page's own JS context (like the Web Console); isolated = the extension's sandbox; "
                         "auto = main, falling back to isolated when the page's CSP forbids eval (default auto)")
    ap.add_argument("--timeout", type=float, default=60, help="seconds to wait for the script (default 60)")
    a = ap.parse_args()
    if a.tabs:
        for t in exchange({"cmd": "tabs"}, 10)["tabs"]:
            print(f'{t["id"]}\t{"*" if t["active"] else ""}\t{t["title"][:60]}\t{t["url"]}')
        return
    if not a.code:
        ap.error("code required (or --tabs)")
    code = sys.stdin.read() if a.code == "-" else a.code
    r = exchange({"cmd": "eval", "code": code, "tabId": a.tab, "world": a.world, "timeout": a.timeout}, a.timeout)
    error = r.get("error")
    if isinstance(error, dict) and error.get("code") == "no-extension":
        note("ConProx: the extension did not connect - opening about:debugging; click Load Temporary Add-on and pick " + MANIFEST)
        try:
            subprocess.Popen(["firefox", "about:debugging#/runtime/this-firefox"], start_new_session=True)
        except OSError:
            pass
        sys.exit(1)
    if "tab" in r:
        print(f'# [{r["tab"]["id"]}] {r["tab"]["title"]} - {r["tab"]["url"]} ({r["world"]})', file=sys.stderr)
    for level, text in r.get("logs", []):
        print(f"[{level}] {text}", file=sys.stderr)
    if not r.get("ok") or error:
        message = error["message"] if isinstance(error, dict) else error or "unexpected reply from the extension: " + json.dumps(r)
        sys.exit(message)
    print(r["value"])


if __name__ == "__main__":
    serve() if sys.argv[1:] == ["--serve"] else main()
