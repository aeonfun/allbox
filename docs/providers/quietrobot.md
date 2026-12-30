# quietrobot

Quiet Robot Sandboxes: Linux microVMs (Debian 12, x86_64) whose network mode is enforced outside the box and
can change while it runs. Install: `pip install 'allbox[quietrobot]'` (SDK `quietrobot-sandboxes` 0.13+, no other
packages). Key: `QR_API_KEY`, or config `providers.quietrobot.key`.

## What allbox does

| op | how |
|---|---|
| create | `Sandboxes.create(ephemeral=True, timeout_sec=life_s, metadata=labels, egress=...)`, then makes `/work` for the exec user |
| exec | a background command read as it runs, as user `sandbox` (passwordless sudo), up to 24 h; timeout = exit 124 |
| put / get | one tar.gz through the file API, unpacked by one shell command; `get` with `file: true` reads one file with no tar |
| list | `Sandboxes.list(metadata=...)`, filtered again locally; stopped boxes are left out |
| destroy | `Sandbox.destroy` (already gone = success) |
| extend | `Sandbox.set_timeout(life_s)`, counted from now |
| network | `Sandbox.set_egress`, then the box is read back to check the mode |
| url | `ports.expose(port)`: a private address, with its token in the URL |

## Network

| mode | egress | what gets out |
|---|---|---|
| `none` | `deny` | nothing |
| `package` | `allowlist` | the package hosts plus `--host`, on ports 80 and 443 |
| `open` | `open` | the internet |

The rules are applied outside the box, so root in it cannot lift them. `none` and `package` also stop programs that
ignore the proxy variables (a raw TCP connection times out). `allbox net BOX MODE` changes a running box, and
connections already open stop carrying data too. create and `network` fail when the box's own record does not show
the mode asked for; a create that fails this way deletes its box.

If your Quiet Robot organization has default deny rules (Policies page), they stay on in `package` and `open`.

## TTL

- Every box is ephemeral with a time limit equal to its TTL, so Quiet Robot destroys it even when your machine is off.
- That clock stops while a box is paused. allbox never pauses one, but Quiet Robot does on a Free account after
  15 idle minutes, and on any account whose balance runs out. So `native_ttl` is false and allbox's reaper (or
  `allbox reap`) also deletes the box at its TTL, paused or not.
- `--ttl 0 --keep` makes a box with no time limit. A Free account cannot.

## Options

`[providers.quietrobot] options = {...}`:

| option | default | meaning |
|---|---|---|
| `cpu_class` | `eco` | `eco` (shared CPUs) or `performance` (dedicated); the price estimate follows it |
| `template` | `base` | template of a box that names no `--image`: an official one or your own |
| `prebuilt` | none | table of prebuilt name to template |
| `package_hosts` | allbox's list | replaces the `package` allow list (at most 200 rules with `--host`) |
| `url_access` | `private` | `public` gives a URL anyone can open, with no token |
| `put_never` | none | folder paths never put in a box |
| `api_url` | `https://api.quietrobot.ai` | another API address |

`--image NAME` picks a template (`base`, `minimal`, `ubuntu`, `code-interpreter`, `docker`, ... or your own), not a
registry image.

## Sizes and prices

A box has one of these sizes; an ask in between is rounded up, and the estimate and cost cap use the size given.

| class | vCPU / GiB | list price (checked 2026-12-29) |
|---|---|---|
| `eco` | 1/2, 2/4, 4/8, 8/16 | $0.025 per vCPU hour + $0.01 per GiB hour |
| `performance` | 1/2, 1/4, 2/4, 2/8, 4/8, 4/16, 8/16 | $0.05 per vCPU hour + $0.0145 per GiB hour |

Disk is 8, 16 or 32 GB at no extra charge while the box runs. From https://quietrobot.ai/docs/sandboxes/plans-and-limits.

A Free account ($1 of usage, once) runs 1 box at a time, 1 h per box and 2 h a day, with no `open` network: use
`--network package` or `none`, and `--ttl 60` at most.

## Notes

- A box with a 16 or 32 GB disk takes several seconds longer to start than one with 8 GB. Ask for `--disk` only when
  you need it.
- `allbox url` hides the token: `--show-token` prints the working URL. It opens in a browser, which keeps a cookie. A
  script can send the token in the `X-QR-Preview-Token` header instead.
- An organization can make commands wait for a person (approval rules). allbox does not wait: exec fails and says
  which rule held the command. If the rule holds `sudo`, create fails too, since `/work` needs it.
- A create whose answer was lost is sent again with the same `Idempotency-Key`, so it never makes a second box.
- No `pause` op: the provider's clock stops while a box is paused, so its own time limit would no longer hold.
- No `snapshot` op yet: a Quiet Robot snapshot keeps the home folder, not `/work`.
