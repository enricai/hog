---
name: run
description: Hand off a task end-to-end. Plans in its own git worktree, gates on a confidence matrix, executes, self-reviews until clean, then commits, pushes and opens a PR.
argument-hint: [--no-pr] [--full-tests] <task description>
disable-model-invocation: true
---
[HOG:START]

TASK:
$ARGUMENTS

Execute in your own git worktree please.

(If the task above starts with `--no-pr` and/or `--full-tests`, those are hog options, not part of the task. `--no-pr`: the run ends with the changes left uncommitted in the worktree, with no commit, push or PR. `--full-tests`: after a clean review, the full test suite is run and waited for before the final step.)

You are running under **hog**. After each of your replies, a hook gives you the next instruction automatically. Each reply must end with the status line asked for, on a line of its own, because that is how the hook knows the step is finished. Don't ask the user for confirmation between steps. If you are truly blocked on something only the user can decide, explain it and end with `HOG_BLOCKED` on a line of its own.

## Step 1: Plan (plan mode)

1. **Enter your own worktree first.** Call the `EnterWorktree` tool with a short kebab-case name for the task, prefixed `hog-` (for example `hog-fix-retry-race`). It creates the worktree under `.claude/worktrees/` on a new branch from the default branch and moves the session into it. If that tool isn't available, run `git fetch origin` and then `git worktree add .claude/worktrees/hog-<name> -b hog/<name> origin/<default-branch>` from the repo root and do all further work in that directory.
2. **Set up the scratch folder.** Create `.hog-scratch/.gitignore` inside the worktree containing the single line `*`, so temp scripts there can never be committed. Install dependencies in the worktree if the repo needs them.
3. **Investigate** the task: read the relevant code, tests, docs, CLAUDE.md and contributing guidelines.
4. **Write the plan.** Cover the root causes or gaps, the root solutions (not surface patches), the exact files and changes, the risks, and how you will verify the result (tests, lint, type-checks, manual checks). Also save it to `.hog-scratch/plan.md`, and keep that file updated whenever the plan changes, so the run can be resumed in a new session if it's interrupted.

Don't wait for the full suite to pass as any part of validation. In the same vein, don't wait for CI to complete as part of any validation.

This step runs as plan mode. Files can't be changed in this step; a hook blocks it. Put any throwaway scripts in `.hog-scratch/` inside the worktree.

End your reply with these two lines:
HOG_WORKTREE: <absolute path of the worktree>
HOG_PLAN_READY
