# Project Agent Instructions

## Mandatory workflow for code changes

Any task that creates, modifies, renames, or deletes code or another implementation-related project file must use `$gitwork` and, when `README.md` needs a change, `/skill:technical-writing`.

Implementation-related files include source code, configuration, dependencies, scripts, tests, assets, build files, CI/CD workflows, migrations, and other files that can affect project behavior or delivery.

For every qualifying task:

1. Load and read the complete `$gitwork` skill before changing project files.
2. Follow `$gitwork` to establish the Git baseline and preserve unrelated user work before editing.
3. Implement and verify the requested change.
4. Decide whether the change makes the bilingual `README.md` wrong or incomplete. If it does, read `~/.pi/agent/skills/technical-writing/SKILL.md` (`/skill:technical-writing`; agents cannot auto-load it) and update both languages of `README.md` with it; if that file is missing, say so and update without it. Otherwise report `README: unchanged` with the reason.
5. Return to `$gitwork` to review task-owned artifacts, stage only isolated task changes, run its required checks, and create the task commit when safe.
6. Do not report the task as complete until the `$gitwork` workflow and the README step have been completed, or until an exact blocker has been reported.

These requirements are mandatory even when the user does not mention Git or README documentation. Apply each skill's own trigger and safety gates faithfully; never treat a qualifying change as exempt merely because it is small, internal, test-only, or documentation-adjacent.
