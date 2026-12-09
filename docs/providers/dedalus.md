# dedalus

Dedalus Machines: Linux microVMs (Ubuntu, x86_64, root) whose disk survives sleep and wake.

Key: `DEDALUS_API_KEY`, or config `providers.dedalus.key`. No other tools needed (stdlib HTTP).

Options (`[providers.dedalus] options = {...}`):

| option | default | meaning |
|---|---|---|
| `autosleep_s` | 1800 | idle seconds before the machine sleeps (min 60) |
| `min_disk_gib` | 10 | disk of a box that asks for less |
| `ready_wait_s` | 180 | how long create and wake wait for the guest to answer |
| `image` | platform Ubuntu | an org `image_id` (`--image` wins) |
| `api_url` | `https://dcs.dedaluslabs.ai` | API base |

How it works:

- vCPU goes in 0.25 steps (rounded up), memory in MiB. Plan caps the size per box and the machine count
  (sleeping machines count too).
- Machines have no name or tags. allbox keeps the owner record in its ledger, and this provider keeps its
  own record (`STATE/providers/dedalus/boxes.jsonl`: id, labels, created_at) and writes
  `/var/lib/allbox/owner` in the guest. A machine not in that record is never acted on.
- `allbox` sends every POST and DELETE with an `Idempotency-Key`, and sends it again with the same key
  after a 5xx, 429 or lost answer, so a create never makes two machines. A create is sent again for about
  2 minutes, so a machine made while answers were lost is learned (the key replays it). If no answer ever
  comes, the error names the Idempotency-Key so you can find a machine made all the same.
- A failed create deletes its machine, tried 3 times. If that still fails, the error carries the machine
  id (`box_id`), so the ledger keeps the row live and `allbox rm` / `allbox reap` delete it.
- exec runs as root with `timeout -k 10 N`; past `--timeout` it exits 124. Output comes at the end.
  `--env` values go in the execution's `stdin` field and are read by the shell, never in its `command`
  (they still pass through the Dedalus API in that request body).
- put/get move a tar.gz through executions (there is no file API): fine for a few MB, slow for big trees.
- `pause` = sleep, `resume` = wake. exec, put and get wake a sleeping box first.
- No provider lifetime: the allbox reaper (or `allbox reap`) deletes at TTL. Delete is `?force=true`
  and read back until the machine is destroying.

Gotchas seen live:

- Phase `running` comes before the guest can run commands, and a fresh box has gone `failed` a few
  seconds later. create waits for a real command (which also reads the core tools from disk) before it
  answers.
- After a sleep and wake, a guest disk has returned `Input/output error` on files not read before. allbox
  reports that as an outage; re-check files you need after a wake.
- A background process dies when the machine sleeps: raise `autosleep_s` for long jobs.
- The inline output of an execution is 64 KiB per stream; bigger output is spooled in the box and read
  back (the last 1 MiB is kept).
- No egress control, no snapshots, no nested virtualization (`/dev/kvm`).
- The API's CDN refuses Python's default user agent, so allbox sends its own.
- Price (https://docs.dedaluslabs.ai/dcs/dm/pricing, checked 2026-12-09): $0.04536 per vCPU hour and
  $0.01458 per GiB hour while awake; storage past the plan allowance $0.0001 per GiB hour, asleep too.
  The estimate counts the whole disk at that rate.
