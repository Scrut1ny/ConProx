"""Self-checks for the resident link — run: python3 -B tests/test_ConProx.py
Drives the real link (in this process) with a fake extension on one side and real callers on the other."""
import base64, json, os, socket, struct, subprocess, sys, threading, time

os.environ["CONPROX_TEST"] = "1"  # a private port, socket and timings; must precede the import
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ConProx

TOOL = os.path.abspath(ConProx.__file__)
results, notes = [], []
ConProx.note = notes.append  # keep the suite's output clean; the notes are asserted on instead


class Client:
    """The extension's side of the protocol. Bytes the link sends together with its handshake
    response are kept, not discarded."""

    def __init__(self, token=None, origin="moz-extension://test"):
        self.s = socket.create_connection(("127.0.0.1", ConProx.PORT), timeout=10)
        key = base64.b64encode(os.urandom(16)).strip()
        self.s.sendall(f"GET /{token or ConProx.TOKEN} HTTP/1.1\r\nHost: 127.0.0.1\r\nOrigin: {origin}\r\n"
                       "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                       f"Sec-WebSocket-Key: {key.decode()}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode())
        self.buf = b""
        while b"\r\n\r\n" not in self.buf:
            chunk = self.s.recv(4096)
            if not chunk:
                self.s.close()
                raise ConnectionError("refused")
            self.buf += chunk
        if not self.buf.startswith(b"HTTP/1.1 101"):
            self.s.close()
            raise ConnectionError("refused")
        self.buf = self.buf.split(b"\r\n\r\n", 1)[1]

    def read(self, n):
        while len(self.buf) < n:
            chunk = self.s.recv(4096)
            if not chunk:
                raise ConnectionError("closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, data):
        self.s.sendall(data)

    def close(self):
        self.s.close()


def refused(**client):
    """True if the link turned this caller away."""
    try:
        Client(**client)
    except ConnectionError:
        return True
    return False


def listening():
    try:
        socket.create_connection(("127.0.0.1", ConProx.PORT), timeout=1).close()
        return True
    except OSError:
        return False


def frame(text, opcode=1, fin=True):
    """A client frame: masked, any length."""
    data = text.encode()
    n = len(data)
    head = bytes([(0x80 if fin else 0) | opcode, 0x80 | n]) if n < 126 else \
        bytes([(0x80 if fin else 0) | opcode, 0x80 | 126]) + struct.pack(">H", n) if n < 1 << 16 else \
        bytes([(0x80 if fin else 0) | opcode, 0x80 | 127]) + struct.pack(">Q", n)
    mask = os.urandom(4)
    return head + mask + bytes(c ^ mask[i % 4] for i, c in enumerate(data))


def recv_message(c):
    """Link frames are unmasked; a message may arrive in several."""
    message = b""
    while True:
        b1, b2 = c.read(2)
        n = b2 & 0x7F
        if n == 126:
            n = struct.unpack(">H", c.read(2))[0]
        elif n == 127:
            n = struct.unpack(">Q", c.read(8))[0]
        if b1 & 0x0F in (0, 1):
            message += c.read(n)
            if b1 & 0x80:
                return message.decode()
        else:
            c.read(n)  # a pong, for instance


def reply(c, request, **fields):
    c.send(frame(json.dumps({"id": request["id"], **fields})))


def ask(req, timeout=None):
    """Call the link the way the CLI does. exchange() may sys.exit; that is caught like any error."""
    timeout = timeout or req.get("timeout", 5)
    results.append(None)
    slot = len(results) - 1

    def go():
        try:
            results[slot] = ConProx.exchange(req, timeout)
        except SystemExit as e:
            results[slot] = e
    threading.Thread(target=go, daemon=True).start()
    return slot


def done(slot):
    for _ in range(600):
        if results[slot] is not None:
            return results[slot]
        time.sleep(0.02)
    raise SystemExit("the caller never got an answer")


def start_link():
    thread = threading.Thread(target=ConProx.serve, daemon=True)
    thread.start()
    for _ in range(300):
        try:
            socket.socket(socket.AF_UNIX).connect(ConProx.SOCK)  # connects and hangs up without a word
            return thread
        except OSError:
            time.sleep(0.02)
    raise SystemExit("the link never started listening")


link = start_link()

# --- no extension: the caller is told, in a bounded time, instead of waiting forever ---
t0 = time.monotonic()
r = done(ask({"cmd": "tabs"}, 5))
assert r["ok"] is False and r["error"]["code"] == "no-extension", r
assert 2.5 < time.monotonic() - t0 < 8, "it waited FIRST_CONTACT seconds, no longer"
assert any("waiting for the extension" in n for n in notes), "a slow first contact says so"
notes.clear()

# --- the extension connects: a request is relayed, its reply is routed back, in fragments, past a ping ---
c = Client()
slot = ask({"cmd": "eval", "code": "'hi'", "timeout": 5})
request = json.loads(recv_message(c))
assert request["cmd"] == "eval" and request["code"] == "'hi'" and isinstance(request["id"], str), request
c.send(frame(json.dumps({"id": request["id"]})[:-1] + ", ", fin=False))
c.send(frame('"ok": true, ', opcode=0, fin=False))
c.send(bytes([0x89, 0x80]) + b"\0\0\0\0")
c.send(frame('"value": "hi", "tab": {"id": 7, "title": "t", "url": "https://x"}}', opcode=0))
r = done(slot)
assert r["ok"] and r["value"] == "hi" and r["tab"]["url"] == "https://x", r
assert notes == [], "a link that is up answers too fast for a note"

# --- a caller without the token is refused, and the link keeps serving the real one ---
assert refused(token="wrong-token"), "a caller without the token must be refused"
# A web page cannot choose its Origin, and the token is public: so a page posing as the extension is
# refused as well, and the extension's own connection is not replaced by it.
assert refused(origin="https://evil.example"), "a web-page origin must be refused"
slot = ask({"cmd": "eval", "code": "'still here'", "timeout": 5})
reply(c, json.loads(recv_message(c)), ok=True, value="still here")
assert done(slot)["value"] == "still here", "the real link must have survived the attempt"
slot = ask({"cmd": "eval", "code": "'again'", "timeout": 5})
reply(c, json.loads(recv_message(c)), ok=True, value="again")
assert done(slot)["value"] == "again"

# --- two callers at once: each gets its own answer ---
a, b = ask({"cmd": "eval", "code": "'A'", "timeout": 5}), ask({"cmd": "eval", "code": "'B'", "timeout": 5})
seen = {}
for _ in range(2):
    request = json.loads(recv_message(c))
    seen[request["code"]] = request
    reply(c, request, ok=True, value=request["code"][1])
assert done(a)["value"] == "A" and done(b)["value"] == "B", seen

# --- a big reply whose length is not a multiple of four (the unmask must stay aligned) ---
big = "x" * 70001
slot = ask({"cmd": "eval", "code": "'big'", "timeout": 5})
reply(c, json.loads(recv_message(c)), ok=True, value=big)
assert done(slot)["value"] == big

# --- the extension drops mid-request: reported, not hung on; and a new link is picked up ---
slot = ask({"cmd": "eval", "code": "'lost'", "timeout": 3})
recv_message(c)
c.close()
r = done(slot)
assert r["ok"] is False and "disconnected" in r["error"]["message"], r
c = Client()
slot = ask({"cmd": "eval", "code": "'back'", "timeout": 5})
reply(c, json.loads(recv_message(c)), ok=True, value="back")
assert done(slot)["value"] == "back"

# --- a failed script comes back as its error text, never as a value ---
slot = ask({"cmd": "eval", "code": "boom()", "timeout": 5})
reply(c, json.loads(recv_message(c)), ok=False, error="TypeError: boom\n    at f (x.js:1:1)")
r = done(slot)
assert r["ok"] is False and "TypeError: boom" in r["error"], r

# --- the link retires by itself once the extension has been gone for LINGER seconds ---
c.close()
for _ in range(300):
    if not link.is_alive():
        break
    time.sleep(0.02)
assert not link.is_alive(), "the link should have exited"
assert not os.path.exists(ConProx.SOCK) and not listening(), "it should have taken its socket and port with it"

# --- for real: the CLI starts a link of its own (a separate process) and talks through it ---
env = {**os.environ, "CONPROX_TEST": "1", "PATH": ""}  # no firefox on PATH: tests must never launch a browser
p = subprocess.Popen([sys.executable, TOOL, "'spawned'", "--timeout", "5"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
for _ in range(100):
    try:
        c = Client()
        break
    except OSError:
        time.sleep(0.05)
else:
    raise SystemExit("the spawned link never listened")
request = json.loads(recv_message(c))
reply(c, request, ok=True, value="spawned")
out, err = p.communicate(timeout=20)
assert (p.returncode, out) == (0, "spawned\n"), (p.returncode, out, err)
c.close()
for _ in range(300):  # and retires the same way
    if not os.path.exists(ConProx.SOCK):
        break
    time.sleep(0.02)
assert not os.path.exists(ConProx.SOCK), "the spawned link should have retired"
print("test_ConProx: ok")
