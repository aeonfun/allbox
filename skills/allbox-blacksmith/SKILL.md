---
name: allbox-blacksmith
description: "Blacksmith Testboxes through allbox: a warm GitHub Actions runner with your repo's CI setup, secrets and services, billed per runner minute, 2 h max. CI only, never a general sandbox (route skips it unless allowed). Setup, prices, gotchas."
---

# allbox on Blacksmith

Blacksmith runs GitHub Actions jobs on its own runners. A **Testbox** is a warm runner started from a
`workflow_dispatch` workflow in your repo: it has your CI's dependencies, services and secrets, and runs commands
against your local tree. allbox treats it as a CI box only: `allbox route` never picks it unless you allow it by
name. See the `allbox` skill for the shared commands and safety rules.

## Good for

- Running a repo's tests on a box set up exactly like CI (services, secrets, OIDC), before pushing.
- Reproducing a CI failure.

Not for: general sandboxes, untrusted code (the box has CI secrets), network control, long runs.

## Setup

1. A GitHub org with the Blacksmith GitHub App installed (https://app.blacksmith.sh).
2. Install the CLI: `curl -fsSL https://get.blacksmith.sh -o /tmp/bs-install.sh && sh /tmp/bs-install.sh`
3. Log in (browser): `blacksmith auth login` (`--device` on a machine without a browser). One org per login:
   pass `--org <slug>` or set `BLACKSMITH_ORG`. For CI and agents, an org admin makes a token with
   `blacksmith org-token create` and logs in with `--api-token -`.
4. In the repo, run `blacksmith testbox init` once (interactive): it writes `.github/workflows/blacksmith-testbox.yml`,
   which must exist on the ref you use.
5. Config: `[providers.blacksmith] options = { repo = "owner/name", workflow = "blacksmith-testbox.yml", ref = "main" }`.

## Commands

```sh
allbox route --allow blacksmith ...                       # only when allowed by name
allbox create -p blacksmith --ttl 60 --name tb1           # warmup: idle timeout from the TTL
allbox exec tb1 -- 'npm test'                             # syncs the local tree first; exit code passes through
allbox get tb1 coverage/ ./coverage/
allbox rm tb1                                             # stops the Testbox
```

## Limits and prices (as of 2026-12-09, from blacksmith.sh/pricing and the docs)

- Testboxes bill as normal runner minutes: $0.004 per minute for a 2 vCPU x64 runner (list), billed per minute
  rounded up. ARM about 0.625x, Windows 2x, macOS much more. 3,000 free 2 vCPU x64 minutes per org per month.
- Size follows the workflow's runner label (allbox default cap 2 vCPU / 7 GiB). For several sizes keep one Testbox workflow per label (`blacksmith-testbox-<N>vcpu.yml`) and set option `max_label` (e.g. `blacksmith-16vcpu-ubuntu-2404`): create picks the smallest label that fits. `testbox warmup` can not pass workflow inputs, so one workflow can not switch `runs-on`.
- Life is the workflow's `timeout-minutes` (allbox caps it at 2 h).

## Gotchas

- Warmup needs the testbox workflow on the remote ref and write access; the first `exec` can wait for the box to finish setting up.
- **Always `rm` when done**: an idle Testbox keeps billing until its idle timeout.
- The box holds real CI secrets: treat it like CI, never run untrusted code on it.
- Without `--org` (or `BLACKSMITH_ORG`) the CLI may use another logged-in org and see nothing.
- Deleting caches or sticky disks is a separate Blacksmith CLI task, not part of allbox.
