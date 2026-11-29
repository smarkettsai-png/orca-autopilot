# Repair contract

Use these structures for plans, evidence, and PR handoff. Keep facts, inferences, and user approvals distinguishable.

## Work-package plan

Register a JSON object with a `packages` array. Each package has:

```json
{
  "id": "pkg-1",
  "title": "Observable outcome",
  "issue_urls": ["https://github.com/owner/repo/issues/123"],
  "status": "PROPOSED",
  "risk": "low",
  "depends_on": [],
  "relationships": [],
  "predicted_paths": ["src/component/"],
  "acceptance_criteria": ["Observable result"],
  "verification": ["command or concrete manual check"]
}
```

Requirements:

- `id` is unique within the run and uses lowercase letters, digits, and hyphens.
- `status` starts as `PROPOSED`; update it through `run_state.py package`, never by editing the ledger.
- `risk` is `low`, `medium`, or `high`; only approved low-risk packages are parallel candidates.
- Every `depends_on` value resolves to another package in the same plan, without self-dependencies or cycles.
- `relationships` entries use `blocked-by`, `duplicate-of`, `same-root-cause`, or `conflicts-with` and identify the related package or Issue.
- Predicted paths are advisory. Acceptance criteria and verification entries must be observable and non-empty.

## 核准與提交回執

- 範圍核准記錄 `plan_sha256`，涵蓋 run 的 `PREPARE` 和套件的 `APPROVED`。套件狀態更新不影響計畫雜湊。從 `NEEDS_REPLAN` 登錄計畫會清除舊核准，並將 run 移至 `TRIAGE`。在 `AWAIT_SCOPE_APPROVAL` 執行 `run_state.py approve --run-id <id> --kind scope --actor <actor>`。
- 發布核准記錄 `plan_sha256` 和核准時的 `head_sha`。run 和套件的發布關卡會從該 worktree 重新讀取 Git HEAD。計畫或 HEAD 變更時，就算沒有新回執，舊核准也會失效。缺少綁定欄位的舊核准同樣失效。
- 發布核准失效時，run 與待發布套件回到 `AWAIT_PUBLICATION_APPROVAL`。重新審查後，在原 worktree 執行 `run_state.py approve --run-id <id> --kind publication --actor <actor>`，再重試 `PUBLISH_APPROVED` 和 `PUSH_AND_DRAFT_PR`。
- 每次提交後以 `git rev-parse HEAD` 取得完整 SHA，並以同一 SHA 作為 `receipt --kind commit` 的 `--key` 和 `--value`。重錄同一 SHA 不會新增回執或事件。完整模式在建立 PR 前以集合比對 HEAD 與提交回執。Lite 模式沒有經審查的提交回執，仍須比對 worktree HEAD，且合併時固定使用已驗證的 SHA。

## Evidence package

Produce one evidence package per implemented work package:

```markdown
## Work package

- ID:
- Linked Issues:
- Base SHA:
- Head SHA:
- Branch:

## Change

- Root cause or rationale:
- Changed files:
- Scope deviations:

## Acceptance evidence

| Criterion | Evidence | Result |
| --- | --- | --- |

## Verification

| Command or check | Base result | Branch result | Exit code |
| --- | --- | --- | --- |

## Review

- Independent reviewer:
- Anti-gaming checks:
- Skipped checks and reason:
- Residual risks:
```

Do not mark a package verified when a criterion lacks evidence, the relevant baseline cannot be distinguished, or the independent review found unresolved scope drift.

## Failure classes

- `transient`: tool timeout, temporary network failure, or unavailable runner; retry only within budget.
- `needs-replan`: newly discovered dependency, overlap, or invalid verification contract.
- `needs-human`: product ambiguity, missing authority, or materially uncertain trade-off.
- `unsafe`: secret exposure, destructive action, security-sensitive scope, or policy conflict.
- `verification-failed`: the candidate does not meet its contract.
- `integration-conflict`: individually valid packages fail when combined.

Every failure record includes the package, state, evidence, attempted commands, retry count, and recommended next action.

## Draft-PR handoff

The draft PR includes:

1. Linked Issues using neutral references such as `Relates to #123` unless closing is separately approved.
2. Base/head SHAs and package dependencies.
3. Root cause and implementation summary.
4. Acceptance-criteria mapping and exact verification evidence.
5. Skipped checks, residual risks, and explicit agent provenance.
