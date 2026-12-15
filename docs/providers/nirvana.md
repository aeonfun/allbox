# nirvana

Nirvana Labs Cloud VMs: cheap big CPU boxes with SSH and their own public IP.

Key: `NIRVANA_API_KEY` (an org API key), or config `providers.nirvana.key`. Needs `ssh` and `ssh-keygen`.

Options (`[providers.nirvana] options = {...}`):

| option | default | meaning |
|---|---|---|
| `region` | `us-sva-2` | region for VMs and the VPC |
| `project_id` | the key's only project, else `Default` | project to use |
| `image` | newest `ubuntu-noble-*` | OS image name (`--image` wins) |
| `user` | `ubuntu` | SSH login of the image |
| `ready_s` | 600 | how long create waits for the VM and SSH |
| `vpc_wait_s` | 900 | how long create waits for the VPC |
| `keep_vpc` | false | keep `allbox-vpc` when its last VM goes, so later creates skip the 1 to 10 min VPC build (the VPC bills about $5 a month while it stands) |

How it works:

- Sizes are instance types (`n1-highcpu-N` 2 GB per vCPU, `n1-standard-N` 4 GB, `n1-highmem-N` 8 GB).
  create picks the cheapest type on sale with at least the asked vCPU and memory and reports the real size.
  Types marked `available: false` are skipped. Boot disk: 64 to 512 GB.
  Biggest on sale in us-sva-2 (2026-12-11): `n1-highcpu-48` (48 vCPU / 96 GB), so the cap is 48 vCPU.
- Owner labels ride as VM tags (`allbox` marker, `al:KEY:VALUE`, or `alx:<hex>` for values with other
  characters). Only VMs named `allbox-*` with the marker tag are ever acted on.
- First create makes the VPC `allbox-vpc` and reuses it after. Each VM gets one firewall rule
  `<vm>-ssh`: TCP 22 from this machine's public IPv4 to the VM's private IP. If your IP changes, the next
  exec/put/get re-points the rule. When the last VM in `allbox-vpc` is deleted, the VPC goes too, unless `keep_vpc` is set.
- A file lock (`STATE/providers/nirvana/vpc.lock`) covers create's `VPC ready` to `VM sent` and destroy's
  re-check plus VPC delete, so two allbox processes on one machine never drop a VPC a create is about to
  use. Installs on other machines sharing the project are not covered by it.
- A failed create deletes its VM, tried 3 times. If that still fails, the error carries the VM id
  (`box_id`), so the ledger keeps the row live and `allbox rm` / `allbox reap` delete the VM later. A VM
  request whose answer was lost is looked up by its name for about a minute and deleted.
- exec env (`--env`) goes over ssh's stdin as `export` lines and is read by the remote shell: it is never
  in the remote command line or the guest's process list. get streams the archive to a local file, so
  any size works.
- SSH trusts the box's host key on first use (`StrictHostKeyChecking=accept-new`, a per-box known_hosts
  file dropped at destroy): a man in the middle on the very first connection after create is not caught.
- A per-box SSH key lives under `STATE/providers/nirvana/keys/<vm>/` and is removed at destroy.
- No provider lifetime: the allbox reaper (or `allbox reap`) deletes the VM at its TTL.

Gotchas seen live:

- VPC create is slow and uneven: from 30 s to over 10 minutes. The first box pays it.
- A VM is `ready` 70 to 135 s after create, SSH answers about 25 s later; create waits for cloud-init.
- A new firewall rule takes a few seconds to apply.
- Firewall rules are ingress allow only, and every VPC gets provider egress blocks (no outbound SMTP and a
  few other ports). There is no egress control of your own, so only network `open` is offered.
- Without an explicit subnet the API puts a VM in the project's oldest VPC: allbox always passes its own.
- The org quota (vCPU, RAM, public IPs, VPCs) is shared with every other VM of the org.
- The API's CDN refuses Python's default user agent, so allbox sends its own.
- Price (https://nirvanalabs.io/pricing, checked 2026-12-09): $0.016 per vCPU hour, $0.004 per GB hour,
  $0.004 per public IP hour, $0.00013 per GB hour of disk; the VPC $5 a month (about $0.0068 per hour)
  while it exists.
