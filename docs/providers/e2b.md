# e2b

Firecracker microVMs from E2B. Install: `pip install 'allbox[e2b]'` (SDK `e2b` 2.67+, Python 3.11+). Key: `E2B_API_KEY`.

## What allbox does

| op | how |
|---|---|
| create | `Sandbox.create(template, timeout=life_s, metadata=labels, lifecycle={on_timeout: kill, paused_retention})`, then makes `/work` for the exec user |
| exec | `commands.run` as `options.user` (default `user`), streamed; timeout = exit 124 |
| put / get | one tar.gz through the envd file API, unpacked by one shell command; `get` with `file: true` reads one file with no tar |
| list | `Sandbox.list(SandboxQuery(metadata=...))`, filtered again locally |
| destroy | `Sandbox.kill` (already gone = success), then waits up to `destroy_wait_s` until the listing drops the box (E2B's list lags a kill by seconds) |
| extend | `Sandbox.set_timeout(id, life_s)` |
| pause / resume | `Sandbox.pause` / `Sandbox.connect` |
| snapshot / drop_snapshot | `create_snapshot` (box runs on) / `Sandbox.delete_snapshot`; create with `from` starts from one |
| url | `https://` + `get_host(port)` (public to anyone with the link) |

Network: `none` = `allow_internet_access=False`; `package` = `network.allow_out` with the package hosts and
`deny_out 0.0.0.0/0` (E2B matches allowed names on TLS SNI or HTTP Host); `open` = default. Option
`deny_hosts` puts the IPv4 addresses of those hosts in `deny_out` on an open box.

`package` also closes E2B's DNS server path. Once `allow_out` names a domain, E2B allows all traffic (any port,
not only DNS) to its DNS servers, 8.8.8.8 by default, and `deny_out` cannot remove it. So a `package` box is
created with `network.dns_servers = []` (or `package_dns_servers`), and allbox resolves the allowed names on the
host and writes their IPv4 addresses (up to 4 each) to the box's `/etc/hosts`, then points `/etc/resolv.conf` at
`127.0.0.1` (or those servers) so other lookups fail at once. Registries still work: E2B matches allowed names on
SNI or Host, not on the address. A `*.name` host cannot be pinned, so names under it resolve only when listed
plainly too. E2B filters names only on HTTP port 80 (Host) and TLS 443 (SNI); other ports and QUIC see only the
CIDR rules, which drop everything in `package`.

## Options

| option | default | meaning |
|---|---|---|
| `templates` | `[{name="base", cpu=2, mem_gib=0.5, disk_gib=10}]` | sized templates to pick from, smallest that fits wins |
| `build_sized` | `true` | when no template fits, build a sized copy of `base_template` once (`allbox-base-<N>cpu-<MB>mb`) |
| `base_template` | `base` | source of sized copies |
| `user` | `user` | exec user (base template: passwordless sudo) |
| `paused_retention_s` | `86400` | how long E2B keeps a paused box before deleting it (min 1 h) |
| `api_url` | SDK default | API override |
| `package_hosts` | built-in list | replaces the `package` allow list |
| `package_dns_servers` | `[]` | IPv4 DNS servers a `package` box may reach (all traffic to them is allowed, so only resolvers you run); empty = none, names come from `/etc/hosts` |
| `destroy_wait_s` | `20` | how long destroy waits for the listing to drop a killed box |

## Gotchas

- CPU and RAM come from the template, not the create call. `base` is 2 vCPU / 512 MiB, too small for big builds
  (an npm install can run it out of memory). Ask `--mem 2` or more and allbox builds a sized template once (about
  20 s); it stays in your team until `e2b template delete`.
- `Sandbox.connect` resumes a paused box and billing restarts, so allbox refuses exec/put/get on a paused box:
  `resume` it first.
- When envd stops answering (`SandboxUnreachableException`, "channel closed") while list still says running, the
  guest most likely ran out of memory. Retrying the same box rarely helps; remove it and use a bigger size.
- Never run `e2b sandbox kill --all` on a shared team: it kills every box, not only yours.
- Big uploads can outlast the SDK request timeout: allbox gives each upload 120 s plus 2 s per MiB (max 15 min)
  and retries on timeouts. Each retry writes a new `/tmp/allbox-*.tgz` name: after a write times out, envd
  answers every later write to that path with `500: error opening file: ... permission denied`.
- Region is per project, not per box.

## Notes (2026-12-09)

- Price (e2b.dev/pricing, checked 2026-12-09): $0.000014 per vCPU-second, $0.0000045 per GiB-second of memory
  (0.0504 / 0.0162 per hour); disk is free (10 GiB Hobby, 20 GiB Pro).
- `resume` sets the box's timeout to the life it had left at `pause` (kept in `STATE/providers/e2b/paused.json`),
  or to the request's `life_s`, and reads it back. A box paused outside allbox resumes with 300 s.
- create sends the box's ref as the idempotency key; a create that fails after the box was made finds it by ref and
  kills it. With `from`, no sized template is built.
- The e2b SDK 2.67+ needs Python 3.11 or newer; on 3.10 the provider says so instead of pointing at the extra.
- `get` of a missing path fails with kind `bad_request` (`gone` means the box is gone).
