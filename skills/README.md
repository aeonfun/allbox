# allbox agent skills

Agent Skills (a folder with a `SKILL.md` that has `name` and `description` frontmatter) that teach a coding
agent how to use `allbox`. They work in Claude Code and other agents that read the same format.

| skill | what |
|---|---|
| `allbox` | the router: when to use a sandbox, which provider, the commands, safety rules, JSON outputs |
| `allbox-e2b`, `allbox-daytona`, `allbox-depot`, `allbox-luxor`, `allbox-nirvana`, `allbox-dedalus`, `allbox-quietrobot`, `allbox-azure`, `allbox-blacksmith` | one per provider: what it is good for, setup, flags, limits and prices with a date, gotchas |

## Install

With allbox installed (the skills ship inside the package):

```sh
allbox skills install                 # into ~/.claude/skills (Claude Code, user level)
allbox skills install --dir .claude/skills   # one project only, or any agent's skills dir
allbox skills install --force         # replace copies already there
allbox skills list
```

`ALLBOX_SKILLS_DIR` sets the default target. Skills already in the target are kept unless `--force`.

Or by hand from a checkout: copy each folder in this directory (not this README) into your agent's skills dir:

```sh
cp -R skills/allbox skills/allbox-* ~/.claude/skills/
```

Prices and limits in the provider skills carry the date they were checked; plans change, so check the
provider's pricing page before a big run.
