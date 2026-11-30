import { existsSync } from 'node:fs'
import { basename, dirname, join, posix, win32 } from 'node:path'
import {
  buildSystemHealthAlerts,
  defaultRunner,
  extractTerminalQuestion,
  fetchGithubIssuesWithStatus,
  findAutopilotConfigForRepo,
  hasAutopilotReceipt,
  hasHandoffCreatedIssue,
  inspectLocalBranchSync,
  isHandoffSessionTitle,
  looksLikeLocalAttentionNeeded,
  mergeBoardItems,
  readLedgerIssues,
  readLocalDevLock,
  resolveGitRepository,
  resolvePluginRootDir,
  syncBundledSkillsAndCli
} from './board-data'
import type { CommandRunner } from './board-data'
import { localBoardCommand, parseWorkspaceHost, remoteBoardCommand, SAFE_GIT_FLAGS, samePath } from './platform'
import type { HostPlatform, WorkspaceRef } from './platform'
import type { NeedsYouItem } from './protocol'
import { TrustedWorkspaces } from './trust'

interface WorkspaceRow {
  id: string
  path: string
  hostId?: string | null
  projectId?: string | null
  name?: string
}

interface AgentRow {
  terminalId?: string | null
  state?: string
  task?: { title?: string }
  title?: string
  stateStartedAt?: number
  agent?: string
}

export interface WorkerHostMethods {
  'workspace.readContext': () => Promise<{ workspaceId?: string | null } | null>
  'workspace.list': (params: { includeStatus: boolean }) => Promise<{ workspaces?: WorkspaceRow[] }>
  'agents.list': (params: { workspaceId: string }) => Promise<{ agents?: AgentRow[] }>
  'terminal.read': (params: { terminalId: string; maxLines: number }) => Promise<{ lines?: string[] }>
  'terminal.create': (params: { workspaceId: string; title: string; command: string }) => Promise<{ terminalId: string }>
  'terminal.focus': (params: { terminalId: string }) => Promise<{ focused: boolean }>
  'statusBar.update': (params: { id: string; text: string; tone: 'warning' | 'neutral'; tooltip: string }) => Promise<unknown>
  'notifications.show': (params: { title: string; body: string }) => Promise<unknown>
}

export interface WorkerApi {
  host: {
    call<M extends keyof WorkerHostMethods>(method: M, ...args: Parameters<WorkerHostMethods[M]>): ReturnType<WorkerHostMethods[M]>
  }
  commands: { register(command: 'open-autopilot', handler: () => Promise<string>): void }
  events: { on(event: 'agent.status.changed' | 'workspace.changed', handler: () => Promise<void>): void }
  log(message: string): void
}

const POLL_INTERVAL_MS = 15_000

// A bare `orca` from the worker resolves to Orca.exe in the app folder on Windows, so use the bundled CLI.
function resolveOrcaCli(): string {
  const resources = (process as { resourcesPath?: string }).resourcesPath
  const bundled = resources ? join(resources, 'bin', process.platform === 'win32' ? 'orca.exe' : 'orca') : ''
  return bundled && existsSync(bundled) ? bundled : 'orca'
}

function orcaResult<T>(res: { stdout: string; stderr: string; exitCode: number }, label: string): T {
  if (res.exitCode !== 0) throw new Error(label + ' 失敗：' + (res.stderr.trim() || res.stdout.trim()))
  return (JSON.parse(res.stdout) as { result: T }).result
}

interface WorkerOptions {
  runner?: CommandRunner
  pluginRoot?: string
  stateRoot?: string
  platform?: HostPlatform
}

export default function activate(
  orca: WorkerApi,
  { runner = defaultRunner, pluginRoot = resolvePluginRootDir(), stateRoot, platform }: WorkerOptions = {}
) {
  const tuiScriptPath = join(pluginRoot, 'src', 'tui', 'app.ts')
  const paths = (platform ?? process.platform) === 'win32' ? win32 : posix
  const pathStyle = paths === win32 ? 'windows' : 'posix'
  const backgroundRunner: CommandRunner = (cmd, args, options) =>
    runner(cmd, cmd === 'git' ? [...SAFE_GIT_FLAGS, ...args] : args, options)
  try {
    syncBundledSkillsAndCli(dirname(pluginRoot))
  } catch (err) {
    orca.log('bundled skills/cli sync skipped: ' + String(err))
  }
  const notifiedIds = new Map<string, string>()
  const activeBoardTerminals = new Map<string, string>()
  const trusted = new TrustedWorkspaces()
  let pending: Promise<unknown> = Promise.resolve()

  // Serialize workspace snapshots with explicit opens so an older snapshot cannot restore trust.
  function enqueue<T>(operation: () => Promise<T>): Promise<T> {
    const result = pending.then(operation)
    pending = result.catch(() => {})
    return result
  }

  async function resolveActiveWorkspace() {
    try {
      const ctx = await orca.host.call('workspace.readContext')
      const { workspaces = [] } = await orca.host.call('workspace.list', { includeStatus: true })
      const registered = workspaces.map((row) => {
        const ref: WorkspaceRef = { workspaceId: row.id, path: row.path, host: parseWorkspaceHost(row.hostId) }
        return { ref, projectId: row.projectId, name: row.name }
      })
      trusted.sync(registered.map(({ ref }) => ref))
      const registeredKeys = new Set(registered.map(({ ref }) => JSON.stringify(ref)))
      for (const key of activeBoardTerminals.keys()) {
        if (!registeredKeys.has(key)) activeBoardTerminals.delete(key)
      }
      const active = registered.find(({ ref }) => ref.workspaceId === ctx?.workspaceId)
      return { active, registered, contextId: ctx?.workspaceId }
    } catch (err) {
      trusted.sync([])
      activeBoardTerminals.clear()
      throw err
    }
  }

  async function countNeedsYou(): Promise<{
    projectName: string
    needsYou: NeedsYouItem[]
  } | null> {
    const { active, registered } = await resolveActiveWorkspace()
    if (!active || !trusted.isTrusted(active.ref)) return null

    const gitInfo = await resolveGitRepository(active.ref.path, backgroundRunner)
    const rootPath = gitInfo.rootPath
    const autopilot = findAutopilotConfigForRepo(rootPath, gitInfo.repository, stateRoot)

    const related = registered.filter(({ ref, projectId }) =>
      ref.host.kind === 'local' && (
        (Boolean(active.projectId) && projectId === active.projectId) || samePath(ref.path, rootPath, pathStyle)
      )
    )

    const [ledgerRows, ghResult, branchSync] = await Promise.all([
      autopilot ? readLedgerIssues(autopilot.dbPath, runner) : Promise.resolve([]),
      fetchGithubIssuesWithStatus(rootPath, runner),
      inspectLocalBranchSync(rootPath, backgroundRunner)
    ])
    const githubIssues = ghResult.issues
    const activeRepairRows = ledgerRows.filter(
      (r) => r.status === 'running' || r.status === 'claimed' || r.attempt_status === 'running'
    )
    const localLock = readLocalDevLock(rootPath)

    const agentQuestions: NeedsYouItem[] = []
    for (const { ref, name } of related) {
      const isPrimaryRepoWs = samePath(ref.path, rootPath, pathStyle)
      try {
        const res = await orca.host.call('agents.list', { workspaceId: ref.workspaceId })
        for (const agent of res.agents || []) {
          if (!agent.terminalId) continue
          const agentState = String(agent.state || '')
          const isExplicitWait =
            agentState === 'blocked' || agentState === 'waiting' || agentState === 'permission'
          const agentTitle = agent.task?.title || agent.title || ''
          const isDoneOrIdle = agentState === 'done' || agentState === 'idle'
          const isHandoffDone = isDoneOrIdle && isHandoffSessionTitle(agentTitle)

          const matchedRepairRow = isDoneOrIdle
            ? activeRepairRows.find(
                (r) =>
                  (r.orca_worktree_id && r.orca_worktree_id === ref.workspaceId) ||
                  (r.worktree_path && samePath(r.worktree_path, ref.path, pathStyle)) ||
                  agentTitle.includes(`#${r.issue_number}`)
              )
            : undefined
          const isRepairDone = Boolean(matchedRepairRow)
          const isMatchedLocalLock = Boolean(
            localLock &&
              isPrimaryRepoWs &&
              ((localLock.terminalId && localLock.terminalId === agent.terminalId) ||
                (!localLock.terminalId && !isHandoffDone && !isRepairDone))
          )
          const isLocalDoneCandidate =
            isDoneOrIdle && isPrimaryRepoWs && !isHandoffDone && !isRepairDone

          if (!isExplicitWait && !isHandoffDone && !isRepairDone && !isLocalDoneCandidate) continue

          let output = ''
          try {
            const readRes = await orca.host.call('terminal.read', {
              terminalId: agent.terminalId,
              maxLines: 40
            })
            output = (readRes.lines || []).join('\n')
          } catch {
            output = ''
          }

          if (
            isHandoffDone &&
            hasHandoffCreatedIssue({
              output,
              repository: autopilot?.repository || gitInfo.repository,
              githubIssues,
              agentUpdatedMs: agent.stateStartedAt || Date.now()
            })
          ) {
            continue
          }

          if (isRepairDone && hasAutopilotReceipt(output)) {
            continue
          }

          if (
            isLocalDoneCandidate &&
            !isExplicitWait &&
            !isMatchedLocalLock &&
            !looksLikeLocalAttentionNeeded(output)
          ) {
            continue
          }

          agentQuestions.push({
            id: `agent-${agent.terminalId}`,
            kind: 'agent-question',
            title: matchedRepairRow
              ? `#${matchedRepairRow.issue_number} ${matchedRepairRow.title}`
              : isMatchedLocalLock && localLock
                ? localLock.title
                : agentTitle || `${name || basename(ref.path)} 中的助手需要你确认`,
            question: extractTerminalQuestion(output),
            terminalId: agent.terminalId,
            workspaceId: ref.workspaceId,
            agentName: agent.agent || 'Agent',
            state:
              agentState === 'blocked'
                ? 'blocked'
                : agentState === 'permission'
                  ? 'permission'
                  : 'waiting',
            updatedAt: new Date(agent.stateStartedAt || Date.now()).toISOString()
          })
        }
      } catch {
        continue
      }
    }

    const systemAlerts = buildSystemHealthAlerts({
      repository: autopilot?.repository || gitInfo.repository,
      autopilotInstalled: Boolean(autopilot),
      autopilotLabel: autopilot?.label,
      pollIntervalSeconds: autopilot?.pollIntervalSeconds,
      maxConcurrentWorkers: autopilot?.maxConcurrentWorkers,
      githubError: ghResult.error,
      branchSync,
      ledgerRows,
      githubIssues
    })

    const merged = mergeBoardItems({
      ledgerRows,
      githubIssues,
      agentQuestions,
      systemAlerts,
      publication: autopilot?.publication ?? null
    })
    return {
      projectName: basename(rootPath),
      needsYou: merged.needsYou
    }
  }

  async function refreshStatusBarAndNotify() {
    try {
      const summary = await countNeedsYou()
      if (!summary) return
      const count = summary.needsYou.length
      await orca.host.call('statusBar.update', {
        id: 'autopilot-status',
        text: count > 0 ? `Autopilot · ${count} 待处理` : 'Autopilot',
        tone: count > 0 ? 'warning' : 'neutral',
        tooltip:
          count > 0
            ? `${summary.projectName} 有 ${count} 件事需要你回复或确认（点击打开 Orca Autopilot）`
            : `在终端打开 ${summary.projectName} 的 Orca Autopilot 控制台 (TUI)`
      })

      // Once answered, the same terminal's next question notifies again. Only this project's
      // ids, or switching projects would repeat every notification.
      const currentIds = new Set(summary.needsYou.map((item) => item.id))
      for (const [id, project] of notifiedIds) {
        if (project === summary.projectName && !currentIds.has(id)) notifiedIds.delete(id)
      }
      for (const item of summary.needsYou) {
        if (!notifiedIds.has(item.id)) {
          notifiedIds.set(item.id, summary.projectName)
          await orca.host.call('notifications.show', {
            title: `${summary.projectName} 需要你确认`,
            body: item.title
          })
        }
      }
    } catch (err) {
      orca.log(`status bar refresh failed: ${String(err)}`)
    }
  }

  // Paired-server workspaces are absent from workspace.list and refused by terminal.create;
  // the Orca CLI can target that server. shortcut: opens a new tab per click, reuse needs the CLI handle.
  async function openPairedServerBoard(workspaceId: string) {
    const cli = resolveOrcaCli()
    const { environments = [] } = orcaResult<{ environments?: { id: string }[] }>(
      await runner(cli, ['environment', 'list', '--json'], { timeoutMs: 15_000 }), 'orca environment list')
    for (const { id } of environments) {
      const listed = await runner(cli, ['worktree', 'list', '--environment', id, '--json'], { timeoutMs: 15_000 })
      if (listed.exitCode !== 0) continue
      const { worktrees = [] } = orcaResult<{ worktrees?: { id: string; path: string }[] }>(listed, 'orca worktree list')
      const worktree = worktrees.find((row) => row.id === workspaceId)
      if (!worktree) continue
      const command = remoteBoardCommand({ workspaceId, path: worktree.path, host: { kind: 'remote', hostId: 'runtime:' + id } })
      orcaResult(await runner(cli, ['terminal', 'create', '--environment', id, '--worktree', 'id:' + workspaceId,
        '--title', 'Autopilot', '--command', command, '--focus', '--json'], { timeoutMs: 30_000 }), 'orca terminal create')
      return '已在終端開啟 ' + posix.basename(worktree.path) + ' 的 Orca Autopilot 控制台'
    }
    throw new Error('請先在 Orca 左側選擇一個專案工作區。')
  }

  async function openTerminalBoard() {
    try {
      const { active, contextId } = await resolveActiveWorkspace()
      if (!active && contextId) return await openPairedServerBoard(contextId)
      if (!active?.ref.path) throw new Error('請先在 Orca 左側選擇一個專案工作區。')
      const { ref } = active
      if (ref.host.kind === 'unknown') throw new Error('無法辨識所選工作區的執行主機。')

      const name = (ref.host.kind === 'remote' ? posix : paths).basename(ref.path)
      const key = JSON.stringify(ref)
      const existingTerminalId = activeBoardTerminals.get(key)
      if (existingTerminalId) {
        try {
          const focused = await orca.host.call('terminal.focus', { terminalId: existingTerminalId })
          if (focused.focused) {
            if (ref.host.kind === 'local') trusted.trust(ref)
            return '已切換到 ' + name + ' 的 Orca Autopilot 終端控制台'
          }
        } catch {
          // A stale terminal can be replaced on the same workspace host.
        }
        activeBoardTerminals.delete(key)
      }

      let command: string
      if (ref.host.kind === 'remote') {
        command = remoteBoardCommand(ref)
      } else {
        command = localBoardCommand(tuiScriptPath, ref.path, platform)
        const bun = await runner('bun', ['--version'], { timeoutMs: 3_000 })
        if (bun.exitCode !== 0) throw new Error('需要 Bun 才能啟動看板。請從 https://bun.sh/docs/installation 安裝。')
      }
      const created = await orca.host.call('terminal.create', { workspaceId: ref.workspaceId, title: 'Autopilot', command })
      activeBoardTerminals.set(key, created.terminalId)
      if (ref.host.kind === 'local') trusted.trust(ref)
      try {
        await orca.host.call('terminal.focus', { terminalId: created.terminalId })
      } catch {
        // A headless host may create the terminal without granting focus.
      }
      return '已在終端開啟 ' + name + ' 的 Orca Autopilot 控制台'
    } catch (err) {
      const body = err instanceof Error ? err.message : String(err)
      try {
        await orca.host.call('notifications.show', { title: '無法開啟 Orca Autopilot', body })
      } catch {
        orca.log('Orca Autopilot could not open: ' + body)
      }
      return body
    }
  }

  orca.commands.register('open-autopilot', () => enqueue(openTerminalBoard))

  const refresh = () => enqueue(refreshStatusBarAndNotify)
  orca.events.on('agent.status.changed', refresh)
  orca.events.on('workspace.changed', refresh)
  void refresh()
  const pollTimer = setInterval(() => { void refresh() }, POLL_INTERVAL_MS)
  return () => clearInterval(pollTimer)
}
