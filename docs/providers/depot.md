# depot

Depot Sandboxes: Linux microVMs (Ubuntu 24.04, user `runner` with passwordless sudo, Docker built in), amd64 or
arm64, 2 to 64 vCPU, up to 256 GiB, 24 h max. Install: nothing extra (`pip install 'allbox[depot]'` is empty; the
provider uses the standard library only). Key: `DEPOT_TOKEN` (an organization token).

## What allbox does

allbox speaks Depot's Connect API (`https://api.depot.dev/depot.sandbox.v1.SandboxService/<Method>`, JSON coding)
directly: unary calls are a JSON POST, `RunCommand` and `ReadFile` are server streams, `WriteFile` a client stream.

| op | how |
|---|---|
| create | `CreateSandbox` with `resources` (vCPU raised to fit 4 GiB per vCPU, min 2), `timeoutMinutes` from `life_s`, `architecture`, `disableTailnet`, `disableDepotCache`; waits until running, then makes `/work` |
| exec | `RunCommand` of `/usr/bin/timeout -k 10 S /bin/bash -lc CMD` (login shell); output streamed; past `timeout_s` = exit 124. Env values go through `WriteFile` into a file in a fresh 0700 dir, which the command sources and removes first: no value is ever in the `RunCommand` args |
| put / get | one tar.gz through `WriteFile` (1 MiB chunks) / `ReadFile` under `/tmp`, unpacked by a shell; `get` with `file: true` reads one file with no tar; a missing path fails with kind `bad_request` |
| list | `ListSandboxes` (live states), labels read back from the box name, then checked with `GetSandbox` (the list lags a kill) |
| destroy | `KillSandbox`, then waits until `GetSandbox` reports it ended; already gone = success |
| extend | `SetSandboxTimeout` (counts from now; Depot caps it at 24 h after start) |
| snapshot | `SnapshotSandbox`; create with `from` boots a new box from it |

### Owner and ref without labels

Depot keeps no labels, only a name and an env map. allbox names every box `<name>--<owner id>--<ref>` and keeps
user labels in the box env `ALLBOX_LABELS` (JSON). `list` reads the owner labels back from the name, so the host's
live check (`rm`, `extend`, the reaper) refuses a box whose name does not match its ledger row, exactly as with
real labels. A box whose name is not in that shape is never touched: every op on it fails, and `ls --all` shows it
read-only with no labels. Names are not unique on Depot; the random ref makes ours unique, so a create whose answer
was lost is looked up by its name (for up to `options.create_find_s`, as `ListSandboxes` lags) before
`CreateSandbox` is sent again. If a resend still made a twin, the twins are killed and one box is kept. When a
create fails after the box was made and the cleanup fails too, the error carries `box_id` so the ledger row stays
live and `ls` / `reap` delete the box later.

## Network

Depot has open outbound internet and no egress control in the API, so only `open` is declared; a create asking
`none` or `package` fails with kind `unsupported`. Boxes are kept off the org's tailnet (`options.tailnet = true`
to join) and inbound is never opened.

## Options

| option | default | meaning |
|---|---|---|
| `api_url` | `https://api.depot.dev` | API endpoint |
| `org_id` | none | sent as `x-depot-org` (only a token of more than one org needs it) |
| `arch` | `x64` | default arch when the request names none (`x64` or `arm64`) |
| `image` | Depot base image | `imageRef`; Depot takes only its own registry's snapshot images |
| `depot_cache` | `false` | true keeps the Depot Cache env (a token that reads and writes the org cache: never for untrusted code) |
| `tailnet` | `false` | join the org's tailnet |
| `ready_wait_s` | `180` | how long create waits for the box to run |
| `create_find_s` | `60` | after a lost create answer, how long to look for the box by name before sending again |

## Gotchas

- Billed per vCPU second only (memory and disk are free): $0.00005 per vCPU second = 0.18 per vCPU-hour
  (https://depot.dev/pricing, sandboxes, checked 2026-12-09). The most expensive provider per vCPU. Route plain big
  CPU boxes elsewhere; Depot is for arm64, Docker builds, and lots of RAM per vCPU.
- 1 vCPU is rejected (minimum 2). Memory is at most 4 GiB per vCPU, whole GiB only. Over 64 vCPU fails to boot.
- The disk floor is 150 GiB: a smaller ask gets 150 (the size read back is what lands in the ledger).
- The API has no command timeout or kill; the timeout runs in the box. Output arrives one event per line (about
  3,500 lines/s): write big output to a file and `get` it.
- `ListSandboxes` lags a kill by 5 to 10 s and leaves out ended boxes; `GetSandbox` is the truth.
- A box past its timeout ends as `finished` up to about 40 s late; a kill gives `cancelled`. Ended boxes cannot restart.
- Snapshots keep the home dir and `/workspace` only (not `/work`, not `/tmp`, not processes), 25 GiB max, and the API
  has no delete call, so there is no `drop_snapshot`.
- The arm64 image has no Go, and Rust sits in `~/.cargo/bin` (run `. ~/.cargo/env`).
- No `/workspace` by default; the file API runs as `runner`, so it cannot write `/root`.
