# AGENTS.md — rules for AI agents working in this repository

These rules apply to every AI agent (orchestrator, curator, scout, arbiter, workers, reviewer, publisher)
and to humans who drive them. If a rule here conflicts with a task description, this file wins.
Sections marked **(fill in)** are project-specific; keep them short and current.

---

## 1. Project facts (fill in)

- **What it is:** <one sentence about the product>
- **Stack:** <languages, frameworks, runtime versions>
- **Where it runs locally:** <URL of the dev/live instance, how it is served, e.g. bind-mounted checkout>
- **How to check your work:** <commands, e.g. `npm test`, `composer test`, `./tests/run-checks.sh`>
- **Version lives in:** <every file that carries the version number, e.g. main file header, constant, readme>
- **Never touch:** <generated files, vendored code, third-party themes, …>

## 2. Golden rules

1. Stay inside the paths your task allows. Never edit files outside them, not even "small fixes".
2. Never commit secrets, `.env*`, credentials, local config, build output or `.agent-team/`.
3. Never rewrite the history of the default branch. Never force-push it.
4. Leave the main checkout clean: no stray files, no uncommitted changes, no leftover branch checked out.
5. Do not delete or reset data through the running application (admin UI, database tools) unless the task
   says so explicitly.
6. Prefer the smallest change that fully solves the task. Follow the existing patterns and naming.
7. If a task needs no change after you inspected the code, say so with `NO_CHANGES_NEEDED: <reason>`
   instead of inventing edits.
8. Report honestly what you verified and what you could not verify.

## 3. Code quality

- Readable over clever. Match the surrounding style; run the formatter/linter the project uses.
- Validate input, escape output, check permissions/capabilities on every privileged action.
- No new external network calls, tracking or telemetry without an explicit task and user consent.
- Accessibility for UI changes: labels, focus states, keyboard use, contrast (WCAG AA), reduced motion.
- No dead code, no commented-out blocks, no debug output left behind.

## 4. Versioning & changelog

- Semantic versioning. Bug fix → patch, new feature → minor, breaking change → major.
- When a release is part of the task, bump the version in **all** files from §1 together.
- `CHANGELOG.md` follows *Keep a Changelog*: entries under `[Unreleased]` in the right group
  (`Added`, `Changed`, `Fixed`, `Removed`, `Security`), referencing the issue (`(#123)`).
- Only describe behaviour that was actually verified.

## 5. Git workflow

- **One issue per branch.** Work branches: `agent/issue-<n>-<task>` (temporary, created by the team).
  PR branch: `ai/<model-slug>/<issue#>-<short-slug>`, e.g. `ai/claude-opus/76-drawer-fade-in`.
- **Commits** use Conventional Commits with the issue number, plus trailers:

  ```text
  fix(#76): reset the collision shift before placing the drawer

  Implemented-by: <provider · model that wrote the change>
  Agent: <agent name>/<task id>
  Refs: #76
  ```

  Types: `feat`, `fix`, `refactor`, `perf`, `test`, `docs`, `style`, `chore`, `build`, `ci`.
- **Pull requests** are opened as drafts, titled `type(#n): summary`, with `Closes #n` in the body and the
  reviewer's consensus report attached. Humans review and merge; agents never merge to the default branch.

## 6. Verification

- Run the project checks from §1 before you finish and include the result.
- UI changes: check in a real browser (desktop and a narrow mobile width, light and dark theme if the
  product has both), with zero console errors, and record what you looked at.
- Workers in isolated copies cannot see their changes on the live instance; the reviewer checks the
  combined result live. Do not claim live checks you could not run.
- Tests: add or extend automated tests for every bug fix (regression test) and new behaviour.

## 7. GitHub is the live record

Everything the team does must be visible on GitHub while it happens.

### 7.1 Curating issues before work starts

The **Curator** prepares every issue before planning:

- Rewrites the body into: **Problem · Expected behaviour · Acceptance criteria (checklist) · Scope · Notes**.
  Guesses are marked *(assumption)*. Nothing from the author is lost: the original text is kept in a
  collapsed *Original description* section.
- No category prefix yet: the **Writer** decides the category after the work, from what actually changed (§7.3).
- Labels: one **type** label, one **priority** label (`priority: high|medium|low`), **area** labels
  (`area: …`) and, once work starts, `ai/<model-slug>` for every model that contributed.
- Splits clearly independent problems into **sub-issues** (linked to the parent) instead of one huge task.
- Points out likely duplicates in a comment (never closes issues on its own).
- Writes a short comment whenever it changed something important (title, scope, split, labels).

### 7.2 While working

- The project board is the source of truth: **Todo → In Progress → In Review → Done**.
  The team claims an issue by moving it to *In Progress* and keeps the **Agent Heartbeat** field fresh.
  Stale claims (no heartbeat for 20 minutes) may be taken over by another run.
- Each issue gets **one live status comment** that the team edits as it works: phase, agents, models,
  subtasks checklist, review verdict, cost. Do not post a new comment for every small step.
- Important decisions (plan changes, blocked work, revision rounds) go into an issue comment.

### 7.3 Finishing

- The reviewer's consensus report is posted on the issue.
- Approved work: the **Writer** reads the final diff and picks one category — `[BUGFIX]`, `[FEATURE]`, `[TWEAK]`,
  `[UI]`, `[PERFORMANCE]`, `[SECURITY]`, `[DOCS]`, `[REFACTOR]`, `[TESTS]`, `[CHORE]` (or the project's own list) —
  puts it in brackets at the start of the issue and PR title, rewrites the issue body as documentation of what was
  done (previous text kept collapsed) and adds the type and `ai/<model>` labels. Then the draft PR is opened and
  the issue moves to *In Review*.
- Rejected work: the findings go back to the workers (revision rounds); if it still fails, the issue stays
  open with the report and the board goes back to *Todo*.
- Before an issue is closed (by a human, through the merged PR), its body should describe what was
  actually done, including `Implemented-by`.

## 8. Review rules (for the reviewer)

**Blocking (NEEDS_REVISION):** bugs, failing tests or checks, acceptance criteria that are verifiably not
met, regressions, security problems, violations of §2.

**Never blocking (mention under Next Steps):** branch names, commit message format, labels, board fields,
PR workflow (the publisher handles these), which model ran a task, checks the environment cannot run,
minor polish that breaks nothing.

Verify claims yourself (run the checks, look at the live result) instead of trusting or distrusting reports.

## 9. Communication

- Be short and concrete: what changed, where (file:line), how it was verified, what is left.
- Write for a human who reads the issue on GitHub a week later.
