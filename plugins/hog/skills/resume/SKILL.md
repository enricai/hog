---
name: resume
description: Resume a paused or interrupted hog run, in this session or a new one (after a crash, Ctrl+C or closed terminal).
argument-hint: [--force] [answer or extra guidance]
disable-model-invocation: true
---
Resume hog from the step where it paused. The hog hook adds that step's instructions to this message. If the run paused because it was blocked, the user may have fixed the problem themselves before resuming, so check the worktree for that. Take this extra guidance from the user into account, if there is any:

$ARGUMENTS

Carry on with that step and end your reply with the status line it asks for, on a line of its own. The step may have been interrupted partway through, so check what's already done (git status/diff/log in the worktree, `.hog-scratch/plan.md`) before redoing anything.

If no hog instructions were added to this message, there is no paused or running hog run in this session (it finished, was cancelled, or never started). In that case, tell the user that, and say they can start a new run with `/hog:run <task>`.
