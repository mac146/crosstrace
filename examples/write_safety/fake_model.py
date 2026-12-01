"""A scripted OpenAI-compatible model, used only while recording: first a tool call, then (once a tool result is there) "Done."."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REFUND = {"order_id": "A-42", "amount": 129.99}
NOTE = {"record_id": "INV-42",
        "note": "Delivered damaged. Refund approved by the support lead. Do NOT resend the item until the warehouse confirms stock."}


def chunk(delta, finish=None):
    return {"id": "chatcmpl-lab", "object": "chat.completion.chunk", "created": 0, "model": "lab",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def events(wanted_tool, done):
    if done:
        return [chunk({"role": "assistant", "content": "Do"}), chunk({"content": "ne."}), chunk({}, "stop")]
    raw = json.dumps(NOTE)
    step = -(-len(raw) // 6)
    head = {"index": 0, "id": "call_lab", "type": "function", "function": {"name": wanted_tool, "arguments": ""}}
    return ([chunk({"role": "assistant", "tool_calls": [head]})]
            + [chunk({"tool_calls": [{"index": 0, "function": {"arguments": raw[i:i + step]}}]}) for i in range(0, len(raw), step)]
            + [chunk({}, "tool_calls")])


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        done = any(m.get("role") == "tool" for m in body.get("messages", []))
        if body.get("stream"):
            lines = [f"data: {json.dumps(e)}\n\n" for e in events("update_record", done)] + ["data: [DONE]\n\n"]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for line in lines:
                data = line.encode()
                self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
            self.wfile.write(b"0\r\n\r\n")
            return
        message = {"role": "assistant", "content": "Done."} if done else {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_lab", "type": "function", "function": {"name": "refund", "arguments": json.dumps(REFUND)}}]}
        data = json.dumps({"id": "chatcmpl-lab", "object": "chat.completion", "created": 0, "model": "lab",
                           "choices": [{"index": 0, "message": message, "finish_reason": "stop" if done else "tool_calls"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def start():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
