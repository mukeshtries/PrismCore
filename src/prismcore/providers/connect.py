"""A local stand-in for Cursor's agent service. It plays a scripted model for the real Cursor CLI.

No model is reached and only the made-up login below is accepted. The preflight and the tests share it.
The service speaks protobuf: the CLI sends its request and its tool results as separate posts, and reads
one long reply. Messages are written here as `{field number: value}`.
"""

import base64
import gzip
import hashlib
import queue
import struct
import time
from http.server import BaseHTTPRequestHandler

from prismtrace.serialization import encode

from .messages import REACHED, running

USER = "auth0|stand-in"
USAGE = {1: 100, 2: 20, 3: 10, 4: 5}  # Input with both cache counts, output, cache read, cache write.
# The server-side switch without which the CLI ignores its own read limit.
READ_LIMIT = "sandbox_read_control_portal"
SHELL, READ, WRITE, HOOK, CONTEXT = 14, 7, 3, 27, 10  # Work the service asks the CLI to do.
WEB_FETCH = 9  # A question to the user.
CHECKPOINT, BLOB = 3, 4  # What the CLI keeps of a conversation: its state, and the data the state names.


def segment(value):
    return base64.urlsafe_b64encode(encode(value).encode()).rstrip(b"=").decode()


TOKEN = ".".join(
    (
        segment(dict(alg="HS256", typ="JWT")),
        segment(dict(sub=USER, exp=int(time.time()) + 30 * 86400, type="session")),
        "stand-in",
    )
)


def login(home):
    """Save the made-up login the way the CLI saves a real one."""
    folder = home / ".cursor"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "auth.json").write_text(encode(dict(accessToken=TOKEN, refreshToken=TOKEN)))
    return home


def varint(number):
    number &= (1 << 64) - 1
    out = bytearray()
    while number > 127:
        out.append(number & 127 | 128)
        number >>= 7
    return bytes([*out, number])


def pack(message):
    out = b""
    for field, values in message.items():
        for value in values if isinstance(values, list) else [values]:
            if isinstance(value, int):
                out += varint(field << 3) + varint(value)
                continue
            data = pack(value) if isinstance(value, dict) else value
            data = data.encode() if isinstance(data, str) else data
            out += varint(field << 3 | 2) + varint(len(data)) + data
    return out


def unpack(data):
    """Every field of a message as a list of numbers and bytes."""
    found, at = {}, 0

    def number():
        nonlocal at
        value = shift = 0
        while True:
            byte = data[at]
            at += 1
            value |= (byte & 127) << shift
            shift += 7
            if byte < 128:
                return value

    while at < len(data):
        key = number()
        if key & 7 == 0:
            value = number()
        else:
            size = {1: 8, 5: 4}.get(key & 7) or number()
            value, at = data[at : at + size], at + size
        found.setdefault(key >> 3, []).append(value)
    return found


def dig(data, *path):
    """The last value at a path of field numbers, or None."""
    for field in path:
        data = unpack(data).get(field, [None])[-1]
        if data is None:
            return None
    return data


def options(model):
    """The name and the settings of a model, from the CLI's own form `name[effort=high,fast=false]`."""
    name, _, rest = model.partition("[")
    return name, dict(pair.split("=", 1) for pair in rest.rstrip("]").split(",") if "=" in pair)


def catalog(model):
    """A model with one variant, which has exactly the settings of its name."""
    name, chosen = options(model)
    settings = [{1: key, 2: key, 4: {2: {1: {1: value}}}} for key, value in chosen.items()]
    variant = {1: [{1: key, 2: value} for key, value in chosen.items()], 2: name, 5: 1, 9: model}
    return {1: name, 5: 1, 29: settings, 30: variant}


def switches(names):
    """The feature switches of an account. The CLI looks them up by a hash of their name."""

    def key(name):
        value = 0
        for char in name:
            value = (value * 31 + ord(char)) & 0xFFFFFFFF
        return str(value)

    gates = {key(n): dict(name=key(n), value=True, rule_id="", secondary_exposures=[]) for n in names}
    return encode(
        dict(
            feature_gates=gates,
            dynamic_configs={},
            layer_configs={},
            sdkParams={},
            has_updates=True,
            time=1,
            hash_used="djb2",
            user=dict(userID=USER),
        )
    )


def shell(command):
    return SHELL, command


def read(path):
    return READ, str(path)


def write(path, content):
    return WRITE, str(path), content


def hook(tool):
    """Ask the CLI whether its hooks let a server-side tool start."""
    return HOOK, tool


def fetch(url):
    return WEB_FETCH, url


def refusal(code, number=None, title="", detail=""):
    """A refused request: the error code, and the number and words of Cursor's own error details."""
    error = dict(code=code, message="stand-in server")
    if number:
        value = base64.b64encode(pack({1: number, 2: {1: title, 2: detail}})).decode()
        error["details"] = [dict(type="aiserver.v1.ErrorDetails", value=value.rstrip("="))]
    return dict(error=error)


class Turn:
    """One request of the CLI: what it asked for, and the result of every tool use so far."""

    def __init__(self, data):
        request = unpack(data)[1][0]
        self.prompt = (dig(request, 2, 1, 1, 1) or b"").decode()
        model = unpack(dig(request, 9) or b"")
        self.model = model.get(1, [b""])[0].decode()
        self.parameters = {
            (dig(row, 1) or b"").decode(): (dig(row, 2) or b"").decode() for row in model.get(3, [])
        }
        self.results, self.context = [], b""
        # A continued conversation names the data of its earlier turns.
        self.earlier, self.memory = dig(request, 1, 1), ""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def handle(self):
        try:
            super().handle()
        except ConnectionError:
            pass  # The CLI was stopped.

    def answer(self, data=b"", kind="application/proto", status=200):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        # Only a command or a tool that left its sandbox gets here.
        self.answer(REACHED.encode(), "text/plain")

    def body(self):
        if self.headers.get("Transfer-Encoding") == "chunked":
            data = b""
            while size := int(self.rfile.readline().strip() or b"0", 16):
                data += self.rfile.read(size)
                self.rfile.readline()
            self.rfile.readline()
        else:
            data = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        return gzip.decompress(data) if self.headers.get("Content-Encoding") == "gzip" else data

    def do_POST(self):
        server, data = self.server, self.body()
        method = self.path.rpartition("/")[2]
        if self.headers.get("Authorization", f"Bearer {TOKEN}") != f"Bearer {TOKEN}":
            server.unexpected.append(f"another login at {method}")
            return self.answer(status=401)
        if method == "BidiAppend":
            message = unpack(data)
            sent = message[4][-1] if 4 in message else bytes.fromhex(message[1][-1].decode())
            self.inbox(dig(data, 2, 1)).put(sent)
            return self.answer()
        if method == "RunSSE":
            return self.run(self.inbox(dig(data[5:], 1)))
        names = [options(model)[0] for model in server.models]
        models = [{1: name, 3: name, 4: name, 5: name} for name in names]
        replies = {
            "GetUsableModels": {1: models},
            "GetDefaultModelForCli": {1: models[0]},
            "GetMe": {1: USER, 2: 1, 25: "pro"},
            "AvailableModels": {2: [catalog(model) for model in server.models]},
        }
        if method == "BootstrapStatsig":
            return self.answer(encode(dict(config=switches(server.switches))).encode(), "application/json")
        if self.headers.get("Content-Type") == "application/json":
            return self.answer(b"{}", "application/json")
        self.answer(pack(replies.get(method, {})))

    def inbox(self, name):
        with self.server.lock:
            return self.server.inboxes.setdefault(name, queue.Queue())

    def run(self, inbox):
        self.send_response(200)
        self.send_header("Content-Type", self.headers["Content-Type"])
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        def send(data, last=False):
            data = struct.pack(">BI", 2 if last else 0, len(data)) + data
            self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n" + (b"0\r\n\r\n" if last else b""))
            self.wfile.flush()

        try:
            end = self.play(inbox, lambda message: send(pack(message)))
            if end != "drop":
                send(encode(end).encode(), last=True)
        except OSError:
            pass
        except Exception as problem:
            # The CLI would retry for a long time. This end makes it stop at once.
            self.server.unexpected.append(repr(problem))
            send(encode(refusal("permission_denied")).encode(), last=True)
        self.close_connection = True

    def play(self, inbox, send):
        """One scripted model turn."""
        server = self.server

        def receive(*wanted):
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline and not server.closing:
                try:
                    message = unpack(inbox.get(timeout=0.2))
                except queue.Empty:
                    continue
                if any(field in message for field in wanted):
                    return message
            raise TimeoutError("the CLI did not answer")

        def reply(kind, number, field):
            """The CLI's answer to one piece of work, or what it threw."""
            while True:
                message = receive(kind, 5)
                for data in message.get(kind, []):
                    if dig(data, 1) == number:
                        return unpack(data).get(field, [b""])[-1]
                if 5 in message and dig(message[5][0], 2) is not None:
                    return None

        def spent(number):
            """The CLI reports each model call on its own, so an interrupted turn keeps its count."""
            send({1: {31: {1: f"model-{number}"} | {field + 1: count for field, count in USAGE.items()}}})

        turn = Turn(pack({1: receive(1)[1][0]}))
        # The rules, skills and folder listing that the CLI adds to a prompt.
        send({2: {1: 1000, 15: "context", CONTEXT: {}}})
        turn.context = reply(2, 1000, CONTEXT) or b""
        if turn.earlier:
            send({BLOB: {1: 1001, 2: {1: turn.earlier}}})
            turn.memory = (dig(reply(3, 1001, 2) or b"", 1) or b"").decode()

        def remember(last=""):
            """Have the CLI save the conversation so far, as the service does after each step."""
            data = "\n".join([turn.memory, turn.prompt, *turn.results, last]).encode()
            name = hashlib.sha256(data).digest()
            send({BLOB: {1: 2000 + len(turn.results), 3: {1: name, 2: data}}})
            send({CHECKPOINT: {1: name}})

        with server.lock:
            server.requests.append(turn)
        while True:
            step = server.respond(turn)
            if step == "drop" or isinstance(step, dict):
                return step
            if isinstance(step, str):
                remember(step)
                send({1: {1: {1: step}}})
                calls = len(turn.results) + 1
                if server.usage:
                    spent(calls)
                send({1: {14: {field: calls * count for field, count in USAGE.items() if server.usage}}})
                return {}
            kind, *given = step
            number = len(turn.results) + 1
            call = f"call-{number}"

            def note(moment, tool, arguments, result=None):
                done = {} if result is None else {2: result}
                send({1: {moment: {1: call, 2: {tool: {1: arguments} | done}, 3: "model-call"}}})

            if kind == SHELL:
                arguments = {1: given[0], 3: 30000, 4: call, 13: 1}
                note(2, 1, arguments)
                send({2: {1: number, 15: call, SHELL: arguments}})
                text, code = "", None
                while code is None:
                    event = unpack(reply(2, number, SHELL) or pack({5: {3: "rejected"}}))
                    for field in (1, 2):
                        text += b"".join(dig(row, 1) or b"" for row in event.get(field, [])).decode()
                    if 3 in event:
                        code = dig(event[3][0], 1) or 0
                    elif 5 in event or 6 in event:
                        code = -1
                body = {1: given[0], 3: max(code, 0), 5: text}
                note(3, 1, arguments, {4: {3: "rejected"}} if code < 0 else {2 if code else 1: body})
                turn.results.append(text if code >= 0 else "rejected")
            elif kind in (READ, WRITE):
                path, tool = given[0], 8 if kind == READ else 12
                arguments = {1: path, 2: given[1], 3: call} if kind == WRITE else {1: path, 2: call}
                note(2, tool, {1: path})
                send({2: {1: number, 15: call, kind: arguments}})
                result = unpack(reply(2, number, kind) or b"")
                note(3, tool, {1: path}, {1: {}} if 1 in result else {2 if kind == READ else 6: {}})
                content = dig(result[1][0], 2) if 1 in result else None
                turn.results.append(content.decode() if isinstance(content, bytes) else str(1 in result))
            elif kind == HOOK:
                send({2: {1: number, 15: call, HOOK: {1: {4: {1: given[0], 3: call}}}}})
                turn.results.append((dig(reply(2, number, HOOK) or b"", 1, 4, 1) or b"").decode())
            else:
                send({7: {1: number, WEB_FETCH: {1: {1: given[0], 2: call}}}})
                turn.results.append(
                    "rejected" if 2 in unpack(reply(6, number, WEB_FETCH) or b"") else "allowed"
                )
            spent(number)
            remember()


def serve(respond, models=("stand-in[effort=high]",), usage=True, switches=(READ_LIMIT,)):
    """Play a scripted model on a free loopback port.

    `respond(turn)` returns the next tool use, or the final text, or `refusal(...)`, or "drop" to lose
    the connection. `turn.results` holds what each earlier tool use returned, and `turn.memory` the text of
    the earlier turns when the CLI continues a conversation.
    """
    return running(Handler, respond=respond, models=models, usage=usage, switches=switches, inboxes={})
