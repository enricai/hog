#!/usr/bin/env python3
"""
Hog state machine for Claude Code.

Wired up as three hooks (see ../hooks/hooks.json):
  hog.py prompt    -> UserPromptSubmit: starts / resumes / cancels a run
  hog.py pretool   -> PreToolUse: enforces each step's file and git rules
  hog.py stop      -> Stop: reads Claude's status line and hands it the next step

Flow (one state file per session):

  plan ─▶ confidence ──all ≥ threshold──▶ execute ─▶ review ◀─────────────┐
            ▲   │ any below                           │ medium/high items │
            │   ▼                                     ├──▶ fix ───────────┘
          research                                    │   (stopped converging: pause and ask the user)
                                                      ├──▶ low items only: fix once, no re-review ─┐
                                                      ▼ clean                                     │
                                                      ◀───────────────────────────────────────────┘
                               [--full-tests] fulltest ── fails ──▶ fix ─▶ review ...
                                                      ▼ passes / not enabled
                  publish (commit, rebase, push, PR) ─▶ cleanup ─▶ done      (--no-pr: wrapup ─▶ done)

If the task names an existing branch, worktree or PR, the plan step works there and reports it with a
HOG_TARGET line (st["target"]). Publish then pulls and pushes that branch (no rebase onto main, no force
push) and comments on the existing PR instead of opening one, and cleanup never removes a worktree that
was already there before the run.

The loops that repeat until something is good enough (research, the double checks, full-suite fixes) aren't
capped at a number of rounds. Each report gets a "distance from done" score (see the *_score functions), and
a loop pauses for the user only when it stops converging: when the last PATIENCE reports never beat the best
earlier one by at least MIN_DELTA. Scores are never negative and every new best drops by at least MIN_DELTA,
so a loop ends (done or paused) within (first score / MIN_DELTA + 1) * PATIENCE + 1 rounds.
"""
import json
import os
import random
import re
import sys
import time

# ---------------------------------------------------------------- settings
THRESHOLD = int(os.environ.get("HOG_CONFIDENCE_THRESHOLD", "90"))
# Convergence gate: a loop is stalled when this many reports in a row bring no new best score.
PATIENCE = max(1, int(os.environ.get("HOG_PATIENCE", "3")))
MIN_DELTA = 1  # a new best must beat the old one by at least this much (1 item, or 1 confidence point)
# Review score weights: a high item counts as several mediums. Low items never trigger another double
# check (a low-only review ends the loop), so they don't count.
SEVERITY_WEIGHT = {"high": 3, "medium": 1, "low": 0}
MAX_NAGS = 2  # times we re-ask for a missing status line before pausing
# "context" = Stop hook feedback (recommended by the docs); "block" = older decision/reason form.
STOP_MODE = os.environ.get("HOG_STOP_MODE", "context")

# Steps 1 and 7 run as plan mode: no file changes except the scratch folder.
PLAN_MODE_PHASES = {"plan", "review"}
# Steps 3-5 run outside plan mode: new temp scripts/snippets are fine, but no plan changes
# (editing or overwriting existing project files is blocked).
PRE_EXECUTION_PHASES = {"confidence", "research"}
READ_ONLY_PHASES = PLAN_MODE_PHASES | PRE_EXECUTION_PHASES
WRITE_PHASES = {"confidence", "research", "execute", "fix", "fulltest", "publish", "wrapup", "cleanup"}  # need more than plan mode allows
ACTIVE_PHASES = READ_ONLY_PHASES | {"execute", "fix", "fulltest", "publish", "wrapup", "cleanup"}
RESUMABLE_PHASES = ACTIVE_PHASES | {"paused"}

# The user types these (plugin skills are namespaced as /<plugin>:<skill>).
CMD_RE = re.compile(r"^\s*/hog:(run|resume|cancel|clean)\b(.*)", re.S)
# A run whose state hasn't changed for this long is treated as abandoned (no session is driving it).
ABANDONED_AFTER = int(os.environ.get("HOG_ABANDONED_AFTER_MINUTES", "30")) * 60
# Run options: --no-pr skips commit/push/PR (all three together); --full-tests runs the full suite
# (and waits for it) after a clean review, before the final step.
OPTION_FLAGS = ("--no-pr", "--full-tests")


def env_on(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes")


NO_PR_ENV = env_on("HOG_NO_PR")
# Optional: run the full test suite (and wait for it) after a clean review, before commit/push/PR.
FULL_TESTS_ENV = env_on("HOG_FULL_TESTS")


def parse_flags(args):
    """Leading option flags, in any order, before the task text. Returns a set of flags."""
    found = set()
    rest = args or ""
    while True:
        m = re.match(r"^\s*(--[a-z-]+)\b", rest)
        if not m or m.group(1) not in OPTION_FLAGS:
            return found
        found.add(m.group(1))
        rest = rest[m.end():]


# Fallback marker in the run skill's body, in case the prompt hook didn't fire.
START_MARKER = "[HOG:START]"

# Status line each phase must end with; used to validate and to wait for the transcript.
EXPECTED = {
    "plan": "HOG_PLAN_READY",
    "confidence": "HOG_CONFIDENCE:",
    "research": "HOG_RESEARCH_DONE",
    "execute": "HOG_EXECUTED",
    "fix": "HOG_FIXED",
    "review": "HOG_REVIEW:",
    "publish": "HOG_PR:",
    "wrapup": "HOG_DONE",
    "fulltest": "HOG_FULLTESTS:",
    "cleanup": "HOG_CLEANED:",
}

# ---------------------------------------------------------------- prompts
SCRATCH_NOTE = ("You may write new temp scripts, test snippets or probe files to check things. Prefer "
                ".hog-scratch/ inside the worktree (git-ignored); create a new file elsewhere in the repo only "
                "when it has to live there to run, such as a temporary test. Editing or overwriting existing project "
                "files is blocked in this step.")

# Appended to the task in the initial prompt (../skills/run/SKILL.md; keep in step) and re-sent with
# the task when a new session resumes the run. Keep the "Remember:" reminder in CONFIDENCE_PROMPT in step too.
ROOT_CAUSE_NOTE = ("Always fix the root cause. Never fix the symptom or create band aids for fixes or fix issue "
                   "using defensive coding (unless the user specified it).")

# Appended to every step that creates and/or executes a plan.
NO_WAIT_NOTE = ("Don't wait for the full suite to pass as any part of validation. In the same vein, "
                "don't wait for CI to complete as part of any validation.")

# How Claude must stop when it needs the user. Keep in step with ../skills/run/SKILL.md. A paused run does
# nothing until /hog:resume, so the user has to be told that's the way back in.
BLOCKED_HOWTO = ("explain what's blocking you, say exactly what the user needs to do to fix it, tell them to run "
                 "`/hog:resume` once it's fixed (optionally followed by guidance), and end with HOG_BLOCKED on a "
                 "line of its own")

# Where the work goes. Keep in step with step 1 of ../skills/run/SKILL.md.
TARGET_RULES = """First check whether the task names an existing branch, worktree or pull request as the place to do the work (a PR URL or number, a branch name, a worktree path). Only an explicit reference counts.
- Nothing named: create your own worktree with the EnterWorktree tool, with a short kebab-case name prefixed `hog-` (if it isn't available: `git fetch origin`, then `git worktree add .claude/worktrees/hog-<name> -b hog/<name> origin/<default-branch>`, and work there).
- A PR is named: `gh pr view <number or url> --json number,url,state,headRefName,isCrossRepository,maintainerCanModify`. If it's merged or closed, """ + BLOCKED_HOWTO + """. Otherwise the work goes on its head branch and into that PR: no new branch, no new PR.
- A worktree is named, or the branch (or the PR's head branch) is already checked out in one (check `git worktree list --porcelain`, which includes the main checkout): do the work in that worktree. Call EnterWorktree with `path` set to it; if that's refused, work there with absolute paths. Don't create another worktree or branch.
- A branch is named that isn't checked out in any worktree: still create a worktree, but on that existing branch, not a new one: `git fetch origin`, then `git worktree add .claude/worktrees/hog-<name> <branch>` (this also works when the branch only exists on origin). For a PR from a fork (isCrossRepository true): `git worktree add --detach .claude/worktrees/hog-<name>`, then run `gh pr checkout <number>` inside it. Then call EnterWorktree with `path` set to the new worktree. If the local branch is behind its upstream, fast-forward it (`git merge --ff-only @{u}`).
- If a reference is genuinely ambiguous (for example several branches or PRs match), """ + BLOCKED_HOWTO + """.
When the work goes on an existing branch, also save the worktree's `git status --porcelain` from before you changed anything to .hog-scratch/plan.md, so changes that were already there are never taken for this run's, and add this line just before the status lines below:
HOG_TARGET: {"branch": "<branch>", "pr": "<PR url, or null>", "worktree_existed": true|false}
(`worktree_existed` is true only when you reused a worktree that was already there, and false when you created it.)"""

PLAN_PROMPT = """[hog · plan · plan mode]
If you haven't yet, pick the worktree to work in and enter it, then create `.hog-scratch/.gitignore` in it containing the single line `*`.
""" + TARGET_RULES + """
Finish the plan for the task (no file changes in this step, except saving the plan to .hog-scratch/plan.md): root causes/gaps, root solutions, exact files and changes, risks, and how you'll verify.
""" + NO_WAIT_NOTE + """
End your reply with these lines (the HOG_TARGET line above only when the work goes on an existing branch):
HOG_WORKTREE: <absolute path of your worktree>
HOG_PLAN_READY"""

CONFIDENCE_PROMPT = """[hog · confidence check · outside plan mode, no plan changes yet]
How confident are you about each of the root causes/gaps and the root solutions? Give me a confidence matrix with percentages please.

Remember: always fix the root cause. Never fix the symptom or create band aids for fixes or fix issue using defensive coding (unless the user specified it).

Rules:
- One row per root cause/gap AND one row per root solution. Base each % on evidence you actually gathered (code read, scripts run, docs found), and name that evidence.
- If a check needs a temp script or snippet, you may write and run one, but don't actually execute any changes from the plan yet.
- End your reply with exactly one line of JSON in this form (no code fence):
HOG_CONFIDENCE: {"dimensions": [{"name": "<short name>", "confidence": <0-100>}, ...]}"""

RESEARCH_PROMPT = """[hog · research round {round} · outside plan mode, no plan changes yet]
These dimensions are below {threshold}%: {low}

Please do research online, investigate, read code, create temp scripts, etc. in order to bring all confidence dimensions to {threshold}%. Don't actually execute any changes from the plan yet.
({scratch})

When done, update the plan with what you learned (in your reply and in .hog-scratch/plan.md). {no_wait}
End your reply with the line:
HOG_RESEARCH_DONE"""

EXECUTE_PROMPT = """[hog · execute]
All confidence dimensions are at {threshold}%+. Update the plan with everything the research found (also in .hog-scratch/plan.md), then execute it now, only inside your worktree{wt}.
Run the tests / lint / type-checks this repo uses for the code you touched.
{no_wait}
{temp_files}Do NOT commit, push or open a PR yet.
End your reply with the line:
HOG_EXECUTED"""

# Step 7 wording escalates with each double check (iteration 0 = first review). Rounds after the last
# wording pick one of these at random (see pick_review_ask).
_REVIEW_TAIL = "to make sure everything is 100% correct, 100% complete and in 100% compliance with this repo."
REVIEW_ASKS = [
    "Double check your changes " + _REVIEW_TAIL,
    "Double check your changes AGAIN " + _REVIEW_TAIL,
    "Double check your changes ONE MORE TIME " + _REVIEW_TAIL,
    "Double check your changes for the VERY LAST TIME " + _REVIEW_TAIL,
    "Since you keep finding issues, please double check your changes AGAIN " + _REVIEW_TAIL,
    "Since you keep finding issues, please double check your changes ONE MORE TIME " + _REVIEW_TAIL,
    "Since you keep finding issues, please double check your changes for the VERY LAST TIME " + _REVIEW_TAIL,
]

REVIEW_PROMPT = """[hog · review round {round} · plan mode]
{ask} {no_wait}

Look at the full diff in the worktree{wt} (including untracked files), the original task, and the repo's own conventions (CLAUDE.md, CONTRIBUTING, lint/format/test config, neighbouring code). Do not edit files in this phase. If anything needs to change, write it up as a plan.
Give each change a severity:
- high: the change is wrong or broken: a bug, a regression, a failing or missing check for the core behaviour, a part of the task not done, or a repo rule broken in a way that would block merging.
- medium: a real gap that a reviewer would ask to fix: an unhandled edge case, a missing test, inconsistent behaviour, or code or docs that don't follow the repo's conventions.
- low: a nit that doesn't affect correctness, completeness or compliance: wording, naming taste, comment typos, small readability tweaks.
If unsure between two severities, pick the higher one. If you find only low items, they are applied once and the run moves on without another double check.
End your reply with exactly one line of JSON (no code fence):
HOG_REVIEW: {{"changes_needed": true|false, "changes": [{{"severity": "high|medium|low", "change": "<short description>"}}, ...]}}"""

FULLTEST_PROMPT = """[hog · full test suite · round {round}]
The review came back clean, and this run was started with --full-tests, so before {next_step} run this repo's FULL test suite now and wait for it to finish.
This step replaces the earlier "don't wait for the full suite" rule, for this step only. Still don't wait for CI.
- Work inside the worktree{wt}. Use the repo's own full-suite command (check package.json, Makefile, pyproject/tox, CONTRIBUTING, CI config, CLAUDE.md). If the suite is long, run it in the background and wait for it rather than letting it time out.
- Don't change any files in this step. If something fails, just report it; fixes happen in the next step.
- If a failure is clearly pre-existing and unrelated to this change (it also fails on the default branch), say so and don't count it.
- If the repo has no test suite at all, say so and report passed: true.
End your reply with exactly one line of JSON (no code fence):
HOG_FULLTESTS: {{"passed": true|false, "failures": ["<test or file: short reason>", ...]}}"""

FULLTEST_FIX_PROMPT = """[hog · fix full-suite failures]
The full test suite failed: {failures}
Fix the root cause of each failure related to this change, inside the worktree{wt}. Don't weaken, skip or delete tests to make them pass. Re-run the failing tests to confirm.
{no_wait}
Do not commit yet. After this, the changes go through review again and then the full suite runs again.
End your reply with the line:
HOG_FIXED"""

FIX_PROMPT = """[hog · apply review changes]
Execute the changes from your review plan now, inside the worktree{wt}. Re-run the relevant tests/lint.
{no_wait}
Do not commit yet.
End your reply with the line:
HOG_FIXED"""

LOW_FIX_PROMPT = """[hog · apply low-severity review changes]
The last double check found only low-severity items. Apply exactly those small fixes now, inside the worktree{wt}, and re-run the relevant tests/lint. Don't make any other changes.
{no_wait}
Do not commit yet. There's no further double check after this, unless a fix turns out to need more than a small, safe edit: in that case make it, then end with the line `HOG_FIXED: review` instead, and it will be double-checked again.
End your reply with the line:
HOG_FIXED"""

PUBLISH_PROMPT = """[hog · publish]
The review came back clean. Now, from inside the worktree{wt}:
1. Make sure nothing temporary gets committed (.hog-scratch/, temp scripts or tests from research{temp_files}, debug files, stray logs).
2. Commit the changes, following this repo's commit message conventions (split into logical commits if the repo prefers that).
3. Before creating the PR, rebase onto the latest main: run `git fetch origin`, then `git rebase origin/main`. If this repo's default branch isn't `main`, use `origin/<default branch>` instead.
   If there are conflicts, resolve them this way: Rebase this branch onto main, preserving the features/changes/fixes from both branches.
   Resolve each conflicted file, `git add` it, and run `git -c core.editor=true rebase --continue` (so no editor opens) until the rebase finishes. Then re-run the tests / lint / type-checks for the code the conflicts touched. {no_wait}
   If a conflict can't be resolved without dropping something from one side, run `git rebase --abort`, push nothing, list which files conflict and why, then """ + BLOCKED_HOWTO + """.
{retest}4. Push the worktree branch and set upstream: `git push -u origin HEAD`. If the push is rejected only because the rebase rewrote commits that were already pushed, use `git push --force-with-lease -u origin HEAD`.
5. Open a PR non-interactively: `gh pr create --base <default branch> --title "..." --body-file <file>`. Write the body file in .hog-scratch/. Body: the task, root causes, the solution, the final confidence matrix, how it was verified, and, if the rebase had conflicts, how each was resolved. If the repo has a PR template (for example .github/pull_request_template.md), fill it in as the body, since gh skips the template when you pass a body.
Don't wait for CI to complete; report the PR as soon as it's open.
End your reply with the line:
HOG_PR: <pr url>"""

PUBLISH_EXISTING_PROMPT = """[hog · publish · existing branch]
The review came back clean. This run works on the existing branch `{branch}`{pr_note}, so don't create another branch or PR, don't rebase onto the default branch, and never force-push: other people may already be using this branch. From inside the worktree{wt}:
1. Make sure nothing temporary gets committed (.hog-scratch/, temp scripts or tests from research{temp_files}, debug files, stray logs). Commit only this run's own changes: leave alone any uncommitted changes that were already in the worktree when the run started (they're listed in .hog-scratch/plan.md).
2. Commit the changes, following this repo's commit message conventions (split into logical commits if the repo prefers that).
3. Pick up anything pushed to the branch meanwhile: run `git fetch`, then, if the branch has an upstream (`git rev-parse --abbrev-ref @{{u}}` succeeds), `git -c core.editor=true pull --rebase --autostash`. This replays only this run's unpushed commits on top of the upstream.
   If there are conflicts, resolve them this way: preserve the features/changes/fixes from both sides.
   Resolve each conflicted file, `git add` it, and run `git -c core.editor=true rebase --continue` (so no editor opens) until the rebase finishes. Then re-run the tests / lint / type-checks for the code the conflicts touched. {no_wait}
   If a conflict can't be resolved without dropping something from one side, run `git rebase --abort`, push nothing, list which files conflict and why, then """ + BLOCKED_HOWTO + """.
{retest}4. Push: if the branch has an upstream, plain `git push` (it goes to the branch's own remote, which for a PR from a fork is the fork). If it has none, `git push -u origin HEAD`. If the push is rejected, don't force it: say why, then """ + BLOCKED_HOWTO + """.
5. {pr_step}
Don't wait for CI to complete; report the PR as soon as it's updated.
End your reply with the line:
HOG_PR: <pr url>"""

PR_COMMENT_NOTE = ("don't open another PR and don't change its title or description. Add a comment to it that "
                   "summarizes this run: `gh pr comment {pr} --body-file <file>`, with the body file written in "
                   ".hog-scratch/: the task, root causes, the solution, the final confidence matrix, how it was "
                   "verified, and, if the pull had conflicts, how each was resolved.")

EXISTING_PR_STEP = "This work belongs to the existing PR {pr}: " + PR_COMMENT_NOTE

FIND_PR_STEP = ("Check whether the branch already has an open PR: `gh pr list --head {branch} --state open --json url`. "
                "If it has one, that's the PR for this work: " + PR_COMMENT_NOTE.replace("{pr}", "<its url>") + " "
                "If it has none, open one non-interactively: `gh pr create --base <default branch> --head {branch} "
                "--title \"...\" --body-file <file>`. Write the body file in .hog-scratch/. Body: the task, root causes, "
                "the solution, the final confidence matrix, how it was verified, and, if the pull had conflicts, how each "
                "was resolved. If the repo has a PR template (for example .github/pull_request_template.md), fill it in "
                "as the body, since gh skips the template when you pass a body.")

WRAPUP_PROMPT = """[hog · wrap up · no commit / push / PR]
The review came back clean. This run was started with --no-pr, so don't commit, push or open a PR. From inside the worktree{wt}:
1. Delete temporary files (temp scripts or tests from research{temp_files}, debug files, stray logs). Leave .hog-scratch/ alone; it's git-ignored.
2. Leave every real change uncommitted in the worktree.
3. Summarize for the user: the worktree path and branch, each changed file and why, the final confidence matrix, and how it was verified.
End your reply with the line:
HOG_DONE"""

KEEP_BRANCH_NOTE = ("Keep the branch (local and remote) and the PR: don't delete the branch, don't close the PR, "
                    "and don't delete the remote branch.")

CLEANUP_PROMPT = """[hog · clean up]
The PR is open: {pr}. Now clean up everything this run created, except the branch and the PR:
1. Stop any background processes or watchers you started for this run (dev servers, test watchers, long-running commands).
2. Confirm nothing would be lost: in the worktree{wt}, `git status --porcelain` must show no changes outside .hog-scratch/, and the branch must have no commits that aren't on origin (`git log @{{u}}..HEAD` is empty). If anything isn't pushed, don't remove the worktree; report it instead.
3. Leave the worktree: call ExitWorktree with action "keep" (never "remove": that would also delete the branch). If you entered it with plain git, or ExitWorktree doesn't apply, just work from the main checkout{project}.
4. Remove the worktree folder and its contents (.hog-scratch/, temp files) with git, which leaves the branch alone: `git worktree remove --force {wtpath}`, then `git worktree prune`.
5. """ + KEEP_BRANCH_NOTE + """
End your reply with exactly one line of JSON (no code fence):
HOG_CLEANED: {{"worktree_removed": true|false, "notes": "<short note>"}}"""

CLEANUP_EXISTING_PROMPT = """[hog · clean up]
The PR is {pr}. This run worked in a worktree that already existed before it started ({wtpath}), so don't remove that worktree. Clean up only what this run added:
1. Stop any background processes or watchers you started for this run (dev servers, test watchers, long-running commands).
2. Delete this run's temp files (temp scripts or tests from research{temp_files}, debug files, stray logs) and the .hog-scratch/ folder, unless it was there before the run. Leave every other file alone, including changes that were already there when the run started.
3. If you entered the worktree with EnterWorktree, leave it with action "keep" (never "remove": that would delete the worktree and its branch). Otherwise just work from the main checkout{project}.
4. """ + KEEP_BRANCH_NOTE + """
End your reply with exactly one line of JSON (no code fence):
HOG_CLEANED: {{"worktree_removed": false, "notes": "<short note>"}}"""

CLEAN_CMD_HEADER = """[hog · clean up runs]
Clean up the hog runs listed below. For each one, remove everything the run created except its branch and PR:
- Stop background processes or watchers you started for that run, if it ran in this session.
- If its worktree still exists, check it for work that would be lost: changes outside .hog-scratch/ (`git -C <worktree> status --porcelain`), or commits that aren't on the remote (`git -C <worktree> log @{{u}}..HEAD`, or a branch with no upstream that has commits the default branch doesn't). {force_rule}
- A run marked "worktree pre-existed" did its work in a worktree that was already there before the run: never remove that worktree, and skip the lost-work check and the removal steps for it. Only delete the run's .hog-scratch/ folder in it (if it's still there), then forget the run.
- If you're currently inside that worktree, leave it first: ExitWorktree with action "keep" (never "remove", which also deletes the branch).
- Remove the worktree folder with git, which leaves the branch alone: `git worktree remove --force <worktree>`, then `git worktree prune`. If git says it's locked by another live session, skip it and say so; only unlock (`git worktree unlock <worktree>`) when the owning session is gone.
- """ + KEEP_BRANCH_NOTE + """
- When a run's worktree is gone (or never existed), forget the run by running its forget command, shown below.
Finish with a short table: run, what was removed, what was kept, anything skipped and why.

Runs to clean:
{runs}"""

PLAN_MODE_EXIT_NOTE = ("[hog] The session is in Claude Code's plan mode, which blocks the work this step needs. "
                       "Call ExitPlanMode with a one-paragraph summary of where things stand; once it's approved, "
                       "do only what this step asks:\n\n")

NAG_PROMPT = """[hog] Your last reply didn't end with the status line I need to continue: {expected}
If you're finished with this step, reply with just that line. If you're blocked and need the user, """ + BLOCKED_HOWTO + "."


def pick_review_ask(round_no, st, reuse=False):
    """The first rounds use the escalating wordings in order. Later rounds (the loop runs for as long as
    it keeps converging) pick one of them at random, never the same as the previous round. `reuse`
    re-sends the current one (resume)."""
    if round_no <= len(REVIEW_ASKS):
        idx = round_no - 1
    elif reuse and st is not None and st.get("last_ask") is not None:
        idx = st["last_ask"]
    else:
        last = st.get("last_ask") if st is not None else None
        idx = random.choice([i for i in range(len(REVIEW_ASKS)) if i != last])
    if st is not None:
        st["last_ask"] = idx
    return REVIEW_ASKS[idx]


def review_prompt(round_no, wt, st=None, reuse=False):
    """round_no is 1-based (1 = first review = iteration 0)."""
    ask = pick_review_ask(max(round_no, 1), st, reuse)
    return REVIEW_PROMPT.format(round=round_no, wt=wt, ask=ask, no_wait=NO_WAIT_NOTE)


def fulltest_prompt(st, wt):
    nxt = "wrapping up" if st.get("no_pr") else "committing, pushing and opening the PR"
    return FULLTEST_PROMPT.format(round=max(st.get("fulltest_rounds", 0), 1), next_step=nxt, wt=wt)


RETEST_AFTER_REBASE = ("   This run uses --full-tests: if the rebase brought in new commits from the default branch, run the "
                       "FULL test suite again and wait for it before pushing (still don't wait for CI). If it fails, "
                       "don't push; list the failures, then " + BLOCKED_HOWTO + ".\n")


RETEST_AFTER_PULL = ("   This run uses --full-tests: if the pull brought in new commits, run the FULL test suite again and "
                     "wait for it before pushing (still don't wait for CI). If it fails, don't push; list the "
                     "failures, then " + BLOCKED_HOWTO + ".\n")


def publish_prompt(st, wt):
    target = st.get("target")
    if target:
        branch, pr = target["branch"], target.get("pr")
        pr_step = EXISTING_PR_STEP.format(pr=pr) if pr else FIND_PR_STEP.format(branch=branch)
        return PUBLISH_EXISTING_PROMPT.format(
            branch=branch, pr_note=f" of PR {pr}" if pr else "", wt=wt, temp_files=temp_files_inline(st),
            no_wait=NO_WAIT_NOTE, retest=RETEST_AFTER_PULL if st.get("full_tests") else "", pr_step=pr_step)
    return PUBLISH_PROMPT.format(wt=wt, temp_files=temp_files_inline(st), no_wait=NO_WAIT_NOTE,
                                 retest=RETEST_AFTER_REBASE if st.get("full_tests") else "")


def finish_prompt(st, wt):
    """What follows a clean review (or a passing full suite): wrap-up or publish."""
    if st.get("no_pr"):
        return "wrapup", WRAPUP_PROMPT.format(wt=wt, temp_files=temp_files_inline(st))
    return "publish", publish_prompt(st, wt)


def fmt_low(scores):
    return ", ".join(f"{n} ({p:g}%)" for n, p in scores if p < THRESHOLD) or "see your last matrix"


# ---------------------------------------------------------------- convergence gate
# Each repeat-until-good loop keeps the scores of its reports in st["<loop>_scores"]: how far that report
# was from done (0 = done). The loop pauses only when it stops converging (see stalled()).
LOOP_LABEL = {"research": "research loop", "review": "double-check loop", "fulltest": "full-suite fix loop"}
SCORE_UNIT = {"research": "confidence points short of {t}%", "review": "weighted open items (high = 3, medium = 1)",
              "fulltest": "failing tests"}


def research_score(scores):
    """Confidence points still missing: the sum of each dimension's shortfall below THRESHOLD."""
    return sum(max(0.0, THRESHOLD - p) for _, p in scores)


def review_score(changes, needed):
    """Severity-weighted open items. A review that says changes are needed but lists none counts as one."""
    s = sum(SEVERITY_WEIGHT[sev] for sev, _ in changes)
    return s if s or not needed else SEVERITY_WEIGHT["medium"]


def fulltest_score(failures):
    """Number of failures; a failed run that doesn't list them counts as one."""
    return len(failures) if isinstance(failures, list) and failures else 1


def stalled(scores):
    """True when the last PATIENCE reports never beat the best earlier report by at least MIN_DELTA
    (patience-based early stopping). Compares against the best so far, not the previous round, so one
    noisy round neither ends a loop that's converging nor keeps one alive that isn't."""
    if len(scores) <= PATIENCE:
        return False
    return min(scores[-PATIENCE:]) > min(scores[:-PATIENCE]) - MIN_DELTA


def record_score(st, loop, score):
    """Add a report's score to its loop's history; True if the loop has now stalled."""
    hist = st.setdefault(f"{loop}_scores", [])
    hist.append(round(float(score), 2))
    return stalled(hist)


def fmt_trajectory(st, loop):
    hist = st.get(f"{loop}_scores") or []
    unit = SCORE_UNIT[loop].format(t=THRESHOLD)
    return (f"{' → '.join(f'{s:g}' for s in hist)} ({unit}); no new best in the last {PATIENCE} "
            f"round{'s' if PATIENCE != 1 else ''}")


def temp_files_line(st):
    files = st.get("temp_files") or []
    if not files:
        return ""
    return ("Temp files you created during the confidence/research steps: " + ", ".join(files)
            + ". Delete each one unless the plan deliberately keeps it as part of the change.\n")


def temp_files_inline(st):
    files = st.get("temp_files") or []
    return (": " + ", ".join(files)) if files else ""


def wt_suffix(st):
    return f" ({st['worktree']})" if st.get("worktree") else ""


RESUME_PREAMBLE = """Hog is resuming the run{task} at the '{phase}' step.
The run may have been interrupted partway through this step. Before redoing anything, find out what is already done: check `git status`, `git diff` and `git log` in the worktree, and read .hog-scratch/plan.md (the saved plan) if it exists. Then continue this step from where it stopped; don't start it over or duplicate work.
"""


def short(text, n=100):
    text = text or ""
    return text if len(text) <= n else text[:n - 1] + "…"


def resume_context(st, cwd, adopted, permission_mode=None):
    parts = [RESUME_PREAMBLE.format(phase=st.get("phase"),
                                    task=f" for \"{short(st['task'])}\"" if st.get("task") else "")]
    if adopted:
        parts.append("This is a new session, so the earlier conversation is not available here: rely on the "
                     "worktree, .hog-scratch/plan.md and the step instructions below.")
        if st.get("task"):
            parts.append("The task, exactly as the user gave it:\n" + st["task"])
        parts.append(ROOT_CAUSE_NOTE)
    wt = st.get("worktree")
    if wt and not _inside(cwd, wt):
        parts.append(f"First return to the run's worktree: call EnterWorktree with path {wt} "
                     f"(or, if that tool isn't available or refuses the path, work in {wt} with absolute paths).")
    if st.get("resumed_from_stall"):
        loop = st.pop("resumed_from_stall")
        parts.append(f"The run had paused because the {LOOP_LABEL.get(loop, loop)} stopped converging. The user "
                     "may have fixed some of it themselves or given guidance with this resume: check the worktree "
                     "and take both into account. Its progress history starts over from here.")
    if st.get("last_confidence") and st.get("phase") in ("confidence", "research"):
        parts.append("Last confidence matrix: " + ", ".join(f"{n} {p:g}%" for n, p in st["last_confidence"]))
    step = phase_prompt(st)
    if permission_mode == "plan" and st.get("phase") in WRITE_PHASES:  # (16)
        step = PLAN_MODE_EXIT_NOTE + step
    parts.append("Carry on with this step:\n\n" + step)
    return "\n".join(parts)


def phase_prompt(st):
    """The instruction for the phase the run is currently in (used on resume)."""
    phase, wt = st.get("phase"), wt_suffix(st)
    if phase == "plan":
        return PLAN_PROMPT
    if phase == "confidence":
        return CONFIDENCE_PROMPT
    if phase == "research":
        return RESEARCH_PROMPT.format(round=max(st.get("research_rounds", 0), 1), threshold=THRESHOLD,
                                      low=fmt_low(st.get("last_confidence", [])), scratch=SCRATCH_NOTE, no_wait=NO_WAIT_NOTE)
    if phase == "execute":
        return EXECUTE_PROMPT.format(threshold=THRESHOLD, wt=wt, no_wait=NO_WAIT_NOTE, temp_files=temp_files_line(st))
    if phase == "fix":
        if st.get("fix_reason") == "tests":
            return FULLTEST_FIX_PROMPT.format(wt=wt, no_wait=NO_WAIT_NOTE,
                                              failures=st.get("last_failures") or "see your last report")
        if st.get("fix_reason") == "review_low":
            return LOW_FIX_PROMPT.format(wt=wt, no_wait=NO_WAIT_NOTE)
        return FIX_PROMPT.format(wt=wt, no_wait=NO_WAIT_NOTE)
    if phase == "fulltest":
        return fulltest_prompt(st, wt)
    if phase == "review":
        return review_prompt(max(st.get("review_rounds", 0), 1), wt, st, reuse=True)
    if phase == "publish":
        return publish_prompt(st, wt)
    if phase == "wrapup":
        return WRAPUP_PROMPT.format(wt=wt, temp_files=temp_files_inline(st))
    if phase == "cleanup":
        return cleanup_prompt(st)
    return ""


def worktree_existed(st):
    return bool((st.get("target") or {}).get("worktree_existed"))


def cleanup_prompt(st):
    wt = st.get("worktree")
    proj = st.get("project_dir")
    if worktree_existed(st):
        return CLEANUP_EXISTING_PROMPT.format(pr=st.get("pr", "(see above)"), wtpath=wt or "see above",
                                              temp_files=temp_files_inline(st),
                                              project=f" ({proj})" if proj else "")
    return CLEANUP_PROMPT.format(pr=st.get("pr", "(see above)"), wt=wt_suffix(st),
                                 project=f" ({proj})" if proj else "",
                                 wtpath=wt or "<worktree path>")


# ---------------------------------------------------------------- state
def state_dir():
    arg = sys.argv[2] if len(sys.argv) > 2 and "${" not in sys.argv[2] else ""
    d = arg or os.environ.get("CLAUDE_PLUGIN_DATA") or os.path.join(
        os.path.expanduser("~"), ".claude", "hog-state")
    os.makedirs(d, exist_ok=True)
    return d


def state_path(session_id):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id or "unknown")
    return os.path.join(state_dir(), f"{safe}.json")


def load_state(session_id):
    try:
        with open(state_path(session_id)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def save_state(session_id, st):
    st["updated_at"] = time.time()
    st["session_id"] = session_id
    p = state_path(session_id)
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=2)
    os.replace(tmp, p)


def new_state(no_pr=False, full_tests=False):
    return {
        "phase": "plan",
        "no_pr": bool(no_pr or NO_PR_ENV),
        "full_tests": bool(full_tests or FULL_TESTS_ENV),
        "project_dir": None,  # where the run was started (main checkout)
        "task": "",
        "fulltest_rounds": 0,
        "research_rounds": 0,
        "review_rounds": 0,
        # Convergence history per loop (see stalled()); reset when a loop finishes or the user resumes it.
        "research_scores": [],
        "review_scores": [],
        "fulltest_scores": [],
        "nags": 0,
        "worktree": None,
        "target": None,  # existing branch/PR/worktree the task named (see TARGET_RULES), else None
        "history": [],
        "started_at": time.time(),
    }


RESUMABLE = RESUMABLE_PHASES


def _inside(path, root):
    if not path or not root:
        return False
    path, root = os.path.realpath(path), os.path.realpath(root)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def find_resumable(cwd, exclude_session):
    """Most recently updated unfinished run started from this repo (or its worktree), from any session."""
    best = None
    try:
        names = os.listdir(state_dir())
    except OSError:
        return None
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(state_dir(), name)) as f:
                st = json.load(f)
        except (OSError, ValueError):
            continue
        if st.get("session_id") == exclude_session or st.get("phase") not in RESUMABLE:
            continue
        if not (_inside(cwd, st.get("project_dir")) or _inside(cwd, st.get("worktree"))):
            continue
        if best is None or st.get("updated_at", 0) > best.get("updated_at", 0):
            best = st
    return best


def forget(session_id):
    for path in (state_path(session_id), state_path(session_id) + ".tmp"):
        try:
            os.remove(path)
        except OSError:
            pass


def runs_for_repo(cwd):
    """Every hog run (any phase) started from this repo or one of its worktrees."""
    out = []
    try:
        names = sorted(os.listdir(state_dir()))
    except OSError:
        return out
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(state_dir(), name)) as f:
                st = json.load(f)
        except (OSError, ValueError):
            continue
        st.setdefault("session_id", name[:-5])
        if st.get("phase") == "moved":
            continue  # bookkeeping left behind when a run moved to another session; its worktree is in use
        if _inside(cwd, st.get("project_dir")) or _inside(cwd, st.get("worktree")):
            out.append(st)
    return out


def run_status(st, current_session):
    """'live', 'abandoned', 'paused', 'done', 'cancelled', 'moved', ..."""
    phase = st.get("phase")
    idle = time.time() - st.get("updated_at", 0)
    if phase in ACTIVE_PHASES:
        if st.get("session_id") == current_session:
            return "live"
        return "abandoned" if idle >= ABANDONED_AFTER else "live"
    if phase == "paused" and st.get("session_id") != current_session and idle < ABANDONED_AFTER:
        return "live"  # probably waiting for its user's answer in another session
    return phase or "unknown"


def effective_phase(st):
    """A paused run keeps the restrictions of the phase it paused in."""
    if not st:
        return None
    return st.get("paused_from") if st.get("phase") == "paused" else st.get("phase")


# ---------------------------------------------------------------- transcript (fallback only)
def entry_text(entry):
    msg = entry.get("message") or {}
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content
                         if isinstance(b, dict) and b.get("type") == "text")
    return ""


def read_transcript(path):
    entries = []
    if not path or not os.path.exists(path):
        return entries
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    entries.append(json.loads(line))
                except ValueError:
                    pass
    return entries


def last_assistant_text(entries):
    for e in reversed(entries):
        if e.get("type") == "assistant":
            t = entry_text(e)
            if t.strip():
                return t
    return ""


def transcript_start(path):
    """The run skill's text, but only when it is the newest user message in the transcript, i.e. a run
    that is just starting. A finished or forgotten run must never be restarted from an old /hog:run."""
    try:
        with open(path, "rb") as f:
            if START_MARKER.encode() not in f.read():
                return None
    except (OSError, TypeError):
        return None
    last_user_text = None
    for e in read_transcript(path):
        if e.get("type") == "user":
            t = entry_text(e)
            if t.strip():
                last_user_text = t
    return last_user_text if last_user_text and START_MARKER in last_user_text else None


# ---------------------------------------------------------------- output
def emit(obj):
    sys.stdout.write(json.dumps(obj))
    sys.exit(0)


def parse_json_after(text, label):
    """Find the last `LABEL: {...}` and decode the JSON object."""
    pos = text.rfind(label)
    if pos < 0:
        return None
    brace = text.find("{", pos)
    if brace < 0:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(text[brace:])
        return obj
    except ValueError:
        return None


TARGET_LINE_RE = re.compile(r"(?m)^[\s`*_>-]*HOG_TARGET:[ \t]*`?(?={)")


def parse_target(text):
    """The last `HOG_TARGET: {...}` line, as {"branch", "pr", "worktree_existed"}, or None if there is
    none or it's a placeholder copied from the instructions."""
    found = list(TARGET_LINE_RE.finditer(text or ""))
    if not found:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(text[found[-1].end():])
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    branch = str(obj.get("branch") or "").strip()
    if not branch or "<" in branch or any(c.isspace() for c in branch):
        return None
    pr = obj.get("pr")
    pr = str(pr).strip() if pr not in (None, "", False) else None
    if pr and (pr.lower() in ("null", "none") or "<" in pr):
        pr = None
    existed = obj.get("worktree_existed")
    if isinstance(existed, str):
        existed = existed.strip().lower() in ("true", "yes", "1")
    return {"branch": branch, "pr": pr, "worktree_existed": bool(existed)}


SEVERITIES = ("high", "medium", "low")


def norm_changes(ch):
    """Review changes as [(severity, text)]. Missing or unknown severity counts as medium."""
    items = ch if isinstance(ch, list) else ([ch] if ch else [])
    out = []
    for c in items:
        if isinstance(c, dict):
            sev = str(c.get("severity", "")).strip().lower()
            txt = c.get("change") or c.get("description") or c.get("text") or json.dumps(c)
        else:
            sev, txt = "", c
        out.append((sev if sev in SEVERITIES else "medium", str(txt)))
    return out


def has_line(text, marker):
    """True if `marker` is on a line of its own (allowing markdown like `...` or **...** around it)."""
    return re.search(r"(?m)^[\s`*_>-]*" + re.escape(marker) + r"[\s`*_.]*$", text) is not None


def to_pct(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    m = re.search(r"-?\d+(?:\.\d+)?", str(v))
    return float(m.group()) if m else None


# ---------------------------------------------------------------- UserPromptSubmit
def on_prompt(data):
    session_id = data.get("session_id", "")
    prompt_text = data.get("prompt") or ""
    m = CMD_RE.match(prompt_text)
    if not m:
        sys.exit(0)
    cmd = m.group(1)
    st = load_state(session_id)

    if cmd == "run":
        superseded = None
        if st and (st.get("phase") in RESUMABLE_PHASES or (st.get("phase") == "done" and st.get("worktree"))):
            old_id = f"{session_id}~{int(time.time())}"
            prev = dict(st)
            if prev.get("phase") != "done":
                prev["phase"] = "cancelled"
            prev["superseded_by_new_run"] = True
            save_state(old_id, prev)
            superseded = (old_id, prev)
        flags = parse_flags(m.group(2))
        st = new_state(no_pr="--no-pr" in flags, full_tests="--full-tests" in flags)
        st["project_dir"] = data.get("cwd")
        task = m.group(2) or ""
        for fl in flags:
            task = task.replace(fl, "", 1)
        st["task"] = " ".join(task.split())  # full text: a new session may need it to resume
        save_state(session_id, st)  # step rules apply from the first turn
        notes = []
        if superseded:
            old_id, prev = superseded
            notes.append(f"This session already had a hog run (\"{short(prev.get('task')) or '?'}\"); it was stopped "
                         f"and kept as {old_id}, with its worktree ({prev.get('worktree') or 'none recorded'}) "
                         f"left in place. Tell the user that `/hog:clean {old_id}` removes it.")
        if st["no_pr"]:
            notes.append("--no-pr is on: the run ends with the changes left uncommitted in the worktree "
                         "(no commit, no push, no PR).")
        if st["full_tests"]:
            notes.append("--full-tests is on: after the review comes back clean, the full test suite is run "
                         "(and waited for) before the final step.")
        if notes:
            emit({"hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": "Hog notes for this run (options are not part of the task): "
                                     + " ".join(notes)}})
        sys.exit(0)

    if cmd == "clean":
        on_clean(data, session_id, st, m.group(2))

    adopted = False
    if cmd in ("resume", "cancel") and (not st or st.get("phase") == "idle"):  # new/forked session
        other = find_resumable(data.get("cwd"), session_id)
        if other and run_status(other, session_id) == "live" and "--force" not in (m.group(2) or "").split():
            mins = int((time.time() - other.get("updated_at", 0)) // 60)
            emit({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext":
                  f"[hog] Don't resume anything. Tell the user: the hog run \"{short(other.get('task')) or '?'}\" for "
                  f"this repo is still active in session {other.get('session_id')} (last activity {mins} min "
                  f"ago). If that session is still open, continue there. If it crashed or was closed, run "
                  f"`/hog:{cmd} --force` here to take the run over."}})
        if other:
            old_sid = other.get("session_id")
            st = dict(other)
            st["adopted_from"] = old_sid
            save_state(session_id, st)
            if old_sid:
                try:
                    with open(state_path(old_sid)) as f:
                        old = json.load(f)
                    old["phase"], old["moved_to"] = "moved", session_id
                    with open(state_path(old_sid), "w") as f:
                        json.dump(old, f, indent=2)
                except (OSError, ValueError):
                    pass
            adopted = True

    if not st:
        sys.exit(0)

    if cmd == "cancel":
        st["phase"] = "cancelled"
        save_state(session_id, st)
        sys.exit(0)

    # resume
    if st.get("phase") == "paused":
        loop = st.pop("stalled_loop", None)
        if loop:
            st[f"{loop}_scores"] = []  # the user's fix or guidance gets a fresh convergence window
            st["resumed_from_stall"] = loop
        st.pop("pause_reason", None)  # left by older versions
        st["phase"] = st.pop("paused_from", "plan")
        st["nags"] = 0
        save_state(session_id, st)
    if st.get("phase") in ACTIVE_PHASES:
        context = resume_context(st, data.get("cwd"), adopted, data.get("permission_mode"))
        save_state(session_id, st)  # resume_context consumes one-time notes
        emit({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": context}})
    sys.exit(0)


def forget_command(sid):
    return f'python3 "{os.path.abspath(__file__)}" forget "{state_dir()}" {sid}'


def on_clean(data, session_id, st, args):
    cwd = data.get("cwd")
    tokens = (args or "").split()
    force = "--force" in tokens
    want_all = "--all" in tokens
    ids = [t for t in tokens if not t.startswith("--")]
    runs = runs_for_repo(cwd)

    def describe(r):
        status = run_status(r, session_id)
        updated = time.strftime("%Y-%m-%d %H:%M", time.localtime(r.get("updated_at", 0)))
        return (f"- session {r['session_id']} | status: {status} (step: {r.get('phase')}) | "
                f"task: {short(r.get('task')) or '?'} | worktree: {r.get('worktree') or 'none recorded'}"
                f"{' (worktree pre-existed: keep it)' if worktree_existed(r) else ''} | "
                f"last activity: {updated}")

    if not ids and not want_all:
        listing = "\n".join(describe(r) for r in runs) or "(no hog runs recorded for this repo)"
        emit({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext":
              "[hog · clean] No run was named, so don't remove anything. Show the user these hog runs for "
              "this repo and how to clean them: `/hog:clean <session-id>` for one run, `/hog:clean --all` "
              "for every run that isn't live, and add `--force` to also discard unsaved work or clean a run "
              "that looks live.\n\n" + listing}})

    targets, skipped = [], []
    for r in runs:
        sid = r["session_id"]
        named = any(sid.startswith(i) for i in ids)
        if not (named or want_all):
            continue
        status = run_status(r, session_id)
        if status == "live" and not force:
            skipped.append(f"- session {sid}: it looks live (a session updated it in the last "
                           f"{ABANDONED_AFTER // 60} minutes). Cancel it there first, or add --force.")
            continue
        targets.append(r)
    for i in ids:
        if not any(r["session_id"].startswith(i) for r in runs):
            skipped.append(f"- {i}: no hog run with that session id was found for this repo.")

    if not targets:
        emit({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext":
              "[hog · clean] Nothing to clean. Tell the user why:\n" + ("\n".join(skipped) or "(no runs)")}})

    force_rule = ("--force was given: remove it even if work would be lost, but list what was discarded."
                  if force else
                  "If anything would be lost, don't remove that worktree or forget that run; report what "
                  "would be lost and say they can commit it or rerun with --force.")
    lines = []
    for r in targets:
        lines.append(describe(r) + f"\n  forget command: `{forget_command(r['session_id'])}`")
        if r["session_id"] == session_id and run_status(r, session_id) == "live":
            r["phase"] = "cancelled"  # cleaning your own live run stops it first
            save_state(session_id, r)
    context = CLEAN_CMD_HEADER.format(force_rule=force_rule, runs="\n".join(lines))
    if skipped:
        context += "\n\nSkipped (tell the user):\n" + "\n".join(skipped)

    # Protect branches and PRs while Claude cleans, in this session.
    guard = load_state(session_id) or {"phase": "idle"}  # reload: the loop above may have cancelled it
    guard["cleaning_until"] = time.time() + 3600
    save_state(session_id, guard)
    emit({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": context}})


# ---------------------------------------------------------------- Stop
def on_stop(data):
    session_id = data.get("session_id", "")
    tpath = data.get("transcript_path")
    st = load_state(session_id)

    if st is None:
        # Fallback: the prompt hook didn't create state, but the run skill was used.
        start = transcript_start(tpath)
        if start is None:
            sys.exit(0)
        task = start.split("TASK:", 1)[1] if "TASK:" in start else ""
        flags = parse_flags(task)
        st = new_state(no_pr="--no-pr" in flags, full_tests="--full-tests" in flags)

    phase = st.get("phase")
    if phase not in ACTIVE_PHASES:
        sys.exit(0)  # done / cancelled / paused: let Claude stop normally

    # Claude's final text. The field is the documented source; the transcript is
    # written asynchronously, so if we must fall back, wait briefly for the status line.
    text = data.get("last_assistant_message") or ""
    if not text:
        for _ in range(8):
            text = last_assistant_text(read_transcript(tpath))
            if EXPECTED[phase] in text:
                break
            time.sleep(0.25)

    # Record the worktree: from the status line, or from cwd once Claude is inside one.
    wt_m = re.search(r"(?m)^[\s`*_]*HOG_WORKTREE:\s*`?([^\s`]+)", text)
    if wt_m and re.match(r"(/|[A-Za-z]:[\\/])", wt_m.group(1)):  # an absolute path, not a placeholder
        st["worktree"] = wt_m.group(1)
    elif not st.get("worktree") and "/.claude/worktrees/" in (data.get("cwd") or ""):
        st["worktree"] = data["cwd"]
    # The existing branch/PR/worktree the task named, if any (see TARGET_RULES).
    target = parse_target(text)
    if target:
        st["target"] = target
    wt = wt_suffix(st)

    def cont(prompt):
        if data.get("permission_mode") == "plan" and st["phase"] in WRITE_PHASES:
            prompt = PLAN_MODE_EXIT_NOTE + prompt
        save_state(session_id, st)
        if STOP_MODE == "block":
            emit({"decision": "block", "reason": prompt})
        emit({"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": prompt}})

    def pause(message, unblock):
        """Pause for the user. `unblock` says what they need to do before running /hog:resume: a paused run
        does nothing until then, so the message always spells out the way back in."""
        where = st["phase"]
        st["paused_from"] = where
        st["phase"] = "paused"
        save_state(session_id, st)
        if where == "cleanup":
            state_note = "The PR is already open; only the cleanup is unfinished."
        elif where == "publish":
            state_note = "Check the worktree: some commits may already exist, but no PR has been opened."
        else:
            state_note = "Nothing has been committed."
        emit({"systemMessage": f"Hog paused: {message} {state_note}\n"
                               f"To unblock: {unblock}, then run `/hog:resume` to continue (you can add guidance "
                               f"after it, e.g. `/hog:resume skip the flaky test`). Headless: "
                               f"`claude -p \"/hog:resume\" --resume {session_id}`. To stop instead: `/hog:cancel`."})

    def advance(new_phase, prompt):
        st["history"].append({"from": st["phase"], "to": new_phase, "t": time.time()})
        st["phase"] = new_phase
        st["nags"] = 0
        cont(prompt)

    def nag():
        if data.get("background_tasks"):
            save_state(session_id, st)  # waiting on background work; Claude Code resumes the turn later
            sys.exit(0)
        st["nags"] = st.get("nags", 0) + 1
        if st["nags"] > MAX_NAGS:
            pause(f"Claude didn't finish the '{phase}' step with its status line.",
                  "read Claude's last reply and sort out whatever it got stuck on")
        cont(NAG_PROMPT.format(expected=EXPECTED[phase]))

    def after_clean_review():
        """The double checks are done: full suite next (if --full-tests), else publish / wrap up."""
        if st.get("full_tests"):
            st["fulltest_rounds"] = st.get("fulltest_rounds", 0) + 1
            advance("fulltest", fulltest_prompt(st, wt))
        advance(*finish_prompt(st, wt))

    if has_line(text, "HOG_BLOCKED"):
        pause(f"Claude is blocked in the '{phase}' step and needs you (see its last reply).",
              "do what Claude asked: fix the issue it reported, or answer its question")

    if phase == "plan":
        if not has_line(text, EXPECTED["plan"]):
            nag()
        advance("confidence", CONFIDENCE_PROMPT)

    if phase == "confidence":
        obj = parse_json_after(text, EXPECTED["confidence"])
        dims = obj.get("dimensions") if isinstance(obj, dict) else None
        scores = []
        for d in dims if isinstance(dims, list) else []:
            if isinstance(d, dict):
                p = to_pct(d.get("confidence"))
                if p is not None:
                    scores.append((str(d.get("name", "?")), p))
        if not scores:
            nag()
        st["last_confidence"] = scores
        if all(p >= THRESHOLD for _, p in scores):
            st["research_scores"] = []
            advance("execute", EXECUTE_PROMPT.format(threshold=THRESHOLD, wt=wt, no_wait=NO_WAIT_NOTE, temp_files=temp_files_line(st)))
        st["research_rounds"] += 1
        if record_score(st, "research", research_score(scores)):
            st["phase"] = "research"  # resume continues researching
            st["stalled_loop"] = "research"
            pause(f"research stopped converging: {fmt_trajectory(st, 'research')}. Still below {THRESHOLD}%: "
                  f"{fmt_low(scores)}.",
                  "add what Claude couldn't find out (an answer, a decision, access, a pointer to the right code)")
        advance("research", RESEARCH_PROMPT.format(round=st["research_rounds"], threshold=THRESHOLD,
                                                   low=fmt_low(scores), scratch=SCRATCH_NOTE, no_wait=NO_WAIT_NOTE))

    if phase == "research":
        if not has_line(text, EXPECTED["research"]):
            nag()
        advance("confidence", CONFIDENCE_PROMPT)

    if phase in ("execute", "fix"):
        if not has_line(text, EXPECTED[phase]) and not has_line(text, "HOG_FIXED: review"):
            nag()
        if phase == "fix" and st.get("fix_reason") == "review_low":
            st["fix_reason"] = "review"
            if not has_line(text, "HOG_FIXED: review"):
                after_clean_review()  # only low items: applied once, no further double check
        st["review_rounds"] += 1
        advance("review", review_prompt(st["review_rounds"], wt, st))

    if phase == "review":
        obj = parse_json_after(text, EXPECTED["review"])
        if not isinstance(obj, dict) or "changes_needed" not in obj:
            nag()
        needed = obj["changes_needed"]
        if isinstance(needed, str):
            needed = needed.strip().lower() in ("true", "yes", "1")
        changes = norm_changes(obj.get("changes"))
        big = any(sev != "low" for sev, _ in changes)
        if not big and (changes or not needed):
            st["review_scores"] = []  # clean or low-only: this double-check cycle has converged
        if not big and not changes and not needed:
            after_clean_review()
        if not big and changes:
            st["fix_reason"] = "review_low"  # low items only: apply them once, then the run moves on
            st["last_changes"] = [f"[low] {t}" for _, t in changes]
            advance("fix", LOW_FIX_PROMPT.format(wt=wt, no_wait=NO_WAIT_NOTE))
        st["fix_reason"] = "review"
        st["last_changes"] = [f"[{sev}] {t}" for sev, t in changes]
        if record_score(st, "review", review_score(changes, needed)):
            st["phase"] = "fix"  # resume applies the latest review, then reviews again
            st["stalled_loop"] = "review"
            pending = "; ".join(st["last_changes"][:5]) or "see the last review"
            pause(f"the double checks stopped converging after {st['review_rounds']} rounds: "
                  f"{fmt_trajectory(st, 'review')}. Still open: {pending}.",
                  "fix the remaining items yourself, or decide how they should be handled")
        advance("fix", FIX_PROMPT.format(wt=wt, no_wait=NO_WAIT_NOTE))

    if phase == "fulltest":
        obj = parse_json_after(text, EXPECTED["fulltest"])
        if not isinstance(obj, dict) or "passed" not in obj:
            nag()
        passed = obj["passed"]
        if isinstance(passed, str):
            passed = passed.strip().lower() in ("true", "yes", "1")
        if passed:
            st["fulltest_scores"] = []
            advance(*finish_prompt(st, wt))
        fails = obj.get("failures") or []
        st["last_failures"] = "; ".join(str(f) for f in fails) if isinstance(fails, list) else str(fails)
        st["fix_reason"] = "tests"
        if record_score(st, "fulltest", fulltest_score(fails)):
            st["phase"] = "fix"  # resume fixes the failures, reviews, then runs the suite again
            st["stalled_loop"] = "fulltest"
            pause(f"the full-suite fixes stopped converging: {fmt_trajectory(st, 'fulltest')}. Still failing: "
                  f"{st['last_failures'] or 'see the last report'}.",
                  "fix the failing tests (or the environment they need) yourself, or decide how they should be handled")
        advance("fix", FULLTEST_FIX_PROMPT.format(wt=wt, no_wait=NO_WAIT_NOTE,
                                                  failures=st["last_failures"] or "see your report above"))

    if phase == "wrapup":
        if not has_line(text, EXPECTED["wrapup"]):
            nag()
        st["phase"] = "done"
        save_state(session_id, st)
        where = st.get("worktree") or "the worktree"
        emit({"systemMessage": f"Hog done (--no-pr). Changes are uncommitted in {where}. "
                               "Nothing was committed, pushed or opened as a PR. The worktree is kept because it "
                               f"holds your changes; when you're finished with it, run /hog:clean {session_id}."})

    if phase == "publish":
        m = re.search(r"(?m)^[\s`*_]*HOG_PR:\s*`?(https?://[^\s`>)]+)", text)
        if not m:
            nag()
        st["pr"] = m.group(1)
        advance("cleanup", cleanup_prompt(st))

    if phase == "cleanup":
        obj = parse_json_after(text, EXPECTED["cleanup"])
        if not isinstance(obj, dict) or "worktree_removed" not in obj:
            nag()
        removed = obj["worktree_removed"]
        if isinstance(removed, str):
            removed = removed.strip().lower() in ("true", "yes", "1")
        pr = st.get("pr", "")
        if worktree_existed(st):
            forget(session_id)  # the worktree was there before the run, so it stays on purpose
            emit({"systemMessage": f"Hog done. PR: {pr}. The run worked in a worktree that already existed "
                                   f"({st.get('worktree') or 'see above'}), so it was kept; the run's scratch "
                                   "files and saved state were cleaned up, and the branch and the PR are kept."})
        if removed:
            forget(session_id)  # nothing left of this run but its branch and PR
            emit({"systemMessage": f"Hog done. PR: {pr}. Cleaned up the worktree and the run's state; "
                                   "the branch and the PR are kept."})
        st["phase"] = "done"
        st["cleanup_pending"] = True
        save_state(session_id, st)
        emit({"systemMessage": f"Hog done. PR: {pr}. The worktree couldn't be removed "
                               f"({obj.get('notes') or 'see above'}); run /hog:clean {session_id} later."})

    sys.exit(0)


# ---------------------------------------------------------------- PreToolUse
GIT_PUBLISH_RE = re.compile(
    r"\bgit\b(?:\s+-C\s+\S+|\s+-c\s+\S+)*\s+(commit|push)\b|\bgh\s+pr\s+(create|merge)\b")
EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")


def scratch_ok(path):
    if not path:
        return False
    p = os.path.abspath(os.path.expanduser(path)).replace("\\", "/")
    roots = ["/tmp", "/private/tmp", os.environ.get("TMPDIR", "")]
    if any(r and (p == r.rstrip("/") or p.startswith(r.rstrip("/") + "/")) for r in roots):
        return True
    return "/.hog-scratch/" in p


def deny(reason):
    emit({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                 "permissionDecision": "deny",
                                 "permissionDecisionReason": reason}})


DESTROY_BRANCH_RE = re.compile(
    r"\bgit\b(?:\s+-C\s+\S+|\s+-c\s+\S+)*\s+branch\b[^|;&\n]*\s(-d|-D|--delete)\b"
    r"|\bgit\b(?:\s+-C\s+\S+|\s+-c\s+\S+)*\s+push\b[^|;&\n]*(\s--delete\b|\s-d\b|\s:\S)"
    r"|\bgh\s+pr\s+close\b")


def on_pretool(data):
    st_raw = load_state(data.get("session_id", ""))
    tool = data.get("tool_name", "")
    ti = data.get("tool_input") or {}
    cleaning = bool(st_raw) and (st_raw.get("phase") == "cleanup"
                                 or st_raw.get("cleaning_until", 0) > time.time())
    if cleaning and tool == "ExitWorktree" and str(ti.get("action", "")).lower() == "remove":
        deny('Use ExitWorktree with action "keep": action "remove" also deletes the branch, which hog keeps. '
             "Remove the worktree folder afterwards with `git worktree remove --force <path>`.")
    if cleaning and tool in ("Bash", "PowerShell") and DESTROY_BRANCH_RE.search(ti.get("command", "")):
        deny("Hog's cleanup keeps the run's branch and PR. Deleting branches or closing PRs isn't part of it; "
             "do that yourself if you really want to.")
    phase = effective_phase(st_raw)
    if phase not in ACTIVE_PHASES:
        sys.exit(0)

    if phase == "fulltest" and tool in EDIT_TOOLS:
        if not scratch_ok(ti.get("file_path") or ti.get("notebook_path") or ""):
            deny("Hog's full-test step only runs the suite and reports the results; fixes happen in the "
                 "next step. Don't change project files here.")

    if phase in READ_ONLY_PHASES and tool in EDIT_TOOLS:
        path = ti.get("file_path") or ti.get("notebook_path") or ""
        if not scratch_ok(path):
            if phase in PLAN_MODE_PHASES:
                deny(f"Hog's '{phase}' step runs as plan mode, so files can't be changed. "
                     "Put throwaway scripts in .hog-scratch/ inside the worktree instead.")
            # Pre-execution: new temp files are fine; existing project files are off limits.
            st = load_state(data.get("session_id", ""))
            mine = path in (st.get("temp_files") or [])
            if not mine:
                if tool == "Write" and path and not os.path.exists(path):
                    st.setdefault("temp_files", []).append(path)
                    save_state(data.get("session_id", ""), st)
                else:
                    deny(f"Hog is in the '{phase}' step: temp scripts and snippets are fine, but don't "
                         "execute any changes from the plan yet, so existing project files can't be edited. "
                         "Write a new temp file (ideally in .hog-scratch/) instead.")

    if tool in ("Bash", "PowerShell") and phase != "publish" and GIT_PUBLISH_RE.search(ti.get("command", "")):
        deny(f"Hog is in the '{phase}' step. Committing, pushing and opening PRs happen only "
             "in the final publish step, after a review comes back clean.")
    sys.exit(0)


# ---------------------------------------------------------------- main
def main():
    if len(sys.argv) > 3 and sys.argv[1] == "forget":
        forget(sys.argv[3])
        print(f"hog: forgot run {sys.argv[3]}")
        sys.exit(0)
    try:
        data = json.load(sys.stdin)
    except ValueError:
        sys.exit(0)
    {"stop": on_stop, "pretool": on_pretool, "prompt": on_prompt}.get(
        sys.argv[1] if len(sys.argv) > 1 else "", lambda _: None)(data)
    sys.exit(0)


if __name__ == "__main__":
    main()
