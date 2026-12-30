"""Stand-in for the real engines behind llama-swap: ``fake_engine.py <port> [start seconds]``.

Chat answers depend on the request, so a test can see what arrived: tools, a slow stream, a break in
the middle, or a failure. It appends one line per event to $FAKE_LOG.
"""
import json
import os
import socket
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def log(text):
    if os.environ.get("FAKE_LOG"):
        with open(os.environ["FAKE_LOG"], "a") as out:
            out.write(text + "\n")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def reply(self, body, kind="application/json", status=200):
        body = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.reply(b"ok", "text/plain")

    def do_POST(self):
        body = self.rfile.read(int(self.headers["content-length"]))
        path = self.path.split("?")[0]
        if path == "/audio_query":
            return self.reply({"seen": self.path})
        if path == "/synthesis":
            return self.reply(b"RIFF" + json.loads(body)["seen"].encode(), "audio/wav")
        if path == "/v1/audio/transcriptions":
            start = body.index(b"RIFF")
            return self.reply({"text": f"channels={body[start + 22]} rate={int.from_bytes(body[start + 24:start + 28], 'little')}"})
        data = json.loads(body)
        if path == "/v1/embeddings":
            return self.reply({"object": "list", "seen": data["input"], "data": []})
        if path == "/v1/audio/speech":
            return self.reply(b"RIFFsbv2" + data["input"].encode(), "audio/wav")
        self.chat(data)

    def chat(self, data):
        word = data["messages"][-1]["content"]
        log(f"start {word[:20]}")
        if word.startswith("fail"):
            return self.reply({"error": {"message": "no"}}, status=500)
        if data.get("tools"):
            call = {"id": "c1", "type": "function", "function": {"name": data["tools"][0]["function"]["name"], "arguments": '{"force": true}'}}
            message = {"role": "assistant", "content": None, "tool_calls": [call]}
        else:
            message = {"role": "assistant", "content": f"{len(word)} characters, format={data.get('response_format')}"}
        seconds = float(word.split()[1]) if word.startswith("slow") else 0
        if not data.get("stream"):
            time.sleep(seconds)
            return self.reply({"object": "chat.completion", "model": data["model"], "choices": [{"index": 0, "message": message, "finish_reason": "stop"}]})
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("transfer-encoding", "chunked")
        self.end_headers()
        try:
            for n in range(5):
                self.event(json.dumps({"object": "chat.completion.chunk", "choices": [{"index": 0, "delta": message if n == 0 else {"content": str(n)}}]}))
                if word.startswith("break") and n == 2:
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.close_connection = True
                    return
                time.sleep(seconds / 5)
            self.event("[DONE]")
            self.wfile.write(b"0\r\n\r\n")
            log("done")
        except OSError:
            log("caller gone")
            self.close_connection = True

    def event(self, text):
        data = f"data: {text}\n\n".encode()
        self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
        self.wfile.flush()

    def log_message(self, *_):
        pass


if __name__ == "__main__":
    time.sleep(float(sys.argv[2]) if len(sys.argv) > 2 else 0)
    log(f"up {sys.argv[1]}")
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
