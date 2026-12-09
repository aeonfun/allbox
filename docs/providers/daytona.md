# daytona

Daytona sandboxes on the app.daytona.io platform. Install: `pip install 'allbox[daytona]'` (SDK `daytona` 0.x;
a 2.x SDK works through its `.v0` client). Key: `DAYTONA_API_KEY` (+ optional `DAYTONA_API_URL`).

## What allbox does

| op | how |
|---|---|
| create | default snapshot (1 vCPU / 1 GiB / 3 GiB) when it fits, else an image (`options.image`, default `python:3.12-slim`) with the asked resources; `ttl_minutes` from `life_s`, labels, no idle auto-stop |
| exec | up to 60 s and not streamed: one exec call. Else a detached session command; its output files are polled and streamed in chunks. Guest `timeout` gives exit 124 |
| put / get | one tar.gz through the toolbox file API; `get` with `file: true` downloads one file with no tar |
| list | `list(ListSandboxesQuery(labels=...))`, filtered again locally, destroyed boxes left out |
| destroy | `delete(wait=True)`; already gone = success |
| extend | `set_ttl` (the TTL counts from create, so allbox adds the box's age) |
| network | `update_network_settings`, then the box is read back; fails unless the record holds the new mode |
| pause / resume | stop / start (disk kept, memory and processes lost) |
| snapshot / drop_snapshot | `create_snapshot(name)` / `snapshot.delete`; create with `from` boots from it |
| url | `create_signed_preview_url(port)` (token in the URL, `options.url_ttl_s`, default 1 h) |

Network: `none` = `network_block_all`; `package` = `domain_allow_list` (at most 100 names, matched on SNI/Host;
the egress proxy re-signs HTTPS with Daytona's CA, which is in the box's CA bundle); `open` = default.

## Options

| option | default | meaning |
|---|---|---|
| `api_url` | `https://app.daytona.io/api` | API endpoint (or env `DAYTONA_API_URL`) |
| `target` | `us` | region |
| `image` | none | always build boxes from this image |
| `image_user` | `root` | user image boxes run as (registry images rarely ship sudo) |
| `snapshot` | Daytona default | snapshot for boxes without an image |
| `create_timeout_s` | `300` | create wait |
| `url_ttl_s` | `3600` | signed preview URL life |
| `package_hosts` | built-in list | replaces the `package` allow list |

## Gotchas

- Keys are per platform: the newer V2 project keys (`dtn_...`, api.daytona.com) get 401 on this endpoint and the
  reverse. allbox talks to the app.daytona.io platform.
- A snapshot box has the snapshot's size whatever you ask; allbox switches to an image build for bigger asks. The
  first build of an image takes minutes, later creates reuse the cache.
- Lower org tiers cap a box at 4 vCPU / 8 GiB / 10 GiB and limit even open boxes to Daytona's essential-services
  list. Raise `max` in config only when your org tier allows it.
- One HTTP call held open for many minutes through Daytona's proxy can die with a read timeout while the command
  is fine: long commands run detached and are polled with short calls, a launch retried after a dropped answer
  never runs twice (mkdir lock).
- Never `daytona sandbox delete --all` on a shared org: it deletes every box.
- Right after create a box can still say "creating" for a few seconds.
