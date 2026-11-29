# Plan: Windows/Linux fork of orca-autopilot (Revision 3, parent-applied)

## 摘要（zh-TW）

- 目標：讓這個 fork 在兩種環境都能用：Windows 11 主機，以及透過 Orca SSH relay 連線的 Linux 伺服器。同時修完稽核 #1-#20、需求 R1-R5，以及 pi-lens 回報的錯誤和警告。
- 已定案（使用者 2026-11-29 回覆「其他同意」）：D1-D8 全部採用預設值。D5 的 fork 是 `smarkettsai-png/orca-autopilot`，GitHub 上這個 repo 還沒建立。macOS 剪貼簿貼圖功能移除。
- Revision 3 由父代理修訂，處理了 Round 2 的 14 個問題，並依照「縮小範圍」把幾個設計換成較簡單、但同樣正確的做法：
  - 授權存放區（GrantStore／branded grant）→ 改成一個「已信任工作區」集合
  - 交易日誌和自動回復 → 改成「鎖加上整個目錄換名」
  - CI 預期 check 改用設定清單，並直接查詢已驗證 SHA 的 check 結果
  - pre-merge 移除假隔離，只保留逾時
  - 發佈只由 tag 觸發
- 拓撲（D1）：watcher、admin 和 TUI 都跑在 Linux 伺服器的 orcad 終端機裡。Windows 插件遇到遠端工作區時，只在該工作區的終端機送出 `exec orca-autopilot '<伺服器路徑>'`，不在本機執行 git。
- 分工：父代理先寫好契約 C1-C9 並提交。每個單元在自己的 git worktree 裡工作，父代理逐一驗收、提交、合併。U3 等 U2 完成，U7a 等 U7b 完成，其餘單元最多同時跑 4 個。

---

ROOT = `D:/Claude/job/orca-autopilot/orca-autopilot/`. All paths below are relative to ROOT unless absolute. `BUNDLE` = `C:/Users/smark/AppData/Local/Programs/orca/resources/app.asar.unpacked/out/` (Orca 1.4.281). Bundle evidence is static inference only; anything that needs a connected server, a real scheduler run or a real signed release is labelled UNPROVEN.

## 1. Decisions (confirmed by the user 2026-11-29)

| ID | Decision | Evidence | Alternative rejected |
|---|---|---|---|
| D1 Topology | Watcher + admin + TUI run on the Linux server inside an orcad terminal, talking only to the Orca runtime they run in (server-local CLI, local git, local paths). The Windows plugin worker never runs git/sqlite/gh for a non-local workspace; it opens that workspace's terminal with the server-installed entry. | `BUNDLE/../../orcad-template/orcad-server.js:1885` (Linux terminals get CLI on `PATH` + `ORCA_CLI_COMMAND`). Watcher needs a local checkout: `issue_watcher.py:114-116`, `git()` `:1209`, `validate_attempt` `:1233-1244`. Workspaces carry `hostId` (`BUNDLE/shared/plugins/workers/plugin-host-api-workspace-methods.js:41,81,103,215`); host ids are `local` / `ssh:<target>` / `runtime:<env>` (`BUNDLE/shared/execution-host/execution-host.js:241-257`). | Windows host driving remote git: no Orca primitive for remote command execution found (UNPROVEN negative). |
| D2 Scheduling | Orca Automation only, lifecycle per C1a. Delete LaunchAgent/launchctl/plist. No Task Scheduler/systemd. | `autopilot_admin.py:564` `automations create`; `BUNDLE/cli/automations/automation-destination.js:57-75`; `show` flags `BUNDLE/cli/specs/automations.js:35-38`; show/edit/remove `BUNDLE/cli/automations/automations.js:51-55,117-160,175-178`. Scheduler while the desktop is disconnected: UNPROVEN. | Second scheduler: duplicate logic, not requested. |
| D3 Release signing (#4) | GitHub artifact attestation, C6. The fork must be public (or a paid plan) for attestations; otherwise release stays blocked (owner: user). | `gh attestation verify --help`: JSON digest at `verificationResult.statement.subject`, `--source-ref` supported. `gh` already required (`issue_watcher.py:1421`). | minisign/cosign: extra binary, key custody. |
| D4 Min Python | 3.9 on both OSes; `tarfile` `filter="data"` only when `hasattr(tarfile, "data_filter")`, else the existing per-member validation. | `str.removeprefix` at `issue_watcher.py:1217,1580,1897,1942,2009,2258`. RHEL 8 `python39` UNPROVEN on the 8.4 box. | 3.8: rewrites for no benefit. |
| D5 Fork identity | `github-issue-workflow-update/release-source.json` = `{"repository": "smarkettsai-png/orca-autopilot", "signer_workflow": ".github/workflows/release.yml"}` (C9). The GitHub repo does not exist yet (`gh repo view smarkettsai-png/orca-autopilot` → "Could not resolve to a Repository", 2026-11-29); until it exists, network updates fail closed with a clear error. If `repository` is `null`, both updaters refuse network update naming the file; `--source-from <dir>` still works; `release.yml` guard fails. Upstream `Niall-Young/orca-autopilot` is never a download, verify or `gh --repo` target. | `origin` = `https://github.com/Niall-Young/orca-autopilot` (public upstream). Upstream refs: `update_workflow.py:24-25,124-125` (`REPOSITORY`), `scripts/orca-autopilot:26,491-498,673-675,730-732` (`DEFAULT_RELEASE_REPO`, `--repo`), `release.yml:49,59`, `orca-plugin.json:8`, `README.md:71,78,176,293,300`, `orca-plugin/README.md:29`. | — |
| D6 TUI runtime | Bun only (≥ the version P0.2 records, local 1.4.2). Remove the Node branch in both callers (`scripts/orca-autopilot:68-93`, `worker.ts:268`); missing Bun = clear error naming the install page. | Node v24.19.0 fails to load `app.ts` (`ERR_MODULE_NOT_FOUND ./attachments`, extensionless imports `app.ts:9-22`). | Node type stripping: touches every TUI import. |
| D7 Pre-merge commands (#7) | Disabled for candidate code by default: `run_pre_merge_commands` returns `blocked: pre_merge_disabled` and the watcher does not publish. Opt-in `pre_merge.allow_same_user_credentials: true` runs them via C1 `shell_argv` with a required timeout; any failure/timeout = no publication. Docs state plainly: this is **not** isolation; the commands run as the same OS user with the same credentials (workers already run candidate code the same way). No env-scrubbing "sandbox" is claimed or tested as a boundary. | `issue_watcher.py:2027-2036` runs in the candidate worktree; same-user stores: `update_workflow.py:57-68`, `scripts/orca-autopilot:349-370`. | Env scrubbing presented as isolation (R2-8): unprovable. |
| D8 CI expectation (#8) | Expected set = config `policy.required_checks` (list of check names; existing `policy.require_ci` key reused, `issue_watcher.py:174,2489`, no new `ci.*` keys). Results are queried **for the verified SHA itself**: `gh api repos/<repo>/commits/<sha>/check-runs` and `gh api repos/<repo>/commits/<sha>/status`. Pass only when every expected name has a completed success on that SHA. `require_ci: true` with an empty `required_checks` → pending with reason `configure policy.required_checks`. Any expected name missing, in progress, or unknown → pending. `require_ci: false` skips the gate (logged). The merge is pinned with `--match-head-commit <verified sha>` (already on `fix/security-hardening`), so a head change after the query makes the merge fail instead of merging unverified code. | `issue_watcher.py:2104-2108,2203-2222,2619-2620` only classify `statusCheckRollup`; `gh pr checks --required` lists only reported checks (R2-2). | Union with `gh pr checks --required`: cannot see unreported checks. |

Resolved UNSURE items: Orca CLI inside Linux orcad terminals: yes (`orcad-server.js:1885`); outside Orca terminals the Linux binary is `orca-ide` (C1 `resolve_orca_cli`). Automations for a server repo are created from the server's own CLI (D2). Live checks UNPROVEN (environment `sam-Lenovo-G770` not connected during planning).

## 2. Contract (parent writes, tests and commits in P0.4 before fan-out)

Children import or call these and never edit them. The parent changes them only between waves, then re-runs every merged unit's gate.

### C1 `github-issue-autopilot/scripts/orca_platform.py` (new, stdlib, 3.9) + parent test `tests/test_orca_platform.py`
Imported by plain `import orca_platform` (script dir is `sys.path[0]` when run by path; tests use C2 `load_script`).
```python
IS_WINDOWS: bool
PathStyle = Literal["posix", "windows"]
RUNTIME_FILES: tuple[str, ...] = ("autopilot_admin.py", "issue_watcher.py", "orca_platform.py")  # per-repo runtime set (U1 owns install/refresh/uninstall)
class UnsafeCommandArgument(ValueError): ...
def scheduled_command(argv: Sequence[str]) -> str: ...
    # ONLY composer for Orca precheck/ensure strings.
    # POSIX: shlex.join(argv).
    # Windows: each element wrapped in double quotes; raise UnsafeCommandArgument for an element containing '"', '%', '!', '\r', '\n' or NUL.
    # Spaces and non-ASCII (e.g. C:\Users\王 小明\AppData\...) are accepted on both.
def shell_argv(command: str) -> list[str]: ...   # user-authored pre-merge string: POSIX ["/bin/sh","-c",cmd]; Windows [COMSPEC or "cmd.exe","/d","/s","/c",cmd]
def process_alive(pid: int) -> bool | None: ...  # None = unknown. POSIX os.kill(pid,0); Windows OpenProcess+GetExitCodeProcess==259 via ctypes. Never os.kill on Windows.
def resolve_orca_cli(configured: str | None) -> str: ...  # ORCA_CLI_COMMAND > configured > ("orca-ide" on Linux else "orca"); replaces shutil.which("orca") at autopilot_admin.py:761-769
def host_identity() -> str: ...                  # f"{socket.gethostname()}|{sys.platform}" — automation owner stamp
@dataclass(frozen=True)
class OrcaTarget:
    cli: str
    path_style: PathStyle                        # injected in tests to simulate the Linux side on Windows
    def argv(self, *args: str) -> list[str]: ... # [cli, *args, "--json"]; never adds --environment / --host
    def env(self, base: Mapping[str, str]) -> dict[str, str]: ...  # base minus ORCA_ENVIRONMENT and ORCA_PAIRING_CODE, so an inherited env var cannot redirect the call to another runtime (R2-6)
@dataclass(frozen=True)
class WorktreeId:
    repo_id: str
    path: str                                    # verbatim, execution-host form
    @classmethod
    def parse(cls, value: str) -> "WorktreeId": ...  # split on FIRST "::"; ValueError if missing
def same_path(a: str, b: str, style: PathStyle) -> bool: ...
```
Every `orca` subprocess in admin and watcher uses `target.argv(...)` and `env=target.env(os.environ)`.
`tests/test_orca_platform.py`: `scheduled_command` round trip through `tests/echo_argv.py` with `[sys.executable, script, "a b", "王 小明", "--flag=v"]`: `cmd /d /s /c` and `powershell -NoProfile -Command` on Windows, `/bin/sh -c` on POSIX → printed argv equals input; rejects `"`, `%`, `!` on Windows; `same_path` mixed `D:\`/`D:/`; `WorktreeId` posix id on Windows; `process_alive(os.getpid())` True, reaped child False/None; `OrcaTarget.env` drops both keys. Which shell Orca uses for prechecks stays a deployment condition (UNPROVEN; both shells are tested).

### C1a Automation lifecycle matrix (U1 implements; C2 fake enforces)
| op | runs on | CLI | flags | stored |
|---|---|---|---|---|
| create (`install`/`ensure`) | the repo's execution host (Linux server terminal for server repos, Windows for local repos) | `resolve_orca_cli`, `env=OrcaTarget.env` | existing create flags, `--precheck <scheduled_command>`; **no** `--host`/`--environment` | that host's Orca runtime; admin writes `automation.id` + `automation.created_on = host_identity()` to the repo config |
| show / edit / disable / remove / rollback | same host | same | `show <id>` global flags only; edit/remove per `automations.js:117-178` | — |

Admin refuses show/edit/disable/remove/rollback when `host_identity() != automation.created_on`; the error names the creating host and the CLI is never called. Config write path: `install`/`ensure` write the two keys; reload = `load_config`; runtime refresh copies config verbatim (unknown keys preserved). Disconnected-desktop scheduling: UNPROVEN.

### C2 Python test harness (parent)
- `tests/support.py`: `load_script(path, name) -> Any` (inserts `path.parent` into `sys.path`; `ImportError` on missing spec/loader); `make_launcher(tmp, name, script) -> str` (`<name>.cmd` = `@"<sys.executable>" "<script>" %*` on Windows, `#!<sys.executable>` file on POSIX; supported argument range for `.cmd` shims: no `"` or `%`, documented); `FakeOrca(tmp, scenario, host="server-a")` and `FakeGh(tmp, scenario)` built on `make_launcher`, with `.cli`, `.calls()`, `.set()`; `REMOTE_ROOT = PurePosixPath("/srv/orca-fixture/repo")`, `LOCAL_ROOT` from `tempfile`.
- `tests/fake_orca_cli.py`: JSONL call log incl. the env keys `ORCA_ENVIRONMENT`/`ORCA_PAIRING_CODE` it received; command key = words before the first `--flag`; per-command allowed-flag table mirroring `BUNDLE/cli/specs/automations.js` (unknown flag → exit 2 with `{"ok":false,"error":{"code":"invalid_argument"}}`); automations stored per `FAKE_ORCA_HOST`; show/edit/remove of an id not in this host's store → `not_found`; `remote_runtime_unavailable` entries exit 1 with Orca's envelope.
- `tests/fake_gh.py`: scenario-driven `attestation verify` (exit code, stdout JSON, `sleep` for timeout), `api repos/<r>/commits/<sha>/check-runs` and `/status` (per-SHA results), `pr view`, `pr merge` (honours `--match-head-commit`: mismatch with the scenario's current head → exit 1), `release` responses; records argv. A scenario can change the PR head between two calls.
- `tests/echo_argv.py`: prints `json.dumps(sys.argv[1:])`.
- `tests/fixtures/orca/*.json`: `repo-list-local.json` (mixed `D:\`/`D:/`), `worktree-list-remote.json` (posix ids `<repoId>::<posix>`), `workspace-list.json` (rows with `hostId` = `local`, `ssh:<target>`, `runtime:<env>`, `null`; two workspaces with the same basename on different hosts), `error-remote-runtime-unavailable.json`. Captured read-only in P0.3, sanitized; unobservable fields `"_unproven": true`.
- `tests/fixtures/ownership.json`: unit id → owned paths (each `{"path":..., "new": bool}`), gate test files (each `{"path":..., "new": bool}`), base ref, dependency. C7 checks it.

### C3 TS contract (parent) — `orca-plugin/src/platform.ts`, `orca-plugin/src/trust.ts`, `orca-plugin/src/issue-input.ts`, `orca-plugin/src/test-support/fake-orca.ts`, parent tests `platform.test.ts`, `trust.test.ts`
```ts
// platform.ts
export type HostPlatform = 'win32' | 'linux' | 'darwin'
export type WorkspaceHost = { kind: 'local' } | { kind: 'remote'; hostId: string } | { kind: 'unknown' }
export function parseWorkspaceHost(hostId: string | null | undefined): WorkspaceHost   // 'local' → local; 'ssh:x' / 'runtime:x' → remote; null/''/other → unknown
export interface WorkspaceRef { workspaceId: string; host: WorkspaceHost; path: string /* verbatim from workspace.list, never resolve()d */ }
// Both return the single command STRING that the existing terminal.create API takes (worker.ts:268) — no {cmd,args} shape (R2-4).
export function remoteBoardCommand(ref: WorkspaceRef): string   // `exec orca-autopilot '<path>'` (POSIX single-quote escaping); throws unless host.kind === 'remote'
export function localBoardCommand(tuiEntry: string, path: string, platform?: HostPlatform): string
  // POSIX: `exec bun '<entry>' '<path>'`; Windows: `bun "<entry>" "<path>"` (valid in cmd.exe and PowerShell); throws if an argument contains '"' on Windows
export function resolvePythonCommand(which: (n: string) => string | null, platform?: HostPlatform): string[]
export function openUrlCommand(url: string, platform?: HostPlatform): { cmd: string; args: string[] }  // spawn argv, not a terminal string; http/https only; Windows rundll32 url.dll,FileProtocolHandler
export function samePath(a: string, b: string, style: 'posix' | 'windows'): boolean
export const NULL_DEVICE: string
export const SAFE_GIT_FLAGS: readonly string[]   // ['-c','core.fsmonitor=false'] prepended to every background git call
// trust.ts — #17: background git only for workspaces the user explicitly opened (R2-5: no branded grant, no free-form path parameter)
export class TrustedWorkspaces {
  trust(ref: WorkspaceRef): boolean       // only explicit user actions call this; false (no-op) unless ref.host.kind === 'local'
  isTrusted(ref: WorkspaceRef): boolean   // exact match on hostId + workspaceId + path
  sync(registered: readonly WorkspaceRef[]): void   // drop every entry whose (workspaceId, path, host) is no longer registered; a re-registered path under the same id is NOT trusted again until trust() is called
}
// issue-input.ts
export type RepositorySlug = string & { readonly __brand: 'RepositorySlug' }
export function parseRepositorySlug(s: string): RepositorySlug     // ^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$ else throws
export interface PublicAttachment { name: string; sizeBytes: number; mime?: string }   // no local path field
export interface DirectIssueInput { repository: RepositorySlug; title: string; body: string; labels: string[]; attachments: PublicAttachment[] }
```
Rules: the worker keeps one `TrustedWorkspaces` per process. Background events (poll timer, `agent.status.changed`, `workspace.changed`) call `sync()` first, then run git only for `isTrusted(ref)` workspaces. `open-autopilot` is the only `trust()` caller in the worker. The TUI treats its own start as the user action for its own target. Missing or unknown host = deny. `fake-orca.ts` exports `fakeOrcaRunner(fixtures)` (runner signature `runner(cmd, args, opts)`) and `fakeWorkerHost(fixtures)` (stub `orca.host.call` for `workspace.readContext`/`workspace.list`/`terminal.create`/`terminal.focus`, recording calls; `terminal.create` takes `{command: string}` like the real API; on a disconnected host it rejects).

### C4 Static checks (parent)
- `pyrightconfig.json`: `pythonVersion "3.9"`, `typeCheckingMode "standard"`, `include` = every tracked Python file from the P0.2 inventory, `extraPaths` = the three skill `scripts` dirs + `tests`, `exclude` = `.archify`, `orca-plugin`. Extensionless `scripts/orca-autopilot`: P0.2 runs `npx --yes pyright@1.1.414 scripts/orca-autopilot`; if it reports 0 files analysed, U5b moves the body to `scripts/orca_autopilot_cli.py` and leaves a ≤10-line launcher.
- `ruff.toml`: `target-version = "py39"`, `select` = `E`,`F` + the codes pi-lens reported (`I001`,`UP035`,`UP017`,`S608`,`SIM117`,`S108`). Version pinned in P0.2.
- TypeScript (R2-14): parent creates `orca-plugin/package.json` with pinned devDependencies `typescript` and `@types/bun` (versions recorded in P0.2) and updates `orca-plugin/tsconfig.json` (`noEmit`, `strict`, `types: ["bun"]`); tests are **included**, nothing is excluded for missing Bun types. Command: `bun install --frozen-lockfile --cwd orca-plugin` then `bunx --cwd orca-plugin tsc -p tsconfig.json`.
- `scripts/check.py` (parent, stdlib): the single list of check commands (unittest, pyright, ruff, tsc, bun test). CI and P4 both run `python scripts/check.py`; it prints each command's exit code and fails on the first non-zero. Ruff is installed with `python -m pip install ruff==<pin>` (CI always; locally only after the user approves the install in P0.2).

### C5 Commit receipts (#2, U3 + U4)
- After each commit the worker runs `python <repair>/scripts/run_state.py receipt --run-id <id> --kind commit --key <sha> --value <sha>` (`<sha>` = `git rev-parse HEAD`). Re-recording the same SHA is idempotent (`run_state.py:355-366,416-422`). `prompt_for` (`issue_watcher.py:1615`) and `github-issue-repair/SKILL.md` instruct this.
- `validate_attempt` (runs before any PR exists, `issue_watcher.py:1222-1259,1586-1612`): requires `attempt.head_sha == git rev-parse HEAD` of the worktree **and** `attempt.head_sha` ∈ the set of commit-receipt values. Set membership, not order (receipts reload as key-sorted JSON, R2-3). No commit receipt = reject (removes the shortcut at `~:1254`). It never reads the PR.
- PR binding happens later, at merge time only (`reconcile_pull_requests`): the recorded `head_sha` must equal the PR `headRefOid`, and the merge uses `--match-head-commit <head_sha>`.
- Lite mode (`worker_mode == "lite"`, which returns before reading the ledger): there is no repair ledger, so it requires `attempt.head_sha == worktree HEAD` and the same merge-time pin; docs state lite mode has no reviewed-commit receipt.

### C5a Approval binding (#20, U4 implements)
- Scope approval (run gate): binds `plan_sha256`. A plan change (re-registration, `run_state.py:274-284`) invalidates it → `NEEDS_REPLAN → TRIAGE`; new run approval required.
- Publication approval (package gate): binds `plan_sha256` + `head_sha` = the worktree `git rev-parse HEAD` at approval time. At publication the current HEAD is re-read from git (not from receipts); any difference invalidates the approval, even when no new receipt was recorded (R2-11).
- Invalidation moves the run/package back to `AWAIT_PUBLICATION_APPROVAL`; the existing approve command (`run_state.py:290-304`) is accepted again from that state and records the new `head_sha`. The error message names that command.
- Legacy ledger rows without these fields = not approved; same error and same re-approval path.

### C6 Attestation (#4)
Argv (each updater has its own ~25-line copy; the skill updater ships standalone):
`["gh","attestation","verify",str(archive),"--repo",FORK,"--signer-workflow",f"{FORK}/{signer_workflow}","--source-ref",f"refs/tags/v{version}","--format","json"]`, timeout 120 s, `FORK`/`signer_workflow` from C9. Releases are created **only** by a `v*.*.*` tag push (no `workflow_dispatch`, R2-1), so the source ref is always that tag. Accept iff exit 0 **and** the parsed JSON is a non-empty list where some element's `verificationResult.statement.subject[*].digest.sha256` equals the locally computed SHA-256 of `archive`. Reject (`UpdateError`, nothing extracted, installed tree unchanged) on: `FORK` null, `gh` missing, timeout, non-zero exit, unparsable JSON, digest mismatch. Order: streamed download with byte cap → checksum → attestation → lock (C8) → extract to staging → swap.

### C7 `tests/test_portability_scan.py` (parent; auxiliary gate, never sufficient alone)
- One method per unit scanning only its owned files for forbidden tokens: `launchctl`, `LaunchAgents`, `plistlib`, `os.getuid`, `os.kill(` outside `orca_platform.py`, `shell=True`, unguarded `symlink_to(`/`symlinkSync(`, `/tmp` literals, `/bin/sh` in tests, `xdg-open` outside `platform.ts`, `'python3'` TS literal, `command -v`, `/dev/null` in TS, `C:\\` / `/home/`, `Niall-Young/orca-autopilot` outside one allowlisted README attribution line, `list2cmdline`, `node ` runner literal.
- `test_ownership_manifest`: every path in `tests/fixtures/ownership.json` exists, or is marked `"new": true` **and** its unit is not yet merged (R2-13); no path has two owners in the same wave.
- `test_release_workflow_pins`: every `uses:` in `.github/workflows/*.yml` matches `@[0-9a-f]{40}`; no top-level `contents: write`; `release.yml` has no `workflow_dispatch`.
- `test_release_source`: C9 file parses; `repository` is null or a slug; never the upstream slug.
- At P0.4 the expected-red set is exactly the unit scan methods; the manifest, pins (after P2) and source tests are green or listed.

### C8 Update lock and atomic swap (#15, #16; U5a and U5b each implement their own copy) — simplified (R2-9, R2-10)
- Lock: one per-user path for both updaters and every skills root: `Path.home() / ".orca-autopilot" / "update.lock"`, created with `os.mkdir`, containing `owner.json` {pid, host, tool, started}. Taken after C6 passes and before the first change to installed data. A held lock → error naming the owner; never auto-broken; `--force-unlock` removes it after the user confirms the owner is gone.
- Targets: every directory the run changes — each skills root's managed skill dirs, each per-repo runtime dir it refreshes, and (full installer) the standalone dir and the shim/symlink files.
- Install: for each target, build the new tree in a sibling `<target>.new-<pid>`; when all are built, rename each `target → target.old-<pid>` then `.new → target`. Any failure renames everything already swapped back, deletes the `.new` dirs, releases the lock and exits non-zero. On success delete the `.old` dirs, then release the lock. If a rename-back itself fails, keep `.old` and print its path. No journal and no automatic recovery on a later run.
- Limits: download is streamed in chunks and aborted past 50 MiB (nothing written outside the temp dir); before extraction, total uncompressed ≤ 200 MiB and ≤ 5000 members (one constant each).

### C9 `github-issue-workflow-update/release-source.json` (parent, D5)
`{"repository": "smarkettsai-png/orca-autopilot", "signer_workflow": ".github/workflows/release.yml"}`. Read by `update_workflow.py` (relative to its skill dir), `scripts/orca-autopilot` (from its source/install root's bundled `github-issue-workflow-update/`), `release.yml` guard (`repository == github.repository`, else fail). Replaces `REPOSITORY`, `DEFAULT_RELEASE_REPO` and the installer's `--repo` flag (deleted; dev installs use `--source-from`).

## 3. Units

All `general-purpose` (routing table: ordinary implementation + tests). Peak = 35k + 25k per 1,000 lines read or changed; >90k = dedicated agent, none >180k. Every unit gate also runs: `npx --yes pyright@1.1.414 <owned .py>` 0 E/W; `ruff check <owned .py>` 0; C7 `-k test_<unit>`; `lens_diagnostics` (lsp, full) on owned files 0 E/W or each finding listed with a reason; every unittest command must print `Ran N tests` with N > 0. "Red-first" = written and seen failing on the unit's base before the fix.

| id | goal | owned files | lines (peak) | gate (commands + red-first assertions) | dep |
|---|---|---|---|---|---|
| U1 admin-scheduling | R1/D2: remove LaunchAgent/launchctl/plist/`os.getuid`; C1a lifecycle; `RUNTIME_FILES` for install, diff, refresh, failure rollback (files + schedule state), uninstall, migration of an old 2-file runtime; `resolve_orca_cli` at `:761-769`; `scheduled_command` for precheck/ensure (`:298,:517`); `OrcaTarget.env` on every orca call; `command` timeout (`:32-43`, #11); possibly-unbound `result` `:43`, `connection` `:220`; test loader → `load_script`; docs for new config keys. | `github-issue-autopilot/scripts/autopilot_admin.py`, `tests/test_autopilot_admin.py`, `github-issue-autopilot/SKILL.md`, `github-issue-autopilot/references/orca-automation.md`, `github-issue-autopilot/references/configuration.md` | 2,000 → 85k | `python -X utf8 -m unittest discover -s tests -p "test_autopilot_admin.py"`. Red-first: `test_refresh_installs_all_runtime_files`, `test_refresh_failure_restores_files_and_schedule`, `test_mutations_refused_on_other_host`, `test_show_uses_only_global_flags`, `test_precheck_accepts_spaces_and_non_ascii_paths`, `test_precheck_rejects_quote_on_windows`, `test_inherited_orca_environment_not_forwarded`, `test_admin_timeout_propagates`, `test_runtime_runs_outside_repo`. | C |
| U2 watcher-platform-relay | Ledger `close()` + context manager (WinError 32); `pid_alive` → `process_alive`, `None` skips destructive cleanup at `:464,:780,:823,:929` (#10); `command()` required timeout incl. retry path `:1048-1059` (#11); D7 pre-merge (`:2027-2036`): default blocked, opt-in `shell_argv` + timeout, failure/timeout → no publish (#7); `orca_call` via `OrcaTarget` (argv + env); `WorktreeId`/`same_path`; test loader + no `/tmp`/`/bin/sh` literals. | `github-issue-autopilot/scripts/issue_watcher.py` (phase 1), `tests/test_issue_watcher.py`, `tests/test_watcher_relay.py` (new) | 2,650 → ~101k, dedicated | `... -p "test_issue_watcher.py"` and `... -p "test_watcher_relay.py"`. Red-first: `test_unknown_liveness_never_cleans_up`, `test_pre_merge_blocked_by_default`, `test_pre_merge_timeout_blocks_publication`, `test_command_timeout_on_retry`, `test_posix_worktree_ids_on_windows_host`, `test_orca_cli_command_precedence`, `test_inherited_orca_environment_not_forwarded`, `test_runtime_unavailable_no_cleanup`. | C |
| U3 watcher-publication-security | #2 per C5 (remove shortcut `~:1254`; `prompt_for` `:1615` instructs a receipt per commit; merge-time PR head binding; lite-mode rule); #3/#9 push verified SHA to verified repo (`"origin"` at `:2066,:2138,:2148,:2171,:2181,:2189,:2374,:2527,:2554,:2681`); #6 reject empty labels (`:117-120`) + re-check labels/`updatedAt` before publish (fixture `config()` labels updated); #8 per D8; #12 `_valid_receipt_dict` `:1454-1462`; remaining lens findings in `issue_watcher.py` incl. `load_config:143-170`. | `github-issue-autopilot/scripts/issue_watcher.py` (phase 2), `tests/test_watcher_security.py` (new), `tests/test_issue_watcher.py` (fixture labels only) | 1,700 → ~78k | `... -p "test_watcher_security.py"`, then `... -p "test_*watcher*.py"`. Red-first: `test_missing_receipt_rejected`, `test_head_not_in_receipts_rejected`, `test_receipt_order_irrelevant`, `test_validate_attempt_never_reads_pr`, `test_merge_refused_when_pr_head_differs`, `test_lite_mode_requires_head_match`, `test_one_success_one_unreported_pending`, `test_checks_queried_for_verified_sha`, `test_head_change_between_query_and_merge_refused`, `test_require_ci_without_required_checks_pending`, `test_require_ci_false_publishes`, `test_empty_labels_rejected`, `test_non_string_status_no_crash`. | U2 merged |
| U4 repair-ledger | C5a on run and package gates; legacy rows not approved, named command, re-approval path; receipts per C5 (idempotent same SHA); docs (incl. the commit-receipt step); lens 1 E; loader → `load_script`. | `github-issue-repair/scripts/run_state.py`, `tests/test_run_state.py`, `github-issue-repair/SKILL.md`, `github-issue-repair/references/repair-contract.md` | 1,300 → ~68k | `... -p "test_run_state.py"` (existing two-gate/replan tests `:127-161,181-216` stay green). Red-first: `test_legacy_approval_not_honoured`, `test_replan_invalidates_run_approval`, `test_commits_before_package_approval_allowed`, `test_head_change_without_receipt_invalidates`, `test_reapprove_after_invalidation`, `test_same_sha_receipt_idempotent`. | C |
| U5a skill-updater | D5/C9 source (delete `REPOSITORY`); C6; C8 lock/swap/limits; `filter="data"` when available; lens 2 E/2 W (`:125`); loader `:17-25` → `load_script`. Existing #1 (`:82-97`) and #5 (`:203-234`) tests stay. | `github-issue-workflow-update/scripts/update_workflow.py`, `tests/test_workflow_update.py`, `github-issue-workflow-update/SKILL.md` | 1,300 → ~68k | `... -p "test_workflow_update.py"`. Red-first (urllib stubbing at `:203-234` + `FakeGh`, temp skills root and temp `HOME`/`USERPROFILE` only). Rejection cases, each asserting no staging dir left and installed tree unchanged: `test_null_fork_refuses_network_update`, `test_upstream_asset_rejected`, `test_checksum_ok_no_attestation_rejected`, `test_wrong_signer_rejected`, `test_digest_mismatch_rejected`, `test_gh_timeout_rejected`, `test_gh_missing_rejected`, `test_download_stream_aborts_over_limit`, `test_extract_limit_before_change`, `test_concurrent_lock_refused`. Separate acceptance and failure-path cases: `test_fork_asset_accepted_and_installed`, `test_failed_swap_restores_previous_tree`, `test_rename_back_failure_keeps_old_dir`. | C |
| U5b full-installer | `.cmd` shims on Windows (human use only; internal callers always invoke `[python, script, ...]`), symlinks on POSIX; `chmod` POSIX only; D6 Bun only (`:68-93`); baseline failure `test_build_tui_command_prefers_bun_and_resolves_git_root`; D5/C9 (delete `DEFAULT_RELEASE_REPO`, `--repo`); C6; C8 (same lock path; standalone dir + shims are swap targets); #14 downgrade + asset URL repo == fork; #15 streamed limits (`:465-480`); #5 redirect assertion parity; C4 extensionless fallback if P0.2 requires; `build_release.py` lens 2 E/1 W; loader → `load_script`. | `scripts/orca-autopilot` (+ `scripts/orca_autopilot_cli.py` only if C4 fallback), `scripts/build_release.py`, `tests/test_orca_autopilot_cli.py` | 2,100 → ~88k | `... -p "test_orca_autopilot_cli.py"`. Red-first: the U5a rejection/acceptance/lock/limit list mirrored for the installer, `test_failed_swap_restores_standalone_and_shims`, `test_redirect_drops_authorization`, `test_downgrade_rejected`, `test_foreign_asset_url_rejected`, `test_missing_bun_clear_error`, `test_windows_shim_forwards_args` (Windows only: shim → `echo_argv.py` with spaces and non-ASCII, argv equal). | C |
| U7b board-worker | C3 wiring: worker builds `WorkspaceRef` from `workspace.list` (`hostId`, verbatim `path`, drop `resolve()` at `:60,:81`); one `TrustedWorkspaces`; background refresh `:72-88,287-298` runs `sync()` then git only for trusted refs, with `SAFE_GIT_FLAGS`; `open-autopilot` = the only `trust()` caller; remote → `terminal.create({command: remoteBoardCommand(ref)})`, unknown/disconnected → notification, no local fallback; local → `terminal.create({command: localBoardCommand(...)})` (D6) replacing `:268`; `NULL_DEVICE`; chmod/symlink branch `board-data.ts:1543,1563`; #19a `createDirectIssue(input: DirectIssueInput)` with `--repo` on `gh label create`/`gh issue create` (`:921-943`) and body without paths (`:887-909`; update `board-data.test.ts:42`); lens on owned TS incl. `protocol.ts`. | `orca-plugin/src/board-data.ts`, `orca-plugin/src/worker.ts`, `orca-plugin/src/board-data.test.ts`, `orca-plugin/src/worker.test.ts` (new), `orca-plugin/src/protocol.ts` | 2,300 → ~93k, dedicated | `bun test orca-plugin/src/board-data.test.ts orca-plugin/src/worker.test.ts`. Red-first (`fakeWorkerHost` + `fakeOrcaRunner`, assert recorded calls): `background events run no git for untrusted workspace`, `removed then re-registered path under same id is untrusted`, `remote workspace sends server command string with verbatim path, no local spawn`, `same basename on two hosts targets the right workspace id`, `null hostId denied`, `disconnected host notifies`, `trusted local workspace still refreshes with core.fsmonitor=false`, `windows local board command is a quoted string`, `gh writes carry --repo`, `issue body has no local path`. | C |
| U7a tui-cli | `python3` → `resolvePythonCommand` (`orca-cli.ts:1544,1586,1606`); `xdg-open` → `openUrlCommand` (`:1692`); remove macOS clipboard (`:1945`); #18 match by workspace id + `samePath` (`:146,:359,:1242`); `loadBoardSnapshot` (`:458-482`) runs git only for its own start target (TUI start = user action) with `SAFE_GIT_FLAGS`; #19b Direct Issue (`:1407-1422`) builds `DirectIssueInput` without paths; `app.ts` Bun entry; lens on owned TS. | `orca-plugin/src/tui/orca-cli.ts`, `orca-plugin/src/tui/app.ts`, `orca-plugin/src/tui/attachments.ts`, `orca-plugin/src/tui/tui.test.ts`, `orca-plugin/src/tui/commands.ts`, `orca-plugin/src/tui/input.ts`, `orca-plugin/src/tui/render.ts`, `orca-plugin/src/tui/screen.ts` | 2,600 → ~100k, dedicated | `bun test orca-plugin/src/tui`. Red-first: `snapshot runs git only for start target`, `remote-style posix path not resolved locally`, `terminal match prefers id over basename`, `mixed D:\ and D:/ match`, `direct issue input has no local path`, `windows opens url via rundll32`. | U7b merged |

## 4. Dependencies, isolation and waves

- **Isolation (single writer per tree):** after P0.4 the parent creates one plain git worktree per unit (not Orca worktrees): `git worktree add ../oa-wt/<unit> -b wip/<unit> <base>`, where `<base>` = contract commit `C` for wave-1 units, and the `fork/windows-linux` tip after the dependency merged for U3/U7a. The parent records `<base>` per unit in `ownership.json`. Each child writes only in its worktree.
- **Acceptance check (R2-12):** in the unit worktree, the changed set = `git diff --name-only <base>` ∪ untracked paths from `git status --porcelain --untracked-files=all`. Every path must be an owned path of that unit; any other path → reject the unit, the child redoes it (nothing is reverted by status inference). Then run the unit gate there, commit there (one commit, Simplified-Chinese conventional), merge into `fork/windows-linux` with `git merge --no-ff wip/<unit>` one unit at a time, and re-run that unit's gate on the merged tree.
- **Waves (concurrency 4):** wave 1 = U2, U7b, U5b, U1; as slots free: U4, U5a. Wave 2 = U3 (after U2 merged), U7a (after U7b merged).
- **Integration gates:** I1 after U1 + U5a + U5b merged: refresh through both updaters (temp skills root, temp home, `FakeGh`) leaves runtime dirs with all `RUNTIME_FILES` and an unchanged schedule; a concurrent skill update + full install → one refused by the shared lock. I2 after U7a + U7b: the TUI fake-runner test captures the actual Direct Issue body and both `gh` write argv. Then P4.
- Before every merge and at P4: `git status --short` shows `.archify/` and other pre-existing untracked files unchanged and unstaged.
- Rollback: a failed merged unit is reverted with `git revert -m 1 <merge>`; dependents wait.

## 5. Parent-only sequential steps

- **P0.1 Branch + skills:** `git switch -c fork/windows-linux` from `fix/security-hardening`. Check whether `$gitwork` / `$good-readme` skill files exist; missing → follow the requirements' intent and note it in the final report.
- **P0.2 Baseline (record exit codes and counts):** `python -X utf8 -m unittest discover -s tests` (expected 145 / failures=5 / errors=71); `bun test orca-plugin/src`; tracked-source inventory (`git ls-files`) → every file mapped to one owner in `ownership.json`; `npx --yes pyright@1.1.414` on the inventory and on `scripts/orca-autopilot` (C4 fallback decision); ruff pin (local install asks the user first); `typescript` / `@types/bun` pins; `orca plugin validate . --json`.
- **P0.3 Orca fixtures (read-only):** `orca --version`, `orca environment list --json`, `orca repo list --json`, `orca automations show --help`, `orca automations create --help`; when the environment connects, the same from a server terminal plus `orca worktree list --json` and a `workspace.list` sample. Sanitize into C2; unavailable fields `_unproven`. If local rows show `hostId: null`, amend `parseWorkspaceHost` before P0.4.
- **P0.4 Contract:** write C1-C9 + parent tests + `scripts/check.py`; gate: `... -p "test_orca_platform.py"` green, `bun test orca-plugin/src/platform.test.ts orca-plugin/src/trust.test.ts` green, pyright/ruff/tsc 0 on contract files, C7 red only in unit scan methods (record the list). Commit `chore: 建立跨平台契约、测试替身与可移植性扫描` = commit `C`.
- **P1 Fan-out** per §4.
- **P2 CI:** `.github/workflows/ci.yml`: matrix `windows-latest`, `ubuntu-latest`; Python 3.13 on both + 3.9 on ubuntu; actions SHA-pinned; steps: setup-python, setup-bun (pinned), `python -m pip install ruff==<pin>`, `bun install --frozen-lockfile --cwd orca-plugin`, `python scripts/check.py`, TUI smoke `bun orca-plugin/src/tui/app.ts --help` on both OSes; `permissions: contents: read`. `release.yml`: trigger **only** `push` of tags `v*.*.*`; job 1 tests (read-only, both OSes, `python scripts/check.py`); job 2 guard (C9 `repository == github.repository`, else fail) → build → `actions/attest-build-provenance` on every asset → publish (`contents: write`, `id-token: write`, `attestations: write` only in job 2); Windows `.cmd` shim smoke + ubuntu install smoke replace `macos-latest`/`shasum`. Verified by C7 `test_release_workflow_pins`.
- **P3 Docs:** bilingual `README.md`, `orca-plugin/README.md`: Windows install, Linux server install via relay terminal, Bun requirement (D6), `ORCA_CLI_COMMAND`/`orca-ide`, Python 3.9+, removed LaunchAgent, D7 (not isolation), D8 `policy.required_checks`, C9 fork, commit-receipt step, manual verification `gh attestation verify <file> --repo smarkettsai-png/orca-autopilot --signer-workflow smarkettsai-png/orca-autopilot/.github/workflows/release.yml`. Manifest `orca-plugin.json:8` and README links point to the fork. Gate: README install/schedule/update commands match `--help` output of the changed CLIs. Commit `docs: 更新 Windows/Linux 与 Orca relay 安装说明`.
- **P4 Full validation (exit codes in the final report):** `python scripts/check.py` (0 failures/errors), `orca plugin validate . --json`, `orca plugin test . --json`, `orca plugin check . --json`, `lens_diagnostics` full on the P0.2 inventory. Any unscanned file or inconclusive server result = "validation incomplete", listed by file. Local runs cover Windows; Linux coverage = CI ubuntu jobs (user chose not to run Linux tests locally) plus the relay-simulating tests (`test_watcher_relay.py`, posix-path fixtures, `FakeOrca` host stores).
- **P5 Remote (each step needs explicit user confirmation):** the user creates `smarkettsai-png/orca-autopilot` (public, required for D3) or confirms the parent may run `gh repo create`; add it as remote `fork`; push the branch there; PR inside the fork (never against upstream); both CI jobs green. Release proof: push tag `v0.3.0` in the fork → release job attests and publishes; on Windows run both updaters against it with real `gh` → accept; `gh attestation verify` on a tampered copy (one appended byte) → reject; verify with `--signer-workflow` pointing at upstream → reject; record commands and exit codes. Live relay smoke (server-terminal Automation creates the coordinator terminal, Windows board opens the remote workspace) is a manual user step, UNPROVEN until done.

## 6. Risks

| unit | label | likely failure | parent action |
|---|---|---|---|
| U1 | high-risk (migration) | Old runtimes lack `orca_platform.py`; host stamp differs after a hostname change. | `test_refresh_installs_all_runtime_files` + migration test; host mismatch error tells the user to re-run `ensure` on the new host. |
| U2 | high-risk (data loss) | Liveness false negative → cleanup. | `None` never cleans up (red-first test). One re-dispatch with the failing test, then report. |
| U3 | high-risk (security) | In-flight attempts without receipts are rejected; repos without `policy.required_checks` stay pending. | Intended; README documents both and `require_ci: false`. |
| U4 | high-risk (migration) | Existing approvals dropped. | Intended; error names the approve command; re-approval path tested. |
| U5a/U5b | high-risk (security, data) | Tests touch the real home or skills dir; swap leaves mixed versions. | Tests set temp `HOME`/`USERPROFILE` and skills root; swap-failure tests assert the previous tree is intact. |
| U5b | high-risk (Windows quoting) | Shim mangles args. | Internal callers never call shims (C7 token check); supported range documented and tested. |
| U7a/U7b | high-risk (#17, #18) | `hostId` null for local workspaces → board unusable locally. | Deny is safe; P0.3 checks and amends `parseWorkspaceHost` before P0.4. |
| all | — | Child writes outside its worktree/ownership. | Reject the unit diff (§4). |

## 7. Known facts (children must not re-discover)

Revision 1 facts stand (baseline 145/5/71, WinError 32 ×106, `os.getuid` ×8; line maps for `issue_watcher.py`, `autopilot_admin.py`, `run_state.py`, `update_workflow.py`, `scripts/orca-autopilot`, `orca-plugin`, tests, `release.yml`; pi-lens counts). Added:
- `worker.ts` (304): `tuiScriptPath` from local plugin root `:29-30`; `resolveActiveWorkspace` `:40-66` (`resolve(match.path)` `:60`); `countNeedsYou` `:68-~110` runs `resolveGitRepository` + `inspectLocalBranchSync` `:75,:88`; `openTerminalBoard` `:246-281` (`terminal.create` with a POSIX `command -v bun ... else exec node` string `:268`); background refresh on `agent.status.changed`/`workspace.changed`/15 s poll `:287-298`.
- `orca-cli.ts` `loadBoardSnapshot` `:458-483` calls `resolveGitRepository` and `inspectLocalBranchSync` directly; Direct Issue details with local paths `:1407-1422`. `board-data.ts` body with `SavedAttachment.path` `:887-909`, `gh label create`/`gh issue create` `:921-943`, `merge-tree`/`status` runner `:1138-1173`.
- `scripts/orca-autopilot`: `parse_args` `:640-~680`; `main` `:716-748`; no-flag run = `launch_tui(target)` `:743-744`; `--source-from` local update `:723-727`.
- `autopilot_admin.py`: `command` `subprocess.run` without timeout `:32-43`; install file lists `:630-635,656-676,689-695,713-722,792-804`; `shutil.which("orca")` `:761-769`; disable/remove `:1121-1150`.
- Bundle: `automations.js:35-38` (show flags), `:72` (`--host` is create-only); `automation-destination.js:53-75`; `cli-argument-boundary.js:5-6` (global `environment`, no `host`).
- `orca-plugin/` has `tsconfig.json` but no `package.json` (2026-11-29).
- Fork `smarkettsai-png/orca-autopilot` does not exist on GitHub yet (2026-11-29).

## 8. Coverage

| item | owner |
|---|---|
| #1 path escape — regression kept | U5a |
| #2 HEAD bound to commit receipt | C5, U3, U4 (docs) |
| #3/#9 push verified SHA to verified repo | U3 |
| #4 release signing | D3, D5, C6, C9, U5a, U5b, P2, P5 proof |
| #5 token on redirect — regression parity | U5a, U5b |
| #6 empty labels / re-check | U3 |
| #7 pre-merge credentials | D7, U2 |
| #8 CI expectation | D8, U3 |
| #10 unknown liveness | U2 |
| #11 timeouts | U2 (watcher incl. retry), U1 (admin) |
| #12 non-string status | U3 |
| #13 workflow permissions / SHA pins | P2, C7 |
| #14 downgrade + asset repo | U5b |
| #15 extraction/download limits | C8, U5a, U5b |
| #16 backup + lock | C8, U5a, U5b, I1 |
| #17 background git | C3 `TrustedWorkspaces` + `SAFE_GIT_FLAGS`, U7b, U7a |
| #18 basename terminal match | U7a, U7b (worker id match) |
| #19 `--repo` on gh writes / no local paths | C3 `issue-input.ts`, U7b, U7a, I2 |
| #20 approvals bound to plan + HEAD | C5a, U4 |
| R1 fork, macOS removal | U1, U5b, U7a, U7b, D5 |
| R3 tests on Windows + Linux | every gate, P2 matrix, P4 |
| R4 Orca Windows/Linux + relay | D1, C1, C1a, C2, C3, U1, U2, U7a, U7b, P0.3 |
| R5 pi-lens + linter E/W | C4 (pyright, ruff, tsc incl. tests), P0.2 inventory → owners (`scripts/orca-autopilot` U5b, `protocol.ts` U7b, `tui/commands.ts`/`input.ts`/`render.ts`/`screen.ts` U7a, `tests/test_workflow_update.py` U5a), P4 |
| Process (gitwork, good-readme, `.archify/`) | P0.1, §4, P3, P4 |

### Critical Files for Implementation
- `D:/Claude/job/orca-autopilot/orca-autopilot/github-issue-autopilot/scripts/orca_platform.py` — Python contract: runtime file set, scheduled-command composer, liveness, CLI resolution, env stripping.
- `D:/Claude/job/orca-autopilot/orca-autopilot/orca-plugin/src/trust.ts` — decides whether any background git call may run for a workspace.
- `D:/Claude/job/orca-autopilot/orca-autopilot/github-issue-autopilot/scripts/issue_watcher.py` — holds #2, #6-#12 and the relay seam; two sequential owners.
- `D:/Claude/job/orca-autopilot/orca-autopilot/github-issue-workflow-update/release-source.json` — the only place the fork repository name lives.
- `D:/Claude/job/orca-autopilot/orca-autopilot/scripts/orca-autopilot` — installer/updater: shims, attestation, shared update lock, Bun-only TUI launch.
