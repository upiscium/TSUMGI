#!/usr/bin/env python3
"""Two speech engines that are only Python libraries, each as a server that llama-swap can start.

    serve.py whisper    --port 5801 --model /models/faster-whisper --language ja
    serve.py style-bert --port 5802 --model-dir /models/jvnv-f1 --bert /models/bert --dictionary /models/open_jtalk

One file, standard library only, so it runs inside the engine's own Python environment. It never
downloads anything, never logs text or sound, and does one request at a time.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import struct
import threading
from email import message_from_bytes
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

OFFLINE = {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1", "TOKENIZERS_PARALLELISM": "false"}


class BadRequest(Exception):
    pass


def wav(rate: int, pcm16: bytes) -> bytes:
    return (b"RIFF" + struct.pack("<I", 36 + len(pcm16)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
            + b"data" + struct.pack("<I", len(pcm16)) + pcm16)


def load_whisper(args):
    from faster_whisper import WhisperModel
    model = WhisperModel(args.model, device=args.device, compute_type=args.compute_type, local_files_only=True)

    def answer(headers, body):
        form = message_from_bytes(b"content-type: " + headers["content-type"].encode() + b"\r\n\r\n" + body, policy=HTTP)
        parts = {p.get_param("name", header="content-disposition"): p.get_payload(decode=True) for p in form.iter_parts()}
        if not parts.get("file"):
            raise BadRequest("file is missing")
        if (parts.get("response_format") or b"json") not in (b"json", b"text"):
            raise BadRequest("response_format must be json or text")
        language = (parts.get("language") or b"").decode() or args.language
        # The settings that the old TSUMGI measured (#178).
        segments, _ = model.transcribe(io.BytesIO(parts["file"]), language=language, beam_size=5, vad_filter=False,
                                       condition_on_previous_text=False)
        text = "".join(segment.text for segment in segments)
        if parts.get("response_format") == b"text":
            return "text/plain; charset=utf-8", text.encode()
        return "application/json", json.dumps({"text": text}, ensure_ascii=False).encode()
    return "/v1/audio/transcriptions", answer


def upsample_without_onednn(torch) -> None:
    """Style-Bert's upsampling layers stop for about 9 seconds at every length of sound that the process has not
    made before, when oneDNN runs them. PyTorch's own code makes the same sound with no such stop."""
    slow = torch.nn.ConvTranspose1d.forward

    def forward(self, *args, **options):
        with torch.backends.mkldnn.flags(enabled=False):
            return slow(self, *args, **options)
    torch.nn.ConvTranspose1d.forward = forward


def load_style_bert(args):
    # A missing Open JTalk dictionary would start its own downloader, so its place is always given.
    if not (Path(args.dictionary) / "sys.dic").is_file():
        raise SystemExit("the Open JTalk dictionary is missing")
    os.environ["OPEN_JTALK_DICT_DIR"] = args.dictionary
    import torch
    from loguru import logger
    from style_bert_vits2.constants import Languages
    from style_bert_vits2.nlp import bert_models
    from style_bert_vits2.tts_model import TTSModel
    logger.remove()  # the library logs the text it reads
    torch.set_num_threads(args.threads)
    upsample_without_onednn(torch)
    bert_models.load_tokenizer(Languages.JP, args.bert)
    bert_models.load_model(Languages.JP, args.bert, device_map=args.device)
    folder = Path(args.model_dir)
    weights = sorted(folder.glob("*.safetensors"))
    if len(weights) != 1:
        raise SystemExit("--model-dir must hold exactly one .safetensors file")
    model = TTSModel(model_path=weights[0], config_path=folder / "config.json", style_vec_path=folder / "style_vectors.npy", device=args.device)
    model.load()

    def answer(headers, body):
        try:
            text = json.loads(body)["input"]
        except (ValueError, KeyError, TypeError):
            raise BadRequest("input is missing") from None
        if not isinstance(text, str) or not text.strip():
            raise BadRequest("input is empty")
        with torch.inference_mode():
            rate, samples = model.infer(text=text, language=Languages.JP, speaker_id=args.speaker, style=args.style, style_weight=1.0, line_split=False)
        return "audio/wav", wav(int(rate), samples.astype("<i2").tobytes())
    return "/v1/audio/speech", answer


def make_server(port: int, path: str, answer) -> ThreadingHTTPServer:
    one_at_a_time = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def reply(self, status, kind, body, close=False):
            self.send_response(status)
            if close:  # said aloud, or the caller sends its next request into a closed connection
                self.send_header("connection", "close")
            self.send_header("content-type", kind)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def fail(self, status, message):
            self.reply(status, "application/json", json.dumps({"error": {"message": message}}).encode(), close=True)

        def do_GET(self):
            self.reply(200, "text/plain", b"ok") if self.path == "/health" else self.fail(404, "not found")

        def do_POST(self):
            if self.path != path or not self.headers.get("content-length", "").isdigit():
                return self.fail(404, "not found")
            body = self.rfile.read(int(self.headers["content-length"]))
            try:
                with one_at_a_time:
                    kind, data = answer(self.headers, body)
            except BadRequest as exc:
                return self.fail(400, str(exc))
            except Exception as exc:  # its text could quote the request
                print(f"failed: {type(exc).__name__}", flush=True)
                return self.fail(500, "the engine failed")
            self.reply(200, kind, data)

        def log_message(self, *_):
            pass
    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    engines = parser.add_subparsers(required=True)
    whisper = engines.add_parser("whisper")
    whisper.add_argument("--model", required=True)
    whisper.add_argument("--language", default="ja")
    whisper.add_argument("--device", default="cuda")
    whisper.add_argument("--compute-type", default="float32", help="a GTX 1080 Ti cannot do float16")
    whisper.set_defaults(load=load_whisper)
    bert = engines.add_parser("style-bert")
    for name in ("--model-dir", "--bert", "--dictionary"):
        bert.add_argument(name, required=True)
    bert.add_argument("--speaker", type=int, default=0)
    bert.add_argument("--style", default="Neutral")
    bert.add_argument("--device", default="cpu")
    bert.add_argument("--threads", type=int, default=1)
    bert.set_defaults(load=load_style_bert)
    for each in (whisper, bert):
        each.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    os.environ.update(OFFLINE)
    make_server(args.port, *args.load(args)).serve_forever()


if __name__ == "__main__":
    main()
