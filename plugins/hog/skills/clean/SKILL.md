---
name: clean
description: Clean up hog runs that were interrupted, cancelled or abandoned. Removes their worktrees, scratch files and saved state, and keeps the branch and PR.
argument-hint: [session-id ... | --all] [--force]
disable-model-invocation: true
---
Clean up hog runs for this repository. The hog hook adds the list of runs and step-by-step instructions to this message: follow them exactly.

Arguments given: $ARGUMENTS

Ground rules:
- Never delete a run's branch (local or remote) and never close its PR.
- Don't remove a worktree that holds uncommitted or unpushed work unless `--force` was given; report it instead.
- If no hog instructions were added to this message, tell the user there are no hog runs recorded for this repo.
