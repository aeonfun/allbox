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

How it works:

- Sizes are instance types (`n1-highcpu-N` 2 GB per vCPU, `n1-standard-N` 4 GB, `n1-highmem-N` 8 GB).
  create picks the cheapest type on sale with at least the asked vCPU and memory and reports the real size.
  Types marked `available: false` are skipped. Boot disk: 64 to 512 GB.
- Owner labels ride as VM tags (`allbox` marker, `al:KEY:VALUE`, or `alx:<hex>` for values with other
  characters). Only VMs named `allbox-*` with the marker tag are ever acted on.
- First create makes the VPC `allbox-vpc` and reuses it after. Each VM gets one firewall rule
  `<vm>-ssh`: TCP 22 from this machine's public IPv4 to the VM's private IP. If your IP changes, the next
  exec/put/get re-points the rule. When the last VM in `allbox-vpc` is deleted, the VPC goes too.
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
- Price: $0.016 per vCPU hour, $0.004 per GB hour, $0.004 per public IP hour, $0.00013 per GB hour of
  disk; the VPC about $0.0068 per hour while it exists.
