# program-kit

**Run a long software programme with AI agents, and trust what they hand back.**

You describe what you want in a few lines. Agents interview you, write the spec, build each piece, and have a *different* agent prove it works. Every decision is written down, and every "tests pass" is a file you can re-check against the exact commit. When a session ends, or a subscription hits its rate limit, the next agent, on any model from any provider, reads one page and carries on.

Nothing is merged, pushed or called finished without a check you can see. You stay in charge; the agents do the work.

Plain Markdown and standard-library Python, living in your own repository. Nothing to host, nothing to break.

---

## The problems it solves

| When agents run a long programme… | program-kit… |
|---|---|
| A session ends mid-task and the next one is lost | Regenerates a one-page hand-off from state, so any agent resumes in minutes |
| An agent says "all tests pass" and they never ran | Accepts only evidence records bound to a commit, written by the gate, never by the agent |
| The builder grades its own work | Lets only an independent QA agent accept a task, after planting bugs to see the tests catch them |
| A reviewer checks one commit and another one lands | Refuses to merge anything changed after the reviewed commit |
| Scope drifts one task at a time | Freezes the spec after an independent review; changes go through change requests |
| The same decision is argued again next week | Records every decision as a numbered ruling in an append-only log |
| The bill grows and nobody knows where | Logs every agent run with exact tokens, cost, phase, budget and outcome |

## What you get

**Plan**
- A staged interview that turns a short brief into discovery, product definition, specification, architecture and a frozen review, with you approving each stage
- A register of tasks with stable IDs, each specified just in time with its own SPEC and PLAN

**Build**
- One worktree and branch per task, so tasks run in parallel without touching each other
- Three verification tiers (full, standard, light), so a typo isn't judged like a tenancy change
- Heavy runs on remote "lanes" over plain ssh, so long suites stop holding your machine for hours

**Prove**
- Gates that read the agreed SPEC and PLAN from `main`, not from the branch, so a branch can't grade itself
- Planted bugs (mutation checks) that each named test must catch
- Evidence records named by their own digest, committed and never edited

**Stay in control**
- Merges land one reviewed step at a time
- A drift check that tells you when the documents and the state disagree
- A follow-up register, an ad-hoc task list and a research track, so nothing gets lost between sessions

**Keep it cheap**
- Each role reads only its own brief, so agents start with what they need and nothing more
- A structured cost log read from each agent's own transcript: tokens, dollars, rework share and over-budget runs, per tier and model class
- A budget meter that warns when an agent passes 80% and 100% of its budget
- One command per bookkeeping step, so records can't be skipped

The full list, with what each feature does and why, is in [docs/FEATURES.md](docs/FEATURES.md).

## How it works

```
 your brief
     │
     ▼
 1 discover → 2 define → 3 specify → 4 architect → 5 freeze review → 6 register
     (an agent interviews you; you approve each stage)
     │
     ▼
 for each task:  spec + plan ─► build in its own worktree ─► gate ─► independent QA ─► merge
                     ▲                                        │            │
                     └──────────── findings come back ────────┴────────────┘
```

Throughout, `pk` means `python3 kit/scripts/pk.py`.

## Quick start

**New repository.** Create a repository from this template (the primary branch must be `main`), then:

```
python3 kit/scripts/pk.py init --preset python     # or go, node
python3 kit/scripts/pk.py doctor                   # prints "doctor: ok"
```

Put your brief in `program/BRIEF.md`, commit, and point your agent at `kit/playbooks/00_START.md`.

**Existing repository.** The kit works on a branch named `main`; rename yours first if it is not (`git branch -m main`). From a copy of this repository:

```
sh install.sh /path/to/your-repo --preset python
cd /path/to/your-repo && python3 kit/scripts/pk.py doctor
```

Then add your brief and commit with `git add kit program .gitignore`. The installer commits nothing and refuses a kit copy that doesn't match its manifest. A programme that already ran without the kit moves onto it once with `pk adopt` (see `kit/playbooks/11_adopt.md`).

A worked example with an end-to-end test is in `examples/tiny-service/`.

## A task, start to finish

1. **Dispatch.** The controller sets the task in progress with its tier (`pk status set <ID> in_progress --role controller --tier <tier>`) and commits its SPEC, PLAN, spec-QA `review.md` and status file to main together. A task whose review record is not on main fails both gates with `FAILED: review program/tasks/<ID>/review.md is missing on main`.
2. **Build.** `pk worktree new <ID>` gives the implementer its own branch; it builds test first.
3. **Gate.** The controller runs `pk gate handback <ID> --branch task/<ID>` (or `pk remote gate <ID>` on a lane). It passes only on the exact line `OK: <branch> passes the hand-back gate at <sha>`.
4. **QA.** A different agent reviews the exact commit (`pk worktree review <ID>`), re-runs the commands, plants its own bugs, and accepts with `pk evidence accept <ID> <file> --done`, the only way a task becomes done.
5. **Merge.** `pk merge <ID>` refuses anything QA didn't accept, re-checks the task's SPEC, PLAN and spec-QA `review.md` on main and unchanged, runs the build, tests and scans on a trial merge, and lands one branch with a merge commit.
6. **Clean up.** `pk worktree finish <ID>` removes the task's worktrees and merged branch, and never forces.

Every command is in `kit/playbooks/08_execute.md`.

## Verification tiers

| Tier | For | Ends at |
|---|---|---|
| `full` | access control, tenancy, migrations, cryptography, releases; the default when unsure | `done`, set by QA |
| `standard` | ordinary work off those paths | `done`, set by QA |
| `light` | changes a ruling of your programme names (docs, styles) | `merged`, set by the controller |

The paths that must always be full are listed in `program/checks.yaml`, and the gates refuse a lower tier that touches them.

## What it will never do

- Push, deploy or apply infrastructure. That is always your call (the one opt-in exception: `pk remote` pushes to the mirror of your own check lanes)
- Claim anything about an environment that doesn't exist
- Mark a task done without an independent acceptance bound to a valid gate record
- Write evidence from a dirty tree, edit an evidence record, or rewrite history
- Force-remove a worktree, or merge two branches in one command

## Shaped by real use

The kit was hardened on a real multi-month programme run almost entirely by agents: hundreds of tasks, more than 1,700 recorded rulings, and a release every few days. Most features exist because something went wrong there once.

## Documentation

| Read | For |
|---|---|
| [docs/FEATURES.md](docs/FEATURES.md) | Every feature, the stages, the loop, tiers, evidence and rules in detail |
| [docs/DESIGN.md](docs/DESIGN.md) | The design and the reason behind each rule |
| [docs/FAQ.md](docs/FAQ.md) | Common questions and known limits |
| [docs/UPGRADING.md](docs/UPGRADING.md) | Moving between versions |
| [CHANGELOG.md](CHANGELOG.md) | What changed in each release |
| `kit/playbooks/` | What the agents follow, stage by stage |
| `kit/rules/RULES.md` | The rules, stated once |

## Requirements

Python 3.11 or newer (standard library only), git, and a POSIX shell for `install.sh`.

Upgrade with `sh install.sh /path/to/your-repo --upgrade` from a newer copy. It refuses if either copy of the kit was changed, and never touches `program/`.

The kit's own tests run from this repository: `TMPDIR=$(mktemp -d) python3 -W error -m unittest discover -s kit/tests` (about two minutes; set `KIT_TESTS_SLOW=1` to run everything).

## Licence

MIT. See `LICENSE`.
