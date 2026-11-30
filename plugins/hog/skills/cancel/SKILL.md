---
name: cancel
description: Stop the running hog loop in this session without committing anything.
disable-model-invocation: true
---
Hog is cancelled. Stop the automated loop. Don't commit, push or open a PR unless the user asks. Briefly summarize where things stand: the worktree path, what has been changed so far, and what's left. Tell the user the worktree is still there, and that `/hog:clean` removes it (and the run's saved state) once they no longer need it; the branch and any PR are kept.
