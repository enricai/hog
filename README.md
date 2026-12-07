# hog

A Claude Code plugin that goes whole hog on one task: plan, verify, build, review, rebase and ship, without you in the loop. It doesn't ship until it's sure. It plans in its own git worktree and won't execute until every root cause and solution is at 90%+ confidence. Then it executes, double-checks itself until a review finds nothing above low severity, rebases onto main, and opens a PR.

## Why "hog"?

The name comes from the idiom **"go whole hog"** (in British English, "go *the* whole hog"). It means to do something completely and thoroughly, all the way to the end, without holding back or doing half the job. For example: *"She didn't just repaint the kitchen, she went whole hog: new cabinets, new floors, new lighting."*

It's an American expression from the 1820s. Dictionaries date its first known use to the mid-1820s, and one early recorded use is from 1828, when supporters of Andrew Jackson were called "whole hog" Jacksonites. Nobody knows for certain where it comes from. Popular theories include butchers selling the whole animal rather than just the choice cuts, and a 1779 poem by William Cowper, but none of them has been proven.

That's what this plugin does with a task. It doesn't stop at a first draft. It goes the whole hog: plans, proves it understands the problem, builds, reviews its own work until it's clean, rebases, and opens the PR. (And no, it's not a "resource hog". As soon as a loop stops making progress, it stops and asks you, so a run never spins forever.)

## What it does

You give it a task. It runs this loop on its own:

1. **Plan (plan mode).** It appends *"Execute in your own git worktree please"* and *"Always fix the root cause. Never fix the symptom or create band aids for fixes or fix issue using defensive coding (unless the user specified it)."* to the task. Claude enters its own worktree (`EnterWorktree`, under `.claude/worktrees/`), investigates, and writes a plan. If the task names an existing branch, worktree or PR as the place to do the work, the work goes there instead; see [Working on an existing branch, worktree or PR](#working-on-an-existing-branch-worktree-or-pr).
2. **Confidence gate.** It asks *"How confident are you about each of the root causes/gaps and the root solutions? Give me a confidence matrix with percentages please."* and reminds it: *"Remember: always fix the root cause. Never fix the symptom or create band aids for fixes or fix issue using defensive coding (unless the user specified it)."*
3. **If any dimension is below 90%,** it asks Claude to *"do research online, investigate, read code, create temp scripts, etc. in order to bring all confidence dimensions to 90%. Don't actually execute any changes from the plan yet."* Then it repeats step 2, for as long as the confidence keeps climbing (see [When a loop stops making progress](#when-a-loop-stops-making-progress)).
   Steps 2 and 3 run **outside** plan mode, because checks sometimes need a test script or snippet. Claude can create new temp files. Editing or overwriting existing project files is blocked, which enforces "don't execute any changes from the plan yet". Temp files Claude creates outside `.hog-scratch/` are tracked, and Claude is told to delete them before executing and again before committing.
4. **When every dimension is at 90% or above,** Claude updates the plan and executes it in the worktree.
5. **Review (plan mode).** It asks Claude to double check its changes *"to make sure everything is 100% correct, 100% complete and in 100% compliance with this repo"*. The wording gets firmer with each round. There's no fixed number of rounds: the double checks continue for as long as they keep making progress, and hog pauses to ask you only once they stop getting better (see [When a loop stops making progress](#when-a-loop-stops-making-progress)).
6. **If the review finds changes,** each one is rated high, medium or low:
   - **Any high or medium item:** Claude applies the changes and step 5 runs again.
   - **Only low items** (nits that don't affect correctness, completeness or compliance, like wording or comment typos): Claude applies them once and the run moves on, with no further double check. If one of those fixes turns out to need more than a small, safe edit, Claude flags it and it gets double-checked again.
   - **Nothing:** the review is clean and the run moves on.
7. **When the review is clean (or only had low items),** Claude runs the full test suite first if you passed `--full-tests` (see below), then commits. (With `--no-pr`, it stops here instead: it deletes temp files, leaves the changes uncommitted in the worktree, and summarizes them.) Before creating the PR, it rebases onto the latest `origin/main` (or the repo's default branch). If there are conflicts, it's told: *"Rebase this branch onto main, preserving the features/changes/fixes from both branches."* It re-runs the checks for the code the conflicts touched, then pushes the branch and opens a PR (`gh pr create`) that says how each conflict was resolved. Finally it cleans up after itself: it stops any background processes it started, confirms everything is pushed, leaves and removes the worktree (with its `.hog-scratch/` and temp files), and deletes the run's saved state. Only the branch and the PR remain. If a conflict can't be resolved without dropping one side's work, Claude aborts the rebase, pushes nothing, and the loop pauses for you. When the task named an existing branch or PR, this step differs: hog doesn't rebase onto main or force-push. It pulls the branch's new commits instead, then comments on the existing PR rather than opening a new one, and keeps any worktree that was already there (see [Working on an existing branch, worktree or PR](#working-on-an-existing-branch-worktree-or-pr)).

**Optional full test suite (`--full-tests`, off by default).** After the review comes back clean, and before committing, pushing and opening the PR, Claude runs the repo's full test suite and waits for it. It changes no files during that step. If anything fails, Claude fixes the root cause (without weakening or skipping tests), the changes go through review again, and the full suite runs again. It pauses if the number of failures stops going down. If the rebase before the PR brings in new commits from main, the full suite runs again before pushing. CI is still never waited on. With `--no-pr`, the full suite runs before the wrap-up instead.

Every step that creates or executes a plan also gets: *"Don't wait for the full suite to pass as any part of validation. In the same vein, don't wait for CI to complete as part of any validation."* That covers the plan, research, execute, every review wording, the fix step, and the checks after a rebase. The publish step is also told not to wait for CI after opening the PR.

### When a loop stops making progress

Research, the double checks and the full-suite fixes all repeat until the work is good enough. None of them has a fixed number of rounds. Instead, hog scores every round by how far it still is from done:

| Loop | Score (lower is better, 0 = done) |
|---|---|
| Research | Confidence points still missing: each dimension's shortfall below 90%, added up |
| Double checks | Open issues, weighted by severity: high = 3, medium = 1 (low items never trigger another double check) |
| Full-suite fixes | Failing tests |

A loop keeps going as long as it keeps reaching a new best score. If `HOG_PATIENCE` rounds in a row (3 by default) never beat the best earlier round by at least 1, the loop has stalled: more of the same won't help, so hog pauses and asks you. Comparing against the best round so far, not just the previous one, means one noisy round neither stops a loop that's converging nor keeps one alive that isn't.

This can't run forever: scores never go below 0, every new best is at least 1 lower, and at most `HOG_PATIENCE` rounds can pass without one.

When a loop stalls, hog shows its score history (for example `5 → 3 → 3 → 4 → 3`) and what's still open. Fix the remaining issues yourself or decide how they should be handled, then run `/hog:resume` (see [If a run pauses](#if-a-run-pauses)). The loop then starts over with a fresh history.

## Install

From your shell:

```bash
claude plugin marketplace add enricai/hog
claude plugin install hog@enricai
```

Or inside a Claude Code session:

```
/plugin marketplace add enricai/hog
/plugin install hog@enricai
```

To get updates later, run both commands, then restart Claude Code so the new hooks and skills load:

```bash
claude plugin marketplace update enricai
claude plugin update hog@enricai
```

To try it without installing, clone the repo and load the plugin for one session:

```bash
git clone https://github.com/enricai/hog.git
claude --plugin-dir ./hog/plugins/hog
```

**Requirements:** `python3` on your PATH (on Windows, make sure the `python3` command exists), `git`, and a signed-in `gh` CLI for the PR step. Run it inside a git repo that has at least one commit and an `origin` remote.

## Use

### In a Claude Code session

```
/hog:run Fix the race condition in the job scheduler that drops retries under load
```

| Command | What it does |
|---|---|
| `/hog:run <task>` | Runs the full loop, ending with a PR |
| `/hog:run --no-pr <task>` | Same loop, but stops after a clean review: nothing is committed, pushed or opened as a PR. The changes are left in the worktree, and Claude summarizes them. |
| `/hog:run --full-tests <task>` | Same loop, plus a full test-suite run (waited for) after the clean review, before commit/push/PR |
| `/hog:run --no-pr --full-tests <task>` | Both options; they can come in either order, before the task |
| `/hog:clean` | Lists this repo's hog runs and their status |
| `/hog:clean <session-id>` | Cleans up one run: worktree, scratch files and saved state. Branch and PR are kept |
| `/hog:clean --all` | Cleans up every run that isn't live (interrupted, cancelled, paused or abandoned) |
| `/hog:clean ... --force` | Also discards unsaved work, and cleans runs that look live |
| `/hog:resume [guidance]` | Continues after a pause. Fix what the pause asked you to fix first (see [If a run pauses](#if-a-run-pauses)) |
| `/hog:resume --force` | Take over a run that still looks active in another session (after a crash) |
| `/hog:cancel` | Stops the loop where it is. Nothing further is committed or pushed; the worktree stays until `/hog:clean` |

### From the command line (`claude -p`)

The same skills work headlessly. Nobody is there to answer permission prompts, so pick a permission mode:

```bash
claude -p "/hog:run Fix the race condition in the job scheduler" \
  --permission-mode auto --permission-prompts none
```

To opt out of committing, pushing and the PR, use either form:

```bash
claude -p "/hog:run --no-pr Fix the race condition in the job scheduler" --permission-mode auto --permission-prompts none
HOG_NO_PR=1 claude -p "/hog:run Fix the race condition in the job scheduler" --permission-mode auto --permission-prompts none
```

To run the full test suite before commit/push/PR, use either form:

```bash
claude -p "/hog:run --full-tests Fix the race condition in the job scheduler" --permission-mode auto --permission-prompts none
HOG_FULL_TESTS=1 claude -p "/hog:run Fix the race condition in the job scheduler" --permission-mode auto --permission-prompts none
```

If a headless run pauses (a loop stopped making progress, an unresolvable rebase conflict, or Claude needs input), the process exits. Fix what it reported, then resume that same session by ID:

```bash
sid=$(claude -p "/hog:run <task>" --permission-mode auto --permission-prompts none --output-format json | jq -r .session_id)
claude -p "/hog:resume <optional guidance>" --resume "$sid" --permission-mode auto --permission-prompts none
```

Notes for headless runs:
- `--bare` skips installed plugins. If you use it, add `--plugin-dir /path/to/hog/plugins/hog`.
- If auto mode's classifier refuses a step (for example the push or the PR), allow those commands explicitly: `--allowedTools "Bash(git push *),Bash(gh pr create *)"`.
- Cleanup works the same headless: a run that ends with a PR removes its own worktree. With `--no-pr`, the worktree stays, because that's where your changes are, until you run `/hog:clean`.

### If a run pauses

A run pauses when Claude is blocked on something only you can decide or fix (it ends its reply with `HOG_BLOCKED`), when a loop stops making progress, or when Claude keeps leaving out the status line the loop needs. The pause message says what's wrong and what you need to do.

**To unblock it: fix the issue, then run `/hog:resume`.** While a run is paused, nothing happens on its own, and typing anything else just talks to Claude without restarting the loop. You can add guidance after the command, for example `/hog:resume use the v2 API instead`. Headless: `claude -p "/hog:resume" --resume <session-id> ...`. To give up instead, run `/hog:cancel`.

### If a run gets interrupted

Pressing Esc, a crash, a killed process or a closed terminal doesn't lose the run. Hog's state is saved on disk after every step, and the plan is kept in `.hog-scratch/plan.md` in the worktree. Run `/hog:resume` to pick up at the step that was running.

**Same session** (the conversation is still there):

```bash
claude --continue                                   # or: claude --resume <session-id>
> /hog:resume
```

**Headless:**

```bash
claude -p "/hog:resume" --continue --permission-mode auto --permission-prompts none
claude -p "/hog:resume" --resume <session-id> --permission-mode auto --permission-prompts none
```

**New session** (the old one is gone, or `--resume` started a copy). Start Claude Code in the same repo and run `/hog:resume`, or `claude -p "/hog:resume" ...`. Hog finds the most recent unfinished run started from that repo or its worktree and moves it into the new session. Claude then re-enters the worktree and rebuilds context from the saved plan and `git status`/`git diff`.

If that run still looks active in another session (it was updated in the last 30 minutes), hog won't take it over automatically, because two sessions working in one worktree would collide. It tells you which session has the run. If that session crashed or you closed it, run `/hog:resume --force` to take the run over.

When resuming, Claude is told the step may have been cut off halfway, so it checks what's already done before continuing rather than starting the step over. `/hog:cancel` works the same way, including on a run left behind by a dead session (add `--force` if that run still looks active).

### Working on an existing branch, worktree or PR

If the task names where the work should go, hog does it there and doesn't create a new branch, worktree or PR:

```
/hog:run Address the review comments on https://github.com/acme/app/pull/42
/hog:run On branch feature/billing-export, add CSV export for invoices
```

| The task names | Where the work happens |
|---|---|
| Nothing | A new worktree on a new branch from the default branch (the usual flow) |
| A worktree, or a branch that's already checked out in one (the main checkout included) | That worktree |
| A branch with no worktree | A new worktree under `.claude/worktrees/`, checked out on that existing branch (local, or created to track `origin/<branch>`) |
| A PR | Its head branch, in the worktree it's checked out in, or in a new worktree on it as above. A PR from a fork is checked out with `gh pr checkout`. A merged or closed PR makes the run pause and ask |

Claude reports what it picked with a `HOG_TARGET: {"branch": ..., "pr": ..., "worktree_existed": ...}` line at the end of the plan step, and the rest of the run follows it:

- **Publish:** the branch may be shared, so hog never rebases it onto main and never force-pushes. It commits only the run's own changes (the worktree's `git status` from before the run is saved in the plan, so changes that were already there aren't swept in). It then runs `git pull --rebase --autostash` to pick up anything pushed meanwhile, using the same conflict rules as the usual rebase, and pushes with a plain `git push` to the branch's own remote. If the push is rejected, the run pauses.
- **The PR:** for an existing PR, hog doesn't open another one or change its title or description. It adds a comment summarizing the run and reports that PR. For a branch, it first checks for an open PR on it (`gh pr list --head`), and only opens a new PR if there isn't one.
- **Cleanup:** a worktree hog created for an existing branch is removed as usual, and the branch is kept. A worktree that was already there before the run is never removed, by the run's own cleanup or by `/hog:clean`. Only the run's scratch files and saved state are removed.

### One run per session

Each session drives one hog run at a time. If you start `/hog:run` again in a session that still has an unfinished run, the old run is stopped and kept as a separate record, with its worktree left in place. You're told the record's ID, and `/hog:clean <that-id>` removes it.

### Cleaning up

A run that finishes with a PR cleans up after itself, leaving only the branch and the PR. Everything else needs `/hog:clean`:

| Situation | What's left behind | What to do |
|---|---|---|
| Finished with a PR | Nothing but the branch and the PR | Nothing |
| Finished in a worktree that already existed | That worktree, which hog never removes | Nothing |
| Finished with `--no-pr` | The worktree, because it holds your uncommitted changes | Commit or copy the changes, then `/hog:clean <session-id>` |
| Cancelled, interrupted and not resumed, or abandoned | The worktree and the run's saved state | `/hog:clean <session-id>` or `/hog:clean --all` |
| The worktree couldn't be removed at the end | The worktree | `/hog:clean <session-id>` (the end-of-run message names the ID) |

Run `/hog:clean` with no arguments to see every hog run for the repo, with its session ID, status, task and worktree. Headless: `claude -p "/hog:clean --all" --permission-mode auto --permission-prompts none`.

Safety rules:
- **Unsaved work is never silently discarded.** If a worktree has uncommitted changes, or commits that aren't on the remote, it's left alone and reported. Use `--force` to discard it anyway.
- **Live runs are left alone.** A run another session updated in the last 30 minutes counts as live, so it's skipped unless you add `--force`. The window is set by `HOG_ABANDONED_AFTER_MINUTES`.
- **Worktrees hog didn't create are kept.** If the run worked in a worktree that already existed, `/hog:clean` only removes the run's `.hog-scratch/` folder and saved state from it.
- **Branches and PRs are protected.** Hog removes only the worktree *folder* (`git worktree remove`), never the branch. While it's cleaning, a hook blocks branch deletion (`git branch -d/-D`, `git push --delete`), `gh pr close`, and `ExitWorktree` with `action: "remove"`, because Claude Code's own worktree removal also deletes the branch.
- **A `--no-pr` worktree on exit.** If you close Claude Code while a `--no-pr` run's worktree is still open, Claude Code asks whether to keep or remove it. Choose **keep**: removing deletes the worktree's changes and its branch.

### Running hands-off interactively

The loop never needs you, but Claude Code's own permission prompts still do. Two options:

- **Auto mode (simplest):** `claude --permission-mode auto`. A safety classifier reviews each action instead of asking you.
- **acceptEdits plus allow rules:** `claude --permission-mode acceptEdits` auto-approves file edits in your working directory. Other Bash commands (tests, lint, `git`, `gh`) still prompt, so approve each with "don't ask again" once, or add them under `/permissions`.

Start the loop in your normal mode, not in plan mode. If the session is in plan mode when a step needs to write, the loop asks Claude to leave it, and that exit needs your approval.

Tip: add `.claude/worktrees/` to `.gitignore` so worktrees don't show up as untracked files in your main checkout.

## How it works

The loop runs on three hooks in `hooks/hooks.json`, all handled by `scripts/hog.py`. State is kept in one JSON file per session.

- **UserPromptSubmit.** Watches for `/hog:run`, `/hog:resume`, `/hog:cancel` and `/hog:clean`. `run` creates the state, so the step rules apply from the very first plan turn. `resume` re-sends the current step's instructions.
- **Stop.** When Claude finishes a reply, the hook reads the status line it ends with (it must be on a line of its own, so a passing mention doesn't count), for example `HOG_CONFIDENCE: {...}` or `HOG_REVIEW: {"changes_needed": false}`. The plan step can also report an existing branch, PR or worktree to work in (`HOG_TARGET: {...}`), which changes the publish and cleanup instructions. It works out the next step and hands Claude the next prompt as hook feedback. The hook compares the percentages itself, so the 90% gate doesn't rely on Claude judging its own numbers.
- **PreToolUse.** Enforces each step's rules:
  - **Plan and review (plan mode):** no file changes except in `.hog-scratch/`.
  - **Confidence and research (outside plan mode):** new temp files are allowed, but existing project files can't be edited or overwritten.
  - **Full test suite (`--full-tests`):** runs and reports only; project files can't be changed until the fix step.
  - **Every step before publish:** `git commit`, `git push` and `gh pr create` are blocked. With `--no-pr` there is no publish step, so they stay blocked for the whole run. (Rebasing, conflict fixes and force-with-lease pushes all happen in the publish step, where they're allowed.)

When the worktree comes from `EnterWorktree`, Claude Code's own worktree isolation also blocks edits to your main checkout.

**Why it doesn't switch on Claude Code's built-in plan mode:** Claude can enter plan mode by itself (`EnterPlanMode`), but leaving it (`ExitPlanMode`) is an approval that Claude Code reserves for you. Claude Code re-checks a hook's approval of that tool, and it isn't confirmed that a hook can skip your click. If it can't, every planning and review step would stop and wait for you. So the plugin enforces the rules itself: no file changes during planning and review, no changes to existing files during the confidence and research steps, and no commits before publish. Your session stays in its normal permission mode the whole time.

## Limits and settings (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `HOG_CONFIDENCE_THRESHOLD` | 90 | Minimum % for every dimension |
| `HOG_PATIENCE` | 3 | How many rounds in a row research, the double checks or the full-suite fixes may go without a new best score before hog decides the loop has stalled and pauses (see [When a loop stops making progress](#when-a-loop-stops-making-progress)) |
| `HOG_NO_PR` | unset | `1` makes every run behave like `--no-pr` |
| `HOG_FULL_TESTS` | unset | `1` makes every run behave like `--full-tests` |
| `HOG_ABANDONED_AFTER_MINUTES` | 30 | How long a run must sit untouched before `/hog:clean` treats it as abandoned rather than live |
| `HOG_STOP_MODE` | `context` | Set to `block` on older Claude Code versions whose Stop hooks don't support `additionalContext` |
| `CLAUDE_CODE_STOP_HOOK_BLOCK_CAP` | 8 (Claude Code's own setting) | Max hook continuations in a row with no tool call in between. The loop normally stays well under it. If it's ever hit, run `/hog:resume`. |

The loop pauses instead of running forever. It pauses when a loop stops making progress, when Claude still leaves out the status line after two reminders, or when Claude ends with `HOG_BLOCKED` because it needs your input. To unblock it, fix the issue, then run `/hog:resume` (see [If a run pauses](#if-a-run-pauses)). A paused run keeps the restrictions of the step it paused in and doesn't commit or push anything more until you resume it. If Claude ends a reply while a background job (like a long test run) is still going, the loop waits rather than nagging, and picks up when Claude Code resumes the turn.

## Caveats

- The percentages are Claude grading itself. Each research round makes it gather and cite evidence, but a reading of 90% doesn't guarantee the work is right. Look at the PR before merging.
- Bash can still write files during the steps before execution (for example `sed -i`). The hook blocks the edit tools and git publishing, not every shell command.
- Long runs use a lot of tokens. A loop that stops making progress pauses instead of running on, which keeps the cost bounded.
- The scores the progress check uses come from Claude's own reports (its issue counts and confidence percentages), the same as the confidence gate.

## Repository layout

```
.claude-plugin/marketplace.json    # makes this repo a plugin marketplace named "enricai"
plugins/hog/
  .claude-plugin/plugin.json       # the plugin manifest
  skills/run|resume|cancel|clean/  # /hog:run, /hog:resume, /hog:cancel, /hog:clean
  hooks/hooks.json                 # wires the three hooks
  scripts/hog.py                   # the state machine
```

Before publishing a change, run `claude plugin validate .`.
