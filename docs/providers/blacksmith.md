# blacksmith

Blacksmith Testboxes: a warm GitHub Actions job on a Blacksmith runner, kept alive for commands. CI only:
`general = false`, so `route` never picks it unless you name it (`-p blacksmith` or `--allow blacksmith`).

Auth: the `blacksmith` CLI's own login (`blacksmith auth login`; auth `cli`, allbox handles no key). A user
login needs write access to the repo (warmup dispatches a workflow). Needs `blacksmith` and `git`.

## Setup

1. Pick a repo where the org's Blacksmith GitHub app is installed.
2. Copy [blacksmith-testbox.yml](blacksmith-testbox.yml) to `.github/workflows/blacksmith-testbox.yml` on the
   branch you will use. It checks out nothing and has `permissions: {}`, so a box holds none of the repo's
   source and its token can read nothing.
3. Config:

```toml
[providers.blacksmith]
options = { repo = "owner/name", ref = "main" }
# options.size sets the caps (a bigger runner label raises them); a config max can only lower them
```

Options:

| option | default | meaning |
|---|---|---|
| `repo` | (required) | `owner/name` of the repo with the Testbox workflow |
| `workflow` | `blacksmith-testbox.yml` | the workflow file |
| `ref` | `main` | branch the workflow is dispatched on (it must exist there) |
| `org` | the repo's owner | Blacksmith org (`--org` on every call) |
| `job` | the CLI's pick | job name in the workflow |
| `max_label` | (none) | turns on one runner per size: the biggest runner label allowed, e.g. `blacksmith-16vcpu-ubuntu-2404` (`-arm` for arm64). See [Sizes per box](#sizes-per-box) |
| `workflows` | `blacksmith-testbox-<N>vcpu[-arm].yml` per label | `{label = workflow file}`; set alone, only these labels are used |
| `size` | `{cpu = 2, mem_gib = 7, disk_gib = 74}` | size of the workflow's runner label; it sets the provider's caps (so a 16 vCPU label allows 16), create returns it and refuses a bigger ask (kind `size`) |
| `arch` | `x64` | the runner's arch (`x64` or `arm64`); set `arm64` for an ARM label (also sets the arm64 price) |
| `wait` | `15m` | how long a command waits for a fresh box to come up |
| `cli` | `blacksmith` | path to the CLI |

## Sizes per box

`blacksmith testbox warmup` dispatches the workflow with only the box id as input (its flags are
`--idle-timeout`, `--job`, `--ref`, `--ssh-public-key`; CLI v0.7.169, checked 2026-12-16), so `runs-on`
can not be picked at dispatch. One block can still cover every size: keep one Testbox workflow per runner
label and let allbox pick the label.

1. Copy the template once per label, as `blacksmith-testbox-<N>vcpu.yml` with `runs-on:
   blacksmith-<N>vcpu-ubuntu-2404` (arm64: `blacksmith-testbox-<N>vcpu-arm.yml`, `runs-on:
   blacksmith-<N>vcpu-ubuntu-2404-arm`). Only the sizes up to `max_label` are needed.
2. Config:

```toml
[providers.blacksmith]
options = { repo = "owner/name", max_label = "blacksmith-16vcpu-ubuntu-2404" }
# or name the files yourself (only these labels are used):
# options.workflows = { "blacksmith-2vcpu-ubuntu-2404" = "blacksmith-testbox.yml", "blacksmith-16vcpu-ubuntu-2404" = "blacksmith-testbox-big.yml" }
```

create takes the smallest label that fits the asked vCPU, RAM and disk and warms up its workflow; the
result carries `runner` (the label) and its size. Caps follow the biggest label allowed (a config max only
lowers them); an ask over it fails with kind `size` before anything is dispatched. `options.size` and
`options.workflow` are not used then; without `max_label` and `workflows` the one-label mode works as before.

Runner sizes (https://docs.blacksmith.sh/blacksmith-runners/overview, checked 2026-12-16), in GiB rounded
down from the listed GB like the default size:

| vCPU | x64 RAM / disk GiB (listed GB) | arm64 RAM / disk GiB (listed GB) |
|---|---|---|
| 2 | 7 / 74 (8 / 80) | 5 / 69 (6 / 75) |
| 4 | 14 / 74 (16 / 80) | 11 / 69 (12 / 75) |
| 8 | 29 / 149 (32 / 160) | 22 / 149 (24 / 160) |
| 16 | 59 / 698 (64 / 750) | 44 / 698 (48 / 750) |
| 32 | 119 / 1396 (128 / 1500) | 89 / 1396 (96 / 1500) |

## How it works

- create = `blacksmith testbox warmup <workflow> --ref REF --idle-timeout MIN` (prints a `tbx_` id), then one
  setup run that makes `/work`. exec = `testbox run`, get = `testbox download`, destroy = `testbox stop`,
  list = `testbox list`.
- Every CLI call runs in a fresh temp git repo (origin = `repo`, one empty commit on `ref`) holding only the
  files that call sends, so nothing else of this machine is ever synced. `testbox run` syncs that folder into
  the box's working directory: the command script (no argument length limit) and, for put, one tar.gz. The
  script moves them out first and prints a marker; the CLI's own lines before it are cut from the output.
  Keep your files in `/work`, never in the runner's working directory (each run syncs over it).
- Calls on one box from this machine wait for each other only until the files are synced; the commands then
  run side by side.
- A Testbox has no labels, so the allbox ledger is the owner record. The provider also keeps its own record
  in `STATE/providers/blacksmith/boxes.json`. Only `tbx_` ids are ever acted on. `ls --all` shows other
  running boxes of the workflow with no labels (read only). A user login only sees its own boxes anyway.
- Life: Blacksmith has no hard TTL, so the host's reaper stops the box at its TTL (`testbox stop`), busy or
  not (`native_ttl = false`). The warmup's idle timeout is only a backstop and never runs past the TTL (TTL
  rounded down to minutes, at least 1). The workflow's `timeout-minutes` (120 in the template, the
  provider's 2 h max life) is the hard end. The box's SSH key lives in the CLI's own folder, so a box is
  usable only from the machine that made it.
- exec env: the values go in their own file sent with the script (both land in a fresh 0700 dir in the box),
  which the script sources and removes before the command. No value is on a command line or in the CLI's
  argv. The file does sit in the runner's working directory for the moment between the sync and the move.
- get of a missing path fails with kind `bad_request`; a failed tar or download is kind `transfer`.
- Per-box call locks live in `STATE/providers/blacksmith/locks/` (0700, opened without following links).
- A create whose setup fails stops the box; if the stop fails too, the error carries `box_id`, so the ledger
  row stays live and `ls` / `reap` stop it later.
- exec `timeout_s` runs the command under `timeout` in the box (exit 124).
- Network: an Actions runner has open egress and no policy of yours, so only `open` is offered.
- Price (https://www.blacksmith.sh/pricing, checked 2026-12-09): runner minutes. x64 is $0.004 a minute per
  2 vCPU = 0.12 per vCPU-hour; arm64 is $0.0025 a minute per 2 vCPU = 0.075 per vCPU-hour (used when
  `options.arch = "arm64"`). The first command on a fresh box waits for the job to start (about 20 to 60 s).
