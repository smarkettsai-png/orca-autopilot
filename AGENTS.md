# Project Agent Instructions

## Mandatory workflow for code changes

Any task that creates, modifies, renames, or deletes code or another implementation-related project file must follow the steps below.

Implementation-related files include source code, configuration, dependencies, scripts, tests, assets, build files, CI/CD workflows, migrations, and other files that can affect project behavior or delivery.

For every qualifying task:

1. Run `git status --short` first; existing changes are the user's.
2. Implement, then pass `scripts/check.py`.
3. If `README.md` is now wrong or incomplete, update both languages per `~/.pi/agent/skills/technical-writing/SKILL.md` (if present). Otherwise report `README: unchanged` and why.
4. Stage only this task's files by path and commit. No temporary files, no `--no-verify`, no push unless asked.
5. Cannot separate the user's changes, unfinished merge/rebase, or detached HEAD: do not commit; report why.

No change is exempt for being small. Done means every step is done or its blocker is reported.
