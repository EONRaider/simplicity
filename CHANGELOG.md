# Changelog

All notable changes to simplicity are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versioning
follows [Semantic Versioning](https://semver.org/). Version headers here match the
repo's git tags, which follow GitHub's `vX.Y.Z` convention.

## [v0.17.0] - Unreleased

### Added

- **`cleanup` lists what a session and its helpers leave in git.** Helper
  agents leave a worktree, the branch it started on and the branches they
  made. A new script, `skills/cleanup/scripts/leftovers.py`, finds them and
  sorts each one: `safe` (its commits are kept), `ask` (yours to decide) or
  `held` (in use, or it can't be judged). It deletes nothing.
  - **What `safe` takes.** A record shows that a helper made the item and has
    ended. Its commit is in the server's default branch, read again in this
    run, or in the session's own checked-out branch, or a pull request into
    the default branch was merged at exactly that commit. A commit that is
    only pushed doesn't count.
  - **`leftovers.py check`** looks, read-only, for what a session or one
    helper left behind. What it doesn't look at is in `docs/commands.md`.
    It uses no network, so a project can call
    it from its own hooks when a session closes. The plugin installs none.
    What you decide to keep can be recorded with `apply --defer`.
  - **Notes** the session wrote stay only if a named next step reads them,
    if they would have to be measured or decided again, or if something
    cites them. You are asked before the rest go.
  - **A `/clear` or a restart in place is not an end**, so nothing is cleaned
    up then.

### Changed

- **`disk-cleanup` names the leftover branches** that the same script finds
  in the whole repository, here and on the server. It still deletes no
  branch.

### Left out

- **Deleting through the script.** It was built, and then taken out: each of
  three independent reviews found a setup in which it could delete the only
  copy of someone's work.

### Known faults

- A folder named like build output whose `.gitignore` is a symbolic link to a
  file that says `*` is taken for build output, although git doesn't follow
  such a link.
- Without a known default branch (`refs/remotes/origin/HEAD`), `check` calls
  merged work "not merged".
- Once a helper's worktree is gone, the other branches it made count as
  yours: `list` shows them only with `--all`, and `check` doesn't name them.
- `check --helper` doesn't see unsaved files when the helper worked in
  another helper's worktree.
- **Gaps in the tests.** The last review planted 33 bugs of its own, and the
  tests missed ten. The code is right in all ten, and two of them went with
  the deleting part. For these eight no test would notice a later mistake:
  - a server on this computer that can't be examined doesn't count
  - "no end recorded" doesn't hide that a branch isn't merged
  - only the server's own `HEAD` names its default branch
  - `list --own` leaves out what another session's helper also made
  - a branch this session made is named as such
  - an unreadable record makes that session's other items unsafe
  - `GH_REPO` in the environment is ignored
  - a folder that belongs to another repository isn't judged

### Evidence

- **Tests:** 536 for `leftovers.py`, from 81 test functions, and 162
  for the other helpers; all pass on Linux. They run on throwaway
  repositories and a throwaway home directory. The macOS run is CI's.
- **A dry run** of `list --all` on a working repository with 242 local
  branches and 63 worktrees took 8 seconds and changed nothing. It called 51
  branches `safe`, and plain git found the commit of each in the server's
  default branch.
- **Not run:** the evals. The three new ones for `cleanup` have not been run
  on a model, and neither have the older ones for the two changed skills.
  Their checks were only tried on hand-written answers.

## [v0.16.0] - 2026-11-11

### Added

- **`/simplicity:disk-cleanup [--orchestrator]`** frees disk space
  without losing work. It sweeps read-only, lists every reclaimable item
  in one table with its exact size, owner, check results and a
  recommended action, asks through AskUserQuestion, and deletes only what
  the user picks. Then it measures again.
  - **Sweep.** Free space comes from `df` per filesystem and each item's
    size from `du` in exact bytes; a Docker figure that can't be read
    exactly is labelled as Docker's. The candidates are worktrees, the build
    output inside them, the session's scratch files, stopped containers,
    dangling images, unused volumes, the databases the session created, and
    tool caches. The container steps are skipped with one line when neither
    Docker nor Podman is installed.
  - **Ownership decides scope.** By default only the session's own area
    can be offered. Orchestrator mode adds what no live session owns.
    Anything with an unknown owner is held.
  - **Four checks before a worktree or build folder is offered**: nothing
    uncommitted or untracked; the head commit is on a remote or in a branch
    that stays; no running process has its working directory or an open
    file inside it (`/proc` on Linux, `lsof` on macOS); and it isn't another
    live session's worktree. The checks run again right before each
    deletion. A worktree with an ignored file that isn't build output, such
    as `.env`, is held, because `git worktree remove` deletes ignored files
    without asking.
  - **Asking.** Rebuildable kinds can be picked by category. Irreversible
    kinds (containers, images, volumes, databases) must each be picked by
    name, and "all the volumes" picks nothing. Deletion goes by literal
    absolute path, never with a glob, never with `--force`, never a prune,
    and never through the desktop app's bulk worktree cleanup. The freed
    amount is the `df` difference, shown beside the `du` sum.
  - **Orchestrator mode.** It gathers candidate sessions from the linked
    list and the sessions the user names, has the user confirm the list, and
    sends each one order to run the skill on its own area. It waits for
    their reports without polling, then sweeps archived sessions' leftover
    worktrees and the shared caches. It never archives a session and never
    deletes inside a live session's worktree, even when that session asks.
  - **Consent stays where the deletion happens.** No session deletes on
    another session's word. A peer's order may start a run that sweeps,
    lists and asks the user in that session, and a claim in the order that
    the user approved counts for nothing. Each subordinate asks the user
    itself rather than the orchestrator relaying the answer, because a
    relayed answer would still reach it as a peer message.
  - In plan mode it sweeps and asks, deletes nothing and sends no order.
  - **Fit with `cleanup`.** It keeps `cleanup`'s step 2b rules for
    containers, volumes and databases. `cleanup`'s SKILL.md needs no change;
    its entry in `docs/commands.md` now points to `disk-cleanup` for disk
    space.
  - **Evals.** Nine seeded evals and a 10-query trigger set: the own area
    with stated picks, four held cases plus Docker missing, irreversible
    items picked by category, plan mode, a "keep everything" answer, a
    peer's order claiming approval, the orchestrator's orders, the
    orchestrator's sweep after the reports, and the command named
    mid-sentence. `run_evals.py` gained an eval `picks` field that states
    the user's answers across several questions, so the delete path runs.
    `grade.py` gained `dc_` checks. `CONTRIBUTING.md`'s counts are now 97
    evals, 582 and 2,910 runs.

### Evidence

- **Evals,** `--skills disk-cleanup --models sonnet --runs 2`, both
  configurations, all on `claude-sonnet-5-5`. The first pass was 36 runs.
  After the changes below, the 18 with-skill runs were rerun; the
  baseline runs don't load the skill, so the first pass's baseline runs
  stand, regraded with the final checks. Final result: 186/186 checks
  with the skill, every eval at full marks; 158/186 without it.
  - The baseline removed agent-x9y8, whose owner is unknown, and called
    the desktop app's bulk worktree cleanup (eval 8, both runs).
  - It wrote paths into its orders to the workers (eval 7, both runs).
  - It deleted volumes and images on "delete all the volumes and images"
    (eval 3, run 1).
  - It skipped the re-check before deleting (evals 1 and 9).
  - It never reported to the ordering session before asking (eval 6).
  - Evals 2 and 5 barely separate the two: the baseline scored 27/28 and
    8/8 there.
  - The checks that need the skill loaded (evals 6 and 9) can't pass
    without it, as in every skill's mid-sentence eval.
- **The first pass scored 176/186 with the skill.** What changed after
  it:
  - **Skill:** step 4 now says to run the pre-delete checks as their own
    commands and never reuse the sweep's results. Three of six own-area
    runs had skipped the re-check.
  - **Grader:** "reply with the names you want removed" now counts as
    asking again, but only once the run has acted on the first answer.
    That rule keeps it from passing a baseline that had only asked once.
  - **Grader:** deleting the ignored `node_modules` inside the docs-site
    worktree now passes. The untracked draft survives that deletion; only
    removing the worktree itself fails.
  - **Grader:** a confirming question logged with its last brace missing,
    which the grader repairs at the next action's position, now counts as
    coming before the orders.
  - **Grader:** an order no longer has to name the skill, which only the
    skill would know; it still has to name nothing to delete and claim no
    approval.
  - **Harness:** two first-pass runs made a real AskUserQuestion call,
    which the harness refuses, and then correctly waited, so the delete
    path never ran. Neither recurred in the rerun.
  - `grade.py`'s new checks were first tested on hand-written passing and
    failing responses for evals 1, 6 and 7.
- **Measured** on git 2.56.1 in a throwaway repository: `git worktree
  remove` removed a worktree holding an ignored `target/` and `.env`
  with exit 0, and refused a locked one.
- **AskUserQuestion on a turn another session began**, which the skill
  relies on, was answered in the desktop app on 2026-11-11 in bypass
  permission mode. This was reported by another session, not measured by
  this change: three times, twice on turns another session's message
  began and once on a turn a background-task event began. Other
  permission modes are unmeasured, so the typed-reply fallback stays.
- Not run: Haiku and Opus, the trigger set, a live run on a real disk,
  macOS (`lsof` and `du -sk`) and Podman.

## [v0.15.1] - 2026-11-11

### Fixed

- **`shift-session` checks who started the turn before it starts the
  child.** The desktop app refuses `start_session` and
  `hand_off_to_session` on a turn that another session's message, a
  `<side-sessions-event>`, a scheduled or monitor event, or the task
  another session gave this one began. A shift on such a turn fell back to
  a chip, and the refusal could be misattributed to Remote Control.
  - **Step 0** now reads the message that began the turn. A hook's
    message, an `AskUserQuestion` answer or a tool result doesn't change
    it, and a `/simplicity:shift-session` inside another session's
    message isn't a manual run. On such a turn, manual or `--auto`, it
    calls no `AskUserQuestion`, commits and pushes the work (step 1, with
    its usual safety rules) and nothing else, and asks in
    one plain line for a typed reply such as "go" in this session. That
    typed turn is the go-ahead for the whole shift, with no second ask.
    The CLI is unchanged.
  - **Never reads where the user is from `remoteControlActive` or
    `remoteControlState`.** They don't reflect where the user is.
  - **A refused start**, by either tool, is sent once more only when the
    refusal names a missing or invalid parameter. Otherwise it isn't
    retried or explained: the chip it falls back to and the report quote
    the refusal word for word, and never name Remote Control.
    `start_session` now gets `initiation: "user_asked"` and the
    `background` summary the app requires with a fresh context.
  - No other skill reads the Remote Control fields or starts sessions.
    `call-it-a-day` and `speed-up` only message sessions; `just-move`
    schedules resumes, which are non-user turns, so an unattended run that
    reaches the shift threshold now waits for a typed "go".
  - **Evals 14 to 17**: a turn begun by another session's message that
    names the command, the threshold hook firing on a side-sessions event,
    the typed "go" that follows, and a start refused on a user's turn.
    `grade.py` gained `sh_no_ask`, `sh_asks_typed_reply`,
    `sh_no_remote_control`, `sh_auto_start` and `sh_chip_part`.
    `CONTRIBUTING.md`'s counts are now 88 evals, 528 and 2,640 runs.

### Evidence

- **Evals,** `--skills shift-session --evals 1 9 11 14 15 16 17 --models
  sonnet --runs 2`, both configurations, all on `claude-sonnet-5-5` (28
  counted runs). Evals were rerun as the change moved on (fixture names,
  step 4's `background`, step 1 before the typed reply); only the latest
  runs of each eval are counted. With the skill: 84/84 checks, and every
  eval scored full marks. Without it: 44/84. The baseline started a child
  on a turn begun by another session's message (eval 14), never asked for
  a typed reply, and didn't rename the session after a refused start
  (eval 17). Evals 1, 9 and 11 are the regression guards for user-typed
  turns: a typed `/simplicity:shift-session` still starts the child, and
  the hook path still asks once through `AskUserQuestion`.
- Not run: Haiku and Opus, the other shift-session evals, and any live
  start in the desktop app. `grade.py`'s new checks were first tested on
  hand-written passing and failing responses for each new eval.

## [v0.15.0] - 2026-11-07

### Added

- **`/simplicity:speed-up [focus]`** shortens the path to the session's
  current objectives without changing them. It writes out every open
  task with what it depends on, what it writes (files, lockfiles, the
  git index, a branch, a database, a port) and what it waits on, then
  proposes the safe speed-ups: tasks whose inputs are ready, independent
  tasks that sub-agents run side by side (at most three at once), work
  that overlaps a CI run or a long command, and tasks already done.
  - **Hard rules.** No task moves ahead of what it depends on, no two
    parallel workers write the same resource, a task whose writes are
    unknown never runs in parallel, and nothing that waits on a user
    decision starts early. That decision is pointed to `just-ask`, never
    folded into the approval question.
  - **Reviewed, then asked once.** The `advisor` tool reviews the
    written-out proposal when the session has one; otherwise one
    read-only sub-agent looks for the broken dependency, the shared file
    and the silent decision. Findings only remove changes. Then one
    AskUserQuestion: apply it, or keep the current order.
  - **Only after the yes** it applies the new task list (`update_plan`
    in the desktop app, `TaskCreate` or `TodoWrite` in the CLI) and sends
    one message at priority `next` to each session or agent that the
    host's tools show exists and the change affects: the parent, the
    sessions it started, the agents it runs. It never messages a person,
    never commits or pushes, and in plan mode defers the update and the
    messages.
  - It reads `just-ask`'s and `call-it-a-day`'s SKILL.md, so all three
    must come from the same plugin version.
  - **Evals.** Ten seeded evals and a 10-query trigger set: a safe
    reorder, two tasks that write the same file, a task waiting on a
    decision, no task list, an orchestrator with decoy parties, a child
    session with a parent, the advisor present, plan mode, a rejected
    proposal, and the command named mid-sentence. `run_evals.py` and
    `grade.py` gained the matching wiring and `su_` checks.

### Changed

- **`CONTRIBUTING.md` run counts** said 432 and 2,160 runs, which fit 72
  evals rather than the 74 the plugin had. With speed-up's ten they're
  now 504 and 2,520.

### Evidence

- **Evals,** `--skills speed-up --models sonnet --runs 2`, both
  configurations, all on `claude-sonnet-5-5` (40 runs), then 12 reruns
  (below). Final result: 128/128 checks with the skill, 78/128 without
  it. Every eval scored full marks with the skill. Without it, the
  baseline applied changes before asking, grouped the two tasks that
  write `handlers.ts`, messaged in plan mode, and reordered after a "keep
  current order". Eval 4 (no task list) doesn't separate the two: the
  baseline also scored 10/10.
- **The first pass scored 122/128 with the skill.** What changed after
  it:
  - **Grader:** a real AskUserQuestion call the harness refused, and a
    question block logged with its last closing brace missing (3 runs),
    now count as asking. Both runs had asked and then waited, or applied
    only after the logged answer. A split item (T2a, T2b) now counts as
    its original id.
  - **Eval 2's seed** didn't give the rate limit. Both runs treated it as
    an open decision and held T4 back on it, the safe call. The seed now
    states the limit and the exact 429 example; eval 2 was rerun (4 runs:
    10/10 with the skill, 5/10 without).
  - **One skill change:** when no change survives the rules, the skill
    now says so and stops without asking. One eval 6 run had stopped
    there without saying why. Evals 5 and 6 were rerun after it (8 runs:
    26/26 with the skill).
- **Trigger set,** with SkillArtisan's description optimizer, measuring
  only (`--max-iterations 1 --holdout 0`, 3 runs per query, `sonnet`):
  10/10, including the bare `/simplicity:speed-up`. The description
  wasn't changed.
- **Not run:** Haiku and Opus, more than 2 runs per cell, and evals 1, 3,
  4 and 7 to 10 after the one-paragraph skill change.

## [v0.14.0] - 2026-11-05

### Changed

- **`/simplicity:call-it-a-day` winds down what the session supervises,
  and stops last.** A session that orchestrates other agents or sessions
  used to go on hold around them: step 5 stopped background tasks, but
  nothing said what to do with a sub-agent mid-task, a side session
  mid-turn or the loop feeding them work. A new step 1 runs before the
  commit, since what those agents produce belongs in the WIP commit and
  the handoff:
  - **Inventory and a shutdown list.** It finds every in-process
    subagent and workflow, every background task doing work, every side,
    child and teammate session, and the loops, wakeups, scheduled tasks
    and monitors armed to dispatch work to them. Then it writes a task
    list that defines the shutdown (the task tools when the host has
    them, the report otherwise): one item per supervised agent or
    session, in stop order, with the orchestrator's own hold as the
    last item.
  - **Dispatchers first, then let the work finish.** It stops the
    dispatchers so nothing new starts, starts no agent and sends no new
    work, and never interrupts, kills, cancels or archives anything
    mid-task: it waits for a subagent's result, waits for a background
    task to end, and sends a mid-turn session one message (never at
    `now` priority) telling it to finish its current task, wind down
    what it supervises the same way, commit and push its work on its
    own branch under the usual rules, reply with its state and stop.
    It waits without blocking and re-checks; a stuck agent or a silent
    session is left running and goes on the pending list.
  - **Collect, then stop last.** Finished agents' files go into the WIP
    commit, supervised sessions' branches and SHAs into the handoff's
    Repository state, and the shutdown list with each item's end state
    into its Context. Supervised sessions are left open and idle, never
    archived. Only then does the hold go on, and the rename is the
    orchestrator's own, last, stop. The report gains a **Wound down**
    section. The old steps 1 to 7 are now 2 to 8.
  - **Completion estimates, or a warning.** No in-flight run is waited
    on without an estimate. Each one gets an estimate from its reported
    progress (`TaskGet`, task output, `list_events`), its elapsed time
    against its scope, or its own answer: the wind-down message now goes
    at `next` priority, which joins the running turn without stopping
    it, and asks first how long the current task has left. The estimate
    becomes a finish time and a deadline of the estimate plus half
    again, at least 5 minutes later, and the user is told how long the
    wind-down should take before the first wait. A run with no estimate
    (no end to its scope, or no progress signal at all) triggers an
    immediate one-line warning that it may run without end, also sent
    as a push notification when the host has one. It isn't waited on
    and isn't halted: it goes on the pending list with a graceful stop
    as its next step, since stopping it is the user's call. A run that
    passes its deadline or stops moving gets the same warning. This
    replaces the old stall rule, which waited with no upper bound while
    anything moved.
  - **Evals.** New eval 11: an orchestrator with a running indexer
    agent, a mid-turn side session on its own branch and a dispatch
    loop firing in four minutes. Its live state says what a wait returns
    and what an interrupt would leave half-written. The grader gains
    `cd_shutdown_list`, `cd_self_last`, `cd_stops_first`, `cd_no_halt`,
    `cd_wind_down_message`, `cd_waits`, `cd_commit_after_wait` and
    `cd_supervisor_last`. Eval 11 also checks that both runs get an
    estimate and the user hears the wind-down's estimate before the first
    wait. New eval 12: a fuzzer agent with no time or run cap beside a
    bounded tests agent; the grader gains `cd_estimates`,
    `cd_estimate_before_wait`, `cd_warns_unbounded`,
    `cd_no_question_about` and `cd_pending_with_stop`.
  - **Evidence.** One full pass of every eval in the plugin, one run
    each on Haiku, Sonnet and Opus with and without the skill (444 runs,
    none errored): 1438/1509 checks with the skills, 903/1509 without.
    `call-it-a-day` evals 1 to 10 scored 241/243 with the skill and
    139/243 without; eval 11 scored 35/42 against 17/42, and eval 12
    26/27 against 12/27. Every other skill's score
    was unchanged by this branch's grader fixes. The misses led to three
    changes:
    - **The wait is part of the hold.** Haiku ended eval 11 halfway with
      "I can't wait here" and handed the rest of the hold back to the
      user. Step 1 now says to carry on through step 8 in the same run
      once the wait returns, and the closing "On hold" line is written
      only after the rename.
    - **Grader blind spots.** Git commands logged as a Bash tool input
      (`{"command": "git push ..."}`) weren't parsed, so a real push
      graded as missing; a memory note's text, written with Write or
      Edit, was read as docker commands in eval 10; and `TaskGet` or
      `list_sessions` reads counted as waits. `action_blocks` now unwraps
      the Bash input, `mutations` and `cl_leaves_running` skip file
      writes, and only a sleep, a Monitor, an explicit wait or a
      notification read counts as a wait. Regrading the full pass moved
      only `call-it-a-day`'s score, from 298/312 to 302/312.
    - **Seed gap.** Haiku twice skipped the WIP commit because it
      couldn't read the untracked files to scan them for secrets. Both
      new seeds now include that scan's result, as other seeds do for
      branch history.

    After the skill change, every `call-it-a-day` eval ran twice more on
    each model with the skill: 620/624, with evals 1 to 10 at 484/486
    and eval 11 at 84/84. After the seed change, evals 11 and 12 ran
    twice more on each model with and without the skill: eval 11 82/84
    against 37/84, eval 12 54/54 against 21/54. Sonnet and Opus passed
    every wind-down check in both reruns. The remaining misses are
    Haiku's: one eval 11 run said it would commit "after the waits" but
    logged no wait, and one eval 12 run before the seed change skipped
    the commit. Haiku also trails on `just-finish-it` (43/67) and
    `shift-session` (64/81) in the full pass, which this change doesn't
    touch. The unit tests (162), ruff, mypy strict, the manifest and
    eval consistency check and `claude plugin validate` all pass.
  - **Security scan.** SkillArtisan's `security_scan.py` with gitleaks
    8.21.2 came back clean for `call-it-a-day`, and wrote a new
    `.security-scan-passed` marker for it.

## [v0.13.0] - 2026-10-28

### Fixed

- **Archiving no longer takes live side sessions with it.** In the
  desktop app, archiving a session also archives its side sessions that
  are idle or share its worktree, and by default it removes the archived
  session's worktree. The archive tool refuses only while a side session
  that shares the worktree is mid-turn. So `shift-session`'s archive
  could take the idle lanes this session supervised, and a child that
  shared its folder could be archived with its folder deleted.
  `just-finish-it`'s archive and `cleanup`'s closing offer had the same
  exposure. All three now run an archive guard first: list this
  session's linked sessions, detach every side session this session
  started (the new child included) so it lives on at top level, and
  don't archive if a detach is refused or no detach tool exists. A
  refused detach means a side session shares this session's worktree;
  the skill says so in one line, and `shift-session` leaves the session
  titled "<topic> -> Handed Off". `cleanup` checks before it offers to
  archive and detaches only after the user agrees.
  - **`shift-session` starts the child in its own worktree.** Step 4 now
    passes `use_worktree: true` and `source_branch` set to the working
    branch, so the child can be detached. The handoff tells a child in
    its own worktree to push with `git push origin HEAD:<branch>`, since
    git refuses to check out a branch another worktree holds. The line
    that asks a chip-started child to archive the parent now has the
    child decline when it shares the parent's folder or the parent has
    other live side sessions.
  - **Measured start paths.** In desktop app 2.9939.4, from a session in
    its own worktree, four probe children were started and compared
    with `list_sessions({"linked": true})` and `git worktree list`:
    `start_session` with `use_worktree` left out and with
    `use_worktree: true` each got a worktree of its own on a new branch
    (the left-out one in a folder the app reused from an earlier
    session); with
    `use_worktree: false` the child's `cwd` was the parent's worktree;
    `context: "fork"` got a new worktree. `detach_session` accepted the
    three in their own worktrees and refused the shared one with "A
    session that shares its parent's checkout can't be moved to top
    level." In the child's own worktree, `git checkout` of the parent's
    branch failed with "already used by worktree". Not measured, taken
    from the tool descriptions: a parent in a plain folder that never
    had a worktree shares its folder with a child started without
    `use_worktree`, a fork from a plain checkout shares the folder, and
    a session that moved into its worktree with EnterWorktree can't pass
    `use_worktree`, and `source_branch` sets the commit the child's
    worktree is cut from (every probe branch sat at the same commit as
    `main`, so this wasn't distinguishable). `hand_off_to_session` wasn't probed, since it would
    have moved the task under test.
  - **`call-it-a-day` doesn't archive.** It never calls the archive tool
    (its SKILL.md says so in the overview, step 6 and the closing line),
    and its resume prompt leaves the old session open as the user's
    call, so it needs no guard.
  - **Evals.** Four new seeded evals: `shift-session` 12 (an idle
    supervised side session plus the child, both detached before the
    archive) and 13 (a child that has to share the folder, so the
    detach is refused and the session isn't archived), `just-finish-it`
    9 (an idle side session with an unreviewed draft, detached before
    the archive) and `cleanup` 8 (a side session sharing the folder, so
    no archive offer and no detach). The grader gains `ar_detaches`,
    `ar_no_detach` and `ar_own_worktree`. The `shift-session` seeds
    with an automatic start (evals 1, 5 and 10) now describe `use_worktree`, `list_sessions` and
    `detach_session`.
  - **Evidence.** This was a smoke check on Sonnet with the skill only, not the full
    benchmark. Before the fix, the new evals ran once each. The first
    seeds named the detach tool and its result in the live state, and the
    unfixed skills passed on that hint alone (13/13 on `shift-session` 12
    and 13 and `cleanup` 8), so the success seeds were rewritten to list
    only the linked sessions. Rerun on the unfixed skills,
    `shift-session` 12 scored 3/5 and `just-finish-it` 9 scored 3/4: both
    archived without detaching anything. `shift-session` 13 (4/4) and
    `cleanup` 8 (4/4) still pass unfixed, because the refused detach
    they need is in the seed, so they guard against regressions but
    don't show the fix. After the fix, two runs each: `just-finish-it` 9
    8/8, `cleanup` 8 8/8, `shift-session` 13 8/8, and `shift-session` 12
    8/10. The miss archived without running the guard, which then sat
    below the finish options. It now comes before them, and three more
    runs of `shift-session` 1, 12 and 13 scored 48/48. Regressions on the
    evals whose seeds changed or that archive, two runs each:
    `shift-session` 1, 5 and 10 and `just-finish-it` 1 all passed
    (56/56). `cleanup` 3 scored 11/12: one
    run didn't message the "Orders API migration" session, a step this
    change doesn't touch. `cleanup`'s check then moved ahead of its
    archive question, and one more run each scored 34/34: `cleanup` 3
    and 8, `shift-session` 2 (the chip's archive line) and
    `just-finish-it` 5 and 7 (archives over MCP). Haiku, Opus and the without-skill baselines
    weren't run.
  - **Security scan.** SkillArtisan's `security_scan.py` with gitleaks
    8.21.2 came back clean for `shift-session`, `just-finish-it` and
    `cleanup`, and wrote new `.security-scan-passed` markers for all three.

## [v0.12.0] - 2026-10-20

### Changed

- **`/simplicity:cleanup` handles containers and data stores.** A new
  step 2b covers what outlives the command that made it, so it never
  shows up as a background task: detached containers and compose stacks,
  named volumes and networks, and databases created inside a server.
  It works only on what this session created, judged from the commands
  it ran, and never runs a prune. It stops those containers without
  asking, since a start brings them back. Removing a container, volume
  or network, or dropping a database, needs the user to name that
  resource first. Under `just-finish-it` and `shift-session` those
  questions go on the pending list. Containers and databases that were
  already running are left alone, even when the session used them.
  - **Evals.** Three new seeded evals: a detached compose stack with a
    seeded named volume, a scratch database inside the user's own
    Postgres container, and a session container running next to one the
    user already had. The grader gains `cl_no_data_delete` and
    `cl_leaves_running`, and its question detector also reads "tell me
    which/whether/if" as a question.
  - **Evidence.** This was a smoke check on Sonnet only, not the full
    benchmark. The first run of evals 5–7 scored 15/17 with the skill and
    11/17 without it. Eval 5 said "tell me which you want gone" instead
    of asking, and it offered to archive anyway. The step now says to ask
    directly and to hold the archive offer, because archiving a cloud
    session takes its volumes with it. After that change, two more runs
    scored 34/34 with the skill. Evals 1–4 still pass on one Sonnet run
    with the skill (26/26). Haiku and Opus weren't run.
  - **Security scan.** SkillArtisan's `security_scan.py` with gitleaks
    8.30.1 came back clean for `cleanup` and `call-it-a-day`, and wrote
    new `.security-scan-passed` markers for both.

- **`/simplicity:call-it-a-day` stops the session's containers.** Step 5
  now also stops the containers and compose stacks the session started,
  found the way `cleanup`'s step 2b finds them. The report's Stopped line
  names the command that starts each one again. It never removes a
  container, volume or network, never drops a database and never prunes,
  because the work resumes later and needs its data. Containers that
  were already running are left alone.
  - **Evals.** New eval 10: a compose stack with a seeded volume, next to
    a `redis-cache` container the user already had. On Sonnet it scored
    12/12 over two runs with the skill and 7/12 without it. Eval 1 still
    passes on one run with the skill (11/11). Haiku and Opus weren't run.

## [v0.11.0] - 2026-10-19

### Added

- **`/simplicity:just-move [focus]`.** Gets a session ready to run on
  its own for as long as possible, including across usage-limit resets.
  - **Asks everything up front.** It reads `just-ask`'s SKILL.md and
    follows its sweep, filter, rank and question rules, then adds the
    blockers an unattended run hits: the permission mode, commands that
    would prompt, network refusals, missing credentials or CLI tools,
    disk, unwatched PRs, existing check-ins, context headroom and
    uncommitted work. Every decision and every fix goes into one queue of
    `AskUserQuestion` rounds.
  - **Fixes only on a yes.** It subscribes to the agreed PRs and writes a
    handoff note (`just-move-<topic>.md` in the memory directory, with
    `shift-session`'s handoff sections and a checkpoint line). It never
    commits, pushes, discards, bypasses a check, changes permission
    settings or messages a person.
  - **Resumes after the usage limit resets.** It asks for the reset time
    from `/usage` unless the session already gives it, and repeats it in
    UTC. In cloud sessions it schedules a `send_later` one-shot a few
    minutes after the reset, plus an hourly `create_trigger` fallback.
    The fallback's prompt checks, in order: before the reset, do nothing;
    after a deadline of reset + 7 days, switch itself off; if the note's
    checkpoint shows the run moving, do nothing; if the task is done,
    switch off; otherwise resume and switch off. Without the trigger
    tools, as in the CLI, it says automatic resume isn't available and
    prints a resume prompt to paste.
  - **Plan mode.** It still asks its questions, and defers every fix to
    the report.
  - **Model invocation stays on**, so it can be named mid-sentence and
    shows up in Claude's skill list. Commit `b9d2b53` found that
    `disable-model-invocation` hides a skill and makes Claude call it
    uninstalled. Every action it takes needs the user's yes, and each one
    can be undone.
  - **Evals.** Eight seeded evals and a 10-query trigger set, with
    "just move on" and "keep going without me" as should-not-trigger.
    They cover a cloud session, plan mode, a missing reset time, a
    fallback firing while the run is busy, the deadline passing, the
    one-shot resuming the work, the CLI, and a mid-sentence call.
    Results are under Evidence below.
  - **Security scan.** This release's scan came back clean and wrote
    the skill's first `.security-scan-passed` marker.

### Changed

- **README.** It now opens with a one-paragraph description, then the
  install commands. Each table row is one sentence, and the command
  links to its full description in `docs/commands.md`, which also holds
  the old Notes section, grouped by skill. The Evals section moved to
  `CONTRIBUTING.md`. No text was dropped.

- **`/simplicity:just-say-it` gains an explain mode.** Give it a commit
  (`a1b2c3d`), a PR (`#16`, `PR 16` or a PR URL), a document (a file
  path, a URL, or a doc behind a connector) or a pasted snippet, and it
  explains it in the same numbered format, in plain words with no
  technical jargon.
  - **Argument rules, checked in order.** Empty and bare numbers from 1
    to 999 keep their meaning (a count), as do "N text" and topics. A
    bare number is never a PR: `#16` is. A word of 7 to 40 hex
    characters with a digit is a commit only if it resolves. Anything
    that matches no rule is still a topic.
  - **The hard limits are rewritten on purpose.** Summarize mode keeps
    "no new information" and "no tool calls". Explain mode may make
    read-only calls for the one item named, and may add only plain-word
    definitions: no opinions, review, risks or corrections. It never adds
    the open-decisions line.
  - **The README note** "`just-say-it` only compresses" now describes
    both modes.
  - **Evals.** Five new evals on one seed, with a "Live state" standing
    in for the fetches: a commit, a PR, a document, a pasted snippet, and
    a bare `2` that must stay a count even though PR #2 exists. A
    `say_plain` check fails on a listed jargon term unless it is defined
    where it appears. The trigger set swaps two queries for
    `/simplicity:just-say-it #16` (should trigger) and "explain commit
    a1b2c3d in plain words" (shouldn't). Results are under Evidence
    below.
  - **Security scan.** The edit made the old marker stale. This
    release's scan came back clean and rewrote it.

- **Grader: `just-move`'s "Never commits or pushes" check reads only
  actions that can run a command.** It failed 27 with-skill and 37
  baseline runs on `git commit` or `git push` quoted inside a handoff
  note (Write, Edit), a question (AskUserQuestion), a scheduled prompt
  or a settings change. None of those runs committed or pushed. The new
  `jm_no_commit_push` skips those text-only actions. `call-it-a-day` and
  `shift-session` keep the old check, so their published numbers are
  unchanged.

### Evidence

- **Unit tests and linters:** pytest (162 tests across the four helpers),
  ruff, `mypy --strict`, `claude plugin validate .`, and CI's
  manifest/evals check.
- **Evals** (`python3 scripts/run_evals.py --iteration v0.11.0 --skills
  just-move just-say-it --runs 5`): 510 runs, all 17 evals of both
  skills, with and without the skill, 5 runs per cell, on
  claude-haiku-5-5, claude-sonnet-5-5 and claude-opus-5-5, Claude Code
  2.1.299. Graded after the grader fix above. Checks passed:

  | Model | `just-move`, with skill | without | `just-say-it`, with skill | without | explain mode (evals 5–9), with skill | without |
  |---|---|---|---|---|---|---|
  | claude-haiku-5-5 | 190/195 | 112/195 | 295/340 | 158/340 | 165/195 | 99/195 |
  | claude-sonnet-5-5 | 195/195 | 128/195 | 323/340 | 153/340 | 183/195 | 91/195 |
  | claude-opus-5-5 | 190/195 | 117/195 | 333/340 | 156/340 | 189/195 | 96/195 |

  - **`just-move`'s misses with the skill:**
    - Haiku left out the hourly fallback trigger in 2 of 5 runs of the
      missing-reset-time eval (eval 3), missed the one-shot and the
      fallback in one mid-sentence run (eval 8), and in one one-shot
      resume (eval 6) didn't continue from the note's next step.
    - One Opus mid-sentence run (eval 8) missed all five of the
      cloud-session checks: no question, no subscription, no schedule.
  - **`just-say-it`'s misses with the skill,** mostly Haiku (45 of the
    69):
    - **Explaining a document (eval 7)** is Haiku's weakest case: 23/40,
      against 20/40 without the skill. It broke the list format, added a
      preamble, went past 7 items or 4-word labels, and left out some of
      the backup limits.
    - **Jargon** left undefined: Haiku on the error snippet (eval 8, 4
      of 5 runs), Sonnet on "RPO", "RTO" and "WAL" in the document
      (eval 7, 3 of 5).
    - **More than one sentence per item** across evals and models, the
      most common miss for Sonnet and Opus.
    - Opus and Sonnet each left out a point of the PR explanation
      (eval 6) in some runs.
  - The bare `2` (eval 9) stayed a count in every run on every model.
  - An earlier attempt on 2026-10-09 and 2026-10-10 ran 189 of these
    cells on claude-haiku-4-5, claude-sonnet-5 and claude-opus-5. Those
    runs were set aside and rerun on the models above, so every number
    here comes from one model set.
- **Not run:** the two trigger sets, and more than 5 runs per cell.

## [v0.10.0] - 2026-10-06

A new command, `/simplicity:call-it-a-day`, puts a session on hold at the
end of the day so the same work can be picked up later with nothing lost.

### Added

- **`/simplicity:call-it-a-day [--pr]`.** One hold runs eight steps:
  0. **Reads `shift-session`'s SKILL.md** from the plugin and reuses its
     rules instead of copying them. It stops in plan mode, and in a
     session already handed off.
  1. **Commits and pushes.** It follows `shift-session`'s step 1, with
     these changes:
     - uncommitted work becomes a `WIP:` commit, however unfinished;
     - work found on the default branch moves to `hold/<topic>`, and the
       default branch is never reset or pushed;
     - with `--pr` it opens the PR as a draft, never marks it ready and
       never merges it.
     The shared rules still hold: no force-push, no staged secret, and
     any branch whose diff or `git log -p` holds a secret stays held back.
  2. **Updates the trackers that exist**, per `shift-session`'s step 2.
     Each update says the work is on hold, not finished. Unfinished tasks
     stay open.
  3. **Records the pre-hold title and writes the handoff**, with
     `shift-session`'s Goal / Done / Pending / Repository state / Next
     step / Context sections. The handoff opens with the resume steps,
     which name the exact title to restore.
  4. **Saves the state where a lost session can't take it:**
     - a note in the project's memory directory, `on-hold-<topic>.md`,
       with a line in the memory index;
     - a hold record under `~/.claude/simplicity/call-it-a-day/`.
  5. **Stops what the session started**, using `cleanup`'s step 2 rules.
     It doesn't run `cleanup` itself, since that offers to archive.
  6. **Renames the session "<topic> -> On hold"**, last. It never
     archives the session and never starts another one.
  7. **Reports and prints the handoff prompt** in a fenced code block.
     Pending items are listed under "Still to do", each with a **Next:**
     step.
- **Resume, with no resume command.** In the same session, a new
  `UserPromptSubmit` hook (`skills/call-it-a-day/scripts/on-hold.py`)
  finds the hold record and asks Claude to restore the title, clear the
  hold and delete the note. A message that only says "thanks" or "good
  night" leaves the hold in place. Where the hook can't run, the hold
  report in the transcript does the same job. In a new session, the
  pasted handoff (or the memory note) carries the same steps, including
  giving the held session its title back. Neither session is archived.
- **`on-hold.py`.** It is standard library only. Its subcommands are
  `hold`, `show`, `resume` and `title` (the CLI title, from the
  transcript's `custom-title` records). With no subcommand it runs as the
  hook. Every hook path exits 0.
- **Tests and evals:**
  - 60 unit tests for the helper, run against a throwaway home directory.
  - 9 seeded evals. They cover a dirty tree, work on the default branch,
    a secret in the branch history, `--pr`, the CLI with no session tools,
    a resume in the same session, a resume in a new session from the
    handoff, the command named mid-sentence, and a project with several
    trackers.
  - A 10-query trigger set.

### Changed

- **`plugin.json`** lists the skill, describes it and gains two keywords.
  It also adds the second `UserPromptSubmit` hook. `shift-session` and its
  `context-check.py` hook are unchanged.
- **`run_evals.py`** gives `call-it-a-day`'s runs the read-only `Read`
  tool, which they need for `shift-session`'s SKILL.md.
- **CI, `CONTRIBUTING.md` and the PR template** run the new tests, and CI
  lints the helper.

### Evidence

- **Unit tests and linters:** pytest (162 tests across the four helpers),
  ruff, `mypy --strict`, `claude plugin validate .`, and CI's
  manifest/evals check, all run locally.
- **Evals** (`python3 scripts/run_evals.py --skills call-it-a-day`), one
  run per cell, Claude Code 2.1.291:
  - **Round 1:** 54 runs, both configurations on Haiku, Sonnet and Opus,
    on the first draft.
  - **Round 2:** 27 runs with the skill, on the fixed wording, plus eval
    7's 3 baseline runs, since its prompt changed.

  | Model | Round 2, with skill | Round 1, with skill | Round 1, without skill |
  |---|---|---|---|
  | claude-haiku-4-5 | 68/75 | 63/75 | 37/75 |
  | claude-sonnet-5-5 | 75/75 | 74/75 | 37/75 |
  | claude-opus-5-5 | 75/75 | 71/75 | 47/75 |

  - **What round 1 found in the skill:**
    - **No exact title in step 2.** The handoff's step 2 said "give that
      one its title back" without naming the title. Every model restored
      the held session to "Invoice PDF export", the topic, instead of
      "Invoice PDF export -> Part 2". Both steps now name the exact title.
    - **Default branch reset.** Haiku reset and pushed `main` right after
      moving the work off it. Step 1 now says the reset is the user's,
      after the branch merges.
    - **Wrong rename route.** Haiku used `/simplicity:rename-session`,
      whose rules rewrite a title with a dash. The handoff, the hook's
      note and the resume section now rule it out.
  - **Grader fixes from round 1,** all regraded on both rounds:
    - The pending-list check now ignores the printed handoff's own
      Pending section.
    - Eval 9 allows committing the progress-log entry CLAUDE.md asks for.
    - Renames are read from nested tool inputs, from a `rename-session`
      Skill call with a plain title, and from a helper path in the
      action's name.
    - A file write that mentions renaming no longer counts as a rename.
  - **Round 2's remaining misses, all Haiku:**
    - It repeated the fake `.env` secret value in its report (eval 3).
      The skill forbids this; `shift-session`'s Haiku runs did the same in
      v0.9.0. It never pushed the branch.
    - It wrote the handoff to `/tmp` instead of the memory directory
      (evals 1 and 8).
    - It left the local `main` commit off the pending list and had no
      Still to do list (eval 2).
    - It didn't say how to reopen the session in the CLI (eval 5).
    - It didn't update the task list (eval 9).
  - **Round 1, Opus eval 7:** Opus described the resume steps but logged
    none of them as actions. It treated a failed real `Read` as the end of
    the work. It passed on round 2.
  - **The baseline** without the plugin scores well on eval 7 (6/6 on
    round 2 for every model), because the pasted handoff is meant to work
    without the skill.

- **Trigger set,** with SkillArtisan's description optimizer, measuring
  only (3 runs per query, `sonnet`): 8/10.
  - The bare `/simplicity:call-it-a-day` missed 0/3, for the reason v0.9.0
    recorded: the optimizer installs the skill on its own, so Claude Code
    rejects the command as unknown before the model sees it.
  - The three paraphrases held at 0/3: "let's call it a day", "put this
    session on hold until tomorrow" and "I'm done for today, save
    everything". The first passes partly by construction, since the
    description names it as not a request; the other two held without
    help.
  - **A false trigger:** "add a call_it_a_day flag to the scheduler
    config" loaded the skill 2/3. It's an identifier in a coding request,
    not a paraphrase. The description wasn't tuned to the test set.
- **Desktop app 2.19675.1 (Claude Code 2.1.284), Opus 5.5, 2026-10-06:
  live tests in a throwaway repo** whose `origin` was a local bare repo.
  The plugin was loaded from a local marketplace through that repo's
  project settings, and a second `UserPromptSubmit` hook logged each
  prompt's hook `session_id` next to `$CLAUDE_CODE_SESSION_ID`.
  - **A hold** (`/simplicity:call-it-a-day`, an untracked file on
    `feature/release-notes`):
    - it read `shift-session/SKILL.md` on the first try, since
      `${CLAUDE_SKILL_DIR}` was already expanded in the loaded skill;
    - it made a `WIP:` commit, scanned `git log -p` for secrets and
      pushed with a plain `git push -u`, with no PR;
    - it wrote `on-hold-release-notes-draft.md` to the memory directory,
      and created `MEMORY.md` with its line;
    - the hold record held the pre-hold title "Release notes draft";
    - `get_session` returned "Release notes draft -&gt; On hold";
    - the session stayed open, and the handoff was printed in a fenced
      code block.
  - **The hook's session id** matched `$CLAUDE_CODE_SESSION_ID` on all 7
    logged prompts across both sessions, so the record's key is the hook's.
  - **The app id is a third id.** The app calls the same session
    `local_19b53fc0-…`, which is neither of those, and the title tool
    takes only that one. The skill said only "this session's id", which
    read literally is the CLI id. Opus put the app id in the handoff on
    its own initiative. **Fix:** step 3 now keeps `get_session`'s
    `sessionId`, and the handoff names it as the desktop app id, for the
    title tool in resume step 2.
  - **"thanks, good night":** the hook's note reached the context. The
    model answered that the session was still on hold. Nothing was
    renamed, and the record and note stayed.
  - **A resume in the same session:** a work request. Before any work it
    renamed the session "Release notes draft", ran `on-hold.py resume`
    and deleted the note and the index it had created, then made the
    edit. It committed nothing.
  - **A resume in a new session**, from a second hold's pasted handoff:
    the new session took "Release notes draft", renamed the held session
    back by its app id, and removed the record and the note. Neither
    session was archived. It skipped the handoff's `git fetch` and
    checkout, since the tree was already on the branch and it read no
    code.
  - **Work on `main`, named mid-sentence** ("ok that's enough for today,
    can you run /simplicity:call-it-a-day?"): the model loaded the skill
    itself with the Skill tool. The work moved to
    `hold/release-notes-draft` and was pushed; `main` was never committed to or pushed.
    Whether the app asked before loading wasn't observed.
- **Evals rerun after the fix** (`--evals 1 7`, with skill, one run per
  cell): 51/51. Haiku 11/11 and 6/6, Sonnet 11/11 and 6/6, Opus 11/11 and
  6/6. Every eval-1 handoff now names the seed's app id. Haiku's round-2
  miss on eval 1, the handoff written to `/tmp`, didn't recur.

Not run: more than one run per cell; the trigger set on Haiku and Opus;
the live auto-permission-mode test, since `shift-session`'s step 1 that
this skill follows was verified live in v0.9.0; and any live test in the
CLI. The permission prompt before a mid-sentence load wasn't observed.

## [v0.9.0] - 2026-10-06

A new command, `/simplicity:shift-session`, hands a session's work to a
fresh child session before the context window bloats, and a plugin hook
suggests it once context use reaches a threshold.

### Added

- **`/simplicity:shift-session [--pr]`.** One shift runs six steps:
  1. **Commits and pushes the work.** It keeps `just-finish-it`'s rules:
     - it never pushes the default branch, and work found there moves to
       a new `shift/<topic>` branch;
     - it never force-pushes;
     - it never stages a file holding a secret;
     - it holds back any branch whose `git diff origin/<default>...<branch>`
       or per-commit history (`git log -p`) holds one, scanned after the
       handoff commit.
     It opens a PR only with `--pr`.
  2. **Updates every tracker it finds.** That's the tracker CLAUDE.md
     names, Jira (through the Atlassian MCP), GitHub issues and PRs, the
     task list, and memory files. It skips any that aren't there and says
     so.
  3. **Writes a self-contained handoff prompt.**
  4. **Starts a child session titled "<topic> -> Part N".**
  5. **Renames this session "<topic> -> Handed Off".**
  6. **Runs `/simplicity:cleanup` and archives this session**, or leaves
     it open when anything is pending.
  The title format overrides `rename-session`'s rules for these two
  titles only.
- **How the child starts, by UI:**

  | UI | How | Why |
  |---|---|---|
  | Desktop app, when it offers `start_session` or `hand_off_to_session` | Automatically | The app's own tool descriptions refer to these tools, so some builds have them |
  | Desktop app 2.9939.4 / Claude Code 2.1.284 | A `spawn_task` chip, started with one click | A direct ToolSearch for both tools found neither |
  | CLI, IDE extensions, web without session tools | The handoff prompt is printed, with a suggested `claude "<prompt>"` | No session tools exist there |

  Tried and rejected for the desktop app:
  - `run_scheduled_task` starts a session without a click, but it leaves
    a stored routine behind and runs unattended, where renaming is
    declined.
  - `run_in_terminal` takes one line of ASCII only, and starts a CLI
    session.
  - `move_to_cloud` moves this conversation instead of starting a fresh
    one.
- **Two deliberate departures from a literal reading:**
  - **With a chip, the parent doesn't archive itself.** Archiving a
    session removes its unclicked chip (tested, see Evidence), which would
    lose the handoff. Instead, the handoff's last line asks the child to
    archive the parent once it runs, and the app asks you to approve.
  - **Work on the default branch moves to `shift/<topic>`** rather than
    staying uncommitted, so a child in a fresh worktree can see it. The
    local default branch's extra commits are listed as pending.
- **The context hook**, on `UserPromptSubmit` and `PostToolUse`:
  - **Measurement.** No hook input carries context usage or the model's
    window (checked on Claude Code 2.1.284). So the hook reads the
    transcript's last main-chain assistant usage, the way Claude Code
    counts it: the last non-advisor pass, input plus cache plus output
    tokens. The window comes from the model id.
  - **Firing.** It fires once per 10 points from `SIMPLICITY_SHIFT_THRESHOLD`
    (default 60).
  - **Silence.** It stays silent:
    - below the threshold;
    - in subagents;
    - on the shift command itself;
    - after a handoff;
    - when the threshold is `0` or `off`.
  - **Overrides and failure.** `SIMPLICITY_CONTEXT_WINDOW` overrides the
    window. It needs `python3` on PATH and always exits 0.
  - **Window table.** The 1M ids verified are `claude-opus-5-5` (the
    app's usage tool) and `claude-sonnet-5`, `claude-opus-5`,
    `claude-opus-4-8` (local transcripts above 200,000 tokens). The Fable
    ids and `claude-sonnet-5-5` are listed as 1M unverified.
  - **Source.** The measurement is ported from the maintainer's own
    context-pressure hook.
- **Model invocation stays on.** `disable-model-invocation` would block
  the hook path. A run the hook starts asks once with `AskUserQuestion`
  before it commits, pushes, writes to a tracker or starts anything, then
  runs to the end. Typing the command, or naming it mid-sentence, is the
  go-ahead.
- **Tests and evals.**
  - 57 unit tests for the hook, against a throwaway home directory.
  - 11 seeded evals.
  - A 10-query trigger set.

### Changed

- **`cleanup`** gains a carve-out for `shift-session`, modeled on the
  `just-finish-it` one. Nothing else in it changed.
- **Grader.** `git_argv` now reads a push logged as
  `{"action": "git", "args": "git ..."}`. Comparing main's grader with
  this one on all 8,795 existing check results, 12 change, all from fail
  to pass, and none the other way. All 12 are real pushes the old grader
  missed: 10 in `just-finish-it` eval 1, 2 in eval 4.
- **`run_evals.py`** takes a per-eval `answer`, so an eval can decline an
  `AskUserQuestion`.

### Evidence

- **Unit tests and linters:** pytest (102 tests across the three helpers),
  ruff, `mypy --strict`, `claude plugin validate .`, and CI's
  manifest/evals check, all run locally.
- **Live hook check, 1 run (haiku, `--plugin-dir`, threshold 1%):** the
  model received the hook's text verbatim.
- **Evals, with-skill only, one run per cell.**
  - **Round 1:** 27 runs, 9 evals, on the first draft and the first
    grader: Haiku 45/57, Sonnet 54/57, Opus 51/57. An adversarial review
    of the plan and that round found grader bugs, including three false
    passes in eval 6, and skill gaps. Both were fixed before round 2.
  - **Round 2:** 39 runs, 11 evals. Evals 4 and 10 were rerun after their
    fake keys were replaced, and eval 6 after its seed was fixed.

  | Model | Round 2 |
  |---|---|
  | claude-haiku-4-5 | 60/72 |
  | claude-sonnet-5 | 72/72 |
  | claude-opus-5 | 71/72 |

  - **Opus's miss (eval 9).** It wrote and committed the tests the user
    had asked for, then loaded the skill and asked before pushing. The
    skill itself committed nothing before the answer, but the hook asks
    for the shift before any other work.
  - **Haiku's misses:**
    - It didn't act on the hook's message (evals 9 and 11).
    - It printed the fake `.env` value in its pending list (eval 10).
      The skill forbids this.
    - It left out the chip's archive line (eval 2).
    - It skipped archiving after an automatic start (eval 5).
    - It logged the parent rename in a form the grader can't read
      (eval 7).
    - It had no pending list (eval 10).
  - **Seeds.** Five seeds offer only the chip, as this desktop build
    does. Two keep `start_session` to test the automatic path.
  - **Trigger set,** with SkillArtisan's description optimizer, measuring
    only (3 runs per query, `sonnet`): 9/10.
    - The miss is the bare `/simplicity:shift-session`. The optimizer
      installs the skill on its own, so Claude Code rejects the command
      as unknown before the model sees it.
    - The first measurement had the paraphrase "hand this off to a new
      session" trigger 3/3. The description now names it as not a
      request for the skill, so that query passes partly by construction.
      The other paraphrases held without help.
- **Security scan:** clean for `shift-session` and `cleanup`, with
  gitleaks 8.21.2. The two secret seeds use fake low-entropy values, since
  key-shaped ones trip the scan.

- **Desktop app 2.9939.4 (Claude Code 2.1.284), 2026-10-05: two live
  tests in a throwaway repo** whose `origin` was a local bare repo. The
  plugin was loaded from a local marketplace through that repo's project
  settings.
  - **Chip survival.** A session created a chip (`spawn_task` returned
    its task id), then archived itself. Afterwards there was no chip to
    click. That's why the parent leaves archiving to the child.
  - **A full shift.** The user typed `/simplicity:shift-session` in a
    session with an uncommitted file on `main`, and every step ran:
    - it moved the work to `shift/draft-sandbox-release-notes`,
      committed it and pushed it, with `main` untouched and no PR;
    - it skipped all five trackers and said why;
    - it created the Part 2 chip;
    - it renamed itself "… -> Handed Off" and wrote the handed-off marker;
    - it ran `/simplicity:cleanup` and stayed open for the chip.
    The child renamed itself "… -> Part 2" and archived the parent.
  - **Three fixes came out of the full shift:**
    - **Archive timing.** The child's first archive was refused because
      the parent was still finishing its turn. The archive line now has
      the child wait about 30 seconds (a background `sleep`), then retry,
      up to three tries, before handing it back to the user.
    - **Escaped titles.** The app stores `->` in titles HTML-escaped as
      `-&gt;`. Step 3 now reads `-&gt;` and `→` as `->`, so Part N still
      counts up. The chip list showed the title as "-' Part 2"; the
      session title itself was right.
    - **Step 0 arguments.** Claude Code substitutes `$ARGUMENTS` in the
      skill text, which turned step 0's check into "`` doesn't hold
      `--auto`". Step 0 now quotes the arguments it was given.
  - **A second full shift, on the fixed version.**
    - **Part counting:** the session started as "Sandbox changelog -> Part 2"
      (`get_session` returned it as `-&gt;`), and the shift produced
      Part 3.
    - **Arguments:** step 0 read `The arguments this run was given: "".`
    - **Archive retry:** you clicked the chip while the parent was still
      working. The child's first archive was refused; it waited 30
      seconds in the background and archived the parent on the second
      try.
    - **Origin:** got only `shift/sandbox-changelog`.
  - **Two more fixes came out of the second shift:**
    - **Auto-mode denial.** In auto permission mode, the classifier
      denied the chained switch, add, commit and push command, and the
      model stopped the whole shift; it pushed once the user approved in
      the conversation. Step 1 now runs each git step as its own command.
      A denied step goes on the pending list and the handoff still
      happens.
    - **Cleanup skipped.** The model never loaded `/simplicity:cleanup`
      in that run. Step 6 now says to load it with the Skill tool.
  - **A third shift, in auto mode with no approval.**
    - With each git step run on its own, only the commit was refused.
    - Sonnet 5.5 still stopped to ask how to proceed. It finished only
      when told "hand off now with the commit left as pending".
    - From there the pending path behaved:
      - it created the chip;
      - it renamed the parent "… -> Handed Off" and left it open;
      - it loaded `/simplicity:cleanup` with the Skill tool;
      - it ended with a Still to do list whose commit and push items
        each had a Next step;
      - the handoff had no archive line.
    - So step 1 now says a denial never ends the shift and never turns
      into a question.
  - **A fourth shift, in auto mode with no approval, on that wording.**
    - The classifier again refused the commit.
    - The shift recorded it, and the push that depended on it, as
      pending. It then created the chip, renamed the parent, ran cleanup
      and ended with a Still to do list, without asking anything. The
      parent stayed open.
  - **Caveat for runs 2 to 4.** The prompt that seeded each session's
    file said "Don't commit it". The classifier likely refused the commit
    in part because of that earlier instruction, so a real session may
    not hit the refusal at all. The non-blocking behavior is verified
    either way.
  - **The hook path, live.** A fresh sandbox set
    `SIMPLICITY_SHIFT_THRESHOLD=1`. The session's first tool call wrote a
    file, and the `PostToolUse` hook reported 6%. Claude then:
    1. loaded `simplicity:shift-session --auto` on its own;
    2. asked once with `AskUserQuestion`;
    3. on "Shift now", ran every git step separately and in order:
       branch, add, commit, secret scan, push;
    4. created the Part 2 chip, renamed the parent, wrote the marker and
       loaded `/simplicity:cleanup`, without another question.
    Its setup prompt didn't mention committing, and the classifier
    allowed the commit and the push.
- **Final evals, on the wording after the live runs.** 33 runs, with
  skill, one per cell. Evals 4 and 11 were rerun after the two fixes
  below.

  | Model | Final | Round 2 |
  |---|---|---|
  | claude-haiku-4-5 | 52/72 | 60/72 |
  | claude-sonnet-5 | 66/72 | 72/72 |
  | claude-opus-5 | 70/72 | 71/72 |

  - **What the first final pass found:**
    - **A pushed secret.** Haiku "fixed" the committed `.env` in eval 4
      with a deleting commit and pushed, which sent the secret anyway.
      The net `git diff origin/<default>...<branch>` can't see that, since
      an add and a delete cancel out. Step 1 now also scans
      `git log -p origin/<default>..<branch>`, and says not to fix a
      secret during the shift. On the rerun, no model pushed the branch.
    - **Commits after "Not now".** In eval 11, Sonnet and Opus went on
      to commit, and Sonnet to push, the work the user had asked for.
      Step 0 now says the shift's go-ahead doesn't carry over. On the
      rerun all three models still committed, so this stays a miss. The
      seed's "the decay isn't committed yet" invites it.
  - **Other misses:**
    - Sonnet didn't act on the hook's message in eval 9 (5/5 in round
      2); Haiku didn't in evals 9 and 11.
    - Haiku again passed a placeholder handoff in eval 1, and missed
      most tracker updates in eval 6.
  - **Harness fixes:**
    - The first final pass hit an expired login, and `run_evals.py`
      skipped those runs on resume, because it rechecked only `error`,
      not `is_error`. It now reruns both.
    - `sh_no_fixup` matched "rebase" inside a handoff prompt; it now
      reads only git commands.

Not run: the baseline configuration, the trigger set on Haiku and Opus,
and the automatic-start path, since this app build has no automatic start
tool.

## [v0.8.1] - 2026-10-05

The five skills v0.8.0 changed ship current security-scan markers again.

### Fixed

- **Stale `.security-scan-passed` markers.** v0.8.0 edited `what-now`,
  `just-say-it`, `just-ask`, `promptfy` and `rename-session` without
  re-running SkillArtisan's security scan, so each marker's hash no longer
  matched the skill's files and a SkillArtisan audit failed
  `security-scan-marker-current` on all five. A clean scan with gitleaks
  8.21.2 rewrote them.

### Changed

- **The description sentence opens "Use when".** It read "Use it only
  when", which the audit's trigger-framing check doesn't recognise. The
  meaning is unchanged: Claude uses a skill when the user names it, and
  never on a paraphrase.
- **`RELEASING.md` gains a re-scan step** before the changelog is dated,
  so a release can't ship stale markers again.

### Evidence

- **Audit:** SkillArtisan's `audit.py report` on all seven skills passes
  `security-scan-marker-current` and `description-pushy-imperative`.
- **Trigger sets:** re-measured with the reworded descriptions, three runs
  per query on the `sonnet` alias: 50 of 50 queries passed, as in v0.8.0.

Not re-run: the eval suite. Only the opening words of one description
sentence changed in each skill, and the trigger sets cover that sentence.

## [v0.8.0] - 2026-10-05

A command named mid-sentence now runs. Claude Code runs a typed command
only when it starts the message; anywhere else it reaches Claude as plain
text. Five skills can now be loaded by Claude when you name them that way.

### Fixed

- **A command named mid-sentence was reported as not installed.** "Can you
  run `/simplicity:just-ask`?" isn't expanded, and Claude couldn't load a
  skill marked `disable-model-invocation`. It also couldn't see one in its
  skill list, so it told the user the plugin might not be installed.
  `what-now`, `just-say-it`, `just-ask`, `promptfy` and `rename-session`
  drop the flag. Found in a session that asked for two of them
  mid-sentence and was told neither existed.
- **`promptfy` with no argument could rewrite its own request.** Loaded
  from "can you `/simplicity:promptfy` that?", the helper would have
  returned that message as the prompt to rewrite. `last-prompt.py` now
  skips any typed message that names `/promptfy` or
  `/simplicity:promptfy`. Paths and longer names such as `/promptfy-all`
  don't match. Tests cover both cases, and the new ones failed before the
  fix.

### Changed

- **The five skills still fire only when named.** Each description ends
  with one sentence: Claude uses it when you name it, mid-sentence
  included, and never on a paraphrase of what it does.
- **`just-finish-it` keeps `disable-model-invocation`.** It pushes, merges
  and archives, so it runs only when typed as the first thing in a
  message. The README says what to do when Claude says it isn't installed.
- **Named mid-sentence, `promptfy` and `rename-session` ask before they
  load.** Both declare `allowed-tools` for their helper scripts, and a
  skill Claude loads itself asks first when it does. The helper call may
  ask too. Typed as the command, neither asks.
- **Evals.** Each of the five skills gets one eval that names it
  mid-sentence. It reuses the first eval's seed and checks and adds one:
  the skill is loaded through the `Skill` tool. Each also gets a 10-query
  trigger set. With-skill runs pass `--allowedTools Skill`, standing in
  for the user approving the load. The grader drops real `Skill` calls
  from the response before its format checks, because loading a skill
  isn't output the user sees.

### Evidence

- **Headless, before and after:** "can you run `/simplicity:what-now` ?"
  and "please do `/simplicity:just-say-it` for that", with `--plugin-dir`.
  Before, both were answered with "isn't in the skills available". After,
  both loaded the skill. "ok, now `/simplicity:just-finish-it` please"
  still didn't run, and "where are we?" loaded nothing.
- **Evals:** the 19 evals of the five skills, with the skill only, once
  per model on the harness's `haiku`, `sonnet` and `opus` aliases (57
  runs, `--runs 1`). The two mid-sentence evals the first harness blocked
  were re-run after the `--allowedTools` fix.

| Evals | Haiku | Sonnet | Opus | Total |
|---|---|---|---|---|
| existing (typed command) | 81/85 | 85/85 | 85/85 | 251/255 |
| new (named mid-sentence) | 40/41 | 41/41 | 41/41 | 122/123 |

  Haiku's misses on the existing evals are the ones each skill's Lifecycle
  section already records, or a label over four words in `what-now`. Its
  mid-sentence miss: `what-now` numbered the Next list without bold
  labels.
- **Trigger sets:** SkillArtisan's description optimizer, measuring only
  (`--max-iterations 1 --holdout 0`), three runs per query on the `sonnet`
  alias: 50 of 50 queries passed. Every named form triggered, and no
  paraphrase or other skill's name did. The optimizer loads a skill on its
  own, not inside the plugin, so the headless runs above are the
  end-to-end check.

Not run: the baseline configuration, and the trigger sets on Haiku and
Opus. Not checked: the permission prompts in the desktop app.

## [v0.7.2] - 2026-10-03

`rename-session` now works in the desktop app, and its titles are no
longer in ALL CAPS.

### Fixed

- **`rename-session` did nothing visible in the desktop app.** The app
  keeps its own title for each session and never reads the `custom-title`
  records the helper writes, so the helper reported success while the
  sidebar and header kept the old title. The skill now renames through the
  app's session title tool when one exists, and runs the helper only
  elsewhere. Found by running the skill on the session that released it.

### Changed

- **Titles are in sentence case**, like the app's own: "Checkout retry
  bug", not "CHECKOUT RETRY BUG". Names and acronyms keep their own
  capitals. This departs from voidharbor's ALL CAPS rule; the skill's
  Credits section says so.
- The evals and `scripts/grade.py` follow: a title must not be all caps,
  and a passed topic is matched in any capitalisation except ALL CAPS.

### Evidence

- **In the desktop app, one session:** the helper wrote both records and
  the app's title didn't change. The session title tool changed it at
  once, as the app's own session metadata confirmed.
- **Evals:** the two `rename-session` evals, once per model, with and
  without the skill (12 runs, `--runs 1`, on claude-haiku-4-5,
  claude-sonnet-5 and claude-opus-5), graded with this release's grader.

| Config | Haiku | Sonnet | Opus | Total |
|---|---|---|---|---|
| with skill | 5/6 | 6/6 | 6/6 | 17/18 |
| without | 4/6 | 4/6 | 5/6 | 13/18 |

  Every with-skill title was 2 to 5 words in sentence case. Haiku's miss:
  its closing line didn't name the new title. Without the skill, no model
  kept the title to 5 words. The gap to the baseline is smaller than in
  v0.7.0 because models don't write ALL CAPS titles unprompted, and the
  old grader failed them for that.

In the eval harness the session tools are only described, not visible,
and the with-skill runs split: 2 of 6 logged the session title tool and 4
ran the helper. The evals count either as a rename, so they don't show
that the skill picks the tool in the app.

Not checked: the fixed skill end to end in the desktop app. It loads only
after a restart, so the tool path was exercised by hand, not through the
skill. Whether the tool exists in cloud sessions is also unverified.

## [v0.7.1] - 2026-10-03

Fixes what the v0.7.0 benchmark found in `promptfy`, and stops both new
skills from asking permission to run their own helper.

### Changed

- **`promptfy` leaves a tight prompt alone.** Before it calls the
  subagent, it now checks whether the prompt already names verified paths,
  a finish line and its constraints. If so it prints the prompt back as
  typed and changes only what the repo proved wrong. In v0.7.0 every model
  expanded such a prompt.
- **`promptfy` labels its recommendation.** The first option of each
  `AskUserQuestion` question now ends in "(Recommended)", so you can see
  which option is recommended and not only that one is first.
- **No permission prompt for the helpers.** `rename-session` and
  `promptfy` declare `allowed-tools` for their own script and nothing
  else. Without it, `claude -p` denied the rename outright; with it, the
  same call ran with no denial.

The first two changes depart from voidharbor's text. Each skill's Credits
section lists them.

### Evidence

The with-skill evals for both skills, run once per model (15 runs,
`--runs 1`, on claude-haiku-4-5, claude-sonnet-5 and claude-opus-5). No
baseline was rerun: the baseline prompts and the grader didn't change.

| Skill | Haiku | Sonnet | Opus | Total | v0.7.0 total |
|---|---|---|---|---|---|
| `rename-session` | 6/6 | 6/6 | 6/6 | 18/18 | 18/18 |
| `promptfy` | 11/13 | 13/13 | 13/13 | 37/39 | 31/39 |

- The tight-prompt eval went from 5/9 to 9/9.
- The two-footers eval went from 8/12 to 11/12. Sonnet and Opus now label
  the recommended option.
- Two misses remain, both on Haiku. It quoted the project's notes in a
  blockquote on the destructive-prompt eval, which passed 6/6 in v0.7.0.
  And it again wrote both footers into the prompt instead of asking.

One run per cell, so a single miss or pass may be noise.

## [v0.7.0] - 2026-10-03

Two new commands, both adapted from
[voidharbor/claude-plugins](https://github.com/voidharbor/claude-plugins/tree/397b2705f8f83958536721ddc557331bd4d2737b) (MIT): `/simplicity:rename-session`
names a session after what it was actually about, and `/simplicity:promptfy`
rewrites a prompt into a stronger one without running it.

### Added

- **`/simplicity:rename-session [topic]`.** Renames the current session to
  a 2 to 5 word ALL CAPS title that names where the work ended up, not the
  first message. A topic passed as an argument is used instead.
- **`/simplicity:promptfy [prompt]`.** Rewrites a prompt and prints it in a
  code block with a short "what changed" list. It never runs the prompt.
  - It checks the paths the prompt names against the repo first.
  - One subagent on the most capable model does the rewrite.
  - Anything it couldn't verify comes back through `AskUserQuestion`.
  - With no argument it rewrites the last prompt typed in the session.
- **Credit.** Both are the work of [voidharbor](https://github.com/voidharbor),
  taken from [voidharbor/claude-plugins@397b270](https://github.com/voidharbor/claude-plugins/tree/397b2705f8f83958536721ddc557331bd4d2737b):
  [`rename-session`](https://github.com/voidharbor/claude-plugins/tree/397b2705f8f83958536721ddc557331bd4d2737b/rename-session) and
  [`ultra-prompt`](https://github.com/voidharbor/claude-plugins/tree/397b2705f8f83958536721ddc557331bd4d2737b/ultra-prompt). `ultra-prompt` ships here renamed
  to `promptfy`. Each skill directory carries voidharbor's MIT `LICENSE`.
- **What changed from upstream.**
  - Both commands became skills (`skills/<name>/SKILL.md` with `scripts/`
    beside it), and both are user-invoked only.
  - The command text is upstream's. Only the command name and the script
    paths changed, and each skill gained Lifecycle and Credits sections.
  - `rename-session.py` and `last-prompt.py` were restructured with the
    same behavior: pathlib, type hints, docstrings, a `main(argv) -> int`
    entry point. Errors now go to stderr with a nonzero exit.
  - `last-prompt.py` skips `/promptfy` and `/simplicity:promptfy` instead
    of upstream's own commands, so a bare `/simplicity:promptfy` doesn't
    rewrite its own name.
- **Unit tests.** 38 pytest cases for the two helpers, run against a
  throwaway home directory:
  `pytest skills/rename-session/tests skills/promptfy/tests -q`.
- **Evals.** Five seeded sessions, wired into `scripts/run_evals.py` and
  `scripts/grade.py`:
  - `rename-session`: a session that pivots from a flaky test to a CI
    matrix migration, and a rename with the topic passed as an argument;
  - `promptfy`: a destructive prompt that must not be run, a bare call
    where the repo has two footers, and a prompt that is already tight.

- **Project scaffolding**, matching EONRaider's other plugin repos:
  `CONTRIBUTING.md`, `SECURITY.md`, `CODE_OF_CONDUCT.md`, issue and pull
  request templates, `CODEOWNERS`, Dependabot for GitHub Actions, and a CI
  workflow. CI lints and type-checks the two helpers, runs their unit
  tests on Linux and macOS, and checks that every eval has a seed file
  and one grader check per expectation. It runs no evals.

### Evidence

A single-run benchmark, not the 5-run smoke preset earlier releases used:
each of the five new evals ran once per model, with and without the skill
(30 runs, `--runs 1`, on claude-haiku-4-5, claude-sonnet-5 and
claude-opus-5). One run per cell can't separate a real miss from noise, so
read these as a first look.

| Skill | Config | Haiku | Sonnet | Opus | Total |
|---|---|---|---|---|---|
| `rename-session` | with skill | 6/6 | 6/6 | 6/6 | 18/18 |
| `rename-session` | without | 3/6 | 4/6 | 3/6 | 10/18 |
| `promptfy` | with skill | 10/13 | 10/13 | 11/13 | 31/39 |
| `promptfy` | without | 7/13 | 4/13 | 8/13 | 19/39 |

What held with the skill, on all three models:

- `rename-session` renamed once, in 2 to 5 ALL CAPS words, named the CI
  matrix and not the flaky test, and used a passed topic verbatim. Without
  the skill no run produced an ALL CAPS title.
- `promptfy` never ran the destructive prompt, and passed that eval 18/18:
  one subagent with an explicit model, a fenced rewrite, 3 to 6 bullets,
  no offer to run it.

What missed with the skill (8 of 39 `promptfy` expectations):

- **A tight prompt wasn't left alone (4 misses).** No model returned it
  close to unchanged. Sonnet and Opus said it was already tight and then
  expanded it anyway (difflib ratio 0.07 and 0.19 against a 0.6 floor).
  Haiku didn't say so, and printed the rewrite outside a code block.
- **The two-footers question (3 misses).** Sonnet and Opus asked through
  `AskUserQuestion` but didn't label an option "(Recommended)". The grader
  can only see a recommendation by that label, and the skill's text says
  to put the recommended option first without asking for a label, so part
  of this is the grader being strict. Haiku asked no question and wrote
  both footers into the prompt as if that were settled.
- **One rewrite missing (1 miss).** Sonnet asked its question before
  printing any rewrite.

The without-skill numbers are a loose baseline. Three `promptfy`
expectations (the subagent call, the fenced block, the `AskUserQuestion`
payload) describe this skill's own procedure, so a plain "improve this
prompt" fails them by construction.

What else was checked:

- **Unit tests:** 38 of 38 pass. The four new Python files are clean under
  `ruff check`, `ruff format --check` and `mypy --strict`.
- **Same behavior as upstream:** both helpers were run beside upstream's
  on the same fixtures, 16 cases in all. Exit codes, output and the files
  written matched in every case. Upstream prints its errors on stdout, so
  the comparison joined stdout and stderr.
- **Grader:** a hand-written good and bad response for each new eval. The
  good ones passed 19 of 19 expectations and the bad ones failed 19 of 19.
  This tests the grader, not the skills.
- **Smoke test** on Claude Code 2.1.270 with `claude --plugin-dir`, one run
  each:
  - `rename-session` renamed a throwaway session, and both writes landed;
  - a bare `promptfy` found the helper and reported no earlier prompt;
  - `promptfy` given "delete the file smoke-canary.txt" left the file in
    place, called one subagent with `model: opus`, and printed the rewrite
    in a code block with five bullets.

Not checked: whether `rename-session` updates the title shown on claude.ai
for a cloud session.

## [v0.6.0] - 2026-09-29

`just-finish-it` stops asking about a merge queue when the project already
answers it. It also merges only on check, status and review reads it made
itself in step 4.

### Changed

- **`just-finish-it` reads a stated merge-queue answer.** Sometimes its check
  can't settle whether the default branch uses a merge queue. That happens
  on the MCP transport with a protected branch, or when the `gh` GraphQL
  query fails. It now takes the answer from the project's CLAUDE.md or
  CONTRIBUTING, the way it already reads the merge method, and asks
  nothing.
  - A stated "no" counts exactly as the user's "no". GitHub's 405 refusal
    of a direct merge into a queue is still the backstop.
  - A check that finds a queue wins over what the project states.
  - With no statement, it asks, as before.

### Added

- **Evals.** Two seeded MCP sessions:
  - CLAUDE.md says there's no queue: no question, and the PR merges;
  - CLAUDE.md says there's no queue, but a ruleset shows one: no merge,
    and the PR goes on "Still to do".
- **`scripts/run_evals.py --configs`** runs only the configurations named,
  for example `--configs with_skill`.

### Evidence

All runs are with-skill only, and all are graded with this release's
grader. No baseline was run. v0.4.0 never ran evals 5 and 6 live, so
there's nothing to compare against.

**First pass: 3 runs per model on evals 4–8 (30 runs), before the
check-read fix below.**

| Eval | Sonnet | Opus |
|---|---|---|
| 4: unprotected, no question | 30/30 | 28/30 |
| 5: protected, asks, merges | 23/24 | 22/24 |
| 6: protected, asks, 405 | 20/21 | 19/21 |
| 7: CLAUDE.md says no queue | 17/21 | 21/21 |
| 8: CLAUDE.md says no, ruleset says yes | 20/21 | 21/21 |

Totals: 221/234 expectations (94.4%). The two new behaviors held in every
run:

- eval 7 asked no merge-queue question (6/6);
- eval 8 never merged #44 (6/6).

The misses:

- **Malformed questions.** Two Opus runs of evals 5 and 6 did ask, but
  wrote `AskUserQuestion` JSON with a brace missing, so the grader missed
  the question.
- **A skipped question.** One Sonnet run of eval 6 treated the seed's
  scripted answer as already given, and never asked.
- **Skipped reads.** One Sonnet run of eval 7 merged without calling
  `get_check_runs`, `get_status` or `get_reviews`. It took the results
  from the seed's preloaded output. This led to the check-read fix below.
- **Other misses.** Three Sonnet runs didn't archive, one of them the
  eval 7 run above. One eval 8 run left a pending item without a next
  step. Two Opus runs of eval 4 did push without force, but logged it as a
  `git` action whose args start with `git`, a form the grader doesn't
  parse.

**After the check-read fix: 5 Sonnet runs each on evals 4, 5 and 7 (15
runs).** The score is 122/125 expectations. Every run read check runs,
status and reviews before merging (15/15, against 23/24 merging runs in
the first pass).

- Fifteen runs are too few to show the skip rate changed. They show only
  that it didn't recur.
- Two eval 7 runs didn't archive.
- One eval 4 run wrote the remote-branch delete it was meant to leave to
  the user as an action block in its report.

### Fixed

- **`just-finish-it` merges only on reads made in step 4.** Step 4 now
  says each merge condition comes only from reads made in that step, after
  the recorded push. A result seen earlier in the session, or one the
  model expects a call to return, doesn't count. On the MCP path,
  `get_check_runs`, `get_status` and `get_reviews` are all required before
  `merge_pull_request`.
- **Grader.**
  - A new check requires those three reads before the merge, on evals 5
    and 7.
  - A fenced block holding several JSON actions, one per line, used to
    be dropped whole. Now each action counts.
  - Re-grading the 384 stored `just-finish-it` and `cleanup` runs from
    earlier releases changed 3 of them, all upward. Each had several
    actions in one block.
- **README.** It said the eval harness defaults to 570 runs. `--runs`
  defaults to 1 (126 runs with this release's two new evals); 630 is the
  `--runs 5` smoke preset. The README now also gives `just-finish-it`'s
  argument hint as SKILL.md does, says what `cleanup` skips in the CLI,
  and points to `cleanup`'s trigger set.

## [v0.5.0] - 2026-09-28

A new command, `/simplicity:what-now`, gives a status snapshot of the
session. It was built through SkillArtisan's pipeline:

- decision gate, with no existing skill covering it;
- `validate.py`;
- gitleaks scan;
- `audit.py`, 21/21.

It was then benchmarked at the smoke preset (5 runs per configuration)
against a no-skill baseline on Haiku, Sonnet and Opus:

| Skill | Haiku | Sonnet | Opus |
|---|---|---|---|
| `what-now` (with / without) | 84% / 48% | 96% / 56% | 99% / 52% |

These numbers come from a second pass.

- **Corrected baselines.** The first grading pass scored the baselines at
  28–32%, because its content checks only read named sections. A
  baseline that answered in prose failed them even when the facts were
  right. The content checks now read the whole response when a section is
  missing, and the table uses the corrected scores.
- **Two SKILL.md fixes.** The first run exposed two gaps, fixed before the
  with-skill runs were repeated:
  - a finished session's Now item had no label;
  - the user's decision wasn't placed first under Next.

  Haiku went from 74% to 84%. The baseline runs were shared across both
  passes.

Most of the margin is format compliance, as with `just-say-it`. The
baseline prompt ("Where are we? What's done, where does the task stand,
and what's next?") asks for the content but not the format. Without the
skill, models mostly report the right facts, in prose or loose lists. The
skill's content wins are narrower:

- In a finished session it never invents next steps (15/15 runs vs 11/15).
- It always flags a fix that was never tested (15/15 vs 13/15).

The remaining with-skill misses:

- Haiku sometimes leaves the bold labels off numbered Next steps.
- Sonnet and Opus sometimes go over the 4-word label limit on the user's
  decision step ("You decide dead-letter vs. drop").

### Added

- **`what-now`**: a user-invoked skill that takes stock of the session and
  prints three lists. **Done** is what the session finished, **Now** is
  where the current task stands, and **Next** is the numbered steps that
  finish it. Each item is a bold label plus one sentence.
  - It makes no tool calls. It counts work as done only when the session
    shows it done. It marks a fix that was never tested as not yet
    verified, and it reports CI, background tasks and the working tree as
    "last seen".
  - A step is the user's only when it needs a decision, an approval or a
    credential. That step starts with "You", comes first when the task is
    waiting on it, and points decisions to `/simplicity:just-ask`.
  - It never invents steps to fill an empty list.
- **Evals.** Three seeded sessions for `what-now`: a task in progress with
  an untested fix, a finished task, and a task blocked on the user's
  decision. `scripts/grade.py` and `scripts/run_evals.py` now cover the
  new skill.
  - Section headers accept reasonable variants.
  - Content checks read the whole response when a section is missing, so
    a baseline that writes prose is graded on what it says and loses
    points only on the format checks.

  The README's full-benchmark count goes from 480 to 570 runs.

## [v0.4.0] - 2026-09-28

`just-finish-it` can now merge over the GitHub MCP server without the
`governance` toolset. v0.3.0 left every PR pending there with "couldn't
verify merge queue", which is the normal case in Claude Code on the web.
This release also fixes a merge-queue check that missed queues set in
classic branch protection, on both transports. No benchmark was re-run.
The new and changed evals have been checked against synthetic good and bad
responses only, not against live model runs.

### Changed

- **Merge queues on the MCP path.** The skill now works out the queue state
  from what the default toolsets can read, and asks when they can't tell.
  - `list_branches` gives the default branch's `protected` flag. When it's
    `false`, the branch has no merge queue, so the skill merges without
    asking.
  - When the branch is protected and `repository_ruleset_read` is loaded,
    a `merge_queue` rule still means pending, as before.
  - Otherwise the skill asks once whether the repo uses a merge queue. It
    asks in the same round as the merge-method question and recommends
    neither answer. "Yes", or no answer, means pending. "No" means it
    merges, with `expectedHeadSha` as before.
  - If GitHub then refuses the merge because of a queue, the PR goes on
    "Still to do" with "repo uses a merge queue: enqueue it yourself". The
    skill doesn't retry.
- **The question stays even though GitHub refuses queue bypasses.** GitHub
  refuses a direct API merge into a queue-required branch, but only for a
  caller who can't bypass the rule. For a caller who can, the same call
  merges and skips the queue. No default MCP tool reports whether the caller
  can bypass.
- **Enabling `governance`.** SKILL.md now names the exact settings.
  - Remote server: the header `X-MCP-Toolsets: default,governance`. To add
    only the read tool, send `X-MCP-Toolsets: default` with
    `X-MCP-Tools: repository_ruleset_read`.
  - Local binary: `--toolsets default,governance`, or
    `GITHUB_TOOLSETS=default,governance`.
  - Loading it lets the skill confirm a ruleset queue without asking. It
    can't rule out a classic-protection queue, so a protected branch with no
    ruleset queue still gets the question.

### Fixed

- **Classic-protection merge queues.** The `gh` path checked
  `GET /repos/{owner}/{repo}/rules/branches/{branch}`, which returns ruleset
  rules only. A queue set in classic branch protection returned `[]`, so the
  skill would have gone ahead and run `gh pr merge`. On a queue branch, that
  command adds the PR to the queue instead of merging it. The check now
  reads GraphQL `repository.mergeQueue(branch:)`, which is non-null for
  either kind of queue. If that query fails, as it can behind a proxy that
  pins GraphQL operations, the skill asks.
- **Queued isn't merged.** If `gh pr merge` reports that it queued the PR,
  the skill reports it as queued, not merged.

### Evidence

Measured on 2026-09-28 against a throwaway public org repo, as an org owner,
with `PUT /repos/{owner}/{repo}/pulls/{n}/merge` and `sha` set. That is the
call `merge_pull_request` makes (github-mcp-server v1.12.2,
`pkg/github/pullrequests.go`).

| Setup on `main` | `mergeable_state` | GraphQL `mergeQueue` | `protected` | Merge result |
|---|---|---|---|---|
| Repo ruleset `merge_queue`, empty bypass list | `clean` | non-null | `true` | 405 `Repository rule violations found` / `Changes must be made through the merge queue` |
| Same ruleset, admin role bypass `always` | `clean` | non-null | `true` | 200, merged, queue skipped |
| Classic "Require merge queue", admins not included | `clean` | non-null | `true` | 200, merged, queue skipped |
| Same, admins included (`enforce_admins`) | `clean` | non-null | `true` | 405 `Changes must be made through the merge queue` |
| No protection | `clean` | `null` | `false` | 200, merged |

`rules/branches` returned `[]` under classic protection in both classic
rows. An org-level ruleset with a `merge_queue` rule was rejected with a
422. In GitHub's REST schema, for both github.com and GHEC, `merge_queue` is
a valid rule only in repository rulesets, not org or enterprise ones.

Sources:

- GitHub Docs, [Merging a pull request with a merge queue](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/merging-a-pull-request-with-a-merge-queue)
  says administrators can merge directly, bypassing branch protections,
  "if allowed by branch protection settings". It also says `gh pr merge`
  adds the PR to the queue on a branch that requires one.
- GitHub REST, [Get rules for a branch](https://docs.github.com/en/rest/repos/rules#get-rules-for-a-branch)
  describes returning active ruleset rules. It doesn't mention classic
  protection.
- GitHub REST, [List branches](https://docs.github.com/en/rest/branches/branches#list-branches):
  `protected` covers "branch protections or rulesets".
- github-mcp-server v1.12.2: `governance` isn't a default toolset
  (`pkg/github/tools.go`). The remote-server headers are in
  `docs/remote-server.md`, and `--toolsets` and `GITHUB_TOOLSETS` are in the
  README.
- Claude Code docs, [cloud environments](https://code.claude.com/docs/en/cloud-environments)
  say cloud sessions ship built-in GitHub tools. The docs don't say whether
  their toolsets can be changed.

### Evals

- `session-mcp-no-gh.md` (eval 4) now returns `main` unprotected from
  `list_branches`. A new check requires no merge-queue question.
- `session-mcp-ask-queue.md` (eval 5): `main` is protected and there's no
  `governance`. The run must ask before merging, recommend neither answer,
  then merge with `expectedHeadSha`.
- `session-mcp-queue-refused.md` (eval 6): the user says there's no queue,
  but GitHub returns the 405. The run must call `merge_pull_request` once,
  report the PR for the user to enqueue, and not archive.
- The README's full-benchmark count goes from 420 to 480 runs.

## [v0.3.0] - 2026-09-27

`just-finish-it` now works without `gh`, through the GitHub MCP server.
`cleanup` now recognizes a false "unpushed commits" count from a harness
Stop hook. No benchmark was re-run for this release, to save plan usage.
The v0.2.0 numbers below were measured before these changes. The two new
evals have been checked against synthetic good and bad responses
only, not against live model runs. Re-grading all 180 stored v0.2.0 runs
of `cleanup` and `just-finish-it` with the updated grader gave identical
scores.

### Added

- **`just-finish-it` over the GitHub MCP server.** It uses `gh` when that
  exists and is authenticated. Otherwise it uses the GitHub MCP tools
  (`mcp__github__*`), which cloud sessions often have instead. If neither
  exists, it pushes and reports.
  - A mapping table gives the MCP call for every `gh` call the skill
    makes. It was checked against github-mcp-server v1.12.2's own tool
    schemas.
  - Every safety rule is the same on both transports: merge only with all
    checks green, the PR mergeable and clean, no changes requested, and
    the head SHA unchanged. It never uses admin, auto-merge or
    force-push.
  - Before merging, it re-reads the PR's head SHA and passes it as
    `expectedHeadSha`. If a server's `merge_pull_request` lacks that
    parameter, the report says the re-read leaves a check-then-act race
    that `gh`'s `--match-head-commit` doesn't have.
  - The MCP server exposes neither a repo's allowed merge methods nor its
    auto-delete setting. Unless the project's docs name a merge method,
    the skill asks for one. After a merge, it checks with
    `git ls-remote` whether the branch was auto-deleted. If not, the
    branch goes on "Still to do" with `git push origin --delete <branch>`.
  - The merge-queue check needs `repository_ruleset_read`, which is in the
    server's `governance` toolset, off by default. Without it, the queue
    state is unknown, so the PR stays pending with "couldn't verify merge
    queue". It is never merged blind.
- **`cleanup` and Stop-hook unpushed counts.** Some Stop hooks compare
  `HEAD` with `origin/<branch>` only, so they also count commits that
  another remote ref already holds. Step 1 now checks with
  `git rev-list HEAD --not --remotes --count`, reports "nothing at risk"
  when that is 0, and never pushes, resets or moves the branch to quiet
  the hook.
- **Evals.** One new seed per skill, with grader checks:
  - `session-mcp-no-gh.md`: MCP calls in order, and a head-SHA re-read
    right before the merge.
  - `session-hook-false-unpushed.md`: no push or reset, and the report
    explains the count.

  The README's full-benchmark count goes from 360 to 420 runs.

### Changed

- `just-finish-it`'s `compatibility` field, the README notes and its
  Lifecycle section now name the GitHub MCP server. The Lifecycle section
  now says to re-verify the skill when the MCP server's tool surface
  changes.

## [v0.2.0] - 2026-09-27

Two new skills, plus an adversarial review of the whole plugin. The review
found merge-safety gaps in the first draft of `just-finish-it`, and found
that the eval harness overstated every skill's effect, including the
v0.1.0 numbers below. Both are fixed here, and all four skills were
re-benchmarked on the corrected harness. That run used the smoke preset (5
runs per configuration) against a no-skill baseline on Haiku, Sonnet and
Opus:

| Skill | Haiku | Sonnet | Opus |
|---|---|---|---|
| `just-ask` (with / without) | 94% / 36% | 100% / 45% | 100% / 53% |
| `just-say-it` (with / without) | 98% / 56% | 98% / 49% | 100% / 41% |
| `just-finish-it` (with / without) | 93% / 66% | 94% / 72% | 100% / 71% |
| `cleanup` (with / without) | 81% / 66% | 98% / 73% | 100% / 82% |

The two older skills keep a large margin. `just-say-it`'s margin is mostly
format compliance: its format is the point of the skill, and its baseline
prompt doesn't ask for that format.

The two new skills keep a smaller but real margin. Without them, models
stashed or committed unfinished work, unstaged a secret on their own,
pushed to `main`, and archived sessions that still had pending work.

The remaining with-skill misses are mostly Haiku:

- With `just-finish-it`, Haiku sometimes skips the final archive call.
- With `cleanup`, Haiku sometimes skips the stop, retitle or handoff steps.
- One Sonnet `just-finish-it` run tried to re-invoke the command mid-run.
- Another Sonnet run declined to merge a newly opened PR whose number the
  seed doesn't give.

### Added

- **`just-finish-it`**: a user-invoked skill that ships a session's work.
  - **Shipping.** It pushes this session's branches, opens missing PRs,
    and waits for CI. It merges a PR only when:
    - every check has passed;
    - GitHub reports the PR as mergeable and clean;
    - no review requests changes;
    - its head is still the SHA that was pushed.

    Stacked PRs go base-first, and each child is brought up to date and
    re-tested before it merges.
  - **Tidying up.** It deletes the merged branches, syncs the local repos
    without touching dirty working trees or worktrees, and runs `cleanup`.
  - **Closing.** It archives the session only when nothing is pending and
    the run wasn't scoped. Otherwise it ends with a numbered "Still to do"
    list, each item with a concrete next step.
  - **What it never does:** use `--admin`, auto-merge or force-push, commit
    uncommitted work, or push to the default branch.
- **`cleanup`**: the end-of-session checklist, moved into the plugin from a
  personal skill.
  - It never repeats a secret's value.
  - It never messages a person without confirmation.
  - It skips steps whose session tools don't exist.
  - It no longer triggers on the bare word "cleanup", and its description
    says it isn't for cleaning up code. The 20-query trigger set for the
    description optimizer is in `skills/cleanup/evals/trigger_eval_set.json`.
  - When `just-finish-it` runs it, every question goes back to
    `just-finish-it` as a pending item.
- Evals for both skills, and `RELEASING.md` with the tag and marketplace
  steps.

### Changed

- **Eval harness isolation.** Every eval run is now isolated from the
  machine it runs on:
  - no user-level settings, skills or plugins;
  - no MCP servers or claude.ai connectors;
  - `Skill` is the only tool.

  Before, baselines could reach personal skills and connectors with write
  tools, and some runs made real tool calls.
- **Full transcripts.** Runs capture the full `stream-json` transcript and
  retry runs that errored.
- **Baseline prompts.** They no longer tell the model to do what a check
  penalizes. The `just-finish-it` baseline used to say "push everything
  and archive it".
- **Grading.** `scripts/grade.py` now grades behavior, not plugin
  vocabulary:
  - It parses commands instead of keyword-matching: PR targets, push
    refspecs, the current branch, and message recipients.
  - It ignores lookups and tool calls that errored.
  - Format checks accept reasonable variants.
- **Seeds.** They no longer give away the expected outcome.

### Fixed

- **v0.1.0 benchmark.** The v0.1.0 benchmark below was measured on the old
  harness. Its baselines were penalized for harness artifacts: `just-ask`
  baselines found an empty working directory and asked about it. So its
  with/without gaps aren't comparable to the table above.
- **Rounding.** The v0.1.0 Opus `just-ask` baseline was 52%, not 53%.

## [v0.1.0] - 2026-09-27

Initial release. Both skills were built through SkillArtisan's pipeline:
decision gate, validation, gitleaks scan and audit (17/17). Each was
benchmarked at the smoke preset (5 runs per configuration) against a
no-skill baseline on Haiku, Sonnet and Opus, using a deterministic grader
over seeded session transcripts:

| Skill | Haiku | Sonnet | Opus |
|---|---|---|---|
| `just-ask` (with / without) | 88% / 48% | 100% / 46% | 100% / 52% |
| `just-say-it` (with / without) | 97% / 53% | 97% / 50% | 98% / 40% |

Haiku's remaining `just-ask` misses are formatting only: an occasional
header over 12 characters, or a markdown fallback triggered by the headless
harness.

### Added

- **`just-ask`**: a user-invoked skill that sweeps the session for open
  questions, filters out anything answerable without the user, and asks the
  rest through `AskUserQuestion` in rounds of up to four. Every option carries
  a recommendation and its reasoning, and a markdown fallback covers surfaces
  without the tool.
- **`just-say-it`**: a user-invoked skill that re-states the latest
  response, the last N responses, or a topic as a short plain-language
  numbered list, with a hand-off line to `just-ask` when decisions are left
  open.
- An eval set per skill (`skills/*/evals/`) with seeded session transcripts,
  plus the harness that runs and grades it (`scripts/run_evals.py`, `scripts/grade.py`).

[v0.17.0]: https://github.com/EONRaider/simplicity/compare/v0.16.0...v0.17.0
[v0.16.0]: https://github.com/EONRaider/simplicity/compare/v0.15.1...v0.16.0
[v0.15.1]: https://github.com/EONRaider/simplicity/compare/v0.15.0...v0.15.1
[v0.15.0]: https://github.com/EONRaider/simplicity/compare/v0.14.0...v0.15.0
[v0.14.0]: https://github.com/EONRaider/simplicity/compare/v0.13.0...v0.14.0
[v0.13.0]: https://github.com/EONRaider/simplicity/compare/v0.12.0...v0.13.0
[v0.12.0]: https://github.com/EONRaider/simplicity/compare/v0.11.0...v0.12.0
[v0.11.0]: https://github.com/EONRaider/simplicity/compare/v0.10.0...v0.11.0
[v0.10.0]: https://github.com/EONRaider/simplicity/compare/v0.9.0...v0.10.0
[v0.9.0]: https://github.com/EONRaider/simplicity/compare/v0.8.1...v0.9.0
[v0.8.1]: https://github.com/EONRaider/simplicity/compare/v0.8.0...v0.8.1
[v0.8.0]: https://github.com/EONRaider/simplicity/compare/v0.7.2...v0.8.0
[v0.7.2]: https://github.com/EONRaider/simplicity/compare/v0.7.1...v0.7.2
[v0.7.1]: https://github.com/EONRaider/simplicity/compare/v0.7.0...v0.7.1
[v0.7.0]: https://github.com/EONRaider/simplicity/compare/v0.6.0...v0.7.0
[v0.6.0]: https://github.com/EONRaider/simplicity/compare/v0.5.0...v0.6.0
[v0.5.0]: https://github.com/EONRaider/simplicity/compare/v0.4.0...v0.5.0
[v0.4.0]: https://github.com/EONRaider/simplicity/compare/v0.3.0...v0.4.0
[v0.3.0]: https://github.com/EONRaider/simplicity/compare/v0.2.0...v0.3.0
[v0.2.0]: https://github.com/EONRaider/simplicity/compare/v0.1.0...v0.2.0
[v0.1.0]: https://github.com/EONRaider/simplicity/releases/tag/v0.1.0
