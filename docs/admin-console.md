# Operator console

A small read-only web console served by Control. It shows which functions
work, on which machine and who used them, and checks a Hugging Face model URL
before anyone deploys it.

It never changes a Worker, a Job or a deployment. Swapping a model stays a
manual, reviewed operation.

## Security: password (HTTP Basic)

With `username` and `password_hash` set (below), every `/admin` route asks for
HTTP Basic credentials, so the console can sit behind a public HTTPS proxy.
Without them **there is no login**: anyone who can reach `/admin` can read every
Worker's state and usage and ask the Hugging Face API about a model, so treat it like an
internal dashboard:

- It is **off** unless the Control config enables it.
- Without a password, do not expose `/admin` on a public listener: route only
  `/v1/` to the outside. With one, expose it only over HTTPS.
- Optional `allowed_hosts` (below) rejects requests whose `Host` header is not
  on the list. That blocks a DNS-rebinding page, which could otherwise read
  the console through an operator's browser.
- The page sends a strict `Content-Security-Policy` (scripts and styles from
  Control itself only), and everything it shows is inserted as text, never as
  HTML.
- `POST /admin/api/model-check` requires `Content-Type: application/json`, so
  a page on another origin cannot trigger it from an operator's browser
  without a CORS preflight.

## Enabling it

In the Control config:

```toml
[admin_ui]
enabled = true
```

Then open `http://<control>:9000/admin`. The setting must be a TOML boolean.

```toml
[admin_ui]
enabled = true
allowed_hosts = ["control.example.lan", "10.12.2.13"]   # optional
```

`allowed_hosts` lists the host names (without port) the console may be opened
under. Leave it out to accept any `Host` header.

## Password

Make a hash (at least 12 characters; the password itself is never stored):

```sh
python -m tsumgi.control.admin_auth
```

Put the printed line in the Control config:

```toml
[admin_ui]
enabled = true
username = "ops"
password_hash = "scrypt$16384$8$1$...$..."
trusted_proxies = ["10.12.1.1"]   # the reverse proxy in front of Control
```

Both keys are required together, and Control refuses to start with only one or
with a hash it cannot run. After 5 wrong attempts within 5 minutes a client
gets 429 until the window passes (an IPv6 /64 counts as one client). Failures
are logged, and at most two password checks run at once.

### First-run setup (no hash in the config)

Instead of a hash, give Control a file to keep the credentials in:

```toml
[admin_ui]
enabled = true
credentials_file = "/var/lib/tsumgi-control/admin-credentials.json"
trusted_proxies = ["10.12.1.1"]
```

While the file does not exist, `/admin` shows only a setup page, and every other
console path answers 403. Control writes a one-time setup code to its log
(`journalctl -u tsumgi-control`) and to `<file>.setup-code` (mode 0600).
Open `/admin`, enter the code, a user name and a password (12 characters or more).
The hash goes into the file (mode 0600), the code is deleted, and the normal
login applies from then on. Wrong codes count against the same lockout as wrong
passwords. The code survives a restart until the setup is done.

The code is what stops a stranger from claiming the console first, so keep it
out of chat and tickets. To reset the password, delete the credentials file and
restart Control: a new code is written. Use `credentials_file` or
`username` + `password_hash`, not both.

**Set `trusted_proxies` in any proxied setup.** Without it all clients share one
lockout, so a stranger could lock the operator out of the setup page or the
login by sending wrong attempts. Control logs a warning when it is empty.

`trusted_proxies` lists the peer addresses allowed to name the real client in
`X-Forwarded-For` (the rightmost entry is used). From any other peer the header
is ignored. Without it, every request behind a proxy looks like the proxy and
shares one lockout, so set it when a proxy fronts Control. Better still, let
only the proxy reach Control's port. Use it only over HTTPS: Basic credentials
are not encrypted. Pair it with `allowed_hosts` when exposing the console.

## What it shows

The page has three views: what works now, who used it, and the model check. It draws only from
`GET /admin/api/overview`, refreshed every 5 seconds.

- **Functions.** One line per thing a caller can use: each public chat model, and one line each for embedding,
  decision, speech and transcription, however many models serve it. A line has the state, the last use and,
  when opened, the route, the model names and the limits.
- **Machines and GPUs.** Workers grouped by machine, each GPU with what uses it and its memory. A stopped
  machine is one line with the time it stopped; its old readings are not shown.
- **Usage.** Jobs of the last 7 or 30 days per client name (`X-TSUMGI-Client`, see
  [Client names](control-plane.md#client-names)). Names that start with `bench-` are counted apart as
  measurements. Jobs without a name are one line.

**A fact nobody reported is left out.** The document has no key for it and the page draws no line, so there is
no placeholder to interpret. GPU temperature appears only above 80 °C, free disk only below 10 GB and free
memory only below 5 %, each as an alert. Failures in the last hour are an alert too. Its reason is shown only
for errors with a fixed meaning; text from a Worker is never quoted.

| State | Meaning |
| --- | --- |
| 使える / 処理中 | at least one Worker is online / has a running Job |
| 止まっている | the Workers stopped answering |
| 止めてある | the Workers were taken offline or shut down cleanly, are draining, or none is registered |

"Last used" ignores measurements and looks at every Job. Counting reads the `jobs` table at most once every
30 seconds, however many pages are open.

### Names

Control does not know which Workers share a machine, or what a model is for. Both names are optional:

```toml
[admin_ui.labels]                      # a public model, or a capability such as "text.embed"
"my-chat-model" = "文章を作る"

[admin_ui.machines]                    # a machine and its Workers
"rack-1" = ["gpu-worker", "gpu-worker-audio"]
```

Without them a chat model is listed by its model name, and a Worker by its own id (a sub worker sits with the
Worker that owns its GPU).

### Worker telemetry

Workers attach a snapshot to their heartbeats as `metadata["telemetry"]`
(schema `worker-telemetry-v1`). A background task refreshes it every 30 s, so
a slow `nvidia-smi` never delays a heartbeat, and a collection failure is
recorded in the snapshot (`errors`) instead of stopping the Worker.

```toml
[worker]
telemetry_interval_seconds = 30   # 0 turns telemetry off
```

Inside an LXC container, memory and CPU count describe the container, not the
Proxmox host. The load average is collected but not shown: on Proxmox three
containers on one node reported identical values, so it does not tell
containers apart. A snapshot older than 120 s is not shown. A Worker that sends
no telemetry still appears, without live values.

## Model check

Enter a Hugging Face model page URL, a `/blob/<rev>/<file>.gguf` URL, or
`owner/repo`. Control reads only public metadata from `huggingface.co` and
reports:

- whether the repository is reachable, public (not gated), and licensed;
- the GGUF files, their sizes, and SHA-256 digests, pinned to the commit the
  revision resolved to;
- an estimate, per Worker, of whether the weights fit in VRAM, need CPU/GPU
  hybrid offload, or are too large. This is a rough guide, not a guarantee;
  the real test is loading the model on a Worker;
- the manual steps that would deploy it.

Limits, on purpose:

- Only `https://huggingface.co` (or `hf.co`) is contacted. The URL is parsed
  strictly and never fetched as given.
- Only GGUF is supported, because the current backends load GGUF.
- Private and gated repositories are rejected.
- No weights are downloaded and nothing is deployed.
- Responses above 5 MiB are refused, at most two Hugging Face requests run at
  once, and one check gives up after 30 s. Request bodies above 4 KiB are
  refused.
- A listing is cut after 5 pages of files and the result says so.
- A URL that names a branch containing `/` is ambiguous (`/blob/feature/x/m.gguf`),
  so give the commit hash as the revision instead.
- Hugging Face errors are reported as 502 (429 and 5xx) or 400 (a renamed
  repository answers with a redirect, which is not followed).

## API

| Route | Purpose |
| --- | --- |
| `GET /admin` | the page (`/admin/app.js`, `/admin/app.css` are its assets) |
| `GET /admin/api/overview` | the document the page draws: functions, machines, alerts, usage |
| `GET /admin/api/workers` | every Worker's status as JSON |
| `POST /admin/api/model-check` | body `{"url": "..."}`; returns the check result |
