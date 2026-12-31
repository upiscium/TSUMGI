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
| `model_swap.py`, `model_command.py`, `gguf.py` | `tsumgi-model`, on a GPU machine: another model behind the same name, and back |
| `check_real.py` | asks a real model for what stand-ins cannot show |
| `engines/serve.py` | Faster-Whisper and Style-Bert-VITS2 as servers that llama-swap can start |

## Run it

```
tsumgi-gate hash-password          # for [admin] in the config
tsumgi-gate check gate.toml
tsumgi-gate serve gate.toml
```

It needs `ffmpeg` on the path. Start from [`examples/gate.toml`](examples/gate.toml) and
[`examples/llama-swap.yaml`](examples/llama-swap.yaml). **To add a model, edit only the llama-swap
config of its machine**; its `metadata` tells the gate what it is. Strata answers only to host names it
knows: set `STRATA_ALLOWED_HOSTS` when `url` uses a name.

A service names itself with the `X-TSUMGI-Client` header (`[a-z0-9._-]`, up to 64). The name is not
checked, so it decides nothing.

## Install it

Both parts are built from the same commit, with the versions that the tests use. The front machine
gets the gate, every GPU machine gets llama-swap and `serve.py`; the engines and models are yours.

```
nix build github:upiscium/TSUMGI/COMMIT#gate --profile /nix/var/nix/profiles/tsumgi-gate
nix build github:upiscium/TSUMGI/COMMIT#gate-machine --profile /nix/var/nix/profiles/tsumgi-machine
```

Each profile holds its systemd unit in `lib/systemd/system/`. Copy it to `/etc/systemd/system/`,
create the user it names (or name one that can already read the engines, in a drop-in), put the config
where it says, then `systemctl enable --now` it. The same command with another commit updates;
`nix profile rollback --profile PROFILE` and a restart go back.

| File | Holds | Readable by |
| --- | --- | --- |
| `/etc/tsumgi-gate/gate.toml`, `/etc/tsumgi-gate/gpu-1.key` | the settings, and the key of one machine | `tsumgi-gate` |
| `/etc/tsumgi-machine/llama-swap.yaml` | the models | `tsumgi-machine` |
| `/etc/tsumgi-machine/env` | `LLAMA_SWAP_KEY=` the same key, `LISTEN=` address and port | root |

**Each machine must accept calls only from the gate**, because lending is enforced there. Make the
key with `openssl rand -hex 32`, and let the firewall admit only the gate: the key travels in plain
text unless `url` is https. If the page says that a running machine does not answer, look for
`HTTP 401` in the gate's log: the two keys differ.

## Lending a GPU

`POST /admin/api/lend` with `{"machine": "gpu-1", "gpus": [0]}` refuses new calls to every model that
uses the GPU (503, `gpu_lent`), lets the running ones finish, then unloads those models.
`/admin/api/return` takes it back; the next call loads the model again. Both survive a restart.

## Changing the model behind a name

`tsumgi-model` runs on the GPU machine and is for llama.cpp with GGUF files. Its settings are in
[`examples/models.toml`](examples/models.toml), as `/etc/tsumgi-machine/models.toml`. In
`llama-swap.yaml` the name gets two entries, which must share a group with `swap: true`:

```yaml
models:
  chat-27b:
    cmd: /nix/var/nix/profiles/tsumgi-machine/bin/tsumgi-model run current --port ${PORT}
    metadata: { kind: chat, gpus: [0, 1], limits: { input_tokens: 188416, output_tokens: 8192 } }
  chat-27b-candidate:
    cmd: /nix/var/nix/profiles/tsumgi-machine/bin/tsumgi-model run candidate --port ${PORT}
    unlisted: true
    ttl: 600
groups:
  chat: { swap: true, exclusive: false, members: [chat-27b, chat-27b-candidate] }
```

Run it as the user of llama-swap, with its key, in a unit of its own so that a lost connection does not
matter, and stop it with `systemctl stop`:

```
systemd-run --pty --unit=tsumgi-model -p User=tsumgi-machine -p TimeoutStopSec=15min -p KillMode=mixed \
  -p EnvironmentFile=/etc/tsumgi-machine/env /nix/var/nix/profiles/tsumgi-machine/bin/tsumgi-model status
```

| Command | What it does | Chat stops |
| --- | --- | --- |
| `adopt FILE` | once: names the file in use today | no |
| `pick OWNER/REPO` | which files fit the GPUs and keep the length of the input | no |
| `put OWNER/REPO/blob/COMMIT/FILE` | downloads, checks the SHA-256, keeps it as the candidate | no |
| `try --ask-file FILE` | the checks of `check_real.py`, the speed, and your own text, for both models | yes |
| `switch`, `back` | uses the candidate, or the model from before | yes |
| `drop previous`, `drop candidate` | deletes the files | no |

The gate refuses new calls meanwhile (503, `model_held`) and lets the running ones finish; the machine
asks for that at `/machine/hold` of the gate, signed with its own key. After `try` the model in use is
back, whether the candidate passed, failed, did not start, or you stopped it. After a power cut it is
too: a trial changes nothing on the disk, and a `switch` that had not finished starts the old model.
Nothing of your text or the answers is kept.

## Tests

`pytest` in this directory. The end-to-end tests start the real `llama-swap` (`LLAMA_SWAP` names the
binary) with stand-ins for the models, and are skipped without it. `tsumgi_gate/check_real.py` asks a
real model for what stand-ins cannot show: long input, tools and streaming.
