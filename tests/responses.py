"""A local stand-in for the Responses API. It plays a scripted model for the real Codex CLI.

No model is reached and no credential is accepted: a request carrying an Authorization header is refused,
unless a test makes one up and expects it.
"""

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def shell(call, command):
    """A code-mode tool call that runs one shell command."""
    script = f"const r = await tools.exec_command({{cmd: {json.dumps(command)}}});\ntext(JSON.stringify(r));"
    return dict(
        type="custom_tool_call",
        id=f"ctc_{call}",
        call_id=f"call_{call}",
        namespace="functions",
        name="exec",
        input=script,
        status="completed",
    )


def patch(call, text):
    """A code-mode tool call that edits files with apply_patch."""
    script = f"const r = await tools.apply_patch({json.dumps(text)});\ntext(JSON.stringify(r));"
    return dict(
        type="custom_tool_call",
        id=f"ctc_{call}",
        call_id=f"call_{call}",
        namespace="functions",
        name="exec",
        input=script,
        status="completed",
    )


def message(body):
    content = [dict(type="output_text", text=json.dumps(body), annotations=[])]
    return dict(type="message", role="assistant", id="msg_1", status="completed", content=content)


def role(payload):
    """Which call this is, read from the output schema the CLI was given."""
    return payload["text"]["format"]["schema"]["required"][0]


def step(payload):
    """How many tool results the conversation already holds."""
    return sum(item.get("type") == "custom_tool_call_output" for item in payload["input"])


def outputs(payload):
    return [
        json.dumps(item["output"])
        for item in payload["input"]
        if item.get("type") == "custom_tool_call_output"
    ]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        server = self.server
        payload = json.loads(self.rfile.read(int(self.headers["content-length"])))
        with server.lock:
            server.requests.append(payload)
            server.authorized += bool(self.headers.get("Authorization"))
        if self.path != "/v1/responses" or self.headers.get("Authorization") != server.login:
            return self.send_error(400, "stand-in server")
        refused = server.refuse(payload) if server.refuse else None
        if refused == "drop":
            # A stream that opens and then ends without its last event.
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            created = dict(type="response.created", response={"id": "resp"})
            return self.wfile.write(f"event: response.created\ndata: {json.dumps(created)}\n\n".encode())
        if refused:
            status, message = refused
            if isinstance(message, str):
                return self.send_error(status, message)
            data = json.dumps(message).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            return self.wfile.write(data)
        items = server.respond(payload)
        usage = {
            "input_tokens": 100,
            "input_tokens_details": {"cached_tokens": 10},
            "output_tokens": 20,
            "output_tokens_details": {"reasoning_tokens": 5},
            "total_tokens": 120,
        }
        events = [dict(type="response.created", response={"id": "resp"})]
        events += [dict(type="response.output_item.done", item=item) for item in items]
        completed = {"id": "resp"} if server.silent else {"id": "resp", "usage": usage}
        events.append(dict(type="response.completed", response=completed))
        data = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@contextmanager
def serve(respond, silent=False, refuse=None, login=None):
    """Serve on a free loopback port. `silent` leaves usage out of every response.

    `refuse(payload)` may return `(status, message)` to reject the request before any generation, with
    a dict message sent as a JSON body, or "drop" to lose the connection. `login` is the one Authorization
    header that every request must then carry.
    """
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.respond, server.silent, server.refuse, server.login = respond, silent, refuse, login
    server.requests, server.authorized, server.lock = [], 0, threading.Lock()
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        server.endpoint = f"http://127.0.0.1:{server.server_port}/v1"
        yield server
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
