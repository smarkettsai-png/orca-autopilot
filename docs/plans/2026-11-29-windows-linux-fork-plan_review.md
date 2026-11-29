# Windows/Linux fork 派工前審查

## Round 1

Verdict: revise

R1–R5、D1–D4 與稽核 #1–#20 在計畫中均可找到對應項目。下列問題出在實際執行路徑、跨單元介面與驗收條件。D1 的 Linux 本機 watcher 架構可保留，需先修正 Windows 外掛與 Linux runtime 之間的交接。

### R1-1 · blocker · D3 / C6 / U5a / U5b / P2 / P3

- **問題**　C6 要沿用兩個更新器的現有發行倉庫。照此實作，fork 將下載 upstream 的發行包並用 upstream 的 signer 驗證。fork 自己發佈且簽署的資產進不了這條更新路徑。
- **證據**　`git remote get-url origin` 回傳 `https://github.com/Niall-Young/orca-autopilot`。`update_workflow.py:24-25,124-125` 的常數是 `REPOSITORY`。`scripts/orca-autopilot:26,491-498,673-675,730-732` 用的是 `DEFAULT_RELEASE_REPO`，並讓 `--repo` 覆寫下載來源。`release.yml:49,59` 用工作流程所在倉庫組連結，再從 git 上下文推斷發佈目標。`orca-plugin.json:8`、`README.md:71,78,176,293,300` 與 `orca-plugin/README.md:29` 也仍指向 upstream。計畫 `:94,129-132` 未建立 fork 身分或分配 manifest 的所有權。
- **修正**　在 P0 把使用者確認的 fork `OWNER/NAME` 與 signer workflow 路徑寫入 C6，指定兩個 updater、release、manifest 與文件的 owner。允許下載的倉庫、asset URL、`gh --repo` 及 `--signer-workflow` 必須指向該 fork。定義 `--repo` 自訂來源的信任政策，避免任意覆寫 signer。發佈明確指定並核對 fork。授權前維持本機開發，若尚無 fork 身分則阻擋已安裝版本的網路更新。兩套 updater 都以假 GitHub、假 `gh` 測試同名 upstream 資產拒收、fork 資產接受，以及 fork 不可用時停止更新。任何網路備援都必須留在已驗證的 fork 來源。雙語文件更新安裝來源與手動下載包的驗證命令。

### R1-2 · blocker · D1 / C2 / C3 / U7a / U7b

- **問題**　D1 把 TUI 放在 Linux，但 Windows 外掛仍從自己的安裝目錄算出 TUI 路徑，再把它與經 Windows 正規化的 repo path 送進 Linux 終端機。`isRemoteRepo` 只有 path 和呼叫端 target，無法確定 workspace 的執行主機。
- **證據**　`worker.ts:30,40-62,246-273` 以本機 plugin root 算出 `tuiScriptPath`，呼叫 `resolve(match.path)`，再把兩個路徑交給該 workspace 的 `terminal.create`。`orca-cli.ts:458-482` 啟動看板時立即使用執行端的本機 Git 與 SQLite。計畫 `:21,72,79-85,112,126` 的契約與 fixtures 沒有遠端安裝入口或 workspace 執行主機識別，也沒有可驗證的「在伺服器端開啟」交接。
- **修正**　C3 定義 workspace id、執行主機 id、原始路徑及路徑格式的來源，並指定已在 Linux 安裝的 TUI 啟動入口。U7b 以可注入的 terminal runner 驗證 Linux workspace 啟動命令只使用伺服器可解析的路徑和執行檔。U7a 驗證同一 workspace id 的回覆對象，涵蓋同 basename、不同 workspace 的反例。C2/C3 共用帶主機身分的 fixture，且包含主機未連線和身分缺失時的行為。

### R1-3 · blocker · D1 / D2 / C1 / U1 / U2

- **問題**　U1 要為 `automations show` 加 `--host`，該命令會拒絕此旗標。計畫也用同一個 `orca.environment` 表示 Automation 目的地與 watcher 的 CLI 連線，未指定從 Windows 建立、由 Linux 自主管理時如何保留 Automation 所在主機。
- **證據**　Orca bundle `out/cli/specs/automations.js:35-38,71-72` 的 `show` 只接受全域旗標與 `id`，`--host` 說明屬於 `create`。`out/shared/cli/cli-argument-boundary.js:5-6` 的全域選項有 `environment`，無 `host`。`out/cli/automations/automations.js:51-55,95-103,149-160,175-177` 的 show/edit/remove 使用所選 client，create 另行路由。`automation-destination.js:53-69` 記載 managed SSH edit 的桌面限制。`automation-format.js:196-208` 的正規表示式是在產生 follow-up 命令時使用，並另外排除以 `--` 開頭的值。`autopilot_admin.py:259,761-769,1121-1150` 目前既無寫入新設定的入口，也用 `shutil.which("orca")` 取代 C1 所提的解析順序。
- **修正**　先列出 create、show、edit、disable、remove、rollback 各自的執行端、旗標及儲存位置，區分執行主機、操控用 CLI client 與本機 runtime path。U1 指定設定建立、重新載入及 refresh 保留欄位的路徑。U2 在 Linux 上使用 server-local CLI 與本機 checkout。C2 fake 依個別命令檢查旗標，並拒絕錯誤 host 的 show/edit/remove。P0 註明 bundle 推論的範圍，未連線情境與排程實際執行仍標 `UNPROVEN`。

### R1-4 · blocker · C1 / U1 / U2 / U5a / U5b

- **問題**　新共用模組沒有進入 per-repository runtime 的安裝與回復清單。來源目錄執行可成功，排程啟動已安裝的 watcher 或 admin 時會缺少 `orca_platform.py`。
- **證據**　計畫 `:34-35` 假定檔案一起安裝。`autopilot_admin.py:630-635,656-676` 只列 admin/watcher 的來源、快照及版本比對，`:689-695,713-722` 也只更新這兩支，`:792-804` 的初始安裝清單相同。`update_workflow.py:329-340` 與 `scripts/orca-autopilot:617-626` 都會使用 runtime refresh。
- **修正**　U1 明確擁有三個檔案的安裝、差異檢查、refresh、失敗回復、卸載與舊 runtime 遷移。C1 確定 helper 檔名、匯入與檔案集合。U1 gate 從獨立 runtime 啟動 admin/watcher，並驗證更新失敗會回復完整檔案集合及既有排程狀態。U5a/U5b 用同一 refresh 介面做各自的整合驗證，整合 gate 排在 U1 後。

### R1-5 · blocker · C3 / U7a / U7b / #17

- **問題**　信任判定最容易落在 `worker.ts` 啟用與定時刷新邏輯，但 U7b 唯一命令只執行 `board-data.test.ts`。TUI 的看板刷新另有一條直接呼叫 Git 的路徑。給某次看板操作授權後，切換 workspace 或更換註冊對象仍需要安全判定。
- **證據**　`worker.ts:72-88,287-295` 先解析 Git/SQLite，再觸發背景刷新。`orca-cli.ts:469-482` 同樣直接呼叫 `inspectLocalBranchSync`。`board-data.ts:1138-1173` 的函式可注入 runner，會執行 `merge-tree` 與 `status`。計畫 `:111-112,145` 只替 U7b 指定信任行為，沒有讓兩條呼叫路徑共用契約。
- **修正**　把信任與遠端判定放到有 runner 和 workspace/授權來源注入點的測試模組，指定唯一 owner，並讓 worker 與 TUI 都走該介面。規定授權綁定主機、workspace 與完整路徑，缺身分時保守處理。gate 驗證背景事件、未註冊、未授權、切換 workspace 與遠端案例都不會觸發禁止的呼叫，並驗證已授權的本機案例仍可運作。

### R1-6 · blocker · §4 / P1 / §6 所有權

- **問題**　多個 child 共用工作樹時，`git status --porcelain` 無法指出各路徑由哪個 child 寫入。照計畫在單元完成後回復範圍外路徑，會誤刪同波其他 child 的合法成果，也無法只提交該單元的可重現結果。
- **證據**　計畫 `:117-120,128,146` 將 U1/U2/U5b/U7a 放同波、要求共用工作樹，並用 status 差異判斷及回復範圍外路徑。`git status --short --branch` 也確認 `.archify/` 與 `docs/` 是未追蹤的既有資料。DWF `separate-before-serializing-shared-state` 要有實際隔離或單寫入者控制。
- **修正**　派工規格改成每個 child 從明確的基準產生可獨立驗證的變更，父代理合併、按路徑驗收、暫存與提交。若只能共用工作樹，依序授權唯一寫入者並禁止用全域 status 逆推來源或回復檔案。明列 U2 提交及 gate 通過才交給 U3，並在整合時再次核對使用者原有未追蹤路徑。

### R1-7 · blocker · C6 / P2 / P5 / #4、#13

- **問題**　計畫用 P5 的 release dry-run 當真實 attestation 證明，但 P5 只有分支、PR 與一般 CI，沒有可觸發實際簽章與驗證的門檻。兩個更新器可能只通過對自行捏造的 JSON 的測試。
- **證據**　計畫 `:23,94,129,132,142` 要求 fail closed、宣稱 P5 dry-run，卻未定義任何 release proof 步驟。現有 `release.yml:3-6` 只由 `v*.*.*` tag push 觸發。安裝的 `gh attestation verify --help` 確認 JSON 中 digest 位於 `verificationResult.statement.subject`，也支援 `--source-ref` 讓驗證綁定指定 ref。
- **修正**　C6 寫明實際 JSON shape、digest 比對、來源 tag/ref 與 signer 限制。為兩套 updater 指定肯定與拒收案例，至少覆蓋 checksum 正確但無簽章、錯 signer、錯 digest、逾時及無可用 `gh`，並斷言未解壓、未安裝。P2/P5 加經授權、可明確觸發的 fork release 驗證，在公開發佈前驗證實際兩類資產及拒收結果，記錄權限隔離及固定 SHA 的檢查命令。無法獲取簽章證明時將發佈設為待辦。

### R1-8 · blocker · C1 / U1 / U5b / Windows 命令邊界

- **問題**　計畫以 `subprocess.list2cmdline` 當 Windows 殼層的命令組合器，並以 `.cmd` 的 `%*` 加單一引號參數當驗收。前者是 Windows argv 的序列化，不能證明經未知 shell 執行的命令仍有相同的引數。後者仍經批次殼層解析。
- **證據**　計畫 `:44-45,105,110,138,143` 已標示 Windows precheck shell 與 shim 引數為風險。`autopilot_admin.py:298,517` 傳送的確是字串，bundle `automations.js:76-78` 也只描述 precheck 的退出行為。`tests/test_orca_autopilot_cli.py:45-51,104-133` 目前驗證 symlink 與 argv，未啟動 Windows shim。
- **修正**　分別指定本機 argv、Orca 字串執行和 Windows shim 的執行器及安全的引數契約。採用可在 CI 單獨測試的組合器，對未確認能正確運送的輸入明確拒絕。U1/U5b gate 在 Windows 用無副作用的 echo-argv 目標，驗證空白、引號與合法特殊字元的完整轉送，並測試不支援的輸入會被拒絕。將 Orca 真正採用的 shell 留在需驗證的部署條件中。

### R1-9 · major · U7a / U7b / C3 / #19

- **問題**　U7a 只改 TUI 包裝層無法消除 Direct Issue 內的本地附件路徑，且 U7a 的目標目前要求修改 U7b 的共同呼叫端行為。`--repo` 的資料來源也未列入共用契約。
- **證據**　`orca-cli.ts:1407-1422` 將本機路徑組進 `details`。`board-data.ts:887-909,921-943` 的共用函式另把 `SavedAttachment.path` 寫進 Issue 內文，並呼叫 `gh label create`、`gh issue create`。`board-data.test.ts:42` 現在明確要求內文含本地附件路徑。計畫 `:111-112,184` 把兩項分到不同單元。
- **修正**　保留 U7b 對 `board-data.ts` 與其測試的唯一所有權，讓兩側透過一個明定的 Issue 輸入契約交接已驗證的 `OWNER/NAME` 與可公開的附件資料。U7a 移除 Direct 包裝層的路徑。U7b 修改共用 body 與 gh 介面。兩邊的 gate 各自驗證自己的呼叫邊界，整合 gate 檢查實際送出的 body 與兩個 gh 寫入 argv。

### R1-10 · major · C4 / §3 / P2 / P4 / R5

- **問題**　計畫把全 repo 的診斷清理交給現有 file owners，但有未分配的程式，且 P4 可列理由帶著未解診斷結束。CI 缺少對目前 TS 診斷未能確認的可重現檢查。
- **證據**　權威需求 `:20,46` 要求修全 repo 的 Pyright 與 linter E/W。計畫 `:88,101,131,160,190-195` 的 C4 排除 TS，P4 只列 `.py`/`.ts` 並容許剩餘結果。`scripts/orca-autopilot` 是無副檔名的 Python，`orca-plugin/src/protocol.ts`、`src/tui/commands.ts`、`input.ts`、`render.ts`、`screen.ts` 沒有實作 owner。`tests/test_workflow_update.py:17-25` 仍有可見的 Optional loader 群組，U5a 沒列遷移到 C2 的步驟。
- **修正**　P0 以 tracked source inventory 跑完整 Python/TS/linter 基準，納入無副檔名的入口，將找到的問題交給唯一 owner。C4 寫出完整 include 及解譯器。P2/P4 指定可重現的 Python/linter/TS 驗證命令與必要工具，並將 `orca plugin validate/test/check . --json` 的退出碼列入 P4。未掃到的範圍或伺服器無結果記為驗證未完成。

### R1-11 · major · U3 / #8

- **問題**　「每筆已回報的 check 都是 SUCCESS」仍會讓部分檢查尚未出現的 PR 通過。計畫沒有定義預期 check 清單與待合併 HEAD 的關聯。
- **證據**　稽核 `:71` 要求預期檢查全部成功。`issue_watcher.py:2104-2108,2203-2222,2619-2620` 目前只取 `statusCheckRollup`，對回傳清單分類。計畫 `:107,140` 只描述每一筆及空清單，並承諾 `require_ci: false` 仍能發佈。
- **修正**　U3 明定預期集合的來源與缺少資訊時的行為。先比對待合併的 SHA，再檢查預期結果齊全且明確成功。測試部分成功、未知狀態、舊 HEAD 的結果，以及使用者明確停用 CI 要求的路徑。

### R1-12 · major · C1 / U2 / #7

- **問題**　C1 刪除幾個環境變數後，仍讓候選程式碼以發佈帳號執行，並保留該帳號的憑證設定。這無法兌現「pre-merge 指令不具備發佈權限」的安全目標。
- **證據**　稽核 `:70` 指出候選目錄的測試會帶著使用者 `gh` 權限。計畫 `:40-44,106` 複製原環境只刪固定鍵。`issue_watcher.py:2027-2032` 會在候選 worktree 執行指令。`update_workflow.py:57-68` 與 `scripts/orca-autopilot:349-370` 已實際把已登入的 `gh` credential store 當作無 token 環境變數時的來源。
- **修正**　C1 指定 pre-merge 驗證的權限邊界，涵蓋帳號的持久化 Git/gh 憑證與認證代理。若支援的執行環境無法隔離，對不受信任的候選內容停用此路徑並回報。U2 用注入的假 runner 測試執行邊界、憑證狀態及逾時後的拒絕發佈行為。

### R1-13 · major · C5 / U3 / U4 / #2、#20

- **問題**　計畫說舊 approval 應重審，但沒有定義失效後如何重新核准，也沒有明定 scope 階段與 publication 階段各自綁定的 plan/HEAD。C5 的固定 `head` receipt key 會在同一 run 再次提交時遇到既有不可覆寫的 receipt。
- **證據**　`run_state.py:48-57,274-284` 允許 `NEEDS_REPLAN → TRIAGE` 與重新註冊計畫。`:290-304` 對已存在的 approval 會沿用或報衝突，`:316-341` 有 run 與 package 兩種 gate。`:355-366,416-422` 的 receipt 以 key 去重，衝突值報錯。計畫 `:91,107-108,141` 只給固定命令和提示使用者重新核准。現有 `tests/test_run_state.py:127-161,181-216` 已有兩階段批准與重規劃流程。
- **修正**　C5 指定收據所屬 repo/run、何時記錄最終 SHA、同一 run 修訂後的 key 與選取規則。U4 定義兩種 approval 的 hash 來源、失效與重審轉移，將規則同時套用於 run/package。gate 覆蓋舊 ledger 初次升級、重規劃、預期的實作 HEAD 變動，以及最終核准後的 HEAD 變動。U3 用同一組收據語義測試合法發佈與缺收據/錯 SHA 的拒絕，整合後再跑兩個 focused gate。

### R1-14 · major · C2 / C7 / U1–U7 / P0–P4

- **問題**　命令語法可以執行，但若干 done-when 只指定整個 suite 或字串掃描，缺少對照基準與能證明每個單元修正的案例。C7 在 U2 與 U3 掃同一份實作，無法單獨證明 U3 的安全變更。
- **證據**　計畫 `:96-107,109-112,124-131,170,176` 未將 U1 的 admin timeout 或 U5b 的 #5 回歸放入相應單元正文。U2/U3 都執行 `test_*watcher*.py`。U5a 的 #1 Windows separator 與 #5 redirect 案例當前已存在於 `tests/test_workflow_update.py:82-97,203-234`，適合保留作為保護，無法證明尚待修的 #4/#15/#16。`autopilot_admin.py:32-43` 的 `subprocess.run` 和 `issue_watcher.py:1048-1059` 的重試都無 timeout。
- **修正**　把 C7 當輔助 gate，依 unit 明列測試檔、命令、預期收集數、應先失敗的斷言及涵蓋的風險。U2 與 U3 各跑 `python -X utf8 -m unittest discover -s tests -p "test_watcher_relay.py"`、`python -X utf8 -m unittest discover -s tests -p "test_watcher_security.py"`，整合仍跑 watcher 全套。U1、U2 分別驗證逾時從實際入口傳遞，且中斷的更新、排程或發佈不造成副作用。U5b 列入與 U5a 對等的 redirect 斷言。P0.2 先記現有基準，P0.4 新增 C4/C7 後再記合約基準與預期紅燈。

### R1-15 · major · U5a / U5b / C6 / #15、#16

- **問題**　只有 skill updater 認得更新鎖，full installer 仍能同時更新相同技能目錄和 per-repo runtime。也未界定更新中斷後的鎖與備份如何恢復。
- **證據**　`update_workflow.py:322-343` 的下載、解壓、備份與 rollback 位於同一暫存交易。`scripts/orca-autopilot:594-596,617-626` 會寫入 skills 並 refresh runtime。計畫 `:109-110` 只讓 U5a 建鎖，且兩單元沒有共享狀態的擁有者或互斥契約。
- **修正**　在合約寫明 canonical 安裝目標、取得鎖的時點與跨 updater 互斥規則，以及程序中斷後保留備份、辨識待回復交易的流程。U5a/U5b 用不碰真實使用者目錄的 fixture 測試兩種更新同時指向相同目標、rollback 本身失敗、下載超限及解壓超限，斷言後者發生在已安裝資料變動前。

### R1-16 · major · U5b / U7a / U7b / P2 / Node fallback

- **問題**　移除 Bun shebang 後，Node 仍無法載入現有 TUI 模組。U5b 與 U7b 保留 Bun→Node 的分支，但計畫只有 Bun 測試與檢查 Node argv 的測試。
- **證據**　`scripts/orca-autopilot:68-93` 直接以 `node <app.ts>` 啟動，`worker.ts:268` 同樣直接執行。`app.ts:9-22` 使用無副檔名的相對 import，`tests/test_orca_autopilot_cli.py:124-134` 僅驗證組出的 argv。在本機 Node v24.19.0 執行 `node --input-type=module -e "import './orca-plugin/src/tui/app.ts'"`，以 exit 1 和 `ERR_MODULE_NOT_FOUND` 失敗，缺少 `./attachments`。
- **修正**　明定支援的 Node 版本與實際載入方式，把可執行入口和直接、外掛兩個呼叫端的交接寫入契約。Windows 與 Ubuntu 的 CI 各用 Node 真正載入安裝後的 TUI，再用 Bun gate 驗證 Bun 路徑。若產品決定只支援 Bun，需同步修改需求解讀、兩個呼叫端與文件。

### R1-17 · major · §5 / 專案規則 / P2–P5

- **問題**　計畫列出分支、提交與雙語 README，但尚未把兩個強制技能的進入與完成門檻寫進派工。P2 權限與驗證步驟也缺少可跨單元追蹤的 release gate 與發佈回復條件。
- **證據**　repo `AGENTS.md:5-18` 要求實作前載入 `$gitwork`、`$good-readme`，完成雙語 README gate、隔離暫存與提交，缺條件要報確切阻礙。權威需求 `:23-27` 已指出本機技能缺失時依其意旨執行，並要求保留 `.archify/`。計畫 `:124-132` 有保留路徑與本端驗證命令，沒有指定技能檢查點、授權前的 release gate 結果或發佈回復／擁有者。
- **修正**　在 P0 記錄實際能否載入兩個技能，缺檔時採用需求 `:23` 的對應程序，保存可查核的基準與隔離暫存資料。P3/P4 明列 README 雙語、安裝／排程／更新參考的一致性與 plugin gate。P2/P5 指定每個 job 的工具安裝、對應的檢查命令及結果、失敗停止點與未出貨版本的處理人。任何遠端操作維持 P5 的授權條件。

### R1-18 · minor · §3–§4 / 單元估算

- **問題**　U1 的估算加總寫錯，且 `runs alone` 與同波派工的關係容易讀成互斥。
- **證據**　計畫 `:101,105-106,119` 使用 `35k + 25k/1,000`，U1 的 1,500 + 450 是 1,950 行，約 83.75k。U2 約 98.75k。DWF `references/sizing.md:13-17` 對超過 90k 的限制是單一 agent 只接該 unit，任何 agent 不超過 180k。各工作單元用 `general-purpose` 符合 routing 表，這次獨立、跨契約的 D2 審查使用 `deepc` 符合 `references/agent-routing.md:7-9,20-26`。
- **修正**　更正 U1 算式。將 U2 標為專屬 agent，並在每波分別標明併發量與每個 agent 的輸入總量。保留現行的實作路由。

### 審查核對

- 結構檢查比對 8 個單元、26 個不同路徑及稽核 #1–#20。只有 `issue_watcher.py` 列給 U2/U3 兩次，計畫已有 U2→U3 順序。`tests/test_watcher_relay.py`、`tests/test_watcher_security.py` 是明列的新檔，其餘單元路徑均存在於 Git。建議將這個清單比對納入 C7 前置檢查，依 owner、交接 gate 與每個實際測試檔驗證，並拒絕零個測試的結果。
- 核對 bundle `orcad-server.js:1885` 的 Linux `PATH` 與 `ORCA_CLI_COMMAND` 注入受 `isPackaged` 及 CLI shim 成功建立所約束，並找到 `orcad-template/out/cli/index.js`。`automations.js:72` 的 `--host` 和 `automation-format.js:199-202` 的 follow-up 過濾也已核對。此證據只來自 Orca 1.4.281 靜態 bundle。實際連線的 relay、排程 shell 與發佈 attestation 仍是 `UNPROVEN`。
- 核對 `issue_watcher.py:114-116,1196-1218,2911` 與 `autopilot_admin.py:297-298,516-517,803-804` 的本機路徑、子程序呼叫與 runtime 邊界。`python -X utf8 -B -m unittest discover -h`、`bun test --help`、`gh attestation verify --help` 均 exit 0。Orca `plugin validate/test/check` 的語法已從 bundle `out/cli/specs/plugin.js:51-82` 核對。本輪只做靜態查核、唯讀 CLI 確認與上述 Node 載入測試，Windows/Python 和 Bun 全套結果仍待修訂計畫後的實作 gate。
- 查核來源為程式索引及逐行原始碼。Markdown、release YAML 和外部 Orca bundle 屬 `[graph: NOT-CODE, verified by text search (tier 2)]` 的計畫佐證範圍。

### Planner response (Revision 2)

- R1-1 fixed: §1 D5、§2 C9（`release-source.json` 唯一來源，null 時停用網路更新、release guard 失敗、刪除 `--repo`）、C6、U5a/U5b 拒收／接受案例、P2 guard、P3 文件、P5 fork 內 PR 與發佈。
- R1-2 fixed: §1 D1（`workspace.list` 的 `hostId`，bundle `plugin-host-api-workspace-methods.js:81,215`、`execution-host.js:241-257`）、C3 `WorkspaceHost`/`WorkspaceRef`/`remoteBoardCommand`（伺服器已安裝的 `orca-autopilot <path>`，`scripts/orca-autopilot:743-744`）、C2 帶 hostId 的 fixture（同 basename、null、未連線）、U7b/U7a gate。
- R1-3 fixed: §2 C1a 生命週期矩陣（全部在 repo 所在主機用本機 CLI，不加 `--host`/`--environment`，移除 `orca.environment`）、建立主機戳記與換主機拒絕、C2 fake 依命令檢查旗標與分主機儲存、U1 設定寫入／重新載入／refresh 保留欄位、`resolve_orca_cli` 取代 `:761-769`；排程實際執行標 UNPROVEN。
- R1-4 fixed: C1 `RUNTIME_FILES`、U1 安裝／差異／refresh／回復／卸載／舊 runtime 遷移與 `test_runtime_runs_outside_repo`、§4 I1 在 U1+U5a+U5b 之後。
- R1-5 fixed: C3 `trust.ts`（父代理唯一 owner，授權綁 host+workspace+路徑，缺身分拒絕）、所有在 workspace cwd 起子程序的 `board-data.ts` 匯出都需 `LocalGitGrant`、U7b/U7a 的背景事件／未註冊／切換／重註冊／遠端／已授權本機 gate。
- R1-6 fixed: §4 每單元一個 plain git worktree（自契約提交 `C`），父代理按路徑審 diff、在該樹跑 gate、提交、逐一合併；U3/U7a 在前置單元合併且 gate 通過後才建樹；不再用 status 逆推或回復；`.archify/`、`docs/` 未追蹤檔每次合併前核對。
- R1-7 fixed: C6（JSON shape、digest 比對、`--source-ref`、signer、拒收清單且斷言未解壓未安裝）、P2 `workflow_dispatch` prerelease、P5 實際 release proof（接受／竄改拒收／錯 signer 拒收），無 attestation 時發佈待辦、owner 使用者。
- R1-8 fixed: C1 刪除 `list2cmdline`，改 `portable_command`（安全字元集，不支援輸入丟 `UnsafeCommandArgument`）、`shell_argv` 只用於使用者自寫的 pre-merge 字串、echo-argv 在 cmd/PowerShell/sh 往返測試；U5b shim 僅供人用、內部呼叫一律 argv、Windows shim 轉送測試；Orca 實際 shell 留為部署條件。
- R1-9 fixed: C3 `issue-input.ts`（`RepositorySlug`、無路徑的 `PublicAttachment`、`DirectIssueInput`）、U7b 擁有 `board-data.ts` body 與 gh argv（含更新 `board-data.test.ts:42`）、U7a 只改 `orca-cli.ts:1407-1422` 包裝層並排在 U7b 之後、§4 I2 檢查實際 body 與兩個 gh argv。
- R1-10 fixed: P0.2 tracked source inventory 映射唯一 owner、C4 pyright include／無副檔名 fallback、`ruff.toml`、`tsconfig.json` + 固定版本 tsc、未分配檔分給 U5b/U7a/U7b/U5a、P2/P4 指令含 `orca plugin validate/test/check . --json`、未掃到 = 驗證未完成。
- R1-11 fixed: §1 D8（`gh pr checks --required` ∪ `ci.required_checks`、比對 `headRefOid`、空集合 pending、`ci.require: false` 明確停用）、U3 red-first 測試；`--required` 旗標於 P0.2 實測，否則 UNPROVEN 並回報 needs。
- R1-12 fixed: §1 D7（候選內容預設停用，opt-in 才以 `isolated_env` + timeout 執行，逾時／失敗不發佈）、C1 `isolated_env` 涵蓋 HOME/GH_CONFIG_DIR/GIT_CONFIG_GLOBAL/SSH agent/GCM、U2 red-first 測試。
- R1-13 fixed: C5（key = commit SHA、取最新收據、與 worktree HEAD 及 PR headRefOid 相符、同 SHA 冪等）、C5a（scope 綁 plan hash，publication 綁 plan hash + HEAD，失效轉移與重審命令）、U4/U3 red-first 測試。
- R1-14 fixed: §3 每單元明列測試檔、命令、red-first 斷言與 `Ran N tests`（N>0）；C7 改為輔助 gate；U2/U3 各跑自己的新檔再跑 watcher 全套；U1 admin timeout、U2 retry timeout、U5b redirect 斷言入正文；P0.2 記基準、P0.4 記合約後預期紅燈。
- R1-15 fixed: §2 C8（同一鎖路徑跨兩 updater、取鎖時點、journal 狀態、中斷回復、rollback 失敗保留備份、限制在變動前檢查）、U5a/U5b 對應測試、I1 同時更新互斥。
- R1-16 fixed: §1 D6 只支援 Bun（移除兩個呼叫端的 Node 分支、缺 Bun 明確錯誤）、P2 兩個 OS 的 TUI smoke、P3 文件；Node 替代方案列出理由後拒絕。
- R1-17 fixed: P0.1 記錄兩個技能是否可載入及缺檔時的對應程序、P3 雙語 README 與 `--help` 一致性 gate、P2 每個 job 的工具與停止點、P5 發佈回復與 owner、遠端操作逐步需授權。
- R1-18 fixed: §3 重算（U1 2,000 行 → 85k；U2 ~101k、U7a ~100k、U7b ~93k 標為專屬 agent），§4 每波列出併發量與每個 agent 輸入量；實作路由維持 general-purpose。

## Round 2

Verdict: revise

### R2-1 · blocker · D5 / C6 / C9 / U5a / U5b / P2 / P5（R1-1、R1-7、R1-17）

- **問題**　P5 要求兩套 updater 接受 `workflow_dispatch` 產生的 prerelease。正式更新入口找不到這個版本，技能 updater 即使拿到該 metadata 也會拒絕。P2 沒有指定 prerelease dispatch 必須執行於哪個 tag，C6 卻固定要求 attestation 來源是 `refs/tags/v<version>`。此外 U5a 把「接受」案例也列進必須斷言未解壓、未安裝的清單。
- **證據**　計畫 `:123-125,151-152,172,175`。`update_workflow.py:103-109` 使用 `/releases/latest` 並拒收 draft/prerelease，`scripts/orca-autopilot:491-498` 同樣查 latest。`scripts/build_release.py:40-57` 要求 tag 與兩處版本相符。[GitHub Releases API](https://docs.github.com/en/rest/releases/releases#get-the-latest-release)
- **修正**　指定從通過 CI 的 SHA 建立符合版本的 tag、dispatch 的 ref 及 stable 發佈的授權與順序。提供隔離的指定版本驗證入口，讓兩套 updater 對 draft/prerelease 的實際資產走與正式更新共用的下載、驗簽及安裝流程，驗證正常資產確實安裝與拒收案例無副作用。正常 latest 入口維持穩定版政策，證明通過後才讓使用者核准正式發佈。

### R2-2 · blocker · D8 / U3（R1-11）

- **問題**　`gh pr checks --required` 的結果只含已回報的 required checks。當其中一項成功、另一項還沒回報且也未列入 `ci.required_checks`，D8 仍可把成功的子集合當成完整預期集合。另一次 `pr view` 的 `headRefOid` 無法證明 checks 查詢當時所讀的 commit。
- **證據**　計畫 `:28,149`。本機 `gh pr checks --help` exit 0，說明為「Only show checks that are required」。同版本 `checks.go:257-308` 從 PR 最後一個 commit 的 `statusCheckRollup` 收集結果，再篩選 required 項目。稽核報告 `:70` 要求預期檢查全部明確成功。[GitHub CLI v2.103.3 原始碼](https://github.com/cli/cli/blob/v2.103.3/pkg/cmd/pr/checks/checks.go#L257-L308)
- **修正**　以明確配置的完整預期清單，或可讀取的有效分支保護與 ruleset，作為獨立於回報結果的來源。對已驗證 SHA 查詢結果並比對檢查身分。預期清單不可得、結果缺項或 SHA 不符時保持 pending。fake 應模擬一項成功、另一項根本未回報，以及兩次查詢之間 HEAD 改變。補上現有 `policy.require_ci` 到新設定的載入與驗收規則（`issue_watcher.py:174,2489`）。

### R2-3 · blocker · C5 / U3 / U4（R1-13、稽核 #2）

- **問題**　C5 要 `validate_attempt` 在驗證收據時同時比對 `PR headRefOid`，但這個驗證也在首次建立 PR 之前執行。此外 C5 用已保存 `receipts` 的插入順序選最新 SHA，而 ledger 重新載入的是依 key 排序的 JSON。現有 lite path 也在讀取 ledger 之前返回，規格沒有說明如何為它記錄並驗證收據。
- **證據**　計畫 `:115-116,149-150,159`。`issue_watcher.py:1222-1259,1586-1612` 先驗證 worker 完成結果，`:2057-2101,2861` 才推送並開 PR。`run_state.py:161,355-366` 將以 SHA 為 key 的字典排序寫入。需求 `:17` 要求以收據完整綁定 HEAD，worker prompts 與文件也要開始記錄。
- **修正**　把本地收據/HEAD、推送的固定 SHA、PR 已存在時的 `headRefOid` 分成明確階段。以持久化事件順序或顯式序號選取最新 commit，並讓 U3 依賴該 U4 contract gate。定義 lite 模式的可驗證收據來源及相應 prompt；加入首次開 PR、重新載入後較新 SHA 的字典序反而較前，以及 lite 未記收據的案例。

### R2-4 · blocker · C3 / U7b（R1-2）

- **問題**　遠端分支有可送入 Orca 終端機的字串，Windows 本機分支改用 `{cmd, args}`，卻未定義如何透過現有 `terminal.create` 啟動。照表定契約接線會碰到 API 型別不符，或另行啟動處於 Orca 之外的程序。
- **證據**　計畫 `:89-90,153`。Orca 1.4.281 bundle `shared/plugins/workers/plugin-host-api-workspace-methods.js:160-165,254-262` 只接受 `workspaceId`、`title` 與 `command: string`，在新終端機的 shell 執行 command。現有 `worker.ts:268-273` 正是透過 command 啟動。
- **修正**　為本機 Windows/Linux 終端機明定符合 API 的 Bun 啟動方式、實際 shell 邊界及可攜的路徑傳遞。讓 fake 嚴格套用 Orca 的 request shape，分別驗證本機 Windows 含空白路徑可啟動、遠端只在指定 workspace 啟動，以及 Bun 不存在時的訊息。實際 Orca shell 行為保留為 UNPROVEN 直到部署驗收。

### R2-5 · major · C3 / U7a / U7b（R1-5）

- **問題**　C3 的 `LocalGitGrant` 只有共通 brand，授權檔案路徑仍由呼叫端另外傳入。`GrantStore` 只能新增和查詢，沒有實現切換、移除後重註冊時要求掉權的狀態規則。TUI 端也沒有取得可信任 `WorkspaceRef` 與 registered 清單的入口，只接收本機路徑便被視為授權動作。
- **證據**　計畫 `:88,96-101,108,153-154`。`worker.ts:269-273` 將 workspace id 用在 Orca 呼叫。`orca-cli.ts:458-482` 的入口目前接收目標路徑與 runner；Orca bundle `plugin-host-api-workspace-methods.js:214-221` 將計畫倚賴的 `workspace.list` 列為 worker 專用。
- **修正**　讓 grant 解析出受授權的 host、workspace 與 cwd，或在共用程序邊界核對其綁定值和目前授權狀態。明定切換、註冊變更、直接 CLI 啟動及 Windows→Linux 終端機交接各自可信的身分來源與撤銷時點。測試既有 grant 不能用在另一 cwd、切回已撤銷 workspace 仍須重新授權，並從實際 TUI 入口驗證合法本機／伺服器工作區。

### R2-6 · major · C1 / C1a / U1 / U2（R1-3）

- **問題**　C1a 省略 `--environment` 後即假定 CLI 操作目前主機的 runtime。CLI 還支援由環境選擇 runtime。若繼承 `ORCA_ENVIRONMENT`，建立與管理指令可被送給另一個 runtime，`hostname|platform` 卻仍會將該 ID 記在目前主機名下。
- **證據**　計畫 `:48-54,65-75` 只禁止 CLI flags，C2 fake 依 `FAKE_ORCA_HOST` 選 store。需求 `:42` 明載 `--environment <id|name>` 或 `ORCA_ENVIRONMENT`；`:39` 說明排程是實際 watcher 啟動路徑。
- **修正**　指定本機 runtime 選擇所需的環境契約，移除非本機的目標覆寫或在變更前驗證實際選到的 runtime。需要保留 Orca 注入的本機連線資料。新增繼承 `ORCA_ENVIRONMENT` 的生命週期案例，驗證 create、show、edit、remove 和 rollback 都不會觸碰錯誤 store。

### R2-7 · major · C1 / C2 / U1 / U5b（R1-8）

- **問題**　`portable_command` 對每個元素做 ASCII 安全字元限制，會拒絕正常 Windows 使用者、Python 和 checkout 路徑中的空白與非 ASCII。計畫把該函式定為排程唯一組合器，卻只驗證這些輸入會被拒絕，因此無法支援這類安裝。Windows shim 與 fake 的 `%*` 也尚未列明可承諾的引數範圍。
- **證據**　計畫 `:42-45,63,68,74,147,152`。`autopilot_admin.py:296-298,305` 將 `sys.executable`、admin 腳本和 repo config 路徑組成必須可執行的排程字串。需求 `:16,19,27` 要支援 Windows 路徑與 relay，路徑由本機環境組合。
- **修正**　提供有實測的 shell 交接或資料與命令分離的啟動入口，讓常見含空白與中文的 Python、runtime、config 路徑可以排程。Windows shim 和 fake 要有一致且明確的引數契約。以實際 argv 回傳測正常路徑、支援的引號與明確拒絕的輸入。

### R2-8 · major · D7 / C1 / U2（R1-12）

- **問題**　同帳號 opt-in 仍讓不受信任的候選程式進入擁有發佈權限的 OS 帳號。fake runner 的環境變數斷言只證明 scrub 生效，無法證明該帳號的持久化憑證或認證代理受到隔離。
- **證據**　計畫 `:27,46,148,182` 自述 `isolated_env` 是 best effort。`update_workflow.py:57-68` 與 `scripts/orca-autopilot:349-370` 示範無 token 環境變數時，流程仍可讀取當前帳號的 `gh` 認證。第一輪修正條件要求無法隔離時停用不受信任的候選命令（本檔 `:75-79`）。
- **修正**　對不受信任的候選內容維持停用，直到可在獨立執行身分下驗證無法取得發佈憑證。若打算保留同帳號模式，須把它列成使用者需明確接受的 #7 範圍例外，並定義受信任候選內容的授權來源。保留預設拒絕、逾時無發佈及例外路徑回歸測試。

### R2-9 · major · C8 / U5a / U5b / I1（R1-15）

- **問題**　C8 說有鎖即拒絕，同時要求下一次執行從非 committed journal 自動回復。兩個條件都會出現在活躍更新期間。計畫也用單一 skills root 派生鎖，未涵蓋 full installer 一次更新多個 skills roots、或不同 skills roots 共用 per-repo runtime 的情況。
- **證據**　計畫 `:133-136,161`。`scripts/orca-autopilot:144-179,594-626` 可寫多個 skills dirs 再更新 runtimes，`update_workflow.py:317-343` 從單個 root 更新同類 runtime。C8 `backing-up` 狀態未說明如何確認哪些舊檔已有完整備份。
- **修正**　以實際寫入目標定義兩工具共用的互斥範圍。先取得同一組鎖才容許變更或回復，明定活鎖與無法證實已中斷的情境都拒絕，並以 journal 確認每個目標的備份及狀態。測試活躍 writer 同時遇到 recover、不同 roots 重疊到同一 runtime、備份中斷及 rollback 失敗。

### R2-10 · major · C6 / C8 / U5a / U5b（R1-14、R1-15）

- **問題**　計畫只在下載完後檢查壓縮大小。這無法限制超限資產在下載中持續佔用記憶體或磁碟。C8 列出的交易範圍也沒有納入 full installer 在技能與 runtime refresh 前寫入的 standalone 目錄和 shim，後段失敗仍可能留下不同版本的元件。
- **證據**　計畫 `:125,133-136,151-152`。稽核報告 `:77` 明說「串流時就限制大小」。`scripts/orca-autopilot:570-580,594-626` 先安裝 standalone 與 CLI，後更新技能、plugin 與 runtime。`update_workflow.py:96-99` 已有一個下載上限檢查可供保留。
- **修正**　定義兩 updater 的串流讀取上限、暫存清除和停止條件，測無 Content-Length 的超限回應會提早中止。列出 full install/update 的所有持久化目標及提交點或失敗回復範圍，從正常更新入口注入後段失敗，檢查既有 CLI、技能與排程仍可用且版本一致。

### R2-11 · major · C5a / U4（R1-13）

- **問題**　scope 的重規劃路徑已有指向，publication 仍只定義何時失效。實際 HEAD 改變但尚未新增收據時，C5a 按目前文字仍使用同一個舊 SHA；錯過舊核准的合法重審也沒有對應狀態轉移。單純顯示 `approve` 指令不足以令既有 run 或 package 回到可核准狀態。
- **證據**　計畫 `:118-121,150,184`。`run_state.py:48-57,290-304,316-341` 只在指定狀態允許 `approve`，已有核准會沿用或報衝突，run 和 package 均有獨立轉移。稽核報告 `:82` 要求 HEAD 或計畫改變即作廢。
- **修正**　規定兩 gate 從哪裡取得 canonical plan digest 與當前實際 HEAD，何時在持有 ledger 鎖時驗證、將 stale approval 歸檔及回到可核准狀態。測舊 ledger 升級後真正完成重審、無新收據的 HEAD 變動、再次核准，以及修訂後的 run/package 兩種遠端寫入 gate。

### R2-12 · major · §4 / P0.2 / P1（R1-6、R1-17）

- **問題**　`git diff --name-only <C>` 看不到未追蹤路徑，會漏檢 child 新增檔或範圍外輸出。U3/U7a 從已合併的 `fork/windows-linux` 建立，其 `<C>` 差異反而會列出大量合法的前置單元檔案，依流程必須拒絕這些 unit。`status --short` 也只能確認未追蹤狀態，不能證明原本檔案內容未變。
- **證據**　計畫 `:79,148-149,153,158-162,168`。`git status --short --branch` exit 0，既有 `.archify/` 與 `docs/` 均未追蹤。需求 `:23-24` 要求隔離暫存及保留 `.archify/`。
- **修正**　記錄每個 worktree 建立時的實際 base SHA，比對該 base 的 tracked/staged 變更及 `git ls-files --others --exclude-standard`，核准後只暫存 owner 清單中的路徑，再審 staged diff。對既有受保護路徑保存檔案清單及內容基準，合併前驗證。若兩技能可用，P0.1 應明列動手前完整載入，並由父代理在提交前執行其 gates（`AGENTS.md:5-18`）。

### R2-13 · major · C2 / C7 / P0.4 / U1–U7（R1-14）

- **問題**　P0.4 要求 contract base 的 C7 只有 unit 掃描案例失敗，`test_ownership_manifest` 卻要求 gate 測試檔已存在。三個新 gate 檔案依 §3 由後續 child 新增，P0.4 無法同時滿足兩條規則。
- **證據**　計畫 `:79,127-131,148-149,153,170-171` 分別指定 ownership manifest、`test_watcher_relay.py`、`test_watcher_security.py` 及 `worker.test.ts`。它們在 P0.4 提交之後才有 owner 開始工作。
- **修正**　讓 P0.4 明確承認標為 planned 的 gate 檔，owner 驗收時要求存在並收集非零測試，P4 檢查所有 planned 都已兌現。指定 D8、release 與更新交易的 focused gate，由實際入口的測試來證明結果。

### R2-14 · major · C4 / §3 / P2 / P4（R1-10、R1-17）

- **問題**　C4 允許因 Bun 型別缺失而讓 tsc 排除所有 TS 測試，C4/P4 沒有替這些檔案安排另一個可重現的零診斷 gate。P2 明列 `ruff check .`，卻未列固定 Ruff 版本的安裝步驟，發佈測試 job 也沒有引用一份可重用的完整工具與命令清單。
- **證據**　計畫 `:110-113,143,168,172,174,225`。需求 `:20,46` 要求全 repo 的 E/W 清理，現有診斷清單包含測試檔。`P0.2` 說 CI 會安裝 Ruff，P2 的具體 steps 則只列 setup-python 和 setup-bun。
- **修正**　固定 Bun 測試型別依賴，或提供覆蓋所有 `*.test.ts` 的獨立型別檢查。使 P2 CI 與 release 測試重用具備固定 Node/TypeScript、Bun、Python、Ruff 版本與安裝步驟的 gates。P4 以 P0.2 inventory 驗證檢查範圍與結果，亦確認 extensionless Python launcher 的剩餘診斷。

### 審查核對

- 第一輪 18 項皆有 Revision 2 回覆。R1-4、R1-9、R1-16、R1-18 的修訂可結案。其餘待修點已對應至上列項目。
- 唯讀結構檢查核對 8 個實作單元與 #1–#20 的覆蓋表，找到 3 個在 P0.4 尚未交付的 gate 檔。Round 2 以計畫、需求、原始碼、Orca 1.4.281 bundle 與 GitHub CLI 來源作交叉驗證。[graph: NOT-CODE, verified by text search (tier 2)]
- 實際 relay／Automation 執行、Windows 終端機啟動及 GitHub 發佈證明仍為 UNPROVEN。

### Parent-applied (no re-review) — Revision 3

Round caps reached (2 planner, 2 deepc). The user confirmed D1-D8 defaults, D5 = `smarkettsai-png/orca-autopilot`, and asked to trim scope. Applied in plan Revision 3:

- R2-1: release only on `v*.*.*` tag push (no `workflow_dispatch`); C6 source ref always the tag; U5a acceptance split from rejection cases; P5 proof via tag `v0.3.0`.
- R2-2: D8 expected set = `policy.required_checks`; results queried per verified SHA (`commits/<sha>/check-runs`, `/status`); merge pinned with `--match-head-commit`; reuses `policy.require_ci`; FakeGh models unreported check and head change.
- R2-3: C5 uses set membership + worktree HEAD; `validate_attempt` never reads the PR; PR binding at merge time; lite-mode rule stated.
- R2-4: `remoteBoardCommand` / `localBoardCommand` both return the `terminal.create` command string.
- R2-5: GrantStore/branded grant replaced by `TrustedWorkspaces` (exact host+id+path, `sync()` drops removed entries, re-registration untrusted).
- R2-6: `OrcaTarget.env` strips `ORCA_ENVIRONMENT` / `ORCA_PAIRING_CODE`; tests in U1 and U2.
- R2-7: `portable_command` replaced by `scheduled_command` (POSIX `shlex.join`; Windows double-quoting, rejects `"` `%` `!`); spaces/non-ASCII accepted and round-trip tested.
- R2-8: D7 no longer claims isolation; `isolated_env` removed; opt-in documented as same-user.
- R2-9, R2-10: C8 simplified to a per-user lock + staged directory swap (no journal/auto-recovery); covers all roots, runtimes, standalone dir and shims; streamed download cap.
- R2-11: publication approval re-reads HEAD from git; invalidation returns to `AWAIT_PUBLICATION_APPROVAL`, re-approval tested.
- R2-12: acceptance check = `git diff --name-only <unit base>` ∪ untracked from `git status --porcelain --untracked-files=all`; base recorded per unit.
- R2-13: ownership entries carry `new`; missing allowed only until the unit merges.
- R2-14: `orca-plugin/package.json` with pinned `typescript` + `@types/bun`; tsc includes tests; `scripts/check.py` is the single command list for CI and P4; ruff pinned install step.
