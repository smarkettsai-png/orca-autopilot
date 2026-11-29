# Requirements: Windows/Linux fork of orca-autopilot (2026-11-29)

Authoritative input for the planner and the plan reviewer. Planning only: no implementation until the user approves the plan.

## User requirements (quoted, zh-TW)

> 不打算弄linux測試，首先規畫把專案轉成windows/linux可以用的狀態
> 不管原版行為了，當作fork成windows版來處理
> 1. 把所有風險錯誤都修正
> 2. 以當前狀態建立/修改test
> 3. 要與windows/linux的orca可以相容
> 我的環境是Orca執行端在windows 11，但主要工作環境是透過 Orca relay SSH連到linux環境，測試必須cover這塊
> 然後一堆pi-lens E/W也一併修復

Interpretation:
- R1 Fork mindset: backward compatibility with the original (macOS-first) behavior is NOT required. macOS-only features (LaunchAgent / launchctl / `~/Library` / pbcopy) may be removed or replaced. Supported targets: Windows 11 host and Linux (incl. RHEL 8 era tools; Python 3.8+ is NOT assumed, see Known facts for the local Python).
- R2 Fix ALL risks from the audit (items #1-#20 in `C:/Users/smark/.pi/tmp/orca-security-audit-report.md`), not just the ones already fixed. #2 must become a full fix (bind HEAD to a recorded commit receipt; the worker prompts/docs must start recording it). #4 (release signing) and #6 (empty label filter) must be planned; where a user-only decision remains (e.g. signing key), the plan proposes a default and flags it.
- R3 Tests reflect the current (forked) behavior: rewrite/adjust tests so the full suite passes on both Windows and Linux. "Do not run on Linux locally" — Linux coverage comes from CI (GitHub Actions ubuntu-latest) plus tests that simulate the Linux side; Windows coverage runs locally and in CI windows-latest.
- R4 Orca compatibility on Windows and Linux, including the **Orca SSH relay topology**: Orca desktop on Windows 11, repos/worktrees/agents on a Linux server reached via Orca's SSH-tunnel paired environment. Tests must cover this topology (with fakes; no live server in tests).
- R5 Fix pi-lens errors and warnings (Pyright + linter) across the repo, not only in files touched so far. Fix by typing/narrowing, not by blanket `# type: ignore` / disabling rules.

## Process constraints
- Project `AGENTS.md`: code changes go through `$gitwork` and `$good-readme` (skills are NOT installed on this machine; follow their intent: own branch, isolated staging, bilingual README updated when user-facing commands/config change — this fork WILL change install/scheduling, so README must be updated).
- Keep `.archify/` (untracked, user-owned) untouched.
- Commit messages: Simplified-Chinese conventional commits (`fix: ...`, `feat: ...`), one feature/fix per commit.
- Current branch `fix/security-hardening` (2 commits on top of `main` 1d6a4d6). Plan where the fork work branches from.
- Repo files are LF. No hardcoded `C:\` or `/home/<user>` paths; build paths with `Path.home()` / `os.path.join`.

## Known facts (from scoping; children must not re-discover)
- Already fixed on `fix/security-hardening`: `run_state.py` fcntl→msvcrt on Windows (caf14f5); updater member path rejects `\` and `:`; token sent via `add_unredirected_header` in `update_workflow.py` and `scripts/orca-autopilot`; `merge_github_pr` pins `--match-head-commit`; `validate_attempt` checks `source_url` and checks HEAD only when commit receipts exist (shortcut comment in `issue_watcher.py` `validate_attempt`) (96bbf3a).
- Windows test baseline on this branch: `python -X utf8 -m unittest discover -s tests` → 145 tests, failures=5, errors=71. Dominant causes: 106× `PermissionError [WinError 32]` on `state.sqlite3` in tearDown (ledger SQLite connections never closed, `tests/test_issue_watcher.py:38-39`), 8× `os.getuid` (`autopilot_admin.py`), `test_build_tui_command_prefers_bun_and_resolves_git_root` fails at baseline, `/bin/sh` fixtures, chmod executable-bit assertions, `/tmp` literals.
- Portability inventory (static scan):
  - `scripts/orca-autopilot:1,69,134,313,327,564,716` — POSIX shebang, chmod, symlinked commands; TUI needs Bun or Node.
  - `github-issue-autopilot/scripts/autopilot_admin.py:22,98,261,298,517,601,740,945,983,1026` — `~/Library/LaunchAgents`, `launchctl`, `os.getuid`, `shlex.join` + `exec` POSIX command strings.
  - `github-issue-autopilot/scripts/issue_watcher.py:262,1040,2029,2911,3015` — SQLite ledger never closed; `os.kill(pid, 0)` liveness check; `shell=True` commands; executable-bit checks.
  - `orca-plugin/src/worker.ts:24,268`; `orca-plugin/src/board-data.ts:1543,1563`; `orca-plugin/src/tui/app.ts:1` — POSIX quoting, `command -v`, `/dev/null`, `exec`, chmod, symlinks, Bun shebang.
  - `orca-plugin/src/tui/orca-cli.ts:1544,1586,1606,1692,1945,2010` — assumes `python3`; Windows sent to `xdg-open`; macOS-only clipboard.
  - `tests/test_orca_autopilot_cli.py:45,118,338,576`; `.github/workflows/release.yml:30` — symlink assertions, Unix Bun paths, Unix shell release checks.
  - Scheduling: `autopilot_admin.py:22,261,296,305,315,515,805,816` — the live path is an **Orca Automation every 3 minutes** that runs precheck/ensure and starts the watcher in an Orca terminal; LaunchAgent is a legacy migration path. No systemd/cron path exists. Skill updates enter through `update_workflow.py:309,330,335`.
- Orca topology (observed on this machine, Orca 1.4.281):
  - `orca environment list --json` shows one paired environment (name `sam-Lenovo-G770`, `connectionDependency: "ssh-tunnel"`, `orcadDeployment.sshTargetId` set, websocket endpoint on 127.0.0.1). It was not connected during scoping (`remote_runtime_unavailable`).
  - Remote targeting from the host CLI: `--environment <id|name>` (or `ORCA_ENVIRONMENT`), repo selection `--repo path:/linux/abs/path`; worktree IDs are `<repoId>::<worktreePath>` with the execution server's path form. Local repo list mixes `D:\...` and `D:/...` path forms.
  - `issue_watcher.py:1196` `orca_call` runs the configured CLI locally and appends `--json`; `issue_watcher.py:114` config loading requires `repo_path` to be a local directory and dispatch runs local `git` against it. So the watcher today cannot drive a repo that exists only on the Linux server.
  - UNSURE (plan must resolve by reading Orca CLI docs via `orca skills get orca-cli` / the orca-cli skill at `C:/Users/smark/.agents/skills/orca-cli/`, or flag as a user Decision): whether the `orca` CLI is available inside terminals that orcad runs on the Linux server, and whether Orca Automations can target a paired environment.
- Tooling on this Windows host: Python 3.13.15, pyright 1.1.414, Bun 1.4.2, Node v24.19.0; `ruff` NOT installed; `tsc` not installed globally (check `orca-plugin/package.json`).
- pi-lens current session findings (only files touched this session were scanned; the rest of the repo is unscanned): `tests/test_issue_watcher.py` 219 errors / 6 warnings (mostly `importlib` spec Optional and dynamic-module attribute access), `issue_watcher.py` 12 errors / 16 warnings (Optional narrowing, possibly-unbound `result`/`agent`, `finish(**extra)` typing), `tests/test_workflow_update.py` 4 errors, `update_workflow.py` 2 errors / 4 warnings (incl. L125 `startswith` on Optional), `run_state.py` 3 warnings. Pre-existing linter codes seen: I001, UP035, UP017, S608, SIM117, S108.

## Open decisions the plan must surface (propose a default for each)
- D1 Topology: where the watcher runs in the relay setup — (a) on the Linux server inside an orcad terminal, using the server-local `orca` CLI and local git; (b) on the Windows host, driving the remote environment via `--environment` and running git remotely. Recommend one, with evidence.
- D2 Scheduling on Windows/Linux without LaunchAgent: Orca Automation only, or also Task Scheduler / systemd user timer.
- D3 #4 release signing mechanism (e.g. GitHub artifact attestation + `gh attestation verify`, or minisign/cosign with a pinned public key).
- D4 Minimum Python version on Linux.
