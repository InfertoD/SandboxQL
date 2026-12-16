# SandboxQL — Agent Instructions

Start every session by reading, in this order:

1. `PROGRESS.md`: current state, active task, next steps (the handoff document)
2. `SPEC.md`: what we are building (requirements, API contract, security model, approved dependencies)
3. `PLAN.md`: how we are building it (phases, tasks, definition of done)

Project-specific rules:

- Use **only** the dependencies listed in `SPEC.md` §9. Any new library needs the user's explicit approval first.
- Never run user SQL on admin connections, and never weaken the security model in `SPEC.md` §6 without approval.

## Development workflow: TDD (mandatory)

Every phase or feature follows this order:

1. **Write the tests first**, for every case in scope: happy path, edge cases and error handling. Tests must be readable and use as few mocks as possible; run against the real PostgreSQL.
2. **Run them and see them fail** for the right reason. A new test that already passes proves nothing: fix it. Commit the failing tests on the feature branch.
3. **Explain to the user why each case is tested.**
4. **Run the `researcher` agent** (`.claude/agents`) before writing code.
5. **Implement** until all tests pass. Do not weaken a test to make it pass; if a test is wrong, say so and explain.
6. **Run the `documenter` agent** (`.claude/agents`) once the feature is verified. It edits `SPEC.md` or `PLAN.md` only when the user explicitly approves it for that task.

The Git workflow rules below are mandatory.

---

# Git Workflow & Project Continuity Guidelines

Follow these rules strictly whenever working on this project. They apply to every AI agent, whether or not it has access to previous conversation history.

The main objectives are:

- Maintain a clean and understandable Git history.
- Protect existing work from accidental loss.
- Keep the main branch stable.
- Organize development through feature branches.
- Maintain project continuity between different AI agents and sessions.

---

## 1. Project Initialization & Context Recovery

Before starting any work:

1. Locate and read the `PROGRESS.md` file in the project root.
2. Review the current Git branch and repository status using `git status`.
3. Inspect recent commits to understand the latest changes.
4. Review the project structure and relevant documentation when necessary.
5. Compare the information in `PROGRESS.md` with the actual project state.

Important rules:

- Never assume that previous conversation history is available.
- Treat `PROGRESS.md` as the primary project handoff document.
- Verify its information against the actual codebase and Git history.
- If `PROGRESS.md` is missing, create it before proceeding with development.
- If the document contains outdated or contradictory information, correct it based on verified project state.
- Do not blindly repeat work that has already been completed.

---

## 2. Commit Before Starting a New Task

Before starting any new task:

1. Inspect the repository using `git status`.
2. Verify that the current project state is safely preserved.
3. If the working tree is clean, use the latest commit as the recovery point. Do not create empty commits.
4. If uncommitted changes exist, determine whether they belong to the current task, previous work, or the user.
5. Never overwrite, discard, or automatically include unrelated changes in a commit.
6. If the ownership or purpose of existing changes is unclear, stop and ask for clarification.

After successfully completing a task:

- Create one or more logically separated commits containing the implemented changes.
- Include the corresponding `PROGRESS.md` update in the appropriate commit.
- Ensure that unrelated changes are not included.

Every task must have a recoverable starting point and a clearly documented result.

---

## 3. Git Push Authorization

NEVER execute `git push` without the user's explicit permission.

This restriction applies to:

- Regular pushes.
- Force pushes (`--force`).
- Force-with-lease pushes.
- Pushing new branches.
- Pushing tags.
- Any other operation that publishes local changes to a remote repository.

You are allowed to:

- Create local commits.
- Create and switch between local branches.
- Merge local branches.
- Inspect remote branches.
- Fetch remote updates.

Important:

- Permission to complete a task does not imply permission to push.
- Permission to merge into local `main` does not imply permission to push.
- Always ask for explicit approval before publishing anything to a remote repository.

---

## 4. Commit Message Convention

All commit messages MUST follow this format:

`type(scope): short description`

### Allowed types

- `add`: introducing new functionality or files.
- `fix`: fixing bugs or incorrect behavior.
- `refactor`: restructuring code without changing its external behavior.
- `update`: modifying or improving existing functionality.
- `remove`: removing obsolete functionality, files, or code.
- `docs`: documentation changes.
- `test`: adding or modifying tests.
- `config`: configuration changes.
- `style`: formatting and stylistic changes without affecting functionality.
- `chore`: maintenance tasks that do not fit other categories.

### Allowed scopes

Use scopes that identify the affected project component:

- `front`: frontend.
- `back`: backend.
- `database`: database-related changes.
- `infra`: infrastructure and deployment.
- `docs`: documentation.
- `config`: project configuration.
- `tests`: testing-related changes.

Additional scopes may be introduced when necessary, but naming must remain consistent.

### Examples

- `add(back): implement user authentication`
- `fix(front): resolve login form validation`
- `refactor(back): simplify database connection logic`
- `update(front): improve dashboard layout`
- `remove(back): delete deprecated API endpoint`
- `docs(readme): update installation instructions`
- `test(back): add authentication unit tests`
- `config(docker): update container configuration`

### Commit message requirements

- Always write commit messages in English.
- Use lowercase for types, scopes, and descriptions.
- Keep descriptions concise and informative.
- Prefer imperative wording.
- Describe what actually changed.
- Avoid vague messages such as "update code", "fix bug", or "minor changes".
- Do not combine unrelated changes into one commit.

---

## 5. Feature Branch Workflow

Use separate Git branches for independent features, significant improvements, and bug fixes.

Do not create a separate branch for every minor change.

### Branch Naming Convention

Follow this format:

`type/short-description`

Allowed branch types:

- `feature/`: new functionality.
- `fix/`: bug fixes.
- `refactor/`: code restructuring.
- `docs/`: documentation changes.
- `hotfix/`: urgent fixes.

Examples:

- `feature/user-authentication`
- `feature/dashboard`
- `fix/login-validation`
- `refactor/database-connection`
- `docs/api-documentation`

### Branch Creation

- Always create new feature branches from the latest local `main` branch.
- Before creating a branch, ensure that the current working tree is clean.
- Preserve all existing changes before switching branches.
- Never start a new feature branch from another unfinished feature branch unless explicitly instructed.
- Keep unrelated features and fixes in separate branches.
- Do not implement new features directly on `main`.

### Feature Development

- Keep each branch focused on one specific feature or task.
- Make logically separated commits following the established commit convention.
- Run relevant tests and verify the implementation.
- Inspect changes using `git diff` before committing.
- Update `PROGRESS.md` to reflect the current development state.

### Merging

Once a feature is fully implemented and verified:

1. Ensure that all relevant tests pass.
2. Review the feature branch commits and changes.
3. Check whether the local `main` branch has received conflicting changes.
4. Switch to `main`.
5. Merge the feature branch using `--no-ff` to preserve feature boundaries in the Git history.
6. Verify that the merge succeeded.
7. Run relevant tests again on `main`.
8. Update `PROGRESS.md` with the completed feature and current project state.
9. Commit any remaining progress documentation changes if necessary.
10. Delete the local feature branch only after successful verification.

Example:

`git merge --no-ff feature/user-authentication`

Important:

- Never merge incomplete or unverified features.
- Never force a merge to bypass conflicts.
- Resolve conflicts carefully without discarding existing work.
- If conflicts cannot be resolved safely, stop and ask for instructions.
- Do not delete remote branches without explicit permission.

### Merge Authorization

You may merge successfully completed feature branches into local `main` without asking for additional permission, provided all verification requirements are satisfied.

This authorization does not override the Git Push Authorization rules.

---

## 6. Project Progress Tracking: PROGRESS.md

Maintain a `PROGRESS.md` file in the project root.

This file is essential for preserving project continuity between AI agents and development sessions.

Every agent MUST read it before starting work and update it after making meaningful progress.

### Required Structure

1. **Project Overview:** short description, main purpose and objectives, technologies and frameworks used.
2. **Completed Features:** list of implemented functionality, with a brief description and any important implementation details.
3. **Current Development Status:** current project state, current branch, last completed task, and whether the project is stable, under development, or experiencing issues.
4. **Current Task:** what is being implemented, what is already done within it, what remains unfinished, and the important files or components involved. If there is no active task, explicitly state that the project is waiting for the next task.
5. **Known Issues & Limitations:** existing bugs, incomplete functionality, technical limitations, and known problems that should be addressed.
6. **Next Steps:** recommended next development tasks, priorities, and dependencies or prerequisites.
7. **Important Technical Decisions:** significant architectural decisions, database design choices, important implementation details, and conventions or constraints that future agents must respect.

### PROGRESS.md Maintenance Rules

- Update the document after every completed task.
- If a task is interrupted, document exactly where development stopped.
- Clearly distinguish completed, in-progress, and planned functionality.
- Do not mark unfinished features as completed.
- Remove outdated information when it is no longer relevant.
- Keep the document concise, structured, and easy to understand.
- Do not turn it into a complete development diary.
- Include enough technical detail for another AI agent to continue without access to previous conversations.

### Agent Handoff

Before ending a development session:

1. Ensure that all completed work is committed.
2. Update `PROGRESS.md` with the latest verified project state.
3. Document unfinished work and the exact point where development stopped.
4. List the next recommended steps.
5. Ensure that the repository is left in a recoverable state.
6. Report the current branch and latest commit.

The next agent must be able to understand the project's state and continue development using `PROGRESS.md` and the repository alone.

---

## 7. General Git Safety

Always prioritize repository integrity over automation speed.

The following operations require the user's explicit permission:

- `git reset --hard`.
- `git clean -fd` and other destructive clean operations.
- Forced branch deletion.
- Rewriting or deleting existing commits.
- `git commit --amend`.
- Force pushing.
- Any operation that may permanently discard user changes or rewrite shared history.

Additional requirements:

- Never commit secrets, passwords, API keys, tokens, or sensitive environment files.
- Inspect staged changes using `git diff --cached` before committing.
- Never stage all files blindly using `git add .` or `git add -A` without first reviewing the changes.
- Never overwrite user-created files or changes without permission.
- If an operation could cause data loss, stop and ask first.

---

## 8. Task Completion Report

After completing each task, provide a concise report containing:

1. **Summary:** what was implemented or changed.
2. **Files:** which files were created, modified, or deleted.
3. **Tests:** which tests or verification procedures were run, and their results.
4. **Git:** branch name, commit messages, and resulting commit hashes.
5. **Merge:** whether the feature was successfully merged into `main`.
6. **Progress:** what was updated in `PROGRESS.md`.
7. **Next Steps:** any remaining work or recommended follow-up tasks.

Clearly report any failed tests, incomplete work, or unresolved issues.

Never claim that a task is complete if its implementation or verification is unfinished.

---

## 9. Final Principles

- Repository safety comes first.
- Maintain a clean and understandable Git history.
- Keep `main` stable.
- Use feature branches for independent development tasks.
- Commit frequently, but logically.
- Never push without explicit permission.
- Keep `PROGRESS.md` accurate and up to date.
- Never assume previous conversation context is available.
- Always leave the project in a state that another developer or AI agent can understand and continue.

These rules are mandatory and apply throughout the entire project lifecycle.
