"""engines/serve.py with stand-ins for the two libraries: what the gate sends must reach them unchanged."""
import contextlib
import importlib.util
import json
import sys
import threading
import types
from pathlib import Path

import httpx
import pytest

spec = importlib.util.spec_from_file_location("serve", Path(__file__).parents[1] / "engines/serve.py")
serve = importlib.util.module_from_spec(spec)
spec.loader.exec_module(serve)


def run(load, args):
    server = serve.make_server(0, *load(args))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False)


def test_whisper(monkeypatch):
    seen = {}

    class WhisperModel:
        def __init__(self, path, **options):
            seen["load"] = (path, options)

        def transcribe(self, sound, **options):
            seen["sound"], seen["options"] = sound.read(), options
            return iter([types.SimpleNamespace(text="こん"), types.SimpleNamespace(text="にちは")]), None

    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=WhisperModel))
    server, http = run(serve.load_whisper, types.SimpleNamespace(model="/m", device="cuda", compute_type="float32", language="ja"))
    sound = b"RIFF\r\n--x\r\n\x00\xff binary \r\n"
    ask = lambda **data: http.post("/v1/audio/transcriptions", data={"model": "stt", **data}, files={"file": ("recording.wav", sound, "audio/wav")})
    assert ask().json() == {"text": "こんにちは"}
    assert seen["sound"] == sound and seen["options"]["language"] == "ja" and seen["load"][1]["local_files_only"]
    assert ask(language="en", response_format="text").text == "こんにちは" and seen["options"]["language"] == "en"
    refused = ask(response_format="srt")
    assert refused.status_code == 400 and refused.headers["connection"] == "close"  # it closes, so it says so
    assert http.post("/v1/audio/transcriptions", data={"model": "stt"}, files={"other": b"x"}).status_code == 400
    assert http.get("/health").text == "ok"
    server.shutdown()


def torch_parts(state):
    """The two parts of torch that the upsampling fix touches; `state` tells whether oneDNN is off right now."""
    @contextlib.contextmanager
    def flags(enabled):
        state.append(enabled)
        yield
        state.pop()

    class ConvTranspose1d:
        def forward(self, sound, output_size=None):
            return sound, output_size, list(state)
    return {"nn": types.SimpleNamespace(ConvTranspose1d=ConvTranspose1d),
            "backends": types.SimpleNamespace(mkldnn=types.SimpleNamespace(flags=flags))}


def test_upsampling_runs_without_onednn():
    state = []
    torch = types.SimpleNamespace(**torch_parts(state))
    serve.upsample_without_onednn(torch)
    assert torch.nn.ConvTranspose1d().forward("sound", output_size=3) == ("sound", 3, [False])
    assert state == []  # only while the layer runs: the other layers need oneDNN to be fast


def test_style_bert(monkeypatch, tmp_path, capfd):
    class Samples:
        def astype(self, _):
            return types.SimpleNamespace(tobytes=lambda: b"\x01\x00" * 100)

    class TTSModel:
        def __init__(self, **paths):
            self.paths = paths

        def load(self):
            pass

        def infer(self, text, **_):
            if text == "壊れる":
                raise RuntimeError(text)
            return 44100, Samples()

    package = "style_bert_vits2"
    japanese = types.SimpleNamespace(JP="JP")
    torch = types.SimpleNamespace(set_num_threads=lambda _: None, inference_mode=contextlib.nullcontext, **torch_parts([]))
    ignore = lambda *_, **__: None
    for name, module in {"torch": torch, "loguru": types.SimpleNamespace(logger=types.SimpleNamespace(remove=ignore)), package: types.ModuleType(package),
                         f"{package}.constants": types.SimpleNamespace(Languages=japanese), f"{package}.tts_model": types.SimpleNamespace(TTSModel=TTSModel),
                         f"{package}.nlp": types.SimpleNamespace(bert_models=types.SimpleNamespace(load_tokenizer=ignore, load_model=ignore))}.items():
        monkeypatch.setitem(sys.modules, name, module)
    (tmp_path / "sys.dic").touch()
    args = types.SimpleNamespace(model_dir=str(tmp_path), bert="/b", dictionary=str(tmp_path), device="cpu", threads=1, speaker=0, style="Neutral")
    with pytest.raises(SystemExit):
        serve.load_style_bert(args)  # no weights
    (tmp_path / "voice.safetensors").touch()
    server, http = run(serve.load_style_bert, args)
    assert False in torch.nn.ConvTranspose1d().forward("sound")[2]  # loading the voice turns the upsampling fix on
    sound = http.post("/v1/audio/speech", json={"input": "こんにちは", "voice": "f1"})
    assert sound.headers["content-type"] == "audio/wav" and sound.content[:4] == b"RIFF" and len(sound.content) == 244
    assert int.from_bytes(sound.content[24:28], "little") == 44100
    assert http.post("/v1/audio/speech", json={"voice": "f1"}).status_code == 400
    assert http.post("/v1/audio/speech", json={"input": "壊れる"}).status_code == 500
    assert "壊れる" not in "".join(capfd.readouterr())
    server.shutdown()
