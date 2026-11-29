---
name: github-issue-workflow-update
description: 從最新穩定版 GitHub Release 更新已安裝的 GitHub Issue Workflow 技能組，並重新整理已安裝的 Autopilot 執行環境。使用者要求更新、升級或查詢 issue-workflow 更新時使用。原始碼工作區及其他技能請走各自的更新流程。
---

# GitHub Issue Workflow 更新

更新程式管理目前 Agent 技能根目錄下的四個 GitHub Issue Workflow 技能。發行來源和簽署工作流程由本技能的 `release-source.json` 指定。

## 查詢更新

使用 Python 3.9 以上版本執行以下指令。從 JSON 結果回報已安裝版本與最新穩定版。

```sh
python scripts/update_workflow.py check
```

## 安裝更新

使用者明確要求更新時，直接執行以下指令。若主機提示檔案系統或網路權限，依提示取得授權。

```sh
python scripts/update_workflow.py apply
```

安裝前會驗證封裝的 SHA-256，以及指定 GitHub 儲存庫、簽署工作流程與版本標籤的 GitHub artifact attestation。網路更新需要 `gh`。`release-source.json` 的 `repository` 為 `null` 時，網路更新會停止。需要從信任的本機原始碼目錄安裝時，使用 `python scripts/update_workflow.py apply --source-from <目錄>`。

更新會取代受管理技能內的本機修改、重新整理各 Autopilot 執行環境，並保留設定、SQLite 狀態、日誌、嘗試記錄和工作樹。技能更新器與完整安裝程式共用使用者家目錄下的 `.orca-autopilot/update.lock`。遇到鎖定時，先確認結果列出的擁有者程序已結束，再執行 `python scripts/update_workflow.py --force-unlock` 並輸入 `yes`。

成功後回報前一版、安裝版本及已重新整理的執行環境數量。若目前對話尚未重新載入技能，請使用者開始新對話。

- `blocked` 或 `rolled-back` 時，回報錯誤訊息與安裝狀態。
- `partial-update` 時，回報受影響的項目及結果列出的 `.old-<pid>` 備份路徑，供手動復原。
