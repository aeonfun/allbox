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
max = { cpu = 2, mem_gib = 7, disk_gib = 74 }   # the runner label's size
```

Options:

| option | default | meaning |
|---|---|---|
| `repo` | (required) | `owner/name` of the repo with the Testbox workflow |
| `workflow` | `blacksmith-testbox.yml` | the workflow file |
| `ref` | `main` | branch the workflow is dispatched on (it must exist there) |
| `org` | the repo's owner | Blacksmith org (`--org` on every call) |
| `job` | the CLI's pick | job name in the workflow |
| `size` | `{cpu = 2, mem_gib = 7, disk_gib = 74}` | size of the workflow's runner label; create returns it and refuses a bigger ask (kind `size`) |
| `arch` | `x64` | the runner's arch; set `arm64` for an ARM label |
| `wait` | `15m` | how long a command waits for a fresh box to come up |
| `cli` | `blacksmith` | path to the CLI |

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
- Life: the TTL becomes the warmup's idle timeout (rounded up to minutes): the box stops once unused that
  long. A box kept busy runs on, up to the workflow's `timeout-minutes` (120 in the template, the provider's
  2 h max life). The box's SSH key lives in the CLI's own folder, so a box is usable only from the machine
  that made it.
- exec `timeout_s` runs the command under `timeout` in the box (exit 124).
- Network: an Actions runner has open egress and no policy of yours, so only `open` is offered.
- Price: runner minutes, 2 vCPU about $0.004 a minute (list). The first command on a fresh box waits for the
  job to start (about 20 to 60 s).
