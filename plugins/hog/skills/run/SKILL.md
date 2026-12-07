---
name: run
description: Hand off a task end-to-end. Plans in its own git worktree, gates on a confidence matrix, executes, self-reviews until clean, then commits, pushes and opens a PR.
argument-hint: [--no-pr] [--full-tests] <task description>
disable-model-invocation: true
---
[HOG:START]

TASK:
$ARGUMENTS

Execute in your own git worktree please. If the task names an existing branch, worktree or PR as the place to do the work, do the work there instead (see step 1).

Always fix the root cause. Never fix the symptom or create band aids for fixes or fix issue using defensive coding (unless the user specified it).

(If the task above starts with `--no-pr` and/or `--full-tests`, those are hog options, not part of the task. `--no-pr`: the run ends with the changes left uncommitted in the worktree, with no commit, push or PR. `--full-tests`: after a clean review, the full test suite is run and waited for before the final step.)

You are running under **hog**. After each of your replies, a hook gives you the next instruction automatically. Each reply must end with the status line asked for, on a line of its own, because that is how the hook knows the step is finished. Don't ask the user for confirmation between steps. If you are truly blocked on something only the user can decide or fix, explain what's blocking you, say exactly what the user needs to do to fix it, tell them to run `/hog:resume` once it's fixed (optionally followed by guidance), and end with `HOG_BLOCKED` on a line of its own. Do the same whenever a step below says to end with `HOG_BLOCKED`.

## Step 1: Plan (plan mode)

1. **Pick the worktree first.** Check whether the task names an existing branch, worktree or pull request as the place to do the work (a PR URL or number, a branch name, a worktree path). Only an explicit reference counts.
   - **Nothing named:** call the `EnterWorktree` tool with a short kebab-case name for the task, prefixed `hog-` (for example `hog-fix-retry-race`). It creates the worktree under `.claude/worktrees/` on a new branch from the default branch and moves the session into it. If that tool isn't available, run `git fetch origin` and then `git worktree add .claude/worktrees/hog-<name> -b hog/<name> origin/<default-branch>` from the repo root and do all further work in that directory.
   - **A PR is named:** run `gh pr view <number or url> --json number,url,state,headRefName,isCrossRepository,maintainerCanModify`. If it's merged or closed, stop with `HOG_BLOCKED` as described above (say what the user needs to do, then `/hog:resume`). Otherwise the work goes on its head branch and into that PR: no new branch, no new PR.
   - **A worktree is named, or the branch (or the PR's head branch) is already checked out in one** (check `git worktree list --porcelain`, which includes the main checkout): do the work in that worktree. Call `EnterWorktree` with `path` set to it; if that's refused, work there with absolute paths. Don't create another worktree or branch.
   - **A branch is named that isn't checked out in any worktree:** still create a worktree, but on that existing branch, not a new one: `git fetch origin`, then `git worktree add .claude/worktrees/hog-<name> <branch>` (this also works when the branch only exists on origin). For a PR from a fork (`isCrossRepository` true): `git worktree add --detach .claude/worktrees/hog-<name>`, then run `gh pr checkout <number>` inside it. Then call `EnterWorktree` with `path` set to the new worktree. If the local branch is behind its upstream, fast-forward it (`git merge --ff-only @{u}`).
   - If a reference is genuinely ambiguous (for example several branches or PRs match), stop with `HOG_BLOCKED` as described above (say what the user needs to do, then `/hog:resume`).

   When the work goes on an existing branch, save the worktree's `git status --porcelain` from before you changed anything to `.hog-scratch/plan.md`, so changes that were already there are never taken for this run's. Hog then pulls and pushes that branch without rebasing it onto main or force-pushing, comments on the existing PR instead of opening a new one, and never removes a worktree that was already there.
2. **Set up the scratch folder.** Create `.hog-scratch/.gitignore` inside the worktree containing the single line `*`, so temp scripts there can never be committed. Install dependencies in the worktree if the repo needs them.
3. **Investigate** the task: read the relevant code, tests, docs, CLAUDE.md and contributing guidelines.
4. **Write the plan.** Cover the root causes or gaps, the root solutions (not surface patches), the exact files and changes, the risks, and how you will verify the result (tests, lint, type-checks, manual checks). Also save it to `.hog-scratch/plan.md`, and keep that file updated whenever the plan changes, so the run can be resumed in a new session if it's interrupted.

Don't wait for the full suite to pass as any part of validation. In the same vein, don't wait for CI to complete as part of any validation.

This step runs as plan mode. Files can't be changed in this step; a hook blocks it. Put any throwaway scripts in `.hog-scratch/` inside the worktree.

End your reply with these lines. Include the `HOG_TARGET` line only when the work goes on an existing branch; `worktree_existed` is true only when you reused a worktree that was already there, and false when you created it:
HOG_TARGET: {"branch": "<branch>", "pr": "<PR url, or null>", "worktree_existed": true|false}
HOG_WORKTREE: <absolute path of the worktree>
HOG_PLAN_READY
