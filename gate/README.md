# tsumgi-gate

One address, one usage record and one status page in front of machines that run
[llama-swap](https://github.com/mostlygeek/llama-swap). llama-swap starts, stops and swaps models;
this package does only what it does not do.

| Part | What it is |
| --- | --- |
| `api.py` | `/v1/chat/completions`, `/v1/embeddings`, `/v1/audio/speech`, `/v1/audio/transcriptions`, `/v1/audio/voices`, `/v1/models`, `/v1/health`, `/v1/ready` |
| `fleet.py` | asks each machine what it has and runs, picks one for a call, lends GPUs out |
| `store.py` | who called which model, when, and how it ended. Never what was asked or answered |
| `audio.py` | VOICEVOX's own API, and any recording to 16 kHz mono WAV with ffmpeg |
| `overview.py`, `admin.py`, `ui/` | the status page |
| `engines/serve.py` | Faster-Whisper and Style-Bert-VITS2 as servers that llama-swap can start |

## Run it

```
tsumgi-gate hash-password          # for [admin] in the config
tsumgi-gate check gate.toml
tsumgi-gate serve gate.toml
```

It needs `ffmpeg` on the path. Start from [`examples/gate.toml`](examples/gate.toml) and
[`examples/llama-swap.yaml`](examples/llama-swap.yaml). **To add a model, edit only the llama-swap
config of its machine**; its `metadata` tells the gate what it is. Each machine must accept
calls only from the gate, because lending is enforced here. Strata answers only to host names it
knows: set `STRATA_ALLOWED_HOSTS` when `url` uses a name.

A service names itself with the `X-TSUMGI-Client` header (`[a-z0-9._-]`, up to 64). The name is not
checked, so it decides nothing.

## Lending a GPU

`POST /admin/api/lend` with `{"machine": "gpu-1", "gpus": [0]}` refuses new calls to every model that
uses the GPU (503, `gpu_lent`), lets the running ones finish, then unloads those models.
`/admin/api/return` takes it back; the next call loads the model again. Both survive a restart.

## Tests

`pytest` in this directory. The end-to-end tests start the real `llama-swap` (`LLAMA_SWAP` names the
binary) with stand-ins for the models, and are skipped without it. `tools/check_real.py` asks a real
model for what stand-ins cannot show: long input, tools and streaming.
