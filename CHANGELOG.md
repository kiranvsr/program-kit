# Changelog

## 0.16.2

A fix release that makes the everyday checks faster on a large programme. The check that tells you whether documents, approvals and progress notes still agree had grown slower with every finished task, until it took more than a minute. It now does the same work once instead of once per task. Every check is still made, and every answer is the same.

**Faster checks**

- **`pk drift` and `pk status validate` no longer slow down with every finished task.** They read the rulings log and the project's history once for all tasks. Before, they read both again for each one.
- **A long list of worktrees is read faster.** Commands that report on every worktree, such as `pk drift`, `pk handoff check` and `pk worktree list`, now ask several of them at the same time.

### Upgrading from 0.16.1

`sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change, and there is no new setting. Upgrade when no gate is running.

## 0.16.1

A fix release for tasks written as a short brief. A task whose only definition is a brief, with no full specification, is meant to be dispatched on the fast path, which `--fast` turns on. When a standard-tier or light-tier dispatch left out `--fast`, the kit accepted it. The work was then built and reviewed, and only the hand-back gate refused it, because without the fast path the gate wants a specification, a plan and a specification review. The fast path could not be added afterwards, so the only ways on were to edit the status record by hand or to write those documents for finished work.

**Caught before any work starts**

- **The dispatch is refused.** `pk status set <ID> in_progress --tier standard` (or `--tier light`) without `--fast` is now refused when the task has a brief and no specification. The message says why and gives the command to dispatch it on the fast path. This holds whatever the brief says about its tier, or when it says nothing. A task with a specification dispatches as before.

**A way on after dispatch**

- **The fast path by a ruling.** `pk status tier <ID> <standard|light> --fast --ruling R<n>` puts a task that was already dispatched onto the fast path, keeping its status. The controller alone runs it, and only when the task could have been dispatched that way: it is not finished and not already on the fast path, it has a brief and no specification, the tier is standard or light, and the brief passes the same checks as a fast dispatch. The task's history records the change, its ruling and the reason, and `pk status validate` accepts the result. The command then prints what to commit and how the task branch takes the new record.

### Upgrading from 0.16.0

`sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change. A dispatch script that sets a brief-only task to standard or light without `--fast` is now refused; add `--fast` and the ruling.

## 0.16.0

Take over from any session. An agent tool keeps a controller's agents inside the session that started them. When that session crashes, reaches a usage limit or loses its sign-in, the next one cannot reach those agents and does not know how far they got, so work is repeated or two agents end up in the same files. The kit now keeps that knowledge outside the session: which agents are running, what each has finished and what comes next, and who controls the program. A new session, another account or another tool can go on from there. Nothing is refused until somebody takes control with the new command, and a program that does not use it works as in 0.15.0.

**One controller at a time**

- **Taking control.** `pk takeover` makes your session the controller. From then on `pk` refuses the commands that change the program's state, such as a merge or a status change, from any other session, and says who is in control. Gates, reviews and the agents' own commands are never refused.
- **A deliberate step.** Control never moves by itself, because a controller waiting for a long gate looks the same as one that has died. `pk takeover --from <holder>` names the controller you replace, and that one is told to stop if it comes back.
- **You see what was left behind.** `pk takeover` lists the agents that were working, with their last checkpoint and the state of their worktree, the commands still running on the machine, and the tasks and worktrees with work in them that no agent is listed for. For each agent it says whether to resume or replace it, with the command.
- **Out-of-date notes are named.** The same report points out a Now line that is empty or names only finished tasks, a stale hand-off, progress documents that are behind, and a wrong next follow-up number. `pk progress` now keeps a `next follow-up F-<n>` phrase in those documents current, as it already did for the latest ruling. Dated history lines keep what they said.
- **No reminders for the wrong session.** The stop hook no longer asks a session that is not in control to update the progress documents.

**Agents that outlive their session**

- **A list outside the session.** `pk agent start` lists an agent with its task, its worktree and a copy of its dispatch text, where every session on the machine can read it. `pk merge` closes the entries of the task it lands.
- **Checkpoints.** The same command prints the lines to add to the dispatch, which ask the agent to note what is done, what is next and what did not work. Each checkpoint also records the commit and the uncommitted files at that moment.
- **A replacement starts where the last one stopped.** `pk agent show` prints everything a new agent needs. `pk agent start` with `--replaces` hands over the worktree and the dispatch text, and tells the old agent to stop at its next checkpoint if it is still alive.
- **No two agents in one worktree.** Listing a second agent in a worktree that is in use is refused.

### Known limits

- The list and the claim of control are kept on one machine and are not pushed.
- A replacement knows only what the last checkpoint and the files say. The kit asks for checkpoints and shows how old the last one is, but it cannot make an agent write them. An agent that may write only inside its own worktree cannot write any; the controller can do it for it.
- The kit does not start, message or stop agents. Make sure the earlier controller and its agents have stopped before you take over.
- Changes made with git or an editor, and not with `pk`, are not refused.

### Turning it on

| Setting | What it turns on |
| --- | --- |
| `pk takeover` | Your session is the controller, and state changes from any other are refused. Until somebody runs it, there is no controller and no new refusal. `--show` prints the report alone. |
| `pk takeover --from <holder>` | The same when another controller holds control and has stopped. |
| `pk takeover --release` | Control is given up, for a planned change of session. |
| `PK_CONTROLLER=<name>` | Names the controller when your agent tool gives its sessions no id. Set it for every `pk` command, and give the same name to `pk takeover --as`. |

### Upgrading from 0.15.0

`sh install.sh /path/to/your-repo --upgrade`. Nothing changes until you run `pk takeover`, and nothing in your program has to change. List agents with `pk agent start` from your next dispatch on; agents that are already running can be listed too. Once control is claimed, scripts and scheduled jobs that change the program's state must run in the controller's session or with its `PK_CONTROLLER`.

## 0.15.0

Start earlier, prove the same. A finished task spends most of its time waiting: the review starts only when the hand-back gate has ended, and a task that needs another one's code starts only when that one has merged. With long gates, both waits add hours to every task while nothing new is learned. Two new settings let that work begin sooner. The review may start at the hand-back, beside the gate, and a task may be built on another task that is handed back but not merged yet. What is proven before a merge stays the same: no task is accepted without its passing gate record, and a task started on another one merges after it. Both settings are off by default, and without them every command behaves as in 0.14.0.

**A review that starts at the hand-back**

- **Findings hours sooner.** The reviewer reads the branch while its gate runs, so a fault shows up during the gate and not after it, and the task can go back for its fix straight away. A branch without findings is accepted soon after its gate passes.
- **No early acceptance.** The reviewer writes the acceptance and names the commit it covers, and `pk evidence accept` takes it only when the gate's passing record is committed on the branch and the task has been moved to `review`. A record that a running or failed gate left behind uncommitted is refused.
- **A fix goes back to the reviewer.** `pk evidence bind` holds the acceptance to the commit the reviewer named. Code changed after that, for the gate or for a finding, has to be read again before the task can be accepted, so nothing merges unread.
- **You can see where a task stands.** `pk worktree review` prints a line saying whether a passing gate record covers the commit under review yet.

**Tasks built on an unmerged task**

- **No waiting for the merge to start.** `pk worktree new <ID> --on <TASK>` starts a task from another task's branch as soon as that one is handed back, with the latest main merged in. It refuses, and says why, when the other task is not handed back yet or when too many unmerged tasks would be stacked on each other.
- **The order is kept for you.** The gate, `pk merge`, `pk merge check` and `pk remote gate` refuse a task started with `--on` until the one under it is on main, before any build, test or push, and name the task to land first. This is read from the branch's commits. A branch stacked or merged by hand with git is refused too, as long as git still shows whose the work is: see the known limits below.
- **No stale copies.** When the task underneath gained a change after the new one started from it, the new one must take that change in before its gate, as long as the change landed with `pk merge` (see the known limits). When the task underneath was rewritten before it merged, so that the new one still holds work that was thrown away, the new one is refused until it is cut again from main with only its own commits. The message gives the step in both cases.
- **One gate for a whole stack.** `pk gate train` accepts a stack when its tasks are named in order, so two tasks share one test run. They still merge in that order, each only after the one before it landed exactly as tested.

### Known limits

- The kit sees whose work a hand-made stack carries from the other task's evidence folder, or from the other task's branch. Work taken by hand from a task that has not committed its report yet, or from a light-tier task, counts as the new task's own once that other branch is deleted or rewritten. So does code copied, cherry-picked or rebased by hand. It is then part of the new task's diff, review and gate. None of this applies when you use `--on` and leave the branch's history alone.
- Land tasks with `pk merge`. When a later change of the task underneath is merged by hand under a message of your own, the kit does not ask the new task to take it in, with `--on` or without. The new task's gate can then pass on the older copy, and a missing change shows up only when `pk merge` tests the merged result and refuses it.
- After a fast-forward merge between two task branches, or when a branch is cut by hand from another task's branch, git does not say whose the shared commits are. Both tasks can be refused until that is settled, the owner's included, and the message says how. If it stays, merge the owner's branch into the other one, or rename or remove the other branch.

### Turning it on

| Setting | What it turns on |
| --- | --- |
| `early_review: true` | The review may start at the hand-back, while the gate runs, and the stricter acceptance checks above apply. Absent or `false`, the review follows the gate as before. |
| `stacked_tasks: true` | `pk worktree new <ID> --on <TASK>`, and the refusals that keep a stack in order. Absent or `false`, there are no stacks and no new refusal. |
| `stacked_tasks.max_depth` | How many tasks that are not on main yet a stack may hold, the new one included. 3 by default, at least 2. |

### Upgrading from 0.14.0

`sh install.sh /path/to/your-repo --upgrade`. Nothing changes until you add a setting to your checks file, and records written by earlier versions stay valid. Both settings are read from main. Add them after the upgrade is on main and on your gate machines, because an older version refuses a setting it does not know. When you turn on `stacked_tasks`, a branch that already holds another task's unmerged work is refused from then on until that task is on main, so land such pairs in order. `pk doctor` checks both settings. A task in the light tier commits no report, so nothing can be stacked on it.

## 0.14.0

Gates that fail fast. A hand-back gate runs the whole test suite before it runs a task's own checks, its plan commands and its producer. So a task with a type error, a lint error, a failing small test file or a planted-bug table its producer cannot read was refused only after the full suite had run, which in a large project can take hours each time, and a busy day can lose many hours of gate machine time this way. With one new setting, those cheap checks run before the test step and a gate stops within minutes at the first one that fails.

- **What it does.** Before the test step, the gate runs the task's quick checks one after another: the lines under the plan's `## Exact Commands` that are not whole-suite commands (any line that is one of your `test` commands, or `test_scope.parts.run` with a part filled in, is left to the test step), then the commands you list yourself. Each runs under the plan step's time limit and must exit as the plan says. A plan that cannot be read, or lists no command, is refused here too.
- **Where they run.** The gate builds only the merge of the branch into main that it tests, never the task's own worktree. By default the quick checks run right after the build and compile check, in that built merge, so a check that needs built packages (a type check across a workspace, a bundle-size test) finds them. With `after: start` they run before the build, in the task's worktree, for checks that need no build at all.
- **The producer check.** When you name arguments for it (for example `--check-table`), your producer runs with them in the task's worktree before the build, at either placement: it needs no build.
- **The same failure as any step.** The first check that fails ends the gate with the usual tail of its output, the kept full log and the outcome line `gate outcome: fail, ... at fail_fast`, so retries, outcome classes and `pk remote gate` treat it as any failed step. A check that leaves the tree it ran in changed fails the gate.
- **Nothing proven changes.** The plan step and the producer still run every command later, in the task's worktree, as before; the early run only stops a gate sooner. The cheap refusals the gate already made before the build are unchanged.
- **Resume and trains.** With `gate_runs.resume_passed_steps` on, a passed early step is remembered and not run again on a re-run of the same tree; the build is not skipped while the checks after it still have to run, so they always find a built tree. In a gate train (`pk gate train`, `pk remote gate --train`) the build runs once for all members, so a member's plan lines run early only with `after: start`, in its own worktree, in merge order, before the shared build; with the default placement a train says so and leaves them to each member's plan step. Producer checks run per member before the shared build either way. A member that fails stops the train there, nothing is built or tested, and every member is named for a re-gate.

### Turning it on

| Setting | What it turns on |
| --- | --- |
| `gate_runs.fail_fast: true` | The plan's quick lines run after the build, before the test step. Absent or `false`, gates run exactly as before. |
| `gate_runs.fail_fast.after` | `build` (the default): after the build and compile check, in the built merge. `start`: before the build, in the task's worktree; the only placement at which a gate train runs plan lines early. |
| `gate_runs.fail_fast.plan` | `true` by default when `fail_fast` is a mapping; `false` leaves the plan's lines to the plan step alone. |
| `gate_runs.fail_fast.commands` | A list of argv lists: your own quick checks (a type check, a lint) that the plans do not list. They run where the plan's lines run. |
| `gate_runs.fail_fast.producer` | The arguments of a read-only run of each task's producer, for example `[--check-table]`, before the build. Your producer must check and exit without writing anything. |

### Upgrading from 0.13.0

`sh install.sh /path/to/your-repo --upgrade`. Nothing changes until you add `gate_runs.fail_fast` to your checks file. Before you turn on `producer`, make sure every producer accepts the argument you name and writes nothing with it. A plan line that needs files only the test step creates still fails early; move such checks out of the plan, or turn `plan` off and list the quick ones under `commands`. Choose `after: start` only when none of the quick checks needs a build.

## 0.13.0

Faster gate trains. A train tests main with every member merged once, then runs each member's own plan commands and producer in the member's worktree. Those never took the train's test results, because a member's own tree is never the tree the train tested, so each member ran its package suites twice more, one member after another. Measured on a three-member train, that came to about three and a half hours a member and twelve hours in all. With one new setting, a member now takes a package's result from the train whenever nothing that differs between the two trees can change it.

- **What it does.** After the shared steps pass, the gate takes the files that differ between each member's head and the train's tree: main's later commits and the other members' changes. It runs your `test_scope.parts.changed` command in the train's tree, with `{base}` set to the member's head, and every word it prints names a package whose tests may give another result. Every other package's result from the train's test step serves that member. The member's `## Exact Commands` take it when `evidence.plan_reuse_test` is on, and its producer when `evidence.producer_reuse_test` is on (`reuse_gate_test` takes it in any case), exactly as in a single-task gate.
- **Only when it is sound.** Nothing serves a member when the test step did not run the full suite package by package (`test_scope.parts`), when a differing file is under `test_scope.full_when` (or is the kit's or the checks file), when the command fails, or when a file under `test_scope.package_paths` differs but the command names no package. This is the same trust `test_scope.mode: affected` already puts in your workspace tool to find the packages a change reaches, dependents included.
- **Said in the record.** A row taken from a train carries `gate_step_train` with the train's id, beside `from_gate_step: test`, so a reviewer can tell. Bind, accept and merge treat it as any row taken from a gate's test step, and records written before stay valid. Each member's gate output has one `train reuse:` line saying how many results serve it and why.

### Turning it on

| Setting | What it turns on |
| --- | --- |
| `test_scope.parts.changed` | One command with `{base}` in an argument that prints the packages whose tests may change since `{base}` (for pnpm, a short script around `pnpm ls --filter '...[{base}]' --depth -1`), one or more per line. With it, train members take the train's per-package test results that no differing file can change. Needs `test_scope.parts`; pair it with `evidence.plan_reuse_test` and `evidence.producer_reuse_test`. Without it, trains run as before. |

### Upgrading from 0.12.0

`sh install.sh /path/to/your-repo --upgrade`. Nothing changes until you add `test_scope.parts.changed` to your checks file; check its output on a branch first (it should name a package whenever that package or one it depends on changed).

## 0.12.0

A structured cost log. Until now each line of the cost log held a model name as typed, one token total and little else, so the log could not say what a task cost in money, how much went to rework, or whether an agent kept to its budget, and a resumed agent's tokens had to be worked out by hand. From this release `pk cost add` writes richer lines (schema 2), reads the numbers itself, and the report and dashboard use them. Every line written by earlier versions still reads and reports as before.

- **More on each line.** The task's tier, read from its status record. The model's canonical name and class, through a table of names and aliases in the programme's checks file; a name that is not in the table is refused unless you pass `--allow-unknown-model`, and the name you gave is kept when it differs. What ran the agent (`--executor`). The token total, as before, and its four parts (input, cache read, cache write, output) when known. The cost in US dollars from a dated price table, with the table's name; when only the total is known it is priced at the input price and marked so, and a model without a price gets no cost. The phase (`--phase`: spec, build, fix_round, recheck, qa and so on), the round (counted by the kit), the result (`--result`: accept, reject, handback, stop, partial) and why the agent stopped (`--stop`: done, budget, usage_limit, permission, error). The budget (`--budget`, or the `Budget: <N>k tokens` line of the brief named with `--brief`), whether the run went over it, and which brief it was, with its checksum.
- **Exact numbers from the transcript.** `pk cost add --from-transcript <file>` reads the agent's transcript and counts the tokens, their parts, the tool calls and the seconds itself. One response is written on several lines of a transcript, and it is counted once. The total equals the number the tool that runs the agent reports, which is the size of the agent's last response with its context; the parts add up every response once, which is what is billed. Nothing of the transcript's text is printed or kept.
- **Resumes worked out by the kit.** A transcript, or `--cumulative N`, gives an agent's total so far. The kit subtracts what is already logged for the same task and agent label and writes only the difference, as a resume. A total below what is logged is refused.
- **A queue while a merge runs.** `pk cost add --queue` puts the line in a queue file that git ignores, leaving the log alone. `pk cost flush` moves the queued lines into the log in order, and refuses while a merge is running: `pk merge` now holds a lock of its own for that. The rule for the controller: queue while a merge runs, flush after it.
- **A budget meter.** `pk cost watch <transcript> --budget N` follows a running agent and prints one line when it passes 80% and 100% of its budget, and its final total when the transcript stops growing or the process named with `--until-exit` ends. It checks at most once a second and stops on its own.
- **A richer report.** `pk cost report` prints what it printed before and then, per tier and model class: tasks, merged tasks, tokens and cost per merged task, the share of tokens spent on rework (fix rounds, re-checks and spec folds) and seconds; then how often a run went over budget, how many runs stopped at a usage limit, and how often QA accepted a task the first time. `--json` gives everything for scripts. The dashboard shows the same table.
- **A one-time migration.** `pk cost migrate` shows what it would change; `pk cost migrate --write` brings every older line to the new shape: canonical model and class, the name given, the tier, and a mark that it was migrated. A resume line gets a mark that its count may not be a difference, since that cannot be proven now. Nothing is dropped, the order is kept, the old log is kept beside the new one as a backup, and running it again changes nothing.
- The controller brief and the execute playbook say how to log runs with these flags, and that each brief should carry a `Budget:` line. The installer and `pk init` add the queue file to the project's git ignore lines.

### Settings

| Setting | What it does |
| --- | --- |
| `cost.models` | A list of models, each with an `id`, a `class` (A, B, C or D) and optional `aliases`. With it, every line names the canonical model and its class, and an unknown name is refused unless `--allow-unknown-model`. Without it, any model name is logged as given. |
| `cost.prices` | `as_of` (the date of the prices), an optional `id`, and `models`: for each canonical model, its `input`, `cache_read`, `cache_write` and `output` price in US dollars per million tokens. Without it, no cost is computed. |
| `cost.executor` | The word logged as what ran an agent when `--executor` is not given. Without it, `harness`. |

### Upgrading from 0.11.1

`sh install.sh /path/to/your-repo --upgrade`, then add `cost.models` (and `cost.prices` if you want costs) to your checks file. Run `pk cost migrate` to see the counts, then `pk cost migrate --write` once, when no merge is running, and commit the migrated log.

## 0.11.1

A fix release for remote lanes. A tool that a lane step starts in its own session, as Playwright does with its web server, was not stopped when the step ended or timed out: the step's process group ended, but the tool kept running, holding its port. The next run from a worktree of the same name then found that port taken, and Playwright waited on it with no output until the run's time limit. Now a lane stops what a step left running in its worktree in two places. A detached run sweeps its own worktree as soon as its command ends, and the clean-up before every step sweeps each earlier worktree and the step's own before it removes or reuses them. Each sweep stops only processes of the lane's own user that work inside that worktree or name a file inside it. It never stops itself or the processes that started it. It sends a normal stop first, then a forced stop after 10 seconds. A line says how many processes it stopped and where.

### Turning it on

| What | How |
| --- | --- |
| The stray-process sweep | Nothing to turn on: it runs on every lane after the upgrade. `keep_worktrees` turns the clean-up's sweep off with the clean-up. |

### Upgrading from 0.11.0

`sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change. Processes already left on a lane are stopped by the next step that runs there.

## 0.11.0

A new command, `pk evidence bind`, for an acceptance QA writes before the hand-back gate has finished, or before the task branch merges main. QA and the gate often run side by side, so QA can finish its review while the gate's results record does not exist yet; and a branch that merges main after the review moves to a new commit. In both cases the acceptance's `evidence_sha256` and `source_commit` must later be filled from the latest results record, and until now there was no command for it, so each review needed a one-off script and a manual check. `pk evidence bind <ID> <file> --reviewed <sha>` does it: it reads the task branch's latest results record with the usual integrity check, refuses it unless it is a passing record that `pk evidence accept` would take, and refuses unless everything after the commit QA reviewed is the task's own evidence and status files or a clean merge of main. A fix commit, or a merge whose conflict was resolved by hand, goes back to QA first. It then fills the two fields (and, with `--clear-blocked`, empties `blocked_by`), checks the file against the acceptance shape and saves it. It never runs `pk evidence accept` and never commits. `--reviewed` can be left out when the file already names the reviewed commit in `source_commit`; `--branch` names a branch other than `task/<ID>`. The QA brief and the execute playbook now say to use it instead of a script.

### Turning it on

| What | How |
| --- | --- |
| `pk evidence bind` | Nothing to turn on: the command is available after the upgrade. |

### Upgrading from 0.10.2

`sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change.

## 0.10.2

A guidance release: no behaviour changes. Two of the speed settings added in 0.10.0, running the test step part by part (`test_scope.parts`) and judging planted bugs beside the tests (`evidence.early_plants`), stay off unless you turn them on, and are now marked as experimental. On machines with 8 cores or fewer that also run other heavy work, they made the test step slower rather than faster and pushed some tests past their time limits. Leave them off, or measure one gate with each setting on its own, on an idle machine, before you keep it. The other 0.10 settings, reusing the test step's results in the producer (`evidence.producer_reuse_test`) and remote runs that survive a dropped connection (`remote.detach`), are unaffected and safe to keep on.

### Upgrading from 0.10.1

`sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change. If you turned on `test_scope.parts` or `evidence.early_plants` and your gates slowed down or timed out, turn them off.

## 0.10.1

A fix release for the test step run part by part. In 0.10.0, `test_scope.parts` started its parts all at once, up to `workers`, in the order your `list` command printed them, whereas `pnpm -r test` starts a package only after the workspace packages it depends on have finished. On a busy machine that could put a heavy part under peak load the moment the step began, so a test with a tight time budget could time out where it never did before. Now the parts can follow the same dependency order: a part starts only once the parts it depends on have ended, still at most `workers` at a time, and among the parts that are ready the one listed first starts first. Results are judged exactly as before: a failing part fails the step and is named, the parts that depend on it are not started, and each part's result is still kept for the PLAN commands and the producer.

### How to give the order

Each line your `list` command prints may name, after the part, the parts it depends on: `<part> <dep> <dep>...`, separated by spaces. A line with only the part's name works as in 0.10.0, so a list without dependencies changes nothing. A dependency that is not one of the listed parts, or a loop of dependencies, never fails the gate: the step prints one line saying the dependencies are not followed, and starts the parts in list order as 0.10.0 did. The `test parts:` line says `in dependency order` when they are followed.

For a pnpm workspace, `test_scope.parts` can be:

```yaml
test_scope:
  parts:
    list: [node, -e, "<prints each workspace package that has a test script, then the workspace packages with tests it depends on>"]
    run: [pnpm, --filter, '{part}', test]
    workers: 4
```

### Upgrading from 0.10.0

`sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change, and records written before stay valid. To have the parts follow dependency order, make your `test_scope.parts.list` command print each part's dependencies on its line.

## 0.10.0

This release makes a full gate much shorter and makes remote gates and runs survive a dropped connection. A full gate used to run the same test suites up to three times in a row (the test step, the PLAN's commands, then the producer) and only then judge the planted bugs, while the machine's other slots sat idle; now each suite runs once and the planted bugs are judged while the tests run. A remote gate or run used to be lost whenever the laptop's ssh session dropped, although the lane finished it; now the lane keeps it, the runner picks it up again, and nothing has to run twice. Everything is opt-in: a program that changes nothing in `program/checks.yaml` sees no difference.

### Each test suite runs once per gate

- **The test step can run the suite part by part.** With `test_scope.parts`, when the test step runs the whole suite it asks your `list` command for the parts (for a pnpm workspace, the packages that have tests) and runs your `run` command once per part, `workers` at a time, instead of `test`. The step still runs every test `test` would, and fails on the first failing part, which it names. Because each part's result is kept on its own, later steps can use it.
- **The PLAN's suite commands take the test step's result.** With `evidence.plan_reuse_test` already on, a PLAN command such as `pnpm --filter <package> test` that is one of the parts no longer runs again: the gate prints `step plan: <command> reused from the test step (exit 0)`. Before, only a command identical to the whole-suite command could be reused, so the PLAN's per-package suites ran a second time.
- **The producer's commands take it too.** With `evidence.producer_reuse_test`, a producer's ordinary `run_command` for a command the test step ran takes that result, exactly as `reuse_gate_test` does, and the record says so (`from_gate_step: test`). Producers do not need to change to stop running the suites a third time.
- **Nothing is weakened.** A part list that fails or lists nothing makes the step run `test` as one command and say so. An affected-only run is never split and never stands for the whole suite.

### Planted bugs are judged while the tests run

- **Judged beside the test step.** With `evidence.early_plants`, once the build and the compile check pass, the gate starts the producer's planted-bug judging in a separate worktree of the same commit, in the background, under the wrapper `PK_PLANTS_WRAP` names (on a lane, `remote.plants_wrap`, for example a second, smaller slot of the same machine). The test, scan, PLAN and other steps run meanwhile, so the judging no longer waits for them.
- **The verdict is the one you always got.** The evidence step takes only the rows that were killed at the same commit with the same edit and commands, and judges every other row itself, alone, as before. A row that survived beside the tests is judged again, and still fails the gate if it survives. Taken rows are marked `judged_early: true` in the record.
- **A failure stops it early.** If the test step (or any step beside it) fails, the background judging is stopped at once and the gate fails as before; if the judging was still waiting for its slot when the evidence step began, it is stopped and the evidence step judges every row. Each way it ends is one `step plants-early:` line in the gate output.

### Remote gates and runs survive a dropped connection

- **The lane keeps the run.** With `remote.detach`, `pk remote gate` and `pk remote run` start the step detached on the host and follow it with short ssh calls instead of one long session. The run goes on whatever happens to the laptop's connection, and its results are gathered on the host as soon as it ends.
- **Dropped polls are retried.** A poll that fails is tried again, sooner first, then about once a minute, and the output says `did not answer; trying again (the run goes on there)` and `answers again after N s`. Only a host that stays unreachable past `unreachable_seconds` ends the command, with exit 75 and a note that the run is still going.
- **Pick a run up again.** `pk remote attach <ID|owner>` follows a gate (by task ID) or a run (by owner) that this checkout started, after the laptop slept or the terminal closed, and copies back exactly what a normal finish does: the records, the gate outcome, the step marks, the failure digests and the `--get` files. `--forget` stops following one from here.
- **Never twice at once.** Starting a gate or run while the same one is still going, or has ended without being copied back, is refused before anything is pushed, with the `pk remote attach` command that picks it up.

### Turning it on

| Setting in `program/checks.yaml` | What it turns on |
| --- | --- |
| `test_scope.parts: {list, run, workers}` | The test step runs the whole suite part by part, `workers` at a time, keeping each part's result |
| `evidence.plan_reuse_test: true` | PLAN commands identical to a test-step command (now also a part) take its result |
| `evidence.producer_reuse_test: true` | The producer's `run_command` takes the test step's result for an identical command |
| `evidence.early_plants: true` | Planted bugs are judged beside the test step |
| `remote.plants_wrap: [argv]` | The wrapper that judging runs under on a lane (for example a second slot) |
| `remote.detach: true` (or `{unreachable_seconds, poll_seconds}`) | Remote gates and runs run detached and are followed by short polls; `pk remote attach` picks one up again |

For a pnpm workspace, `test_scope.parts` can be:

```yaml
test_scope:
  parts:
    list: [node, -e, "<prints the name of each workspace package that has a test script>"]
    run: [pnpm, --filter, '{part}', test]
    workers: 4
```

### Upgrading from 0.9.1

`sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change, and records written before stay valid. To use what is new, add the settings above; to get the most from them, write PLAN commands and producer commands that are exactly one part's `run` command. Remote runs started by 0.9.1 are not followed by `pk remote attach`; only runs started with `remote.detach` on are.

## 0.9.1

A fix release that keeps the hand-off short and the bookkeeping honest: the hand-off stays within its size budget, finished work drops out of it by itself, a placeholder no longer passes for an approval, and a remote run tells you about evidence it left behind.

- **The hand-off stays within its size budget.** Its list of agents past the fresh-agent threshold used to keep every agent ever flagged, so it grew on every pass. It now lists only the agents of tasks that are still open, newest first, at most 10, and one line counts the rest: "N earlier agents of finished tasks: see `pk cost report`". `pk cost report` still lists every one.
- **Finished work drops out by itself.** `pk merge` now closes a finished ad-hoc task's tracking, keeping its note. The hand-off's Now list also leaves out an ad-hoc task whose status is done or merged, so tasks finished before this release disappear without a hand edit.
- **A placeholder is not an approval.** A change request whose Approval section held only "(pending: the user)" counted as approved, and one whose Applied section held only "(not applied: draft)" made `pk change apply` say "already applied". A section whose only content is one line in parentheses now counts as empty, like a blank one; any other text counts as before.
- **`pk remote run` tells you what it left behind.** After a run, one `not copied back:` line names each new file under `program/evidence/` that no `--get` path brought back, with the `--get` that would. Nothing more is copied than before.

### Upgrading from 0.9.0
`sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change. Run `pk handoff update` once so the hand-off drops the agents of finished tasks; ad-hoc tasks already finished but still tracked as queued leave the Now list at once and can be closed with `pk adhoc set <ID> closed` when you like.

## 0.9.0

This release is about gate speed. A gate no longer has to run the whole test suite for a change that touches one package, and several small tasks can share one gate run.

### Test only what a change can affect (opt-in)

- **The affected-only test step.** With a `test_scope` section in `program/checks.yaml`, the hand-back gate runs your "affected" command instead of the whole suite: for pnpm, `pnpm -r --filter "...[{base}]" test`, where `{base}` is the main commit the gate merged the branch onto (a commit a remote lane has too, so `pk remote gate` behaves the same).
- **The whole suite still runs when it should.** A change to a file under `full_when` (a lockfile, a workspace or root config, shared tooling, the kit), a task of a tier in `full_tiers` (full, by default) or an unknown base runs your `test` command as before. The merge check runs the whole suite too, unless you set `merge_check: scoped`.
- **No package changed, no tests.** A change that touches nothing under `package_paths` runs no tests and says `step test: no package changed; nothing run`.
- **Packages without a dependency edge.** `always` adds arguments (for example `--filter @scope/infra`) wherever the affected command has an element `{always}`, for a package whose tests read other packages' files.
- **Said and recorded.** The gate prints `test scope:` lines, and the results record carries `gate_run.test_scope`: the mode, the filter it ran and the reason.
- **Never mistaken for the full suite.** A producer's `reuse_gate_test` and the PLAN step's `plan_reuse_test` never take an affected run's result for the whole suite; the producer runs that command itself. The step-time scaling (`step_timeout.scale`) measures affected runs apart, so a short one never lowers the full suite's limit.

### Gate trains

- **Several tasks, one gate run.** `pk gate train ID1 ID2 ...` and `pk remote gate --train ID1 ID2 ...` build main with every member merged in order, run the build, compile check, test step and scans on that tree once (the affected tests over all the members' changes, or the whole suite if any member needs it), then each member's PLAN commands and producer.
- **Refused early.** Every member must pass `pk merge check` alone and the members must merge in order, or the train stops before anything runs (for a lane, before anything is pushed).
- **One record per member.** Each member's results record names the train, its members in order and the tree they were tested on (`gate_run.train`).
- **Members merge in train order.** `pk merge` refuses a member until the members before it are merged as they were tested. `pk evidence accept` and `pk merge check` refuse only when that order can no longer hold (an earlier member merged at another head), so reviews can run side by side. A member whose branch had main merged in after the train is gated again alone.
- **Failures name the way back.** If a shared step fails, no member gets a record, and the output prints each member's own gate command; if one member fails, the members before it keep their records.

### Other changes you may notice

- `pk gate` has a new action, `train`; `pk remote gate` has a new flag, `--train`.
- Results records may carry a new optional field, `gate_run`. Records written before keep validating as before.

### Turning it on

The affected-only test step is off until you add a `test_scope` section to `program/checks.yaml` (see the design notes on test scope):

| Setting | What it turns on |
|---|---|
| `test_scope.mode: affected` with `affected` and `package_paths` | run only the tests a change can affect |
| `test_scope.full_when` / `full_tiers` | when the whole suite still runs |
| `test_scope.always` | packages whose tests read other packages' files |
| `test_scope.merge_check` | scope the merge check the same way |

Gate trains need no setting, but every member's producer must use this kit (0.9.0 or later): merge main into an older branch first.

### Upgrading from 0.8.1
`sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change: without a `test_scope` section the test step runs the full `test` command as before, and trains are used only when asked for (`pk gate train`, `pk remote gate --train`).


## 0.8.1

A fix for projects whose checks read git history, for example a check that a file still matches the version a recorded build was made from.

- **The merge check now tests exactly what the merge will be.** Before, it merged the task into a temporary copy of main but left the merge uncommitted, so git still pointed at main. A check that compared files with the latest commit, or looked for the task's commits in history, passed at the hand-back gate and then failed at merge time, after review had already been done. The temporary merge is now committed, so both gates see the same thing.
- **What it means for you:** a task that passes the hand-back gate no longer fails the merge check for this reason. The temporary commit stays inside the temporary copy and is removed with it; no branch ever points at it. Gate steps that resume from an earlier run still recognise the same code.

### Upgrading from 0.8.0

`sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change.

## 0.8.0

This release is about wasting less: fewer re-runs, fewer wrong fixes, less time waiting on gates. The gate now says *why* it failed, skips work it has already done, and catches cheap problems before an expensive run starts. Agents get the lessons and risks they need up front, so less work comes back from review.

### Gates tell you what kind of failure it was

- **Pass, test failure, refusal, infrastructure or timeout.** Every gate run now ends with one line such as `gate outcome: fail, timeout at test`. A missing tool, a killed step, a full disk or a step that ran out of time is no longer mistaken for a broken test, so nobody "fixes" code that was fine.
- **Retry only what is worth retrying.** Infrastructure and timeout failures exit with code 75 (retry), real failures with 1. If the same retryable failure happens twice in a row, it is treated as a real failure, so a genuine hang is not retried forever.
- **Remote runs report the same way.** Results from a remote host come back with the host and lane named, an unreachable host is reported as infrastructure, and `pk gate outcome <ID>` shows the latest result. The dashboard shows it per task.

### Gates skip work they have already done (opt-in)

- **Resume passed steps.** When a gate fails late (say, at the evidence step), the next run skips the steps that already passed on exactly the same code, instead of rebuilding and retesting everything. A new commit, a change on main or a changed configuration runs everything again, and the final merge check always runs in full.
- **Works across hosts.** A step that passed on one remote host counts on another for the same code.

### Cheap checks before expensive runs (opt-in)

- **Host preflight.** Before using a remote host, the kit can check that the tools your gate needs are installed and that there is enough free disk. A problem stops the run before anything is sent, with the fix to apply, instead of failing an hour into the gate.
- **Local checks before pushing.** List quick commands (for example a secret scan of the branch's own commits) to run on your machine before a remote gate starts. A failure stops the gate in seconds, with nothing pushed.
- **Protected files flagged at spec time.** `pk spec precheck` now warns when a task's scope includes a guarded file without explicit approval, so the conflict surfaces before any work is done, not at hand-back.

### Agents start with what they need

- **Lessons register.** `pk lesson add` records a short, evidence-backed lesson ("files under this folder are pinned by recorded evidence; do not edit them"). `pk lesson for <task> --role <role>` prints the ones that apply, ready to paste into a dispatch, so the same mistake is not made twice.
- **Risks named up front.** Implementer dispatches now carry the same list of risks the reviewer will check, so problems are designed out rather than found in review.
- **Tests first, shown.** An implementer's report now shows the first failing run of its new tests, and QA treats a missing one as a finding. It proves the tests can actually catch a bug.

### Fairer reviews

- **Blind spec review.** `pk review blind <task>` gives a spec reviewer a copy of the repository with the other reviewers' reports removed, and refuses if their verdicts have leaked in elsewhere, so the first review is truly independent.
- **Anonymised options.** `pk review options` merges the author's and the challenger's options for an open question into one list labelled A, B, C, so the person deciding judges the options, not who proposed them. `--reveal` shows who wrote what afterwards.

### Cost tracking you can trust (opt-in)

- **Missing cost rows are flagged.** `pk cost check` lists finished tasks that are missing the cost records their tier expects (for example a QA run with no recorded cost), so cost reports are complete. Role spellings such as `spec-qa` are understood.

### Other changes you may notice

- `pk spec precheck` now reports guarded files in a task's scope (projects that list guarded files may see new findings).
- `pk cost add` notes a role outside the known list.
- A remote gate whose host cannot be reached exits 75 instead of 255.
- The reading limits for the controller and QA briefs rose slightly to fit the new guidance.

### Turning it on

All new behaviour is off until you add it to `program/checks.yaml`:

| Setting | What it turns on |
|---|---|
| `gate_runs.resume_passed_steps: true` | skip steps that already passed on the same code |
| `gate_runs.timeout_patterns` | treat output such as `test timed out after` as a timeout |
| `remote.doctor` (`tools`, `min_free_gb`, `before_steps`) | host preflight |
| `remote.before_push` | local checks before a remote gate |
| `cost.check_since` | missing-cost-row checks from that date |

The lessons register, the blind review, anonymised options and the spec-time check work as soon as you upgrade.

### Upgrading from 0.7.7

`sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change. One behaviour change: a gate that fails for an infrastructure reason or a timeout now exits 75 instead of 1, and a remote gate whose host cannot be reached exits 75 instead of 255. If a script of yours treats any non-zero exit as "the code is broken", let it retry on 75.

## 0.7.7

A fix for projects whose extensions prepare the trees the kit builds in (for example by linking installed dependencies or large test fixtures into them).

- **Every step now runs in a prepared tree.** Before, only the trial merge was prepared, so the build passed and the test step then failed in the task worktree with "missing tool", even though nothing was wrong with the code. The hand-back gate now prepares the task worktree too, before any step runs.
- **What it means for you:** gates stop failing on missing dependencies that are installed but were never linked in. Projects without extensions see no change.

### Upgrading from 0.7.6

`sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change. Your tree preparer now also runs on the task worktree at every gate, so make sure running it twice is harmless (check before you link). To skip the task worktree, return `None` when `ctx.purpose == "worktree"`.

## 0.7.6

When a gate step failed, you only saw the last few lines of its output, often just "1 failed, 295 passed" with no test name or error. The rest was lost when the next run cleaned up.

- **Full logs of failed steps are kept.** A failing step's complete output is saved, along with a short digest of just the failure lines. The gate prints where both are. Passing steps keep nothing.
- **The same on remote hosts.** A failed remote gate keeps its log on the host and brings the digest back to your machine.
- **`pk remote log`** lists, searches, tails or copies a task's kept logs from every host, so an agent can find the actual error without re-running anything.
- **Cleaned up automatically** when the task is merged or done, or after 14 days.

### Upgrading from 0.7.5

`sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change. The logs live inside `.git`, so there is nothing new to ignore.

## 0.7.5

A fix for a false alarm. If an evidence record was deleted by mistake and then restored exactly as it was, `pk doctor` and the gate reported "evidence history rewritten" forever after, although nothing was missing or changed.

- **Restored records are recognised.** The history check now confirms that the current copy is byte-for-byte the original and stops reporting it. A record that is still missing or different is reported as before.
- **What it means for you:** one slip with `git add` no longer blocks every later check.

### Upgrading from 0.7.4

`sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change. A `pk doctor` that failed only because of such a restore now passes.

## 0.7.4

A fix for branches that upgrade the kit itself. Such a branch could not be gated or run on a remote host until main had the new kit, because the host used main's older kit and failed straight away.

- **The host uses the branch's kit when it is newer.** A branch carrying a newer kit is now checked on the remote host with that kit. A branch with the same kit as main, or an older one, is checked with main's kit as before.
- **Clear refusal instead of a mid-run failure.** If the host's kit would be too old for a step, the run stops before anything is sent and says which versions are involved and what to do.

### Upgrading from 0.7.3

`sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change.

## 0.7.3

Who runs long runs, from two programmes that had agents sit through them, and `prepare_tree` for the trees lanes and the fingerprint run in: set-up agents waited through 10- to 30-minute gate and fingerprint runs on one, and an implementer held its turn and its context through a 58-minute hand-back gate on the other. The user's principle, relayed by one of them: for tests, builds, gates and fingerprints, where an agent does not need to be engaged the whole time, the controller manages and monitors. Agents are dispatched for judgement only. With it, a `pk remote` fix for a stale scratch clone that could rewind the lanes' mirror, and the lane set-up both programmes had improvised, written down. Backward compatible: a one-host `remote` section and every existing record work unchanged.

What changed:

- `pk remote` never rewinds the mirror's main (KF-67, bug fix). `pk remote gate`, `plants` and `run` push in one atomic push (`git push --atomic --porcelain`). The task branch and `refs/runs/<name>` stay forced, as before: they are the lanes' alone and a fix round may rewrite them. Main is no longer forced: when the mirror's main is not an ancestor of this checkout's main (a stale scratch clone, or a main that has diverged), the push is refused with a message naming the fix, nothing is pushed (the task branch included) and nothing runs, and the refusal is not retried. `--force-main` on all three replaces the mirror's main on purpose.
- Who runs long runs (KF-68). The controller brief has a Long runs section: hand-back gates, deferred plants, fingerprints and full suites are the controller's, each one background command read once when it ends; agents are for implementing, review, QA, specs, set-up and diagnosis, and a set-up or diagnosis brief says "report the commands; do not run the gate or fingerprint". Working rule W5 and seed ruling K20 say the same in one line each.
- The controller runs the hand-back gate (KF-69). The implementer's step 6 is now: targeted tests, `pk evidence check-tree <ID>`, `pk merge check <ID>` and the producer's own table check, then hand back, with `report.md` committed with the work. The controller runs `pk gate handback` (or `pk remote gate`) in the background, commits the record, `latest.json` and the status file, moves the task to review and dispatches QA; a failed gate goes back to the implementer with its failing step. `in_progress -> review` is now allowed for the controller as well as the implementer, so the history says who moved it. Working rules W2 and W3, the implementer, controller and QA briefs, playbook 08 steps 6, 7, 8 and 10, the README loop and DESIGN section 5 say so; DESIGN section 10.2 has the rest. QA keeps its own targeted re-runs.
- Lanes in the controller's documents (KF-70). The controller brief and playbook 08 step 6 say when to prefer lanes (every long run, when a `remote` section exists; this machine keeps merges and judgement) and how: `pk remote gate <ID> [--size S]`, `pk remote plants <ID> --all-pending --chunk-seconds N`, `pk remote run <owner> --size big -- <suite>`, and the fingerprint, which works through `pk remote run` from a clean checkout: `pk remote run <owner> --size big --get program/evidence/fingerprint/<head12> -- python3 kit/scripts/pk.py fingerprint run`, then commit the record that comes back (a test runs exactly that and validates the record). A release set that needs a secret or a live connection only one machine has stays on that machine. No `pk remote fingerprint`: the existing command does it.
- Ad-hoc tasks on lanes (KF-71). `pk remote gate` already took any ID `pk gate handback` takes, an ad-hoc `AH-<nnnn>` included; its help and docstring now say so, a missing task worktree's refusal names `pk adhoc add`, and a test runs an ad-hoc gate on a lane.
- Lane set-up (KF-72). New `kit/playbooks/12_lanes.md`: hosts by variable name, the mirror and lane sizes, a toolchain per lane user from the checksum lock without root, env files that know their host (never another machine's DOCKER_HOST, PATH or SSL_CERT_FILE), ignored files from `setup` and the lockfile-install exception, rootless containers with `cpuset: ${SLOT_CPUS}` and `mem_limit: ${SLOT_MEM}` per lane, a shared host's optional slot command (the host's, not the kit's), a current main, and the checks. New `pk remote doctor` checks each host with one ssh call, `remote.env` exported as a step has it: python3 3.11 or later, git, tar, the bare mirror, each lane's origin, and whether the DOCKER_HOST socket and SSL_CERT_FILE the lane's environment names are there; it prints `ok` or `problem:` lines and exits 1 on any problem, an unreachable host included.
- `prepare_tree` for every tree the kit runs steps in (KF-73). The 0.7.1 extension point ran only in the gates' trial merges and integration trees, so a lane's step tree (`pk remote gate`, `plants`, `run`) and the tree of `pk fingerprint run` had none of the git-ignored dependencies their checkout had installed, and a programme's fingerprint on a lane failed for it. Two new purposes: `remote`, called on the lane after the step tree is checked out (and the shipped changes laid over) and before `remote.setup`, with `ctx.root` the lane's checkout, through the new `pk ext prepare-tree <purpose> <tree> [--head SHA]` (run only when main declares extensions, so a programme without them runs as before); and `fingerprint`, called by `pk fingerprint run` after its clean-tree checks and before the toolchain and the tracks, with `ctx.root` the main checkout of the repository (the lane's checkout on a lane). A refusal fails the step or stops the fingerprint before any command, writing no record. The existing purposes (`handback`, `merge`, `integrate`) are unchanged. DESIGN section 9.6 and the extension docstring describe all five.
- Reading sizes: the additions are paid for by trims, mostly of text the controller read twice (its brief and playbook 08) and version history in playbook 08. Controller reading 54,981 to 54,952 bytes, implementer (full or standard) 19,884 to 19,412, QA 20,851 to 20,803.

Upgrading from 0.7.2: `sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change. Tell the controller and the implementers of in-flight tasks about the new split: an implementer that already ran its gate keeps that record; from the next hand-back the controller runs it. Run `pk remote doctor` once on each lane machine.

## 0.7.2

Lane sizes, several hosts and lane worktree clean-up in `pk remote`, from a programme with two 8-core machines that wants one big lane and two small lanes on each, gates only on a big lane, planted-bug judging and small runs on small lanes, and `--lane auto` choosing across both machines. Before, there was one host, every lane was alike and auto took the first free lane, so a full gate could land on a 2-core lane; and every step left its `.worktrees/<id>` or `.worktrees/run-<name>`, dependencies installed, on the lane for good, until hundreds of them filled a 400 GB disk to 72% (KF-66 there, fixed here). Everything is backward compatible: a 0.7.0 `remote` section parses to the same settings and its steps run on its one host and print as before; what it sees new is that old lane worktrees are removed (`keep_worktrees: true` keeps them) and a fuller `pk remote status`.

What changed:

- Several hosts (new). `remote.hosts_env: [VAR, ...]` is the alternative to `host_env`; giving both is refused. Each variable holds one ssh destination; one that is unset or empty at run time is skipped with one note, and none set is the refusal of an unset `host_env`. Hosts are tried in list order, and each has its own `<dir>/repo.git` and lanes with the same names. `--host VAR` pins a step to one host.
- Lane sizes (new). A `lanes` entry is a bare name, as before (size `default`), or `{name: lane1, size: big}`, a size being a free word. `sizes: {gate, plants, run}` gives each kind of step its default size; a kind it leaves out takes any. `--size S|any` overrides it, and `--lane L` still pins one lane, on any host unless `--host` is given (`--lane` and `--size` together are refused). A size no lane has is refused, in `sizes` and on the command line.
- Choosing across hosts. Auto polls each host, one ssh call per host per poll, and takes the first free or stale lane of the wanted size in host order, then lane order. It never falls back to another size: it waits, saying which size it waits for. A host that does not answer is skipped for that poll with one note per host; a lone host is retried, as before. The mirror is pushed to the chosen host only, and the step runs there under the lane's lock exactly as before.
- No destination in the output. With `hosts_env` the chosen lane is printed as `VAR:lane` and the lane log's start line ends `on VAR:lane`; dry runs print `<VAR>` for the destination, and push and copy-back errors have it replaced. A `host_env` section prints as 0.7.0 did.
- Lane worktree clean-up (KF-66, bug fix). At the start of every step, inside the lane script under the lane's lock and before the step's own worktree is prepared, every direct child of the lane's `.worktrees/` but the one the step is about to use is removed, then `git worktree prune` runs, so at most one worktree stays per lane. The removal resolves `<lane root>/.worktrees`, acts on its direct children only, unlinks a symbolic link without following it (inside a removed tree too) and does nothing when `.worktrees` is itself a link. `remote.keep_worktrees: true` turns it off.
- Copy-back marks. A gate, plants or `run --get` step marks its worktree in the lane's git dir (`pk-fetch/<name>`) and its copy-back removes the mark; the next step on the lane waits for the mark, at most 120 seconds, before it removes or resets that worktree.
- `pk remote status` lists every configured host by its variable name (one not set says so): the base directory's disk use from `df -P`, then each lane's size, checkout, lock (free, busy with its holder and age, stale, or missing), owner lines and last log lines. An unreachable host is shown as unreachable and status exits 0. With `remote.disk_warn_percent` (1 to 99), status and each step's start print a warning line when the disk is at least that full.
- A relative `dir` now works for the lane log too (bug fix): the lane script resolves it against the home the ssh session starts in before it changes into the lane (the log was written relative to the lane before).
- Docs: DESIGN sections 9.3 and 10.2 (with a two-host example), README.

Design choices, each with its reason:

- The 0.7.2 keys appear in the parsed section only when used, so a 0.7.0 section parses to exactly the same mapping and every reader of it is unchanged; `remote.config` fills the defaults.
- Auto never takes another size: a gate on a small lane is the slow, misleading run the sizes exist to stop, and waiting is visible while a wrong lane is not.
- Variable names, not destinations, in the output: a destination can carry a user or an internal name, and logs and transcripts are shared. A `host_env` section keeps 0.7.0's lines so that existing tooling and tests read them unchanged.
- One ssh call per host per poll, stopping at the first host with a free lane: polling stays as cheap as with one host when the first host has room.
- Clean-up under the lane's lock, at the start of the next step rather than at the end of this one: the step's own worktree stays for its copy-back and for a quick re-run of the same task, and nothing else can be using the others while the lock is held. The copy-back runs after the lock is released, so the mark keeps a waiting step from removing a worktree whose records are still being read; the wait is bounded so a copy-back that never comes costs one step two minutes, not the lane.
- The removal is done by a short Python program on the lane rather than `rm -rf` on a glob: it can resolve the directory, test each entry for a link before touching it and leave anything outside `.worktrees` alone.

Upgrading from 0.7.1: `sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change; to use several machines or lane sizes, edit the `remote` section of `program/checks.yaml` (a guarded edit, with the user's word) as in DESIGN section 10.2 and export one variable per machine.

## 0.7.1

A gate can now run steps that need what the programme keeps git-ignored. Opt-in: without `program/extensions.yaml`, or without a `prepare_tree` in it, every gate behaves exactly as on 0.7.0.

What changed:

- `api.prepare_tree(fn)` (new extension point, api 1 unchanged). `fn(ctx)` gets `root`, `tree`, `purpose` (`handback`, `merge` or `integrate`) and `head`, and is called once in each tree the kit makes to run a gate's steps in, after making it and before any step runs there: the trial merge of the hand-back gate and of the merge check, the integration round's combined tree at `pk integrate check`, and the trial of main at `pk integrate close --recheck`. Every module's preparer runs in declared order; it prints `step ext:<module>.prepare_tree: ok (<purpose> tree)`.
- It refuses, never loosens. An exception, a `sys.exit`, a run past the step timeout or any return but None fails the gate with `FAILED: ext:<module>.prepare_tree <reason>` before its first step, and so does any change to the tree's `git status --porcelain --untracked-files=all` (git-ignored files excluded), naming the paths: a preparer may write only git-ignored paths, so it never changes what the gate judges. The same guard refuses a change through git itself, naming it: the shared `info/exclude` or `core.excludesFile`, HEAD, the index (`git ls-files -s -v`: a restaged path, a skip-worktree flag) or a new self-ignoring `.gitignore`. That is the whole guard: a refusal does not undo a change git does not show, and git's global ignore file, attributes and filter drivers are not watched (DESIGN 9.6).
- `pk ext list` shows the point. Docs: DESIGN section 9.6 (with an example that links the main checkout's ignored dependency directories), README.

Why: the trees a gate makes hold only what git tracks, so the programme's installed dependencies are missing there, and a step that needs them (a Python test discovery, a UI type-check, a JavaScript test runner) failed in the trial merge while it passed in the task worktree. A link to the main checkout's own install, made before the steps, mends that without the gate installing anything, and the ignored-paths-only rule keeps the judged tree exactly the merge of the branch.

Upgrading from 0.7.0: `sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change.

## 0.7.0

The kit stays generic and is open to extension, and it can take over a programme that was run another way. Both are opt-in: without `program/extensions.yaml` and `program/adoption.yaml` a programme runs exactly as on 0.6.2.

### Extension interface

The kit stays generic and a programme extends it in code it owns: `program/extensions.yaml` declares the modules under `program/extensions/` and the extension api they speak (1), and `kit/scripts/ext.py` is the one interface. Without the declaration nothing changes: every command, record, gate and report behaves as in 0.6.2.

What changed:

- Declaration and api (new). `program/extensions.yaml` holds `api: 1` and `modules: [{name}]`; each module is a Python module or package under `program/extensions/`. A declared api other than `ext.API_VERSION`, or a declaration that does not read, refuses every pk command and names both versions or the problem.
- Loading from main (new). Extension code is read from main's committed tree into a private temporary directory outside the repository, imported under a package name of its own and removed when the process ends; no bytecode is written into the repository. `PK_EXT_FROM=worktree` loads the working copy for development; the hand-back gate, the merge check, `pk integrate check`, the binding check and every status move refuse while it is set.
- Nine registration calls behind eight points: `api.command`, `api.on_status_transition`, `api.after_worktree_new`, `api.gate_step` (printed as `step ext:<module>.<name>`, after the kit's steps and before the `OK:` line, under the step timeout), `api.drift_check` (codes `X<n>` after D9 in `pk drift`), `api.handoff_lines` and `api.dashboard_data`, `api.adopt_importer` (`pk adopt --from <name> [args...]`) and `api.reference_resolver`.
- Cannot loosen. Hooks run after the kit's own checks; only the exact accepting value passes; an exception or a `sys.exit` in a refusing point (status transition, gate step, after-worktree, importer), or a module that did not load, is a refusal naming it, so a hook never ends a command half-way (such as `pk merge` between its merge commit and its bookkeeping); an exception or a `sys.exit` in an informational point (drift, hand-off, dashboard, resolver) is a note and the command runs on. A gate reads main again before its extension steps, and fails when a module stopped loading meanwhile. A gate step's child processes write into the step's lines, never bare into the gate's output.
- Main is the branch. The extensions, the gates' `checks.yaml` and the guard's SPEC are read from `refs/heads/main`, so a tag named `main` never stands in for the branch. `pk adopt --from <name> [args...] --dry-run` is a dry run: `--dry-run` is the kit's before or after `--from`.
- Integrity. `program/extensions.yaml` and `program/extensions/**` are always guarded (allowed by `Guarded edit:` like any guarded file) and always full-tier. The fingerprint's toolchain block gains `extensions_sha256` (null without extensions; a record without the key still validates). `pk doctor` loads every module; `pk ext list` and `pk ext check` show and validate them without running a hook.
- Docs: DESIGN sections 3, 9.6 and 13; README.

Design choices, each with its reason:

- Main's tree, never the branch's: the rule the gate already follows for `checks.yaml`, so the code that judges a branch is code that was reviewed onto main.
- Collisions and broken modules refuse rather than degrade: a module that did not load may have held a refusal, so the refusing points fail closed while the informational ones only note it.
- A private package name per load: an extension called like a kit module must not replace the kit's module in the running process.
- A `Guarded edit:` line can allow an extension change, unlike the adoption files: extensions are the programme's own code and change through ordinary full-tier tasks.

Upgrading from 0.6.2: `sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change.

### Adopting an existing programme

A programme that ran before the kit moves onto it once, with `pk adopt`, and keeps its history (DESIGN section 9.5, playbook `11_adopt.md`). Without `program/adoption.yaml` nothing changes: every command, record, gate and report behaves as in 0.6.2.

What changed:

- `pk adopt <source.json> [--dry-run]` and `pk adopt --from <importer>` (new). The source is one neutral JSON file, `kit/templates/adoption.schema.json` (`program-kit.adoption.v1`). The whole source is validated before anything is written and every problem is printed; the legacy rulings log, hand-off and the source are copied byte for byte into `program/legacy/`; the register, status records, controller state, cost log and `program/adoption.yaml` are written; `pk register validate`, `pk status validate`, `pk handoff update` and `pk doctor` run after, and a failure puts every file back. It refuses a dirty tree, a branch other than main, a `program/` that holds kit work and a programme that has adopted already. It never commits.
- `program/adoption.yaml` (new). Every key is required; it and `program/legacy/` are always guarded and no `Guarded edit:` line allows them; `pk doctor` checks the digests of the frozen copies, and `pk doctor` and `pk status validate` derive `followup_gaps` again from the source copy and refuse a list that differs.
- Identity. Legacy phase prefixes (`CX-M01-S02-T01`) are task IDs at every site that checks one; the kit issues rulings from `ruling_start` and `pk rulings show R<n>` reads the frozen log below it; follow-ups keep their IDs; ad-hoc tasks become `AH-<nnnn>` keeping `legacy_id`; imported cost rows get the kit's keys, are totalled and are never flagged.
- The `adopted` status (new). A source `done` becomes `adopted`, with `legacy_status`, `legacy_actor`, `legacy_updated_at` and `references` (each `{path, sha256}` under `legacy_evidence_roots`, hashed at HEAD). It is terminal and satisfies dependencies as `done` does, but is never `done`: the hand-off, `pk status list` and the dashboard show it apart, D5 does not count it, `pk change impact` lists it apart, and a gate claim that lists it stays `not_evaluated` and says `adopted; see references`. `pk status validate` checks each reference against the frozen source and the blob at `adopted_commit`; `pk stale` reports a reference that changed since then under `adopted`, as information (exit 0, 1 with `--strict`). Only `pk adopt` writes it; `pk status set` refuses it; `pk status reopen` moves it to `in_progress` (full tier) with the reason as the audit line.
- Generic import rules (new). Tasks in flight are imported `not_started` with `legacy_status` and a "re-dispatch <ID> (was <state> at adoption)" follow-up; a `not_started` entry may carry an empty actor and time, and a parked task's note becomes a follow-up; follow-up IDs missing below the import point are recorded as `followup_gaps` and accepted exactly; register entries the granularity rules, role catalog or gate-ID pattern would refuse are recorded as `legacy_register: {tasks, gates, roles}` and held to shape only until they change, through a change request or otherwise.
- References from new work (new). `Evidence.reference(path)` adds `{path, sha256}` of a legacy file to a results record's `references`; a symbolic link, or a path below one, is refused there, in `pk adopt` and in the checks. They are never inputs and never drift; the hand-back gate, the binding check and `done` check each at the record's head; `pk evidence history` prints them and the dashboard lists them, with a `reference_resolver` extension's description when one is registered.
- Dashboard. Adopted tasks are their own state (a tile, a chip, a share of each phase); the open follow-ups are listed newest first under their count.
- Extensions in a branch. Whenever the trial merge holds `program/extensions.yaml`, the hand-back gate and the merge check (and each round member) run `step ext-check`, so a branch that changes the extensions, or code they import from elsewhere, is tried: `pk ext check` in the trial merge with `PK_EXT_FROM=worktree`, in a child process, so an extension that does not import or register fails the gate before it reaches main.
- Docs: DESIGN sections 3 and 9.5, playbook 11, README and FAQ.

Design choices, each with its reason:

- Nothing from before adoption counts as a kit acceptance: `adopted` is its own state, so a claim, a count or a `done` never rests on a check the kit did not make.
- References are checked at the commit their record names and never bound: old evidence is history, and a later change to it is information, not a broken record.
- Grandfathering is tied to the frozen source, not to a list alone: a grandfathered entry keeps its exemption only while it is exactly what was adopted, so any change brings it under the rules.
- Follow-up gaps are recorded, not filled: the IDs a programme gave out stay its own, and the kit stays gapless from the import point on.
- `ext-check` runs in a child process on the merged tree: the gates keep judging by main's code, and the branch's code is only loaded, never trusted.

## 0.6.2

Two findings from running a program on the kit (KF-59 and KF-60 there): a process the kit's own test suite left running for good, and agents' background wait loops and watchers that outlived their hand-back, 146 loops (some ten days old) and 16 orphaned tails under one agent session. Everything is backward compatible: every record, pointer, status file and `checks.yaml` written before reads, validates and runs as it did, `pk drift` counts the same checks, and nothing is ever stopped unless `pk sweep --kill` is run.

What changed:

- The kit's tests leave nothing running (KF-59, bug fix). The ordered-waiters lock test started a `pk lock run holder` whose command polled every 20 ms for a `go` file, and nothing stopped it when the test failed before writing the file: the temp folder went with the test's cleanup and the orphaned command polled forever. Every `pk lock` child of `test_lock.py` now runs in a session of its own that a cleanup kills, pass or fail; the holder's wait gives up after 60 s; and `test_zz_leftovers.py`, which runs last, fails (after stopping them) on any process still descending from the test runner. It reads `ps` but looks only at the runner's descendants.
- `pk sweep` (KF-60, new command, report only unless `--kill`). It lists this project's stale processes: the children of pk runs that ended, at any age, and non-interactive shell wait loops with their `sleep` and `tail` children and orphaned `tail` watchers, older than `processes.max_age_hours` (24), whose command line or working directory points into the checkout, a worktree, the git common dir or a `processes.paths` prefix. `--kill` stops exactly what it lists: SIGTERM, then SIGKILL after `processes.kill_grace_seconds` (5), checking each pid's start time again first. It never lists another user's process, itself or its ancestors, a pk lock holder or an active pk run with their families, interactive shells, editors or browsers.
- pk's own long-running children are registered (KF-60). `pk lock run`'s command, every gate step and the lanes' ssh are written to `<git common dir>/pk-procs/<pid>.json` (pid, start time, owner, command, pk's pid) while they run and removed when they end, so a child left behind by a killed pk is found whatever its age. Writing the entry never fails the run.
- `pk drift` D9 (KF-60). After the checks `pk drift` prints `D9 note` with the number of stale processes, from one `ps` call (`lsof` only for candidates whose command line does not match, and not on Linux). It is never counted unless `processes.drift: fail`, which makes D9 a check that drifts while any process is listed.
- The briefs (KF-60). The implementer, QA and spec-QA briefs add "Before you hand back, stop every background loop, monitor, tail or server you started." to KF-54's line, and playbook 07 asks for it in the spec author's dispatch. The briefs lost wording that repeated hard rules 2, 4 and 18 and working rule W7, so the reading sets stay under their ceilings.
- `pk doctor` and the gates validate the `processes` section; the `checks.yaml` template shows it.
- Docs: DESIGN sections 3, 9.3, 10.2 and 13; playbooks 07 and 09; README.

Design choices, each with its reason:

- Report first, kill on request: a loop left for one more look costs little, and killing another agent's current wait costs a run. The threshold, not a task's state, decides, because a shell loop carries no task id.
- Matching is narrow on purpose: a shell must be given `-c` and loop or wait, a `sleep` or `tail` counts only as such a shell's child or (a tail) as an orphan, and a path matches only at a path boundary. An interactive terminal, a dev server started with `bash -c`, an editor or a browser in the repository is never listed.
- Pid reuse is checked by start time (now minus `ps`'s elapsed time, which has no time-zone or daylight-saving trap), within three seconds, at report and again before each signal.
- The registry sits in the git common dir, beside the lock, so every worktree of a clone shares it and no tree a gate checks changes.
- D9 is a note by default so a 0.6.1 drift report keeps its checks and its `N of 7` line.

Upgrading from 0.6.1: `sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change. Run `pk sweep` to see what it lists before anything else; add a `processes` section to `checks.yaml` (a guarded edit, with the user's word) to add a scratch path, change the age or make D9 drift. Put the new brief line in any dispatch template of your own.

## 0.6.1

Eight findings from running a program on the kit (KF-21 and KF-49 to KF-55 there, with its follow-ups F-0630, F-0677 and F-0783): gate test steps that timed out on a loaded machine with no failing test, about 280,000 temp folders leaked once per planted-bug run, stand-ins re-cut from an old working copy that silently reverted later commits of main, merge checks run off the heavy lock and lock waiters starved by a holder that ran again at once, flagged test literals that reached main through a stand-in or a ruling, an e2e change that no gate ran, and an agent that ended its turn while its own suites still ran. Everything is backward compatible: every record, pointer, producer, status file and `checks.yaml` written before reads, validates and runs as it did. New gate behaviour is opt-in; the safety fixes (KF-21, KF-49, KF-51) are on by default.

What changed:

- Step limits (KF-50, F-0783, opt-in). `step_timeout` in `checks.yaml` sets the limit of each build, compile_check, test, scan, extra_gate, PLAN and e2e command: one number for all, or `default` and single steps. `scale: {steps, margin, floor, cap}` takes a listed step's limit (default `test`) from the time its longest command took in the last gate run on this machine (`<git common dir>/pk-step-seconds.json`, written only with `scale`; a run that timed out counts its limit), margin (1.5) times it, between the floor (the step's own limit) and the cap (twice the floor). The gate prints `step limit: <step> <seconds> s (<how>)` for each limit that is not 3,600 s. Absent, every step keeps 3,600 s and nothing new is printed; the evidence step keeps `evidence.step_timeout`.
- A temp folder per planted-bug run (KF-49, bug fix). Every baseline and row the evidence runner judges (one worker and the pool, so `pk gate plants` too) and every baseline and attempt of the plant judge (`pk gate rejudge`, the precheck's `--build`) runs with `TMPDIR`, `TMP` and `TEMP` set to its own `pk-plant-tmp-<pid>-<random>` folder, removed after the run, after a timeout or a killed command too. A folder left by a runner that was itself killed is removed by the next run; a running pid's folders are kept.
- Stale-base reverts (KF-51, bug fix). `pk spec precheck` PC-7 compares each hunk of `standin.patch` with the recent history of its file on the base and names, with the file, the hunk and the commit, a hunk that removes lines a commit added and restores lines that commit removed. With a `base-commit: <sha>` line in the patch (`git format-patch --base`), a hunk that only removes or only restores lines of a commit after that base is named too. `--base REF` judges against another ref than main. Skipped, with a note, when the patch does not apply (PC-4).
- The heavy lock in the gates (KF-52, opt-in) and in order (F-0677). `lock: {name: NAME}` (or `lock: NAME`) makes the hand-back gate, the merge check (so `pk merge`) and `pk integrate check` and `close --recheck` hold that lock around the trial merge and their steps, as `pk lock run --name NAME` would. The lock is re-entrant: `pk lock run` and the gates set `PK_LOCK_HELD=<name>:<pid>` for what they run, and a call whose lock is held by that pid or by one of its own ancestor processes (a program's shell wrapper) neither waits nor releases, so a gate under `pk lock run`, or a `pk lock run` inside a gate step, does not deadlock. Waiters are served first in, first out: each writes a ticket in `<name>.queue` beside the lock, refreshes it while waiting and takes a free lock only while its ticket is the oldest live one; a ticket whose pid is gone or that went unrefreshed for two minutes is removed. `pk lock status` adds `queued: N (first: ...)`. The default poll is 2 s (PK_LOCK_POLL still sets it). A signal while a gate waits or holds the lock releases it, removes the trial merge and exits 128 + N.
- The secret scanner before a commit (KF-21 bug fix, KF-55). `secret_scan` in `checks.yaml` (argv lists, the shape of `progress.scan`: run in a temporary directory of copies at their repository paths, `{dir}` and `{root}` replaced) is the project's scanner. `pk spec precheck` PC-8 runs it, else `progress.scan`, over copies of the task folder, `standin.patch` included (a note when neither is set). `pk scan staged [--path PREFIX]` runs it over the staged content of the staged files and exits 1 on a finding. `pk record` scans the files it commits when `secret_scan` is set (a finding undoes the step and commits nothing). `pk progress` scans with `progress.scan`, else `secret_scan`.
- E2e by touched path (KF-53, F-0630, opt-in). `e2e: {command, paths, specs, timeout}`: the hand-back gate runs `command` in the task worktree after the test, scan and extra-gate steps when the branch changes a path under `paths`; the merge check runs it on the trial merge then, and also when main changed a file under `specs` (default `paths`) since the branch's merge base; `pk integrate check` when any member qualifies. Each gate says why it ran or why not. `pk merge check <ID>` says when main's specs changed, so QA knows the merge check will run it. Off unless configured.
- Background steps (KF-54). The implementer, QA and spec-QA briefs say never to end a turn while a background step of one's own is still running; playbook 07 says to put the same line in a spec author's dispatch. The briefs lost lines that only repeated hard rules 11, 12, 15 and 16 and working rule W4, so the reading sets stay under their ceilings.
- `pk doctor` validates `step_timeout`, `lock`, `e2e` and `secret_scan`; the `checks.yaml` template shows all four.
- Docs: DESIGN sections 3, 4.2, 5, 9.3, 10.2, 10.3 and 13; playbooks 07, 08 and 09; README.

Design choices, each with its reason:

- Step limits scale from a measured run on the same machine, never from a record: a lane and a laptop differ by more than the margin, and the file sits in the git common dir, outside every tree the gate checks. A timed-out run records its limit, so a suite that outgrew it gets margin times more next time, up to the cap.
- PC-7 needs both halves of an undo (lines the commit added removed, lines it removed restored) unless the patch records its base: removing recent lines alone is ordinary work, and a stand-in cut on current main from an old working copy has current main as its preimage, so only the undo shows the revert. Run over that program's history it named the revert its controller had caught by hand, and nothing in its open stand-ins.
- The gates' lock is opt-in by name, and re-entrancy is judged from the lock's own holder pid, never from the marker alone: a stale `PK_LOCK_HELD` in a long-lived shell cannot skip a live holder. The ancestor check makes a program's own shell wrapper, which sets no marker, count as the holder.
- Tickets live beside the lock and are judged by pid and age, so a crashed waiter never blocks the queue, and a waiter whose ticket a peer misjudged queues again at the back rather than jumping in.
- `pk record` scans only with `secret_scan` set: it is opt-in there because a scanner over the whole rulings log can refuse a ruling for text committed long ago. The precheck uses `progress.scan` as the fallback because a program that configured one has already chosen its scanner.
- The merge check runs e2e when the branch qualifies as well as when main's specs moved: it is the independent run of the gate's steps, and both are reasons the merged tree may fail.

Upgrading from 0.6.0: `sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change. To use what is new, as guarded edits of `checks.yaml` with the user's word: `step_timeout` (and `scale`), `lock: {name: <the lock your wrapper takes>}`, `e2e` and `secret_scan`. Run `pk scan staged` before committing program text by hand, and cut stand-ins from current main (with `git format-patch --base` where you can).

## 0.6.0

Ten findings from running a program on the kit (KF-33 to KF-42 there) and five of that program's own tools made into kit features: gates that ran the suite twice and refused cheap things only after it, deferred planted bugs that ran as one pass of almost two hours, run outputs found in the record folders only at the gate, merges that conflicted on the task's own status file and on append-only journals, a merge refused for an unrelated uncommitted file, and the research track, feedback register, progress pass, remote check lanes and machine lock that the program had written for itself. Everything is backward compatible: every record, pointer, producer, status file, cost row and `checks.yaml` written before reads, validates and runs as it did; new behaviour is opt-in, except the bug fixes marked so.

What changed, the findings:

- The plan step reuses the test step (KF-33, opt-in). With `evidence.plan_reuse_test: true`, an `## Exact Commands` line whose argv is identical to a `checks.yaml` test command takes that command's exit and output from this gate run's test step, judged against the line's own `# expect N`, and the gate prints `step plan: <command> reused from the test step (exit N)`. When evidence reuse skipped the test step, the plan runs the command. The test-step file handed to `produce.py` is unchanged.
- Timed chunks of deferred rows (KF-34). `pk gate plants <ID> --branch task/<ID> --all-pending --chunk-seconds N [--per-row-seconds S]` splits the deferred rows in table order into chunks estimated at ceil(pool rows / workers) x S plus S per serial row, runs them in order with one plants record each, and stops at the first chunk that is not all killed, naming what remains and the command to go on. S comes from `--per-row-seconds`, else the measured time of this task's plants records, else of the program's other tasks, else the results record's timing, else `evidence.plant_row_seconds`, else 120 s; the source is printed. For several machines, `--plan` prints every chunk of all deferred rows with its estimate and exact command (S and the workers pinned), and `--chunk K/M` judges only chunk K, refusing when the plan has not M chunks. `pk gate plants ... --adopt` lists in the pointer the plants records judged in another checkout, after checking each one's name, schema, task, binding to the latest results record (or its reuse chain), head and row definitions.
- Cheap refusals first (KF-35, bug fix). On the full and standard tiers the hand-back gate checks the producer's presence and the evidence history (`pk evidence check-tree`) before the trial merge and the build, saying `(checked before the build)`; the tier-path check already ran there. `pk status set <ID> in_progress --fast` also refuses what the tier check would: a light brief's backticked `## Scope` path outside `tiers.light_paths` or under a full-tier path, and the changes of an existing `task/<ID>` the gate would refuse.
- The reserved evidence folders (KF-36). The implementer brief names `results/`, `acceptance/`, `plants/` and `latest.json` as the kit's alone and says run outputs go outside the repository. `pk evidence check-tree [ID] [--base REF]`, run before each commit, refuses per commit since the merge base and in the uncommitted state any modified or deleted record, any added file there that is not a digest-named record of its folder's kind, any file in a subdirectory, and a changed `latest.json` that is not a pointer. Bug fix: the store's reader saw only the direct children of those folders, so a file in `results/sub/` was invisible to every check; it is now found.
- The task's own status file (KF-37, bug fix). A merge that conflicts on `program/status/<ID>.json` takes the branch's record, in the gates' trial merge, the merge check, `pk merge` and integration rounds alike, and prints a `resolved:` line; the trial's tier check still refuses a branch record whose tier, fast path or ruling differs from main's. Controllers no longer copy the branch's status file to main first. `pk status reopen` reads "landed" from git (the branch merged into main, or gone while main says done), so a done record copied to main by hand no longer blocks it.
- A merge check before QA, and union files (KF-38). `pk merge check <ID>` runs the merge of `task/<ID>` into main as `pk merge` would make it (with `git merge-tree`, no checkout, no suite) and names the conflicting files or prints `OK: task/<ID> merges into main at <sha> without conflicts`; `pk worktree review` ends with the same result. `merge.union_files` (paths or globs, off by default) names append-only files whose conflict merges as a line union of both sides; a `.json` file whose union does not parse stays a conflict. The late-work rule counts a merge of main resolved that way as clean.
- A dirty main checkout (KF-39, bug fix). `pk merge` refuses only the uncommitted paths the merge or its bookkeeping writes (the branch's changed paths and the task's status file), naming them; anything staged is still refused, and controller bookkeeping files keep their 0.5.5 tolerance. `pk integrate start` and `close` refuse only staged changes.
- A task ID for validate and lint (KF-40). `pk evidence validate <ID>` checks every record the task's pointer names, one line each; `pk evidence lint <ID>` lints the latest results record. Paths work as before.
- Cost of work that is not a task (KF-41). `pk cost add --item <ID> --category <word>` logs research or other work without `--allow-unknown` or a borrowed task ID; the row keeps `task` equal to the item so older readers read it, and `pk cost report` lists such rows by category and item after the tasks (`--category`, `--item` filter).
- The precheck before code exists (KF-42). Without a stand-in or a task branch, `pk spec precheck` checks each plant row's find against the SPEC's `## Prescribed Code`: once in the fenced blocks prescribed for its file, else once in that file's inline code, else once in main's file; a file nothing prescribes is noted as not checkable.
- Test timeouts (with KF-30's guidance in playbook 07): a test that spawns subprocesses or builds many repositories or worktrees sets its own timeout, sized for a loaded machine, rather than the test runner's default.

What changed, the features:

- The research track (opt-in, the `research` section). An isolated folder of strategy items with an index table (`| ID | [title](file) | status |`) that graduate into work only by a ruling that names them. `pk research init`, `list`, `check [FILE...]` (the citation guard over task definitions and briefs, `<file>:<line>: <why>`) and `graduate <ID> --ruling R<n> [--archive]`, which checks the ruling exists and names the item, writes the status and with `--archive` moves the item to the archive folder. `pk drift` gains D8, the same guard, only when the section exists.
- The feedback register (`program/beta-feedback.md`, optional). `pk feedback add`, `set`, `list` and `check` keep a table of the user's feedback (BF-n, date, urgency urgent/high/polish, summary, touches, decision, state, ruling); `pk dashboard` shows a Feedback panel and the hand-off one Feedback line when the file exists. Without it the hand-off is byte-identical to 0.5.5's.
- `pk progress`, the controller's progress pass in one call. It replaces current-state text in the `progress.docs` (`--row`, `--bullet`, `--item "HEADING#N=TEXT"`, `--list "HEADING=FILE"`, `--history TEXT` under `progress.history`), keeps a `Latest ruling R<n> (next R<n+1>)` phrase current, runs `pk handoff update` and `check`, `pk dashboard OUT` when asked and the optional `progress.scan` commands over copies of the docs, and with `--commit MSG` commits exactly the docs and the bookkeeping that changed, refusing a commit that would leave D7 drifting. It never pushes.
- `pk lock run <owner> [--name NAME] -- <command>` and `pk lock status`: the machine lock for heavy runs the rules always named but the kit never shipped. A directory in the git common dir with an owner file, stale-safe (a dead pid is moved aside and judged again before it is cleared; a live holder is never removed), released on exit and on signals; the exit status is the command's. Its directory and owner-file format are those of a shell wrapper a program may already run, so both can share one lock.
- `pk remote` (opt-in, the `remote` section): heavy steps on lanes of another machine over plain ssh, git and tar. `pk remote status`, `gate <ID>`, `plants <ID>` (rows, all pending, or timed chunks; `--plan` prints one `--chunk K/M` command per chunk, each taking a free lane) and `run <owner> -- <command>` (the current worktree with its uncommitted changes). The ssh destination comes from an environment variable, never a file; each lane is a clone of a bare mirror the runner pushes main and the task branch to, and nothing else; the step runs under the lane's `pk lock`; gate steps copy back the pointer and new records, plants steps only new plants records, which are then adopted locally.
- The QA record step. `pk evidence accept <ID> <acceptance.json> --done` appends the acceptance and sets the task done as QA in one command, refusing an acceptance file inside the repository or one of its worktrees.
- Docs: DESIGN sections 3, 4.2, 5, 6, 7, 9.2, 9.3, 10.1, 10.3 and 13; playbooks 07, 08, 09 and 10; the controller, implementer and QA briefs; RULES C2; the `checks.yaml` template (the `merge`, `research`, `remote` and `progress` examples and the new `evidence` keys) and the new templates `research-README.md` and `beta-feedback.md`.

Design choices, each with its reason:

- `plan_reuse_test` is opt-in and matches only an exact argv run by this gate's test step in the same worktree: the reused output is then known to come from this head and this tree, and a program that wants the plan step to run on its own keeps that.
- One evidence-ownership check (`store.tree_problems`) serves `pk evidence check-tree` and the gate's early step, so the implementer and the gate never disagree about the same tree; committed problems are judged commit by commit, merge commits included, so a change later reverted still counts.
- The chunk plan for several machines covers all deferred rows, not only the pending ones, and its commands pin S and the workers: pending rows and measured times differ between machines and over time, and only that keeps chunk K of M the same everywhere. S is measured from plants records before any default, because a fixed default under-split by more than half in the program this came from.
- Each machine writes its own plants record and `--adopt` lists them after checking each one, instead of merging pointers: the pointer stays one writer's file, and nothing unbound to the record can be listed.
- One `conflicts` module decides every resolution (gate trial merge, merge check, `pk merge`, rounds, `pk merge check`, the late-work rule), so the tree the gate judged is the tree that lands. Taking the branch's status record is safe because the trial's tier check still compares it with main's; a JSON union is parsed before it is accepted.
- "Landed" for `pk status reopen` is derived from git, not from main's file: a hand copy no longer blocks a reopen, and late commits on a merged branch are still refused.
- The dirty-main check is narrowed to what the command writes; controller bookkeeping files keep the tolerance 0.5.5 had (an appended, uncommitted ruling is committed with the merge's bookkeeping, as before).
- `pk remote` pushes only to the lanes' own bare mirror, with a forced update: the mirror belongs to the lanes alone, and the remote machine never needs the project's credentials. The lane takes its lock with the kit of the pushed main (`git archive`), so the reset happens under the lock. The host is read from the environment and every shell value is quoted.
- A research citation needs a ruling that exists and names the item, not the word "graduated" alone: only the user's recorded decision turns research into work. D8 appears only with the section, so drift reports keep their count for every other program.
- `pk progress` replaces text and never appends, makes every edit before any write, refuses a commit that would leave D7 drifting, and never pushes: the docs carry current state, a refusal leaves them untouched, and pushing stays the controller's decision.

Upgrading from 0.5.5: `sh install.sh /path/to/your-repo --upgrade`, then `pk handoff update` (a program with `program/beta-feedback.md` gains the Feedback line). Nothing in `program/` has to change. To use what is new, as guarded edits of `checks.yaml` with the user's word: `evidence.plan_reuse_test: true` (one test run per gate), `evidence.plant_row_seconds` (a default row slot for chunks), `merge.union_files` (append-only journals), a `research` section, `progress.history` and `progress.scan` for `pk progress`, and a `remote` section for lanes (export the host variable; each lane a clone of `<dir>/repo.git`; main must carry 0.6.0 for the lanes' lock). Stop copying a branch's status file to main before `pk merge`, run `pk merge check <ID>` before QA, and have implementers run `pk evidence check-tree <ID>` before each commit.

## 0.5.5

Ten findings from running a program on the kit (KF-23 to KF-32 there): a gate step that ran out of time, dispatch mistakes caught only at the gate, change requests that needed two manual follow-ups, acceptances refused for naming the commit that added the report, merges failed by an out-of-memory kill, browser-test teardown races in producers, customer-facing pages shipped without a design check, and a UI fast lane that had to list every stylesheet by path. Everything is backward compatible: every record, pointer, producer and `checks.yaml` written before reads and runs as it did.

What changed:

- The evidence step's limit (KF-23). `produce.py` runs under `evidence.step_timeout` of `checks.yaml` when set (at least 3,600 s), otherwise twice the planted-bug estimate of the latest results record (its judged rows times its measured seconds per row and worker, 120 s when it timed nothing, divided by this run's workers), never below the 3,600 s every gate step had. A limit above 3,600 s is printed with how it was reached; the 80% estimate warning reads the same limit.
- The brief at dispatch (KF-24). `pk status set <ID> in_progress --fast` reads `program/tasks/<ID>/BRIEF.md` and refuses, naming every problem, a brief the gate would refuse: a missing section, a `Tier:` or `Ruling:` line that is not the dispatch's, a standard-tier brief without an exact command, or no brief at all. The gate's own check is the same function (`gate.brief_problems`).
- `--fast` needs `--tier` (KF-25). `--fast` without `--tier` is refused, naming the brief's `Tier:` line and the exact command; a dispatch without `--tier` of a task whose definition is a fast-path brief and no SPEC is refused the same way.
- `pk change apply` finishes the job (KF-26). By default it syncs a traceability matrix that is behind the register before its checks (put back when one fails) and, once the request is applied, re-hashes every approved stage whose files changed, as `pk interview amend` does, printing each path. `--no-sync` is the 0.5.4 behaviour.
- `pk change check [--strict]` (KF-27): a cheap warning, before a commit, for approved files changed since their approval, pointing to the approved request not yet applied or to `pk change create` (a correction: `pk interview amend N`). `pk drift` D1 and D2 name the same way out.
- Late files after the reviewed commit (KF-28). An acceptance's `source_commit` may be a later commit of the branch whose commits after the results record's `head` add only the status file, `latest.json`, `report.md` and records in `results/`, `acceptance/` and `plants/` (and clean merges of main). `pk evidence accept`, `pk status set done` and so `pk merge` accept it; anything else is still unreviewed work.
- Signal kills (KF-29). A gate `FAILED:` line names a command killed by a signal (`exit -9, killed by SIGKILL`, or `exit 137, killed by SIGKILL` through a wrapper, with the out-of-memory note), and `pk merge` runs a merge check failed that way once more, saying so. Any other failure is final.
- Browser-test teardown races (KF-30). Playbook 07 says how a browser test in a producer avoids answering a routed request after its page closed; with more than one plant worker, a kill whose output shows such a race (`evidence.TEARDOWN_RACE`) is judged once more alone (`judged: serial-recheck`).
- Design acceptance (KF-31). `kit/templates/design_acceptance.md` (the brand kit, the widths, every surface at each width in light and dark, before and after, viewed by the implementer and by QA, the brand checks); the task SPEC and fast-brief templates gain a design-acceptance section (`none` when nothing customer-facing changes), and the QA brief says to view the screenshots.
- Globs in the tier paths and the UI fast lane (KF-32). A `tiers.full_paths` or `tiers.light_paths` entry with `*` or `?` is a glob (`apps/web/src/**/*.css`); prefix and exact entries work as before, and `pk doctor` judges a glob against the tracked files. Playbook 07 step 10 documents the UI fast lane: the light tier on the stylesheets and static assets, what it covers, the light gate, the controller's targeted tests and screenshots, and `pk merge --inspected`; the `checks.yaml` template carries the commented example.
- Docs: DESIGN sections 4.3, 5, 6, 9.2, 9.3, 10.1 and 12, playbooks 07, 08, 09 and 10, the QA brief, the `checks.yaml`, SPEC and fast-brief templates.

Design choices, each with its reason:

- `--fast` without `--tier` is refused, not defaulted to standard: the tier decides whether QA runs at all (light has none), so the kit does not choose it for the controller; the refusal names the brief's own tier and the command, so the fix is one copy.
- `pk change apply` syncs and re-hashes by default, with `--no-sync` to opt out: an approved change request is the approval of the new text, and both steps were always run by hand right after; each re-hashed path is printed, so an unrelated hand edit is seen rather than absorbed silently.
- The scaled evidence limit is twice the estimate from a measured record, with a 3,600 s floor: the first run of a task has no measurement and keeps the old limit, and a producer's own commands share the step.
- `pk change check` is a command, not a git hook: as for the stop hook (0.5.4), a git hook fires inside merges and pushes, where a refusal leaves work half done.
- Only kill signals count from exit 128+n, and the merge check runs at most twice: a program's own exit code in that range is not taken for a kill, and a branch that really fails is never retried in a loop.

Upgrading from 0.5.4: `sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change. A program that listed each stylesheet under `tiers.light_paths` may replace them with one glob (a guarded edit of `checks.yaml`, with the user's word); a program whose evidence step needs a fixed limit sets `evidence.step_timeout`.

## 0.5.4

Progress docs behind state, the tasks ready to start, and a stop hook (R570 in the program it came from). There, controllers let the hand-kept progress docs (a dashboard, a successor prompt) fall behind the program state and left agent slots idle during busy event-driven stretches; the user had to ask four times. The program's stop-gap was a script outside the repository run by its agent tool's stop hook. This release makes the check part of `pk drift`, provider-neutral, with the hook as an adapter. Everything is backward compatible: without the new `progress` section `pk drift` runs as before, with one more line, `D7 ok skipped: not configured`, and the ready list.

What changed:

- `pk drift` D7, progress docs behind state. The optional `progress` section of `program/checks.yaml` names `docs` (paths kept by hand) and `state` (paths whose commits change the program state), and optionally `quiet_when`. D7 drifts when a commit on the main branch touching a `state` path comes after the oldest of the `docs` paths' newest commits, judged by history (`<docs commit>..main`): a branch's state commit merged after the docs counts. It names the newer state commits (short sha and subject, at most six, then a count). Without the section it is skipped and says so. HANDOFF staleness stays D3. The gate and `pk doctor` check the section's shape. `kit/scripts/progress.py`.
- `pk status ready [--json]`: the not-started register tasks whose `depends_on` are all done or merged (ready), and those with exactly one dependency not yet done (near-ready, naming it and its status), leaving out any task with a worktree or a `task/<ID>` or `wip/<ID>...` branch. `pk drift` prints it after the checks, as information, never as drift.
- `pk drift --hook <adapter>`, the stop-hook form: D3 and D7 only, on the checkout. It prints nothing and exits 0 when both are clean; otherwise it prints the agent tool's block answer (for the one adapter so far, `{"decision": "block", "reason": ...}`), whose reason names the stale docs, the newer state commits, what to do (run the program's progress pass, republish its tracker, fill free agent slots or say why none fits) and the ready lines. It reads the hook's JSON on standard input and stays silent when the agent is already continuing because of this hook, and when `progress.quiet_when` (a shell command) exits 0. Standard output carries nothing but the answer; a problem is one line on standard error and exit 1, which never blocks.
- `pk hook install <adapter>`, `pk hook remove <adapter>` and `pk hook list` (`kit/scripts/hook.py`). Install merges a stop hook running `python3 <absolute path>/kit/scripts/pk.py drift --hook <adapter>` into the tool's local settings file, creating it if absent and keeping every other key and array; it is idempotent, re-points an old entry of its own at the current path, and refuses when the file is tracked by git or not git-ignored, saying which line to add to `.gitignore`. Remove deletes only its own entry. Neither ever writes the tool's shared settings file or any git hook.
- Docs: DESIGN sections 3 and 9.3, playbook 08 (run `pk drift` after every hand-back, gate, verdict, merge, ruling or dispatch; install the hook where the agent tool has an adapter), playbook 09 (D3 and D7 ok before a hand-off and in the successor's state check), README.

Design choices, each with its reason:

- The check lives in `pk drift`, not in the hook: any controller on any agent tool runs the same check by hand; the hook only makes one tool run it at the right moment.
- Nothing in git hooks: a git hook fires inside merges and pushes, where a refusal leaves a half-done merge or a refused push. Nothing committed: one person's agent tool settings do not belong to everyone, so install refuses a tracked or unignored settings file.
- History, not clock time, decides "after": commits made in the same second, and a branch's status commits merged after the docs, are judged correctly.
- The hook runs only D3 and D7, never the full report: it runs every time the agent stops, and the full report builds a temporary worktree and runs the regenerators.
- The adapter names are written in fragments in the kit's code: the kit names no vendor in its files, yet an adapter has to use the tool's own command and directory names.

Upgrading from 0.5.3: `sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change. To use D7, add the `progress` section to `program/checks.yaml`; to have your agent tool run it at each stop, run `pk hook install <adapter>` (`pk hook list` names the adapters) and remove any hand-made hook that did the same.

## 0.5.3

Planted-bug chunks as kit records (R561 in the program it came from). There, a full-tier task carries 150 to 250 planted-bug rows, and gap rows (QA's surviving plants, spec-QA gaps) arrive in fix rounds. Judged as a chunk, 110 gap rows took 863 s; inside a gate they hold the machine for about an hour. The program judged them in a separate run into a side file of the producer's, `program/evidence/<ID>/gap-plants-extra.json`, and `pk merge` refused it after QA had accepted (F-0403): nothing unbound may land after the reviewed commit. That rule stays. The chunk results are now a kit record, bound to the gate record, that acceptance and merge understand. Everything is backward compatible: every record, pointer and producer written before reads and runs as it did, and a producer that marks no row `defer` gets the 0.5.2 rows.

What changed:

- Deferred rows. A producer marks a planted-bug row `defer: true` (in the row, as `serial`). The gate records every row; a deferred row carries its full definition (path, find, replace, build_argv, test_argv, serial), its `definition_sha256` and `deferred: true`, and no verdict, in its table position. It is not judged at gate time. `planted_bugs_all_killed` and the gate's pass count only the judged rows; the self-test row still runs. The gate's last lines before `OK:` say how many rows are deferred and print the exact `pk gate plants ... --all-pending` command.
- `pk gate plants <ID> --branch task/<ID> (--rows ID,... | --all-pending) [--workers N] [--rejudge] [--timeout S]` (`kit/scripts/plants.py`). It judges deferred rows of the task's latest results record at that record's `head`, never the branch tip, each in a clean detached mirror, with the 0.5.2 pool (serial rows after it, every verdict that is not a clean kill judged again alone, the resource-error recheck). The definitions come from the record: the producer is never run again, and a row whose definition no longer matches its digest is refused, as is a row that is not deferred or that a plants record bound to the same record already judged killed (unless `--rejudge`). It appends an immutable record of the new kind `plants`, `program/evidence/<ID>/plants/<utc>-<sha256[:12]>.json`, through the store, naming the task, `part_of` (the results record's path and digest), the head, the kit version, the workers and seconds, and each row's verdict in the gate's row schema with `serial` and `definition_sha256`. Several chunks may exist and may run any time after the gate, while QA reviews too. It takes no machine lock. Schema: `kit/templates/plants.schema.json`.
- The pointer `latest.json` gains an optional `plants` list (digest, path, part_of, head, produced_at per record); old pointers stay valid. `pk evidence validate`, `pk evidence history`, `pk doctor` and `store.integrity` cover the new kind and folder: every file in `plants/` must be listed, and every listed record must resolve to its digest and, with the schema check, parse as a plants record.
- Coverage. Evidence is complete when every deferred row of the latest results record has a killed verdict in a plants record whose `part_of` is that record and whose head is that record's head. `pk evidence accept`, `pk status set <ID> done` and so `pk merge` refuse until it is, naming the rows not judged yet, the rows judged and not killed with their verdict, and the command to judge them. A full-tier acceptance's own planted-bug quota is unchanged.
- Merge. After the reviewed commit a branch may add records directly in `plants/`, as in `results/` and `acceptance/`. A plants record added then that is bound to another results record stops the merge with a message naming both; one that fails integrity stops it as before.
- The early refusal (the root of F-0403). The late-work rule moves to `kit/scripts/latework.py` and runs at `pk evidence accept` and `pk status set <ID> done` too: committed late work after the record's head, and uncommitted files under `program/evidence/<ID>/` that the kit does not write, are refused at the first of those steps, naming the file, the allowed paths and `pk gate plants`. Before its long run, the hand-back gate names such files when QA had accepted the latest record (the run then writes a new record, which QA must accept again). A gate run whose producer appends no record over such late work passes as before (the record still holds for its inputs) but prints a `late work:` line naming what the merge would refuse.
- Reuse. When the gate reuses a record on unchanged code (0.5.2), the plants records bound to the reused record (or to one it reused in turn) count for the new record: they were judged on the same code. The new record names them in `plants_reused_from`; coverage follows `reused_from`.
- The time estimate. Records now carry `planted_bugs_timing` (seconds, judged rows including the self-test row, workers). Before a run that does not reuse a record, the gate estimates the judged rows' time from the last record's row count and timing and this run's workers; at 80% of the evidence step's 3,600 s limit it prints an `evidence estimate:` warning naming `defer: true`, `evidence.plant_workers` and splitting the task. It never fails the gate.
- Docs: DESIGN sections 3, 5 (steps 4, 6, 7a, 8), 9.2 and 13, playbooks 07 and 08, the implementer and QA briefs, and the results schema (deferred rows, `planted_bugs_timing`, `plants_reused_from`).

Design choices, each with its reason:

- Definitions live in the gate record, with a digest: a chunk judges exactly what the gate recorded, at the gate's head, and never needs the producer again, so a fix round cannot slip a changed row into an old record.
- Plants records are their own kind with a pointer list rather than an amendment of the results record: records are immutable, and several chunks of one record must coexist.
- Coverage is derived from the records every time, never stored: acceptance, `done` and the merge read the same function.
- The gate's own late-work check only warns: in a normal fix round the new record binds the tip, and a record that still holds for its inputs stays valid evidence of its head (the 0.4 rule); acceptance and done are where it refuses.
- The estimate warns at 80% of the limit and uses only a timed record: the producer's own commands share the evidence step, and a guess without a measurement would be noise.

Upgrading from 0.5.2: `sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change. To use chunks, a producer marks gap rows `defer: true`; after the gate, run the printed `pk gate plants` command (in chunks with `--rows`, or `--all-pending`) and commit each plants record with `latest.json`. A program that judged gap rows into its own file stops doing so: accept, `done` and the merge refuse such a file after the reviewed commit.

## 0.5.2

Faster hand-back gates (R546 in the program it came from). There, one gate took about an hour while the machine (10 cores) mostly idled: the build and test steps 5 to 8 minutes, the producer re-running the same suites about 8 minutes, and the planted bugs 2,946 s for 151 rows, 129 baselines and the self-test row, judged one at a time, close to the evidence step's 3,600 s limit. All three changes are opt-in: nothing in `program/` has to change, every record and producer written before reads and runs as it did, and a program that opts into nothing gets byte-identical rows.

What changed:

- Parallel planted-bug judging. `Evidence.planted_bugs(table, build, test, timeout=None, workers=None)`: `workers` rows at once; None means `PK_PLANT_WORKERS`, else `evidence.plant_workers` of the committed `program/checks.yaml`, else 1. With one worker the run is the 0.5.1 run. With more, every baseline and every row runs in its own fresh `git worktree add --detach` mirror of the recorded head, never shared; worktree add and remove are serialised under one lock so git's index lock never races. A table row may say `serial: true`; serial rows, their baselines and the self-test row run alone after the pool. Rows that use a browser, an e2e server or a fixed port must be serial. A kill still needs a passing build and a non-zero test exit. Every pool verdict that is not a clean kill is judged again alone and that verdict recorded: a row that did not build or was not killed, a kill whose test output shows a resource error (EADDRINUSE, address already in use, port is already allocated, ECONNREFUSED on localhost, a timeout, out of memory, ENOMEM, ENOSPC, EMFILE), and every kill of a test whose baseline failed in the pool. A baseline that fails in the pool is run again alone before it can fail the run. The rows keep the table order and schema and gain only the optional `judged` field (`parallel`, `serial`, `serial-recheck`); `test_output_sha256` is computed as before. One progress line per finished baseline and row goes to standard output. Measured on a kit fixture (12 rows, 12 baselines and the self-test row, each test about 1 s): 29.0 s with one worker, 16.1 s with two, 8.8 s with four, 5.5 s with eight.
- Reuse of evidence on unchanged code (`kit/scripts/reuse.py`). With `evidence: {reuse_unchanged_code: true}` on main, the hand-back gate reuses the task's latest results record when it passes the gate's own checks (every command as expected, every planted bug killed), is not a gate record, its head is an ancestor of HEAD, `kit/VERSION` is the same, and the code is byte-identical between that head and HEAD by git mode and blob id: every tracked path outside `program/` except the optional `evidence.reuse_ignore` paths (the kit and every lockfile are always compared), `program/checks.yaml`, the task's `program/tasks/<ID>/`, its producer folder without records and pointer, and the optional `evidence.reuse_compare` paths under `program/` (the producer's shared tools). It then skips the test step and `produce.py` and writes a new record that copies the old one's commands and planted-bug rows, names it in `reused_from` (`{path, digest, head}`), and binds the new head, main and merge base with the old record's input paths hashed again at HEAD; build, compile check, scan, extra gate, the PLAN commands and the drift report still run. One `evidence reuse:` line says which record is reused or why not. `pk gate handback --no-reuse` runs everything.
- No duplicate suite run. The gate's test step hands each command's argv, exit and full output to `produce.py` in a JSON file named by `PK_GATE_TEST_RESULTS` (a temp directory outside the worktree, removed after the evidence step). `Evidence.reuse_gate_test(label, argv, parse=None, expect=0, timeout=None)` returns the row `run_command` would record from that output when the argv is byte-identical to one the test step ran in this root at this head, marked `from_gate_step: "test"`; otherwise it runs the command. Producers opt in by calling it; the example producer does.
- `checks.yaml` gains the optional `evidence` section (`plant_workers`, `reuse_unchanged_code`, `reuse_ignore`, `reuse_compare`); the gates and `pk doctor` refuse a section of the wrong shape by name. The results schema documents the three optional fields, and `pk evidence validate` checks them when present.
- Docs: DESIGN sections 5 and 9, playbooks 07 and 08, the implementer brief, the `checks.yaml` template and the example producer.

Design choices, each with its reason:

- Threads, not processes: every job is a subprocess, so the GIL is not a limit, and the jobs share the lock and the progress printer.
- A fresh mirror per job rather than one per worker restored between jobs: `git worktree add` costs about half a second on a 3,300-file repository, and a fresh mirror cannot carry anything over from the previous row.
- Every non-kill is re-judged alone, not only kills with a resource error: in a passing run there are none, so it costs nothing, and in a program whose judge checks its own needle (where contention turns a kill into a false survivor, not a false kill) it removes the pool's other failure mode.
- Reuse compares git trees, not the old record's inputs: a record that binds every tracked file would never be reusable after a bookkeeping change, which is the case the reuse is for. The record names what it copied, so QA can see that the commands ran at an earlier head with the same code.
- The test-step hand-over covers the `test` step only: the scans and extra gate commands are cheap and their argv rarely matches a producer's.

Upgrading from 0.5.1: `sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change. To opt in, add to `program/checks.yaml` on main, for example `evidence: {plant_workers: 4, reuse_unchanged_code: true}`, and mark serial rows in the producers that need it; a producer opts into the test-step reuse by calling `reuse_gate_test` for its test-suite commands.

## 0.5.1

Three speed-ups a program proved locally, so a spec and a fix round each cost fewer gate runs. Everything is additive: nothing in `program/` has to change, every record written before reads as it did, and no command changes what it accepts.

What changed:

- `pk spec precheck <task folder or ID>` (`kit/scripts/precheck.py`): the spec author's check before spec QA, one line per finding, exit 1 on any. PC-1 the PLAN's plant rows (a table under a `## ` heading that names plants, first column `#`; or the folder's `plants.py` or `plants.json`) each name a killing test and, where the table has the column, a needle; every plant has a PLAN row and the reverse; every find occurs exactly once in the file it names; every `case:` or `check:` needle is in the plant's test file and every killing test is in a test file. PC-2 no needle is a proper prefix of another label in the same test. PC-3 every Failure Modes row has a plant (by its Row column, else by a test it names). PC-4 a `standin.patch` applies to main and three-way onto every task branch main does not contain (local `task/*` and `origin/task/*`, one line per tip, the task's own skipped), by file. PC-5 the gate's own parser reads the `## Exact Commands`. The code is the stand-in applied to a private index (the repository is not written to), else the task branch; without either the code checks are skipped with a note. Without any plant table the plant checks are skipped with a note and each failure mode must still name a test; `--require-plants` makes that a finding, for a program whose PLANs always carry the table. Reason: in the program it came from, spec QA rounds kept finding the same mechanical faults (a find that occurs twice, a needle that is the prefix of another label, a stand-in that no longer applies), and each one cost a review round.
- `pk spec precheck --build`: PC-6, each plant row's replacement, applied alone to a throwaway mirror of the code, must pass main's `build` and `compile_check` commands; the rows that do not build are named with the failing command and its error line. The unmutated code must build first. Reason: the program lost a checkpoint because three replace cells (`if (false) ...` removing a type guard) failed a strict type check, so the gate recorded them `build failed` rather than killed, which a gate run found hours later.
- `pk gate rejudge <ID> --branch task/<ID> --rows <IDs> [--baseline] [--timeout SECONDS]` (`kit/scripts/rejudge.py`): re-runs only the named planted-bug rows the way the evidence runner does, on a clean detached mirror of the branch tip: one edit, the row's build, the row's test, the runner's verdict (`killed`, `not killed`, `build failed`), with the build output's tail. It says on its first and last lines that it is not gate evidence, and writes no record, pointer or status. The rows come from the producer's `rejudge_rows()` when it defines one (rows in the shape of a results record's planted-bug row: `id`, `path`, `find`, `replace`, `build_argv`, `test_argv`; the producer is imported in its own process and its main block does not run), else from the task's latest results record on the branch. It exits 0 only when every named row was killed. Reason: between checkpoints a fixer had to re-run the whole gate, or write a one-off script, to learn whether a changed row now builds and is killed.
- `evidence.PlantJudge`: the mirror, restore and verdict of `Evidence.planted_bugs`, usable one row at a time and with any ref; `pk spec precheck --build` and `pk gate rejudge` both use it. The evidence runner itself is unchanged (its restore and removal moved into a shared base class).
- Task files stay on main. The implementer brief says never to edit anything under `program/tasks/<ID>/` on the task branch: a needed SPEC, PLAN or table change goes in the hand-back, the controller makes it on main and the branch merges main. Every "differs from main" line of the gates (SPEC, PLAN, review, CONTRACT and BRIEF) now ends with that fix, and the controller brief and playbook 08 say it once each.
- Playbook 07, step 5a: the author runs `pk spec precheck` before handing the SPEC and PLAN back; the spec-QA brief runs it with its mechanical checks. Playbook 08 names `pk gate rejudge` for fix rounds.

Design choices, each with its reason:

- The kit takes no machine lock, in the gate or in the two new commands: a lock is a property of the machine a program runs on, not of the kit. A program that serialises heavy runs wraps `pk gate rejudge` and `pk spec precheck --build` in its lock as it wraps the gate.
- `--build` runs main's `build` and `compile_check`, not a producer's per-row build: at spec time there is no producer yet, and those commands are what the gate's own build step runs.
- The rejudge rows come from the producer when it can say them, because a row changed since the last gate run is exactly the one a fixer wants judged; the latest record is the fallback every task already has.
- A "differs from main" line keeps its first words, so a script that matches the start of the line still matches; a test that compared the whole line needs the hint appended (`gate.FIX_ON_MAIN`).

Upgrading from 0.5.0: `sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change. A program with its own spec precheck can call `pk spec precheck` instead (with `--require-plants` to keep a missing plant table a finding); a producer that defines `rejudge_rows()` gets re-judged rows that follow its current table.

## 0.5.0

Sharper review of full-tier specs at a lower cost, and a report of the drift between a program's documents and what they are generated from. It comes from a trial a program ran on three full-tier specs and its merge batches; what the trial dropped is listed below, with its numbers, so that a later program need not run it again. Everything is additive: nothing in `program/` has to change and no existing rule is removed or tightened. A program that adds neither the `drift` section nor the step 6a reviews runs as before, apart from the two hand-off fixes.

What changed:

- `pk drift` (`kit/scripts/drift.py`), with `--rev REV` (default HEAD) and `--strict`: a report-only command that checks one commit in a temporary detached worktree, removed afterwards, so nothing in the checkout is written. D1 regeneration is a no-op: the commands of a new optional `drift.regenerate` list in `program/checks.yaml` (argv lists, run without a shell), then, once stage 6 is approved, the kit's own `pk trace sync` and `pk briefs check`; a changed YAML file counts only when its parsed data changed. D2 approvals: `pk interview next` names no approved stage whose files changed. D3 the hand-off: `pk handoff check`, run on the real checkout before the temporary worktree exists (that worktree would otherwise be listed in the hand-off), and skipped for another revision. D4 an optional `drift.docs_vs_migrations` pair `glob` and `doc`: every matching file is named in the document by its name, its stem or its leading number. D5 every `done` task has an acceptance record. D6 `pk register validate`, `pk status validate` and `pk trace validate` at the highest approved stage. It exits 0 unless `--strict` is given and a check drifts. The gates and `pk doctor` accept the `drift` section and refuse one of the wrong shape; the `checks.yaml` template shows it in a comment. Reason: in the trial a backtest found both known drifts (a generator's output not regenerated and a stale stage approval) in 5 to 6 seconds, and live runs found two real misses in a controller's own change (a matrix claim and the task briefs not regenerated).
- KF-14: `pk handoff check` does not compare the lines under the generated block's Task worktrees heading (each worktree's head and clean or dirty state, and the short-lived worktrees of gates and agents). Reason: any commit or running agent changed them, so the check flapped; in the trial this was the one remaining false alarm of the drift report. Every other line is compared as before, the heading included, and `pk handoff update` still writes the lines as they are.
- KF-15: every hand-off budget refusal (`pk handoff check`, `pk record`, `pk merge`, and now `pk handoff update`) names the section, its size and the bytes over (`the Next steps section is 2539 bytes, 491 bytes over its budget of 2048`), and `pk` prints it on standard output as well as standard error (`common.Refusal`). `pk handoff update` writes the block first and then, over either budget, exits 1 with that line; it used to exit 0 and say nothing about the budget. Reason: a caller that discarded one stream never saw why the hand-off had stopped being fit to hand over.
- `kit/rubrics/`: `tenancy-security.md` (TS-1 to TS-9), `failure-modes.md` (FM-1 to FM-8), `challenger.md` (CH-1 to CH-4) and a README with the zero-context rule: a reviewer gets only the SPEC, the PLAN, the CONTRACT if any, the files they cite and one rubric, and no rulings, hand-back or controller summary.
- `kit/briefs/lens.md`: the zero-context reviewer's brief. It reads its documents in full (a first trial run that only searched them missed findings), writes one line per finding, `ID | severity | anchor | finding | exact fix` with the rubric item as ID, at most fifteen, into its own scratch folder, and never writes to the repository, builds, runs tests or uses the network.
- Playbook 07, step 6a, full tier only: after the author hands back and before spec QA, the tenancy-security lens (class A) and the failure-modes lens (class C) run in parallel; the challenger (class C) runs on the open points before any of them goes to the user, and its new options are shown beside the author's.
- `kit/briefs/spec_qa.md`: on the full tier spec QA reviews blind first (phase 1, its findings written before it opens a lens report), then in the same run rules on every lens row in `review.md` as `SAME`, `NEW-HIGH`, `NEW-LOW`, `FALSE` or `REJECT` (phase 2), and applies the ones it accepts as numbered findings with their exact fixes, which the author makes as for any other finding. There is no synthesizer and no separate judge. Its report gains a Lenses line.
- Playbook 08 runs `pk drift` after each merge batch. The reading table of playbook 09 has the new sizes (controller 49.3 KB, spec QA 13.9 KB, both under their 0.2.0 ceilings) and says what a lens reviewer reads.

The trial, and what it dropped. Three full-tier specs: a replay of an accepted spec whose class B spec QA (7 findings, 374k tokens) was the reference, and two live specs on which the lenses ran first and spec QA ran blind to them, then ruled on their rows. Six lenses were tried, plus a synthesizer and a challenger.

- Dropped, the zoom-out lens (simplicity, scope, reuse): no cut taken on any of the three specs, about 300k tokens in all; the cuts that mattered came from the user's own change requests.
- Dropped, the comprehension lens (a naive reader): 6 genuine gaps of 45 raised, all wording, and 16 false, at 88k to 118k tokens a spec on any model class, since reading the documents costs most of it.
- Dropped, the plant-rigour and readiness lenses: nothing a spec QA or a stand-in build does not already catch; 14 of their 23 rows on the replay were rejected.
- Dropped, the synthesizer: it merged 66 rows and filtered none, so a separate judge (213k tokens) had to sort them, and 27% were useful; lenses and synthesizer together cost 196% of the reference. Spec QA's phase 2 does the judging instead.
- Kept, the tenancy-security and failure-modes lenses: each found one serious defect the blind spec QA missed (two concurrent requests racing with no lock, so a stored deadline and its multiplier could disagree; four statements that bypassed both of the repository's tenant guards), and together they found both important findings of the replay. On the live specs they found 2 of spec QA's 14 and 2 of its 8 findings and missed a cross-document blocker, so they add to spec QA and never replace it.
- Kept, the challenger: options adopted on both live specs, at 56k to 67k tokens each, before the user saw the points.
- Kept, rubrics as files: every reviewer cited rubric ids, and a lens brief with its rubric is about a third of a spec QA brief.
- Cost of the kept form per full-tier spec: tenancy-security about 110k to 160k tokens, failure-modes 75k to 90k, challenger 45k to 65k, about 230k to 315k in all, against 380k to 520k for spec QA itself.

Design choices, each with its reason:

- `pk drift` runs the kit's checks with the kit that runs it, in process, against the worktree of REV; the program's own regeneration commands run as subprocesses there. D1 runs last because it writes into the temporary tree. The trace sync, briefs and trace checks wait for the approvals that make them meaningful, so a program in discovery does not drift on documents it has not written yet.
- KF-14 changes what `check` compares, not what `update` writes: the worktree list stays in the hand-off for a successor, it just no longer decides staleness.
- Spec QA's "never fix the spec yourself" stands: phase 2 turns the accepted rows into findings, and the author applies them.

Upgrading from 0.4.1: `sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change. Scripts that run `pk handoff update` on a hand-off over its budget now see exit 1 with the reason on both streams; trim the section it names. To use `pk drift`'s optional checks, add a `drift` section to `program/checks.yaml` (see the template); without one, D1 runs only the kit's own regenerators and D4 says it is not configured.

## 0.4.1

Fixes for the findings a program recorded while running kit 0.4.0 (KF-1 to KF-9). Nothing in `program/` has to change: every file written by 0.4.0 reads as it did, evidence records included.

What changed:

- KF-1: `pk handoff check` on a hand-off whose markers hold nothing yet (every new program, since `pk init` and `install.sh` write no block) says `program/HANDOFF.md has no generated block yet (a new program); run: pk handoff update, then commit it` instead of calling it stale; it still exits 1, and a state that does not read is still reported first. `00_START.md` step 2 says so. Reason: the first check of every program said stale, which reads as something gone wrong. Running `handoff update` from `install.sh` was the other option; it was not taken because the block names a commit and the branches not merged into main, so it fails in a repository without a commit on main, and the installer promises to commit nothing.
- KF-2: the generated hand-off block has an Interview section, after the Now list, whenever `program/ledger.yaml` exists: the stage `pk interview next` names with its topics closed and open (or "discovery complete" at stage 7), the files changed since that stage's approval when there are any, and over the whole ledger the blocking questions unanswered and the assumptions unconfirmed, counted with their first ten IDs. Without a ledger the section is omitted; a ledger or approval that does not read is one line naming the command to run, never a traceback. Reason: during stages 1 to 6 the block said nothing about the interview, so a takeover had to run `pk interview next` and `report` before it knew where discovery stood. After upgrading, `pk handoff check` reports a program with a ledger as stale once: run `pk handoff update` and commit it.
- KF-3: `pk dashboard <out.html>` (optional, `kit/scripts/dashboard.py`: one script, one template string) writes one self-contained HTML page: the generated hand-off block as `pk handoff update` would render it now, the register with each task's status and tier, the status counts, the gates of `program/gates.yaml` with the status of the tasks that prove them, the cost log by task and by model with the agents past the threshold, and the open follow-ups. It reads only kit-managed files, writes only the file it is given, and the page has no script, no external asset and no clock time, so the same state gives the same bytes. Reason: programs kept a hand-maintained dashboard and their own generator beside the kit. `docs/DESIGN.md` section 14 is amended: a served or interactive dashboard stays out of scope, and the generated hand-off block stays the kit's view of the state; the page only re-renders what the kit already holds, adds no state and decides nothing (the 0.3.0 entry "No dashboard" stands for that sense).
- KF-4: `pk cost add --task ID` refuses an ID that is neither a task in `program/register.yaml` nor an ad-hoc task in `program/controller-state.json`, naming both and the way out; `--allow-unknown` logs it anyway. Reason: a typo, or an ad-hoc ID logged before `pk record --adhoc` created it, silently made an orphan line. Without a register (during discovery) only ad-hoc tasks are known. Existing lines, orphans included, are never checked: `pk cost report` and the hand-off read the log as before.
- KF-5: `pk interview amend N` prints, after the changed paths, one line `amended stage N: K changed file(s) re-hashed into program/approvals/stage-N.json` (exit 0). Reason: it printed only the paths, so nothing said the approval had been rewritten. `no changes` is printed as before. Scripts that read the output line by line see one more line.
- KF-6: a gate id that does not match is refused with the pattern in the message (`G-<NAME>, pattern G-[A-Z0-9][A-Z0-9_]*: NAME is capitals, digits and _, no hyphen`), by `pk trace validate`, `pk gate validate` and the other gate commands, and by `pk register validate`. Reason: `G-R1-CORE` was refused with "expected G-<NAME>", which does not say that NAME takes no second hyphen. The pattern itself is unchanged.
- KF-7: `pk doctor` holds back its warning about a `tiers` path that covers no tracked file while no task has a status record past `not_started` (none at all included), and prints one `note:` line on standard error saying how many it held back and why. Reason: before any code exists every listed full-tier path covers nothing, so the warning fired on every entry from the first day. A status record that does not read counts as started, so it never hides the warning. The exit code and `doctor: ok` are unchanged.
- KF-8: `pk record` prints, after its commit, one line naming the changed and untracked files under `program/` that it left out (`not in this commit, changed under program/: ...`), with the two ways to land them: commit them with git, or run the step with `--no-commit` and commit everything together. It still stages nothing but its own files. Reason: a ruling and the artifact edits it asked for landed in separate commits with nothing saying the edits were left behind. Staging `program/` behind a flag was the other option; it was not taken because a sweep of `program/` can take a half-written status file or an evidence record into a ruling commit, which the evidence and status rules keep to their own commits, and `--no-commit` already covers the one-commit case.
- KF-9: a results record's `inputs` is written as a list of `{"path": ..., "sha256": ...}` objects sorted by path, no longer as a mapping of path to digest. Reason: a mapping puts a path that holds a word such as `token`, `secret`, `auth` or `key` and its 64-character digest on one JSON line, which a secret scanner's generic-key rule reports, so a committed record failed every later scan. Every reader (`pk evidence validate`, `accept` and `lint`, the hand-back gate, `pk gate binding`, `pk merge`, `pk stale`, `pk status set ... done`, gate records' child rows) accepts both shapes through `store.input_digests`, so records written by 0.4.0 stay valid and are never rewritten. A digest prefix (`sha256:<hex>`) would also have defeated the rule, but it changes the meaning of every value and relies on the scanner's character class; the list keeps each value a plain digest and separates it from the path structurally. Records carry no schema version of their own (the pointer's `schema_version` stays 1), and the shape says which form a record holds. `Evidence.inputs` and `hash_inputs` still return a mapping.

Upgrading from 0.4.0: `sh install.sh /path/to/your-repo --upgrade`. Nothing in `program/` has to change. Evidence records written by 0.4.0 keep their mapping of inputs and stay valid; new records use the list. A program with `program/ledger.yaml` sees `pk handoff check` report the hand-off as stale once, because the generated block gains its Interview section: run `pk handoff update` and commit it. `pk cost add` now refuses an ID that is not a register or ad-hoc task; pass `--allow-unknown` where a run is logged against anything else on purpose.

## 0.4.0

A release-level statement of health, and a shorter wait at every gate. The evidence model of 0.2.0 and the tiers of 0.3.0 are unchanged; a program upgraded from 0.3.0 runs exactly as before until it adds `program/release-set.yaml` or sets `parallel_steps`.

What changed:

- `pk status reopen <ID> --reason TEXT [--role qa [--reject]]`: the documented way back for a branch marked `done` (late work after acceptance, or a QA rejection), with the reason kept as an audit line in the status history.
- `pk merge` and `pk evidence validate` check that every record in the store parses as a record of the kit's schema, not only that its bytes match its name; a file named after its own digest that is not a record is refused. The hand-back gate and `pk doctor` do not schema-check the whole store; merge and validate do.
- `pk worktree finish` asks the container tool for each item's compose project label and removes only an exact match, whatever the tool's own `--filter` returned.
- The example-neutrality test reads only the files git tracks in `examples/tiny-service`.
- `pk fingerprint run|plan|validate|show|coverage` and `program/release-set.yaml`: one committed record per commit that runs the project's release set on parallel tracks and derives per-test tables, with readers for how far the tree has moved since and which rows of a task's latest record it covers. Reason: a results record binds one task, so "the whole release set passed at commit X" could only be answered by re-running every task's commands.
- `parallel_steps` in `program/checks.yaml` (default false): the hand-back gate and the merge check run `test`, `scan` and `extra_gate` concurrently and print them in the serial order, so the result is the one the serial run reports. Reason: the three steps are independent and the longest of them, not their sum, should set the gate's wall time; it is opt-in because commands that write into the tree cannot share it.
- Working rule W12, fast default with the slow set in the release set: the `test` step finishes in minutes, slow cases sit behind one environment variable and run in their own release-set tracks. Reason: a thirty-minute suite at every hand-back makes agents skip it or wait on it.
- The kit's own tests follow W12: the cases that build whole repositories, run the gate end to end or install the kit sit behind `KIT_TESTS_SLOW=1` (`kit/tests/_slow.py`), so the default discovery run takes about two minutes instead of eleven and `KIT_TESTS_SLOW=1` still runs every test. A test fails when a module outside the documented six imports the gate.

Design choices, each with its reason:

- The fingerprint is a record per commit under `program/evidence/fingerprint/<head12>/`, outside the per-task store, because it binds a commit and a release set rather than one task's inputs; it is immutable like a task record, and a run at a commit that already has a tracked record is refused rather than rewritten.
- The record is committed only when it is complete and every command was as expected, by the controller, in a plain commit of exactly that directory; a red run stays uncommitted so that main never carries a fingerprint that claims less than green.
- No run store or replay: the kit never re-binds task records, QA runs commands fresh by design, and the merge check runs on a trial-merge commit, so a cached result keyed by commit would never be hit.
- Coverage is computed on read and never written next to the record, so a committed fingerprint is never touched after the fact.
- Absolute paths are refused by a token rule (a reserved prefix after nothing, an option, or punctuation is absolute; after a path segment it is not), so `cwd=/tmp/x` and `-Wl,-L/Users/x` are caught while `tests/tmp` and `src/home` run; environment values are scrubbed and refused only in free text (output tails, toolchain lines, problem strings), because a value such as `test` is also a word in test names.
- `parallel_steps` is off by default because the three steps share one tree, and only the program knows whether its commands can.
- The kit's own slow tests are gated rather than trimmed, and the manifest does not change, because `kit/tests/` is not installed into a program.

Upgrading from 0.3.0: nothing in `program/` has to change. To use the fingerprint, copy `kit/templates/release-set.yaml` to `program/release-set.yaml`, fill the entries, add that path to `guarded_files` in `program/checks.yaml`, and run `pk fingerprint run` from a clean tree at the commit you want to attest.

## 0.3.0

Faster and cheaper runs without a weaker process. The evidence model of 0.2.0 is unchanged (committed, append-only records; latest wins; a record binds only its inputs), and hard rules 1 to 20 and the twelve evidence rules are word for word what they were. Nothing in `program/` has to change to upgrade.

What changed:

- **One rules file.** `kit/rules/RULES.md` replaces `HARD_RULES.md`, `EVIDENCE_HONESTY.md` and `THROUGHPUT.md`: part 1 hard rules, part 2 working rules for every agent, part 3 evidence honesty, part 4 the controller's rules. The briefs, the playbooks, the seed rulings, `docs/DESIGN.md`, the README and the successor prompt point to it instead of restating it. Each role reads its own brief, its parts of the rules and `program/COMMON.md`; `kit/playbooks/09_handoff.md` lists the files with sizes, and a test checks the table.
- **Verification tiers.** A task is `full`, `standard` or `light`, recorded in its status record at dispatch and changed only by a ruling (`pk status set --tier`, `pk status tier`). The gates read the tier from main and enforce it. A light task ends at the new status `merged`.
- **Fast path.** `--fast --ruling R<n>`: one `BRIEF.md` and a ruling replace SPEC, PLAN and spec QA. Refused for the full tier by the status machine and both gates.
- **Parallel work.** `pk worktree review <ID>` (a detached review worktree, a diff file and a stat file that names what the diff leaves out; run again, it moves to the new commit for a re-review), integration rounds (`pk integrate start`, `check`, `close`, `pk merge <ID> --round NAME`), a contract-first template, and QA no longer limited to one branch at a time. Merges stay one at a time.
- **One command per step.** `pk merge <ID>` (merge check, merge, claims, hand-off, bookkeeping commit), `pk record` (ruling, state, hand-off, commit), `pk worktree finish <ID>` (worktrees, merged branch, named symlinks, and the containers and volumes that carry the exact compose project label; never forces).
- **Tracking.** `pk followups` (IDs, close, tag, duplicates; a follow-up is never deleted and its number never reused), `pk adhoc` (work outside the register), `pk cost` (an append-only log of subagent runs, with a fresh-agent threshold). The generated hand-off block opens with a Now list carrying each task's tier, what a blocked task waits on and every open integration round, counts the done tasks by tier, lists a parked task with the decision it waits on, and shows the newest fifteen rulings; `pk handoff check` fails over a size budget. `pk record` writes everything the block says about the controller (`--now`, `--note`, `--queued`, `--parked`, `--handoff-budget`).
- **Dispatch hygiene.** `program/COMMON.md`; brief sections "Decided (do not reopen)" and "Stop and report when"; the return contract (status, commits, one test line, concerns; the report is a file); model classes A to D with every dispatch naming its model; a feasibility probe before briefs; ordered attack questions for full-tier QA; "Steps to verify" in implementer reports; "Verified" and "Not verified" in the controller's status; a Known hazards list in the hand-off template.
- **Seed rulings** K34 to K44 record the new rules with their reasons and supersede K1, K13, K18 and K21 by name.

Design choices, each with its reason:

- The rules file is ordered by audience and each role stops where its part ends, because one file read in part is cheaper than three files that restate each other. Hard rules 21 to 23 (merges one at a time, never force-remove a worktree that holds work, rulings are never rewritten) were stated only in the playbooks and are numbered now.
- A seed ruling whose rule is in the rules file names it and keeps only the reason and how to apply it; a superseded one keeps its own words, because a K number must not change its meaning.
- The tier lives in the status record on main, not only in the SPEC, because the gates must read it from somewhere a branch cannot write, and a fast-path task has no SPEC.
- Lower tiers are off until `tiers.full_paths` in `program/checks.yaml` lists the full-tier paths, so an upgraded program behaves exactly as before and "unsure" means full.
- Full-tier work is named by path, because a script can check a path and cannot check an intention; `kit/`, `program/checks.yaml` and `program/gates.yaml` are always full.
- A light task ends at `merged`, not `done`, so hard rule 6 holds as written: `done` still means QA accepted it with evidence. A `merged` task evidences nothing in a gate claim.
- The light gate keeps the scans, because a secret can land in any file; `--inspected <sha>` must name the branch tip, so the controller's diff inspection is a recorded statement about one commit.
- The standard tier keeps the hand-back gate and the evidence record unchanged and saves only QA's re-run and planted-bug quota (the suite runs twice, not three times), so the evidence model is untouched.
- The fast-path brief is held to what a SPEC and PLAN are held to (on main, unchanged by the branch, required sections), and a fast-path task cannot change a guarded file, because the approval line lives in a SPEC.
- An ad-hoc task's tracking state ends at `closed`, not `done`, so `done` stays a word only QA can write; `closed` is refused while its status record is in flight.
- Any tag defers a follow-up (counted by tag, not listed), because the only use of a tag so far is "not until that task resumes".
- `pk record` requires a ruling, validates everything it can before it writes, runs only on main with nothing staged (with `--no-commit` too), and takes the attribution line as `--trailer`, because a script cannot know who is typing (hard rule 16). A write or a commit that fails puts its three files back. The size budget can only be measured on the rewritten hand-off, so a step that goes over it is committed and then exits 1 with the reason.
- The fresh-agent threshold is 400,000 tokens or three resumes per agent of a task, overridable on `pk cost report`; `--agent` labels one session so its resumes add up.
- The hand-off budget is 60 KB (override: `pk record --handoff-budget BYTES`, so a raise carries a ruling; it is stored as `handoff_budget_bytes` in the controller state and stated in the generated block) and Next steps 2 KB; the rulings window is one clipped line per ruling, because the full text is one command away.
- A full-tier task is never a member of an integration round, and a round's re-check is the whole suite once, because a script cannot choose a safe subset of tests.
- `pk merge` runs `git merge` itself, for one task, and refuses a branch that is not accepted: the kit now refuses to merge unaccepted work, which 0.2 left to the controller. "Accepted" is derived, as `pk status set done` derives it, from the evidence committed at the branch tip; the word `done` in the status file is necessary and not sufficient.
- The acceptance binds the reviewed commit (the `head` of the accepted results record). After it a branch may add only its status file `program/status/<ID>.json`, under `program/evidence/<ID>/` only `latest.json`, `report.md` and records directly in `results/` and `acceptance/` (what the kit and the implementer's report write; a record must carry a record name and the evidence at the tip must pass the store's integrity check, as `pk evidence validate` runs it), and clean merges of main; any other file in the evidence folder, in `results/` and `acceptance/` too (`produce.py`, a `conftest.py`, a test file a runner would collect), is refused like any other late change; a later commit that changes anything else, a revert included, and a merge commit that is not what git makes of its two parents are refused, because nobody reviewed them. The way on is the ordinary one: the gate runs on the new tip, the reviewer is moved to it (`pk worktree review` again) and QA accepts that record.
- `merged` is audited like `done`. The record stores the inspected commit; `pk status set <ID> merged` without `--inspected` is refused; setting it and `pk status validate` both require main to hold a merge of exactly that commit, the task to have been light on main when it landed, and the light path's guard to pass again on what the merge brought in (`<merge>^1..<merge>`, so a file added inside a hand-made merge commit counts). While `task/<ID>` exists, `--inspected` must be its tip. The check works from the merge commit, so it holds after the branch is deleted.
- A full-tier `done` needs an acceptance that lists the commands QA re-ran and at least three planted bugs of its own, so the two depths of the QA brief leave different records. A status record written before tiers existed is not held to it afterwards. Whether the quota applies is read from main's record, never from the branch's, and a branch whose status file drops the `tier` field main's record names changes its tier and fails the gates, so a new task cannot claim that exemption.
- `pk worktree finish --compose-project NAME` selects containers and volumes by the label `com.docker.compose.project=NAME`, which the container tool matches exactly, and never by a name prefix: a name prefix reaches `NAME-dev` and `NAME_e2e`, which are other projects. Images are not removed at all: a label is not reliably on them, a name is the only other handle, and they are rebuilt from the repository. Each thing is removed by its own name, one at a time and without `-f`. Every check and both listings come before the first removal; it refuses an unmerged branch unless `--keep-branch`, a worktree standing on a commit no branch holds, and git-ignored files unless `--drop-ignored`.
- QA reviews in a detached worktree but commits its acceptance on the task branch, so the acceptance still binds the task's latest results record and nothing about `done` changed. The implementer stops when it hands back, as in 0.2: the review worktree exists so that reviews of several tasks run at once and a reviewer's planted bugs never touch the task worktree, not so that the branch can move under the reviewer.
- The kit still names no model: classes A to D are roles, the mapping is the program's (`program/COMMON.md`), and `pk cost add` refuses a run without a model.
- The feasibility probe, steps to verify, verified and not verified, and batched user decisions are rules, brief sections and templates only: none of them relaxes a check, so none needs a gate. Contract first has one check: the contract goes to main with the definition, and the gates hold a branch's copy identical to main's.
- The fast brief is checked as written: its four sections, and a `Tier:` and a `Ruling:` line equal to the status record. A tier is held to the record's own history (the dispatch entry names it, each change names its ruling), so a tier edited by hand does not validate.
- A `tiers` path covers everything under it with or without its trailing slash, and `pk doctor` warns about an entry that covers no tracked file.
- `pk record`, `pk merge` and `pk rulings validate` refuse a rulings log that no longer begins with the bytes committed at HEAD (hard rule 23), so no command of the kit commits a rewritten ruling.
- A round record is re-derived from git when a member lands and when the round closes, so a record written by hand that does not describe `round/<NAME>` covers nothing. That fixes L11 in part: the record cannot prove that `pk integrate check` ran (see Known limits).
- No dashboard: the generated hand-off block is the kit's view of the state.

Upgrading a 0.2.0 program:

1. `sh install.sh /path/to/your-repo --upgrade`. Status records without a tier read as `full`; a 0.2 `controller-state.json` reads as it is and gets follow-up IDs the first time a command writes it; evidence is untouched.
2. Copy `kit/templates/COMMON.md` to `program/COMMON.md` and fill it in.
3. On main, add a `tiers` section to `program/checks.yaml` (copy it from `kit/templates/checks.yaml`) and list your full-tier paths. Leave it empty to keep every task full.
4. Replace references to the three old rule files with `kit/rules/RULES.md` in your hand-off, and add a Known hazards section if you want the seeded list.
5. Run `pk handoff update` and `pk handoff check`. If the check fails on the size budget, move history into rulings and close or tag follow-ups; `handoff_budget_bytes` raises the budget meanwhile.
6. Scripts that parsed `pk status list` get a fifth column (the tier); `pk status set` prints the tier when it is not full. `pk trace impact` and `pk change impact` gain a `merged` bucket.

Known limits:

- A hand edit that rewrites a status record's tier and the dispatch entry of its history together, or the `Tier:` line of a SPEC on main, is not detected by a script: the spec-QA record does not bind the SPEC's bytes, and the audit is main's git history (review finding L6, in part).
- A ruling is checked for existence only. Any existing ruling allows a fast path or a tier change; nothing requires its text to name the task, because one ruling may cover a class of tasks (L17, in part).
- `pk integrate close --recheck` does not drop a member that never merged: a round with such a member stays open, and is shown as open in the hand-off. The branch `round/<NAME>` of a closed round stays among the unmerged branches, because it names the tested tree (L12, in part).
- `pk record` puts its files back when a write or the commit fails; a process killed between the writes is not undone (`git status` shows the three files) (L16, in part).
- The model mapping table of `program/COMMON.md` is not checked: it ships blank, `pk doctor` does not warn about an empty cell and `pk cost add` takes any model name. A check would make `pk doctor` warn on every fresh install (L20, in part).
- Decisions the user owes have no list of their own: one a task waits on is that task's parked note, shown in the hand-off, and any other is a follow-up with the area `needs user` (L20, in part).
- The removals of `pk worktree finish --compose-project` are tested against a stand-in container tool. Only the listing was tried against a real one, read-only: its label filter matched a value exactly and not by prefix.
- A follow-up removed from the controller state together with a matching edit of `followups_issued` is not detected; the audit is git history.
- After `task/<ID>` is deleted, nothing ties a `merged` record's inspected commit to the task: a record set or written then may name a decoy, a light-only merge of another commit (or the branch's own first commit merged on its own), and the audit then checks that merge, not the task's work (re-review N1).
- A started round's record with the correct tested tree typed into it (the tree of `round/<NAME>`) passes the re-derivation, and its members land through `pk merge --round` with no suite run: nothing short of a signed or recomputed result can show that `pk integrate check` ran (re-review N4; L11 in part).
- QA's check that the branch tip is the commit it reviewed is in the QA brief only (`qa.md` step 7). After the review, a late commit followed by a re-run of `produce.py` and a commit of its new record moves the record's `head` to the late commit; if QA accepts that record without the tip check, `pk merge` lands the late commit, which no reviewer's diff showed (re-review N5).
- Seed ruling K18 keeps the words "Tier 1, Tier 2" for model strength, marked superseded by K35: a K number does not change its text.

## 0.2.0

Breaking change: the evidence layout.

- **In-repo, append-only records.** A task's evidence is no longer one `program/evidence/<ID>/results.json` and one `acceptance.json` rewritten in place. Each run appends a new, read-only record named by its own digest, `program/evidence/<ID>/results/<utc>-<sha256[:12]>.json` (QA's acceptances under `acceptance/`), and records are never modified or deleted (rule 11). Each task's pointer `program/evidence/<ID>/latest.json` names its latest results and acceptance record and is the only mutable evidence file; a task branch edits only its own pointer, so evidence never conflicts on merge. `pk evidence validate` with no record, the hand-back gate and `pk doctor` refuse a record whose bytes no longer match its name, a commit (merge commits included) that modified or deleted a record, a pointer that does not name its task's newest record, and a pointer entry that does not resolve to a committed record. `pk evidence history <ID>` lists every record of a task. A refresh appends a record with `supersedes`; a re-acceptance appends an acceptance (`pk evidence accept`).
- **Drift replaces staleness.** A record states what was verified at its `head` and stays true; a later change only makes it drift. `pk stale` is now a drift report (`fresh` or `drifted since <head>`, against the checkout's HEAD) that exits 0 unless `--strict`. Records no longer carry a `stale` field and `Evidence.stale()` is gone. The hand-back gate asks a task for a new record only when its own inputs changed; `pk gate binding` reports drift instead of failing on it; `done` needs the latest acceptance to bind the latest results record and its head to be an ancestor of HEAD. A gate record binds its children by digest and records each child's drift.
- **Acyclic closure.** A record binds only inputs, never a derived output (rule 12). `pk evidence lint` names offending inputs; `Evidence.write`, the gate, the binding check and `done` refuse them. Only a gate record binds other records, by digest; nothing binds a gate record.
- **API.** `Evidence.write()` takes no path and returns `{digest, path, file}`. New commands: `pk evidence lint`, `history`, `accept`, `import` and `validate` with no record (`init` creates nothing); `pk stale --strict`. `pk doctor` runs the evidence integrity checks and warns about a record pending commit.
- **Import path for 0.1 projects.** Run `pk evidence import`: it copies each `results.json` and `acceptance.json` byte for byte into the new layout as the first history entry, writes each task's pointer, and prints the exact `git rm` lines for the originals (it never deletes them). `gates.yaml` records may keep `path: program/evidence/<ID>/results.json` or say `task: <ID>`.

## 0.1.1

Review fixes in the gate, status, evidence, fetch, common, pk and install paths.

## 0.1.0

First release.
