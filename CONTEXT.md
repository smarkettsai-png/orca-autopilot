# Orca Autopilot

Orca Autopilot 將 GitHub Issue 與控制台需求交給 Orca Agent 處理。本詞彙表定義此情境的專用用語。

## Language

**工作類型（Work Type）**：
Autopilot 啟動 Agent 的目的分類：Issue 修復、PR 衝突解決、Issue 撰寫、本地直改、分支同步。
_Avoid_: 任務、Task、角色、Role

**通用設定（General Setting）**：
一個 Agent 在沒有專屬設定時使用的模型與 Effort。
_Avoid_: 預設設定、全域設定

**專屬設定（Work Type Override）**：
一個 Agent 在某個工作類型使用的模型與 Effort，整組取代通用設定。
_Avoid_: 任務設定、Profile
