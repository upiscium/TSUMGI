#!/usr/bin/env python3
"""Stand-in for llama.cpp's llama-server. How it behaves stands at the end of the "weights" it is given.

``dies``: does not start. ``nojson``: ignores response_format. Otherwise it passes every check. A file
``<weights>.die`` makes it fail from the next start on, ``<weights>.slow`` makes starting take 5 seconds.
"""
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

if sys.argv[1:] and "--model" not in sys.argv:
    sys.exit("no model")
ARGS = dict(zip(sys.argv[1:], sys.argv[2:]))
WEIGHTS = ARGS["--model"]
with open(WEIGHTS, "rb") as file:
    MANNER = file.read().rsplit(b"#", 1)[-1].decode()


def tool_call(arguments, **more):
    return {**more, "id": "c1", "type": "function", "function": {"name": "set_backup", "arguments": json.dumps(arguments)}}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self.send_response(200)
        self.send_header("content-length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["content-length"])))
        text = data["messages"][-1]["content"] or ""
        if text.startswith("slow"):
            time.sleep(float(text.split()[1]))
        message = {"role": "assistant", "content": "はい"}
        if data.get("tools") and data["messages"][-1]["role"] == "user":
            off = "止めて" in text
            message = {"role": "assistant", "content": None, "tool_calls": [tool_call({"enabled": not off, "keep_days": 7 if off else 30}, index=0)]}
        elif data.get("response_format"):
            message["content"] = "青です" if MANNER == "nojson" else '{"color": "青"}'
        elif "合言葉" in text:
            message["content"] = "紫の灯台"
        elif text.startswith("who"):
            message["content"] = os.path.basename(WEIGHTS) + " " + " ".join(sys.argv[1:])
        if not data.get("stream"):
            body = json.dumps({"object": "chat.completion", "model": ARGS["--alias"], "choices": [{"index": 0, "message": message}]}, ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("transfer-encoding", "chunked")
        self.end_headers()
        for n in range(10):
            delta = message if message.get("tool_calls") and n == 0 else {} if message.get("tool_calls") else {"content": str(n)}
            self.event(json.dumps({"model": ARGS["--alias"], "choices": [{"index": 0, "delta": delta}]}))
            time.sleep(0.03)
        self.event(json.dumps({"model": ARGS["--alias"], "choices": [], "usage": {"completion_tokens": 28}}))
        self.event("[DONE]")
        self.wfile.write(b"0\r\n\r\n")

    def event(self, text):
        data = f"data: {text}\n\n".encode()
        self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
        self.wfile.flush()

    def log_message(self, *_):
        pass


if MANNER == "dies" or os.path.exists(WEIGHTS + ".die"):
    sys.exit("failed to allocate buffer: out of memory")
if os.path.exists(WEIGHTS + ".slow"):
    time.sleep(5)
ThreadingHTTPServer(("127.0.0.1", int(ARGS["--port"])), Handler).serve_forever()
