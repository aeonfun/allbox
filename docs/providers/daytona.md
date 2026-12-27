# daytona

Daytona sandboxes on either of Daytona's two platforms. Install: `pip install 'allbox[daytona]'` (SDK `daytona`
2.20+ with its `v0-sdk` extra, which carries both clients). Key: `DAYTONA_API_KEY`.

| platform | API | keys | pick it with |
|---|---|---|---|
| **v2** (default) | `https://api.daytona.com` (the current platform, CLI 2.x) | project keys (`dtn_...`) | nothing (or `options.platform = "v2"`) |
| v1 | `https://app.daytona.io/api` (the older platform, CLI 0.x) | the older org keys | `options.platform = "v1"`, or an `options.api_url` on another host |

Keys made for either platform worked on both when checked live on 2026-12-27. `allbox providers` shows which platform's caps are in force.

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
| create | `v2.create(image, resources=Resources(cpu=cores, memory_mib, disk_mib), user, labels, lifecycle_policy={timeout_seconds: life_s, on_timeout: delete}, region, idempotency_key=ref)`, then makes `/work`. A registry ref image is imported first (below). A create call that fails after the box was made deletes it: the box the error names (`sandbox_id`, a create that ended in error), else the one with its ref label; one already gone is fine |
| create from | checks first, before any box: prefix name, the create's `install` label matching the name's, snapshot `ready` (else kind `image`). Then `create_from_snapshot` (it takes no network policy, size or user: the snapshot's own), the size checked (a box smaller than the ask is deleted, kind `size`), then `update_network_policy` and a read back before anything runs |
| exec | `process.start(argv, cwd, env)` (env through the API's env field) and its log stream followed live (resumed from the cursor if the stream drops); guest `timeout` gives exit 124 |
| put / get | one tar.gz through `fs.upload_file` / `fs.read_bytes`, unpacked by a shell; `get` with `file: true` reads one file with no tar. A put has no total limit: it fails (kind `transfer`, after 3 tries) only when no byte moves for `options.put_idle_s` |
| list | the listing (`iter()`), filtered on labels here; destroyed boxes left out (search lags new boxes, so it is not used) |
| destroy | `delete` (waits until destroyed); already gone = success |
| extend | `update_lifecycle_policy(timeout_seconds=life_s)`, counted from now (checked live) |
| network | `update_network_policy` with the etag, then read back until the applied policy holds the mode |
| url | `ports.signed_preview_link(port)` (token in the URL, `options.url_ttl_s`, default 1 h) |
| snapshot | `sandbox.create_snapshot(name)`: memory and disk, the box keeps running. `{"id","start":true,"labels","tail"}` answers `{"snapshot","ready":false}` at once; `{"id","snapshot"}` waits (`options.snapshot_wait_s`) until the snapshot is `ready`; `{"id"}` does both and drops the snapshot on a failed wait. Same names as v1 (box8 = 8 lowercase letters and digits of the `sbx_` id) |
| drop_snapshot | prefix names only; refuses a snapshot still saving; `snapshots.delete`, then reads back that it is gone; already gone = success |
| list snapshots | `{"snapshots":true,"labels"}`: `snapshots.iter()`, prefix names only, labels from the name |
| pause / resume | only with `options.persistent = true` (boxes made `persistent`): `pause` keeps memory and processes, `resume` restores them (a running box is no error; `life_s` = the life left, the delete timeout is set to it, else to the deadline the box had). Pausing a paused box is no error. Not declared otherwise |

Network (all three checked live): `none` = `block_all`; `package` = `block_all` plus `allow_domains` (Daytona refuses
domains without `block_all`); `open` = no policy. Create with `none` or `package` reads the applied policy back
before it returns; a policy with CIDRs counts as not applied (CIDRs would widen any mode).

Sizes: Daytona counts cores, 1 core = 2 vCPU. allbox asks `ceil(vCPU / 2)` cores (so 1 vCPU gets 2) and reports
vCPU back. Per box up to 16 cores (32 vCPU) / 32 GiB by default (`options.tier_max` for a bigger plan). The asked
cores are a floor (reserved and billed), not a limit: without `cpu_max` a box boots with the deployment's CPU cap and
`nproc` says 32 whatever was asked (checked live 2026-12-16 on 2, 4 and 16 vCPU asks). `options.cpu_max = "ask"`
gives a fixed shape (nproc = the ask); a number caps it at that many vCPU.

Images: `options.image` or `--image` takes a v2 image name (`python-3.12-slim`, the default) or an `img_` id as is.
A registry ref (anything with `/`, `:` or `@`, e.g. `ghcr.io/foundry-rs/foundry:latest`) is imported with
`images.pull` (about 6 s, the key needs `write:images`) and its `img_` id cached per ref in
`providers/daytona/v2-images.json` in the state folder; a cached id is read first and imported again when it is gone
or not `ready`, and a tag (not a `@sha256:` digest) after `options.image_refresh_s`. Boxes run as `root`
(`options.image_user`), so an image whose own user cannot make `/work` works.

### v2 options

| option | default | meaning |
|---|---|---|
| `platform` | `v2` | `v1` for the older platform |
| `region` | `us` | region (`earth` = anywhere) |
| `image` | `python-3.12-slim` | image for every box |
| `image_user` | `root` | user boxes run as (`""` = the image's own user); not for `from` boxes |
| `import_images` | `true` | `false` passes registry refs through unimported |
| `image_refresh_s` | `86400` | re-import a tag ref after this long |
| `import_timeout_s` | `900` | import wait |
| `image_region` | none | region an import lands in: one region such as `us-east-ash-1`, not a group like `us` (refused "too broad"); none = the server's pick |
| `cpu_max` | none | `"ask"` = nproc is the ask (fixed shape); a number = at most that many vCPU; none = burst to the deployment cap |
| `persistent` | `false` | persistent boxes: declares and allows pause / resume; create opts out of any project idle timeout; ops wake a sleeping box |
| `tier_max` | none | `{cpu, mem_gib, disk_gib}`: per-box caps of the org's plan |
| `snapshot_prefix` | `allbox-snap-` | names of this install's snapshots |
| `snapshot_wait_s` | `900` | the snapshot wait's deadline |
| `create_timeout_s` | `300` | Daytona's deadline to place and boot a new box (sent as `create_timeout_seconds`); past it the create fails and the box is deleted |
| `wake_queue_s` | `45` | how long a resume or start may queue for capacity (sent as `queue_timeout_seconds`); past it the op fails kind `outage` and the box stays paused or stopped |
| `put_idle_s` | `180` | a put try fails after this long with no byte moving |
| `url_ttl_s` | `3600` | signed preview URL life |
| `package_hosts` | built-in list | replaces the `package` allow list |

Key scopes: boxes need `write:sandboxes` (plus read); snapshots also `write:snapshots` (and read); registry imports
`write:images` (and read). A key without them fails those ops with kind `auth`.

The v2 endpoint is fixed in the SDK; env `DAYTONA_V2_API_URL` points it elsewhere (a test environment).

### v2 gotchas

- Linux boxes are not persistent unless `options.persistent`: no pause otherwise (allbox declares none). The
  lifetime ceiling is 24 h. A persistent create sends `idle_expiry_seconds = DISABLED` (-1), so no idle pause or stop
  handed down from the project's lifecycle defaults applies: Daytona never pauses a box on its own, the host does.
- Daytona re-arms the full `timeout_seconds` on every start and resume (SDK 2.16 docs). So a resume (the op, or the
  wake below) sets the delete timeout back to the life left: the op's `life_s`, else the `timeout_at` read before it.
- With no free capacity Daytona queues a create, resume or start instead of refusing it, up to 24 h by default, and a
  client that stops waiting does not cancel it. allbox always sends its own deadline (`create_timeout_s`,
  `wake_queue_s`), so a caller can move to another provider and no box starts later unused.
- exec, put, get, snapshot, network and url wake a persistent box found `paused`/`pausing` (resume, memory kept) or
  `stopped`/`stopping` (start, disk only) before they run. A box whose delete deadline came while it slept is deleted
  and the op fails kind `gone`, so the caller takes a fresh box. extend leaves a paused box paused.
- Right after create the network policy can say `pending` ("waiting for a live runner") for a second or two; allbox
  waits for `applied`, up to 60 s.
- The platform adds its own `name` label to every box.
- In `none` and `package` boxes a port 53 query to any IP (8.8.8.8, or TEST-NET 192.0.2.1 that routes nowhere) gets
  an answer, always REFUSED with no records, and a TCP connect to any IP on 443 completes a TLS handshake that then
  carries nothing: Daytona's own interceptor, not the internet (names do not resolve, HTTPS outside the list fails;
  checked live 2026-12-16). An egress probe that counts any answer on port 53 as "reached" flags this.
- A box made from a snapshot gets the asked policy set explicitly (the snapshot may hold its box's policy).
- Live 2026-12-16: create 1.3 to 3 s, snapshot ready in under 10 s (memory 185 MB), create from snapshot 5.2 s with
  files and running processes kept, pause 4 to 6 s, resume 2.4 to 2.9 s, registry import about 6 s.
- A registry ref passed straight to `create` is refused (`ImageNotFoundError`): allbox imports it first.
- An import with `region="us"` is refused "too broad for an image": allbox passes `image_region` (unset = the
  server's pick, us-east-ash-1), and `us` boxes create from it. Re-importing a ref already held returns the same
  anonymous image at once (idle expiry 1 h). Live 2026-12-16 with full-scope keys on both orgs: import + create 1.3
  to 10 s (unblob by digest 9.6 to 10.3 s), snapshot ready 2.4 to 2.6 s, create from it 5.1 to 5.3 s with file and
  process kept, snapshot and image drops gone on read back.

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
