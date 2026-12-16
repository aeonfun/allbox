# daytona

Daytona sandboxes on either of Daytona's two platforms. Install: `pip install 'allbox[daytona]'` (SDK `daytona`
2.x with its `v0-sdk` extra, which carries both clients). Key: `DAYTONA_API_KEY`.

| platform | API | keys | pick it with |
|---|---|---|---|
| **v2** (default) | `https://api.daytona.com` (the current platform, CLI 2.x) | project keys (`dtn_...`) | nothing (or `options.platform = "v2"`) |
| v1 | `https://app.daytona.io/api` (the older platform, CLI 0.x) | the older org keys | `options.platform = "v1"`, or an `options.api_url` on another host |

A key of one platform gets 401 on the other. `allbox providers` shows which platform's caps are in force.

Price (both platforms, www.daytona.io/pricing, checked 2026-12-09): $0.0504 per vCPU-hour, $0.0162 per GiB-hour of
memory, disk $0.000108 per GiB-hour past the first 5 GiB (allbox prices every GiB, a slight overestimate).

```toml
[providers.daytona]
key = "env:DAYTONA_API_KEY"
options = { platform = "v1" }   # only for the older platform
```

## v2: what allbox does

| op | how |
|---|---|
| create | `v2.create(image, resources=Resources(cpu=cores, memory, disk), labels, lifecycle_policy={timeout_seconds: life_s, on_timeout: delete}, region, idempotency_key=ref)`, then makes `/work`. With `from`: `create_from_snapshot` (it takes no network policy), then `update_network_policy` and a read back before anything runs. A create call that fails after the box was made finds it by its ref label and deletes it |
| exec | `process.start(argv, cwd, env)` (env through the API's env field) and its log stream followed live (resumed from the cursor if the stream drops); guest `timeout` gives exit 124 |
| put / get | one tar.gz through `fs.write_bytes` / `fs.read_bytes`, unpacked by a shell; `get` with `file: true` reads one file with no tar |
| list | the listing (`iter()`), filtered on labels here; destroyed boxes left out (search lags new boxes, so it is not used) |
| destroy | `delete` (waits until destroyed); already gone = success |
| extend | `update_lifecycle_policy(timeout_seconds=life_s)`, counted from now (checked live) |
| network | `update_network_policy` with the etag, then read back until the applied policy holds the mode |
| url | `ports.signed_preview_link(port)` (token in the URL, `options.url_ttl_s`, default 1 h) |

Network (all three checked live): `none` = `block_all`; `package` = `block_all` plus `allow_domains` (Daytona refuses
domains without `block_all`); `open` = no policy. Create with `none` or `package` reads the applied policy back
before it returns; a policy with CIDRs counts as not applied (CIDRs would widen any mode).

Sizes: Daytona counts cores, 1 core = 2 vCPU. allbox asks `ceil(vCPU / 2)` cores (so 1 vCPU gets 2) and reports
vCPU back. Per box up to 16 cores (32 vCPU) / 32 GiB. Default image `python-3.12-slim` (`options.image` or `--image`
for another; boxes run as root, no `curl` in the default image).

### v2 options

| option | default | meaning |
|---|---|---|
| `platform` | `v2` | `v1` for the older platform |
| `region` | `us` | region (`earth` = anywhere) |
| `image` | `python-3.12-slim` | image for every box |
| `create_timeout_s` | `300` | create wait |
| `url_ttl_s` | `3600` | signed preview URL life |
| `package_hosts` | built-in list | replaces the `package` allow list |

The v2 endpoint is fixed in the SDK; env `DAYTONA_V2_API_URL` points it elsewhere (a test environment).

### v2 gotchas

- Linux boxes are not persistent: no stop, start or pause (allbox declares none). The lifetime ceiling is 24 h.
- Right after create the network policy can say `pending` ("waiting for a live runner") for a second or two; allbox
  waits for `applied`, up to 60 s.
- The platform adds its own `name` label to every box.
- Snapshots (memory snapshots on v2) are not wired up yet; use v1 for snapshot and pause.

## v1: what allbox does


| op | how |
|---|---|
| create | default snapshot (1 vCPU / 1 GiB / 3 GiB) when it fits, else an image (`options.image`, default `python:3.12-slim`) with the asked resources; `ttl_minutes` from `life_s`, labels (plus a fresh `allbox-ref` when the request has none, so a create that times out finds and deletes its box), no idle auto-stop |
| exec | env goes into a file in a fresh 0700 dir (`fs.upload_file`), sourced and removed by the command, so values never sit in the exec request. Up to 60 s and not streamed: one exec call. Else a detached session command; its output files are polled and streamed in chunks. Guest `timeout` gives exit 124 |
| put / get | one tar.gz through the toolbox file API; `get` with `file: true` downloads one file with no tar |
| list | `list(ListSandboxesQuery(labels=...))`, filtered again locally, destroyed boxes left out (boxes in `error` or `build_failed` are listed, and `destroy` deletes them); a stopped or archived box carries `stopped` (its last update) |
| destroy | `delete(wait=True)`; already gone = success |
| extend | `set_ttl` (the TTL counts from create, so allbox adds the box's age) |
| network | `update_network_settings`, then the box is read back; fails unless the record holds the new mode |
| pause / resume | stop / start (disk kept, memory and processes lost); refused (`unsupported`) with `options.ephemeral` |
| snapshot | the raw `create_sandbox_snapshot` request (the SDK's `create_snapshot` waits for the whole save). `{"id","start":true,"labels","tail"}` answers `{"snapshot","ready":false}` at once; `{"id","snapshot"}` waits (one deadline, `options.snapshot_wait_s`) until the box is back from `snapshotting` and the snapshot `active`; `{"id"}` does both and drops the snapshot on any failure. Name: `options.snapshot_prefix` + install8 + folder8 (from the labels) + box8 + the 8 hex tail |
| create from | checks first, before any box: prefix name, the create's `install` label matching the name's, state `active`, at least the asked size (else kind `image` or `size`); the box runs as `image_user` |
| drop_snapshot | prefix names only; refuses a snapshot still saving (Daytona answers ok and keeps it); deletes, then reads back that it is going; already gone = success |
| list snapshots | `{"snapshots":true,"labels"}`: `snapshot.list` paged, prefix names only, labels from the name, filtered on `install`/`folder`/`tail` |
| url | `create_signed_preview_url(port)` (token in the URL, `options.url_ttl_s`, default 1 h) |

Network: `none` = `network_block_all`; `package` = `domain_allow_list` (at most 100 names, matched on SNI/Host;
the egress proxy re-signs HTTPS with Daytona's CA, which is in the box's CA bundle); `open` = default.

### v1 options

| option | default | meaning |
|---|---|---|
| `platform` | `v2` | `v1` picks this platform |
| `api_url` | `https://app.daytona.io/api` | API endpoint (or env `DAYTONA_API_URL`); a host other than api.daytona.com also picks v1 |
| `target` | `us` | region |
| `tier_max` | none | `{cpu, mem_gib, disk_gib}`: per-box caps of a higher org tier (raises the 4 / 8 / 10 default) |
| `image` | none | always build boxes from this image |
| `image_user` | `root` | user image boxes run as (registry images rarely ship sudo) |
| `snapshot` | Daytona default | snapshot for boxes without an image |
| `snapshot_prefix` | `allbox-snap-` | names of this install's snapshots; `drop_snapshot`, `from` and the snapshot list take only these |
| `snapshot_wait_s` | `900` | the snapshot wait's one deadline |
| `prebuilt` | none | `{NAME = "image ref"}`: a create's `prebuilt` NAME builds from that image |
| `root_images` | none | images whose user cannot make `/work`: Daytona builds a thin root layer once |
| `ephemeral` | `false` | ephemeral boxes (for a host that wants no stopped boxes): Daytona deletes one as soon as it stops; no pause/resume; an op on a stopped or stopping box fails kind `gone` |
| `create_timeout_s` | `300` | create wait |
| `url_ttl_s` | `3600` | signed preview URL life |
| `package_hosts` | built-in list | replaces the `package` allow list |

### v1 gotchas

- A snapshot box has the snapshot's size whatever you ask; allbox switches to an image build for bigger asks. The
  first build of an image takes minutes, later creates reuse the cache.
- Daytona caches a failed build per recipe too. A create that ends in `build_failed` counts a rebuild for that image
  (`providers/daytona/rebuilds.json` in the state folder) and retries once with `LABEL allbox.rebuild=N` added, which
  is a new recipe, so it builds afresh; later creates of that image use the same label. Two failures in one create
  fail with kind `image`, and the next create builds again with the next label.
- Lower org tiers cap a box at 4 vCPU / 8 GiB / 10 GiB and limit even open boxes to Daytona's essential-services
  list. On a higher tier set `options.tier_max = { cpu = 16, mem_gib = 32, disk_gib = 50 }` (config `max` can only
  lower caps).
- With the 2.x SDK the v1 client is `Daytona(...).v0`, which talks to app.daytona.io only; another `api_url` needs
  the 0.x SDK (`pip install 'daytona<1'`), else create fails with kind `unsupported`.
- `get` of a path that does not exist fails with kind `bad_request` (`gone` means the box is gone).
- One HTTP call held open for many minutes through Daytona's proxy can die with a read timeout while the command
  is fine: long commands run detached and are polled with short calls, a launch retried after a dropped answer
  never runs twice (mkdir lock).
- Never `daytona sandbox delete --all` on a shared org: it deletes every box.
- Right after create a box can still say "creating" for a few seconds.
