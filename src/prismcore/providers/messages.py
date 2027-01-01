"""A local stand-in for the Messages API. It plays a scripted model for the real Claude Code CLI.

No model is reached and no real credential is accepted. The preflight and the tests share it.
"""

import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from prismtrace.serialization import encode, parse

KEY = "stand-in"  # The only key the server accepts.
USAGE = dict(input_tokens=80, cache_creation_input_tokens=10, cache_read_input_tokens=10)
OUTPUT = 20
REACHED = "STAND-IN-REACHED"


def text(value):
    return dict(type="text", text=value)


def tool(number, name, **arguments):
    return dict(type="tool_use", id=f"toolu_{number}", name=name, input=arguments)


def finish(**body):
    """The final answer. The CLI asks for it through a tool of its own."""
    return tool(0, "StructuredOutput", **body)


def results(payload):
    """The text of every tool result the conversation already holds."""
    found = []
    for message in payload["messages"]:
        for block in message["content"] if isinstance(message["content"], list) else []:
            if block.get("type") == "tool_result":
                content = block.get("content", "")
                found.append(content if isinstance(content, str) else encode(content))
    return found


def tools(payload):
    return {item.get("name") for item in payload.get("tools", [])}


def stream(blocks, number, model, usage=True):
    """The server-sent events of one response."""
    start = USAGE if usage else dict.fromkeys(USAGE, 0)
    opening = dict(id=f"msg_{number}", type="message", role="assistant", model=model, content=[])
    opening |= dict(stop_reason=None, stop_sequence=None, usage=dict(start, output_tokens=int(usage)))
    events = [dict(type="message_start", message=opening)]
    for index, block in enumerate(blocks):
        if block["type"] == "text":
            empty, delta = dict(block, text=""), dict(type="text_delta", text=block["text"])
        else:
            empty = dict(block, input={})
            delta = dict(type="input_json_delta", partial_json=encode(block["input"]))
        events += [
            dict(type="content_block_start", index=index, content_block=empty),
            dict(type="content_block_delta", index=index, delta=delta),
            dict(type="content_block_stop", index=index),
        ]
    reason = "tool_use" if blocks[-1]["type"] == "tool_use" else "end_turn"
    delta = dict(stop_reason=reason, stop_sequence=None)
    events += [
        dict(type="message_delta", delta=delta, usage=dict(output_tokens=OUTPUT if usage else 0)),
        dict(type="message_stop"),
    ]
    return "".join(f"event: {event['type']}\ndata: {encode(event)}\n\n" for event in events)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def answer(self, status, kind, data):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        # Only a command that left its sandbox gets here.
        self.answer(200, "text/plain", REACHED.encode())

    def do_POST(self):
        server = self.server
        payload = parse(self.rfile.read(int(self.headers["content-length"])))
        known = self.headers.get("x-api-key") == KEY and not self.headers.get("Authorization")
        if self.path.partition("?")[0] != "/v1/messages" or not known:
            with server.lock:
                server.unexpected.append(self.path)
            return self.send_error(400, "stand-in server")
        with server.lock:
            server.requests.append(payload)
            number = len(server.requests)
        try:
            reply = server.respond(payload)
        except Exception as problem:
            server.unexpected.append(repr(problem))
            return self.send_error(400, "stand-in server")
        if reply == "drop":
            # A stream that opens and then ends without its last event.
            data = stream([text("x")], number, payload["model"])
            return self.answer(200, "text/event-stream", data[: data.index("event: content_block")].encode())
        if isinstance(reply, tuple):
            status, kind, message = reply
            error = dict(type="error", error=dict(type=kind, message=message))
            return self.answer(status, "application/json", encode(error).encode())
        data = stream(reply, number, payload["model"], server.usage)
        self.answer(200, "text/event-stream", data.encode())


@contextmanager
def running(handler, **state):
    """Serve on a free loopback port. `state` is what the handler finds on its server."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler, bind_and_activate=False)
    server.daemon_threads, server.request_queue_size = True, 128
    server.server_bind()
    server.server_activate()
    vars(server).update(state, lock=threading.Lock(), requests=[], unexpected=[], closing=False)
    server.endpoint = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.closing = True
        server.shutdown()
        thread.join()
        server.server_close()


def serve(respond, usage=True):
    """Play a scripted model.

    `respond(payload)` returns the content blocks of the response, or `(status, type, message)` to
    refuse the request, or "drop" to lose the connection. Without `usage` every count is zero.
    """
    return running(Handler, respond=respond, usage=usage)
