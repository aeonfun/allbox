# ssh

Your own Linux host (a VM or a server you run) as a box provider: one Docker container per box, reached over SSH.
Nothing is made or billed by allbox; the host is yours.

Key: the SSH private key itself (OpenSSH or PEM text, or base64 of it on one line) in `ALLBOX_SSH_KEY` or config
`providers.ssh.key`, else option `key_file` (a path). Through `allbox.plugin` the whole `ALLBOX_SECRET` is the key
(several lines are fine). An encrypted key is not supported (BatchMode, no agent). Needs `ssh` here.

On the host: sshd with key login for `user`, Docker, and `user` in the `docker` group (`docker info` works for it).
The image needs `sh`, `bash`, `tar`, `gzip` and coreutils `timeout` (Debian or Ubuntu based images have them).

Options (`[providers.ssh] options = {...}`):

| option | default | meaning |
|---|---|---|
| `host` | (required) | host name or IP |
| `user` | (required) | login user, in the host's `docker` group |
| `port` | 22 | sshd port |
| `image` | (required unless the request names one) | Docker image boxes start from (`--image` wins) |
| `max_boxes` | 2 | containers of this provider on the host at once (more = kind quota) |
| `known_hosts` | none | the host's public key line(s) (`ssh-keyscan -t ed25519 HOST`): pins it, StrictHostKeyChecking=yes |
| `key_file` | none | private key path, when no key is set |
| `open_network` | `bridge` | Docker network for `open` boxes |
| `pids_limit` | 4096 | `docker run --pids-limit` |
| `arch` | `x64` | what the host runs; a create asking another arch is refused |
| `max_cpu`, `max_mem_gib`, `max_disk_gib` | none | caps on the size given |
| `prebuilt` | none | name -> image for a create's `prebuilt` |

How it works:

- Docker is required: a host where `docker` is missing or not usable by `user` is refused (kind other). There is
  no fallback to a plain folder or a per-box user: neither isolates untrusted code from the host.
- create: `docker run -d --rm --init --network none|bridge --cpus N --memory M --pids-limit P
  --security-opt no-new-privileges --entrypoint sleep IMAGE life_s` named `allbox-ssh-<hex>`, then `/work`
  owned by the image's user. The container ends at `life_s` and `--rm` removes it, on the host, even when this
  machine is gone (native TTL). `life_s` 0 = `sleep infinity` (until destroy or reap). Disk is not enforced (the
  host's Docker disk is shared); the answer echoes the ask.
- max_boxes is counted on the host (`docker ps --filter label=allbox.ssh=1`) under a flock when the host has
  `flock` (util-linux), so two creates at once do not both take the last slot.
- Network: none = `--network none` (loopback only), open = `open_network`. package is refused: Docker has no
  host-name egress filter.
- exec, put and get run in the container (`docker exec -i BOX sh -c ...` over one ssh call): exit 124 on
  timeout, env over stdin (never on a command line), tar.gz for put and get. get with `file: true` is
  `docker cp -L` to a host temp folder: no command in the box, and anything but a regular file is refused.
- Labels are Docker labels `allbox.label.KEY`; every container carries `allbox.ssh=1`. A container without it is
  never touched: exec, put and get read it as gone, destroy refuses it, list leaves it out.
- The key is written to a 0600 file under `STATE/providers/ssh/run-*` on the first ssh of a call and removed when
  the call ends. ssh runs with `-F /dev/null`, no agent, `IdentitiesOnly`. Without `known_hosts` the first host key
  seen is kept in `STATE/providers/ssh/known_hosts` (accept-new).
- Errors: `Permission denied (publickey)` or a changed host key = auth; connection refused or timed out = outage;
  host full = quota; an image that does not exist = image; a box removed (life over, or destroyed) = gone.

Security: Docker is a shared-kernel boundary, and `docker` group membership is root on the host. Use a throwaway
machine that holds no secrets and nothing else you care about, never your laptop or a shared server.
