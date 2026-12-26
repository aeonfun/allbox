# luxor

Luxor Agent Cloud (ex-Tenki): Ubuntu 24.04 VMs, 1 to 32 vCPU, up to 128 GiB, pause with memory kept.
Install: `pip install 'allbox[luxor]'` (SDK `luxor-ai` 1.13.0+, re-exports `tenki_sandbox`). Key: `LUXOR_API_KEY` (`lx_...`).

## What allbox does

| op | how |
|---|---|
| create | `Client.create(cpu_cores, memory_mb, disk_size_gb (min 5), max_duration=life_s, pause_retention, metadata=labels, tags=["allbox"], allow_inbound, allow_outbound)`, then makes `/work` for user `tenki` |
| exec | `bash -lc` (login shell), cwd as `cd DIR &&`; streamed through `start(stream_only=True)`; with timeout_s it runs under `timeout -k 10 N` so the whole process group (children started with `&` too) dies at the limit, exit 124 (Luxor's API timeout alone kills only the top process; it stays as a backstop 30 s later); a signal kill = 128+N |
| put / get | tar staged under `/home/tenki` (the file API is rooted there), moved by a shell; `get` with `file: true` under home reads one file with no tar |
| list | `list(tags=["allbox"])`, filtered on metadata here, terminated boxes left out |
| destroy | `terminate` (already gone = success) |
| extend | `update(sticky=False, max_duration=life_s)`, counted from now |
| pause / resume | `pause` / `resume` (memory and processes kept, about 1 s each) |
| snapshot / drop_snapshot | `snapshot()` / `snapshots.delete`; create with `from` restores (memory included) |
| url | `expose_port(port)` (needs `options.allow_inbound = true`); public with no auth |

Network: `none` = `allow_outbound=False`; `open` = default; `package` = per-box `allow_domains` and is declared
only with `options.egress_allowlist = true`. Egress allow lists are on in every workspace (Luxor support can only
turn them off for one), so the option is an opt in, not a support ask.

## Options

| option | default | meaning |
|---|---|---|
| `egress_allowlist` | `false` | adds `package` (allow lists are on in every workspace unless support turned them off) |
| `allow_inbound` | `false` | let `url` expose ports |
| `pause_retention_s` | `600` | how long a box Luxor paused at max duration is kept before Luxor drops it (clamped to 60 s .. 24 h) |
| `image` | Luxor base | a Luxor registry image used when the request names none (a request's `image` is any OCI ref, by tag or digest) |
| `image_timeout_s` | `900` | how long the first create of an OCI image (per image and size) may wait while Luxor converts it |
| `url_ttl_s` | none | life of an exposed URL |
| `api_url` | SDK default | API override |

## Gotchas

- At max duration Luxor PAUSES the box, it does not kill it: compute billing stops and the paused state is kept
  until the pause retention ends. Paused time does not count toward max duration; a resumed box gets a fresh window.
  So allbox does not treat Luxor's limit as the TTL (`native_ttl` is off): the host's reaper (or `allbox reap`)
  terminates the box at its TTL, paused or not, unless it was created with `--keep`. `max_duration = life_s` stays as
  a backstop that stops compute if no reaper runs.
- Price (luxor.ai/docs/pricing, checked 2026-12-09): $0.000014 per vCPU-second, $0.0000045 per GiB-second of
  memory, disk $0.00000003 per GiB-second past 5 GiB free (per hour 0.0504 / 0.0162 / 0.000108; allbox prices every
  disk GiB). Paused boxes and snapshots bill as storage ($0.20 per GiB-month), not in the estimate.
- A create call that fails after the box was made finds it by its ref and terminates it. `get` of a missing path
  fails with kind `bad_request`.
- `update(max_duration=...)` needs `sticky` set in the same call and counts from now, not from create.
- Metadata keys that look like secrets (a key named `token`) are rejected: never call a label a token.
- The 5 GB default disk has only about 2 GB free; ask `--disk 20` or more for repos and installs.
- No Docker in the base image: `sudo apt-get install -y docker.io && sudo systemctl start docker`.
- A request's `image` is an OCI ref by tag or digest (`python:3.12-slim`, `ghcr.io/o/r@sha256:...`), created through the SDK's
  `container_image`: the first create per image and size waits 20 s to 6 min while Luxor converts it, later ones ~3-9 s.
  Every command runs as root, also when the image has another `USER` (the box gets the tag `<tag>-root`; a box made
  from its snapshot keeps it), in a plain `bash -c`: a login shell would reset the image's PATH (go, cargo); /home/tenki is still there for the file API. Private registries need a
  registry credential in the workspace settings. Images with no shell or not linux/amd64 fail kind image. With both a tag and a
  digest the digest wins; one that does not exist fails kind image (digest refs work since 2026-12-26).
- Prebuilt images have a minimum size (for example 2 vCPU / 4 GiB); a smaller ask is refused and no box is made.
- exec refuses a paused box: resume restarts billing, so it is never done implicitly. A box paused past its life
  (Luxor's max_duration pause: `timeout_at`, else the create time plus the `allbox-life` label, at or before
  `paused_at`) fails kind `gone`, so a caller takes a fresh box; one paused inside its life fails kind `other`.
- Never use the CLI's bulk terminate forms (`--tags`, `--paused`): they hit the whole workspace.
