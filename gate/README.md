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
| `old_console.py` | the old TSUMGI's page, read into this one during a move |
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

## While the old TSUMGI still runs some models

List it as one machine with `kind = "openai"`, and give it `console = "http://old.example:9000"`, the
address in front of its `/admin`. The page then shows the machines behind it, whether each of its models
runs, and its record of use added to this one; a call that the gate passed on is counted once.

- Both pages need **the same user and password**. The login of whoever is looking is passed on to that
  address, and only there; the gate keeps no copy. Its `allowed_hosts`, if set, must contain the host
  name in `console`.
- If it does not answer, its models are shown as 停止; if only its page cannot be read, as 確認不可. The
  log says why. After a refused login (`HTTP 401`) it is asked again five minutes later.
- The page has no lend button meanwhile: an old Worker may use the same GPU, and the gate cannot stop it.

## The sky behind the page

Tokyo, looking south at 21:00 Japan time, on today's date. `ui/sky.js` holds 2,521 stars (magnitude 5.5 and
brighter) and works out where they stand; it asks no other site. `scripts/make_sky.py` wrote the list from
[d3-celestial](https://github.com/ofrohn/d3-celestial), which was made from XHIP (Anderson & Francis, 2012;
VizieR V/137D). Keep `ui/sky.LICENSE.txt` and the credit at the top of `sky.js` wherever the list goes.

## Lending a GPU

`POST /admin/api/lend` with `{"machine": "gpu-1", "gpus": [0]}` refuses new calls to every model that
uses the GPU (503, `gpu_lent`), lets the running ones finish, then unloads those models.
`/admin/api/return` takes it back; the next call loads the model again. Both survive a restart.

## Tests

`pytest` in this directory. The end-to-end tests start the real `llama-swap` (`LLAMA_SWAP` names the
binary) with stand-ins for the models, and are skipped without it. `tools/check_real.py` asks a real
model for what stand-ins cannot show: long input, tools and streaming.
