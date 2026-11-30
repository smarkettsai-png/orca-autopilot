# Run automatically with Orca Automation

請從儲存庫的執行主機執行 `python scripts/autopilot_admin.py install --repo-path PATH --agent codex`。Windows 本機儲存庫使用本機 Orca，Linux 伺服器上的儲存庫使用該伺服器的 Orca 終端機。CLI 依序採用 `ORCA_CLI_COMMAND`、既有設定的 `orca.cli`，以及平台預設值（Linux 為 `orca-ide`，Windows 為 `orca`）。

The Automation runs its bounded precheck every three minutes. The running coordinator locks `coordinator.lock` in its state directory, and the operating system frees the lock when the process exits. If the lock is held, the precheck reports `healthy`. If the lock is free, the precheck closes leftover `Issue Autopilot Coordinator` terminals, starts one new coordinator, and reports `recovered`. If the restart fails, the precheck reports `recovery-failed` and the next scheduled precheck tries again. The precheck always skips the Agent, so scheduled checks and recovery consume no Agent turn. The Automation prompt, which runs `ensure` in a fresh Agent session, is the fallback when Orca starts a run without the precheck. The coordinator owns Issue polling and supervised worker dispatch.

The generated Automation has these fixed safety fields:

- trigger: `*/3 * * * *`
- workspace mode: existing repository worktree
- session mode: fresh
- precheck timeout: 60 seconds
- missed-run grace: 5 minutes
- prompt: run the installed `ensure` command exactly once; do not inspect Issues or repair code

每個儲存庫的 schema-v3 設定與未追蹤的 Git marker 都記錄 `automation.id` 與 `automation.created_on`。管理工具會在建立 Automation 的主機上查詢、編輯、暫停、移除或復原它。重新執行 `install` 會沿用已驗證的 Automation ID。

Use Orca's GUI to pause or resume the loop. A schema-v3 coordinator checks the Automation before every polling cycle and exits when it is paused or deleted. Existing workers are not forcibly stopped. After resuming, the next scheduled precheck detects the missing coordinator and restores it. `autopilot_admin.py stop` provides the same pause behavior from the CLI while preserving state.

The precheck also validates that the configured path still exists as the exact Git root and remains registered in Orca. The coordinator repeats that check while running. Losing either identity disables the Automation with `paused-missing-workspace`; it does not launch a recovery Agent or delete state. Use `list` and a repository name or immutable ID selector to inspect and stop the installation even after the checkout was removed.

Run administrator-level `doctor` to inspect the watcher and scheduler together. It reads the Automation back through Orca, verifies the installed safety fields, and rejects a missing, paused, or drifted Automation. The check never edits or resumes the Automation.

升級前，請在原本的執行主機停用並移除舊排程。若舊版 Orca Automation 的設定缺少 `automation.created_on`，請在原主機的 Orca 介面移除舊 Automation，再執行 `install`。既有 SQLite ledger 會保留。

`refresh-runtimes --all` 逐一準備同層暫存目錄，再以重新命名替換各儲存庫的 `runtime/`，包含 `autopilot_admin.py`、`issue_watcher.py` 與 `orca_platform.py`。更新會保留設定檔內容與 Automation 原本的啟用狀態。失敗時會復原原目錄與排程，若目錄復原失敗則回報保留的備份路徑。

桌面中斷連線時的排程行為尚未確認。部署時也需確認 Orca 執行 precheck 所用的 shell。

To create or reconcile the GUI entry without enabling it, use `install --disabled`. The former `--no-load` option remains as a deprecated alias for compatibility.

For permanent removal, first accept or explicitly discard every unresolved attempt, then run `autopilot_admin.py uninstall --repository-id ID`. The command exports Automation runs, removes the Automation, and archives the repository-isolated local state. Removing an Orca project or deleting a checkout is not an uninstall operation by itself.
