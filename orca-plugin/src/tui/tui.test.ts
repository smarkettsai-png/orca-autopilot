import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { existsSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { basename, join, relative } from 'node:path'
import { pathToFileURL } from 'node:url'
import test, { after, before } from 'node:test'
import type { BoardSnapshot, SavedAttachment } from '../protocol'
import { fakeOrcaRunner } from '../test-support/fake-orca'
import {
  appendInlineAttachment,
  backspaceWithInlineAttachments,
  removeInlineAttachmentById,
  stripInlineAttachmentTokens
} from './attachments'
import {
  filterSlashCommands,
  isSlashMenuOpen,
  parseSlashCommand,
  splitComposerText
} from './commands'
import { InputParser } from './input'
import {
  buildSystemHealthAlerts,
  extractGithubIssueNumbers,
  extractTerminalQuestion,
  hasHandoffCreatedIssue,
  inspectLocalBranchSync,
  isHandoffSessionTitle,
  looksLikeLocalAttentionNeeded,
  readLocalDevLock,
  resolveInstallRepositoryId,
  type CommandRunner
} from '../board-data'
import {
  attachLocalFilePaths,
  collectOrcaAgentState,
  detectAutopilotRunning,
  formatDefaultTerminalTitle,
  formatOscTitleSequence,
  loadBoardSnapshot,
  openUrlInBrowser,
  parseAgentLaunchResult,
  parseLocalFilePaths,
  PI_WORKFLOW_PREAMBLE,
  sanitizeTerminalTitle,
  setOrcaTerminalTitle,
  saveAgentConfig,
  stopAutopilot,
  submitIssueFromTui,
  syncDivergedBranchFromTui,
  type PendingHandoff
} from './orca-cli'
import { IssueBoardTui, parseTuiCliArgs } from './app'
import {
  buildMainRows,
  DEFAULT_SUBMIT_MODE,
  nextIssueKind,
  nextSubmitMode,
  renderTui,
  resolveMainRowUrl,
  resolveSelectedMainRowAction,
  type TuiState
} from './render'
import {
  ANSI,
  PALETTE,
  ScreenBuffer,
  stringDisplayWidth,
  truncateToWidth,
  wrapTextToWidth
} from './screen'

let sandboxRoot: string
const isolatedEnvironment = ['GITHUB_ISSUE_AUTOPILOT_STATE_ROOT', 'ORCA_TERMINAL_HANDLE', 'PI_CODING_AGENT_DIR'] as const
const previousEnvironment = new Map(isolatedEnvironment.map((key) => [key, process.env[key]]))

before(() => {
  sandboxRoot = mkdtempSync(join(tmpdir(), 'orca-tui-tests-'))
  process.env.GITHUB_ISSUE_AUTOPILOT_STATE_ROOT = join(sandboxRoot, 'state')
  process.env.PI_CODING_AGENT_DIR = sandboxRoot
  delete process.env.ORCA_TERMINAL_HANDLE
})

after(() => {
  for (const [key, value] of previousEnvironment) {
    if (value === undefined) delete process.env[key]
    else process.env[key] = value
  }
  rmSync(sandboxRoot, { recursive: true, force: true })
})

test('snapshot runs git only for start target', async (t) => {
  const sandbox = mkdtempSync(join(tmpdir(), 'orca-tui-snapshot-'))
  t.after(() => rmSync(sandbox, { recursive: true, force: true }))
  const repo = join(sandbox, 'repo')
  const target = join(repo, 'subdirectory')
  const other = join(sandbox, 'other')
  mkdirSync(target, { recursive: true })
  const pending = new Map<string, PendingHandoff>([['other', {
    terminalId: 'other', repoPath: other, title: 'Other workspace', agent: 'codex',
    startedAt: new Date(0).toISOString(), startedMs: 0
  }]])
  const calls: string[][] = []
  const runner: CommandRunner = async (cmd, args) => {
    if (cmd === 'git') {
      calls.push(args)
      if (args.includes('--show-toplevel')) return commandResult(repo)
      if (args.includes('get-url')) return commandResult('https://github.com/acme/demo.git')
    }
    if (cmd === 'gh') return commandResult('[]')
    return { stdout: '', stderr: '', exitCode: 1 }
  }
  const settingsPath = join(sandboxRoot, 'settings.json')
  const enabledModels = ['magpie/codex/gpt-6.1-terra']
  writeFileSync(settingsPath, JSON.stringify({ enabledModels }))
  t.after(() => rmSync(settingsPath))
  const snapshot = await loadBoardSnapshot(target, pending, runner)
  assert.equal(snapshot.repoPath, repo)
  assert.deepEqual(snapshot.piModels, enabledModels)
  assert.ok(calls.length >= 3)
  for (const args of calls) assert.deepEqual(args.slice(0, 4), ['-c', 'core.fsmonitor=false', '-C', target])
})

function commandResult(stdout: string) {
  return { stdout, stderr: '', exitCode: 0 }
}

function projectAgentRunner(
  agents: Array<{ terminalId: string; worktreeId?: string; repo?: string }>,
  terminals: Array<{ handle: string; worktreePath?: string; worktreeId?: string }>
) {
  return fakeOrcaRunner([
    { cmd: 'orca', args: ['agent', 'list', '--json'], result: commandResult(JSON.stringify({ result: { agents } })) },
    { cmd: 'orca', args: ['terminal', 'list', '--json'], result: commandResult(JSON.stringify({ result: { terminals } })) }
  ])
}

test('remote-style posix path not resolved locally', async () => {
  const target = '/srv/remote/demo'
  const runner = projectAgentRunner(
    [{ terminalId: 'remote' }, { terminalId: 'relative' }],
    [{ handle: 'remote', worktreePath: target }, { handle: 'relative', worktreePath: relative(process.cwd(), target) }]
  )
  assert.deepEqual((await collectOrcaAgentState(target, runner)).allAgents.map((agent) => agent.handle), ['remote'])
  if (process.platform === 'win32') {
    const noCommands = fakeOrcaRunner([])
    await assert.rejects(loadBoardSnapshot(target, new Map(), noCommands), /path local to this Orca runtime/)
    assert.equal(noCommands.calls.length, 0)
  }
})

test('terminal match prefers id over basename', async () => {
  const target = '/srv/one/demo'
  const runner = projectAgentRunner(
    [{ terminalId: 'right', worktreeId: 'workspace-one' }, { terminalId: 'wrong', worktreeId: 'workspace-two', repo: 'demo' }],
    [{ handle: 'anchor', worktreeId: 'workspace-one', worktreePath: target }, { handle: 'wrong', worktreeId: 'workspace-two', worktreePath: '/srv/two/demo' }]
  )
  assert.deepEqual((await collectOrcaAgentState(target, runner)).allAgents.map((agent) => agent.handle), ['right'])
})

test('mixed D:\\ and D:/ match', async () => {
  const runner = projectAgentRunner([{ terminalId: 'right' }], [{ handle: 'right', worktreePath: 'D:\\Orca\\Demo' }])
  assert.deepEqual((await collectOrcaAgentState('d:/orca/demo', runner)).allAgents.map((agent) => agent.handle), ['right'])
})

test('direct issue input has no local path', async () => {
  const path = 'D:\\private\\user\\shot.png'
  const repoArgs = ['--repo', 'acme/demo']
  const expectedBody = [
    '## 任务类型', '新功能需求', '',
    '## 期望效果', 'The demo fails.', '',
    '## 验收标准',
    '- [ ] 实现上述期望效果，且不破坏现有正常功能',
    '- [ ] 完成后在总结中用简洁的非技术语言说明改动与验证结果', '',
    '## 附件', '- [截图] shot.png (3 B)'
  ].join('\n')
  const runner = fakeOrcaRunner([
    { cmd: 'gh', args: ['label', 'create', 'agent-ready', '--color', '0E8A16', '--description', 'Ready for automated agent execution', ...repoArgs], result: commandResult('') },
    { cmd: 'gh', args: ['issue', 'create', '--title', 'Fix demo', '--body', expectedBody, '--label', 'agent-ready', ...repoArgs], result: commandResult('https://github.com/acme/demo/issues/8') }
  ])
  const result = await submitIssueFromTui({
    repoPath: tmpdir(), repository: 'acme/demo', autopilotInstalled: false,
    defaultAgent: null, mode: 'direct', kind: 'feature', title: 'Fix demo', details: 'The demo fails.',
    savedAttachments: [{ name: 'shot.png', size: 3, mimeType: 'image/png', path }], pendingHandoffs: new Map(), runner
  })
  assert.equal(result.issueNumber, 8)
  assert.equal(result.savedAttachments[0]?.path, path)
  assert.ok(runner.calls.every((call) => call.args.every((arg) => !arg.includes(path))))
})

test('windows opens url via rundll32', async () => {
  const url = 'https://github.com/acme/demo/issues/8'
  const runner = fakeOrcaRunner([{ cmd: 'rundll32', args: ['url.dll,FileProtocolHandler', url], result: commandResult('') }])
  await openUrlInBrowser(url, runner, 'win32')
  await assert.rejects(openUrlInBrowser('file:///private/demo', runner, 'win32'), /HTTP or HTTPS/)
  assert.equal(runner.calls.length, 1)
})

function makeSampleSnapshot(): BoardSnapshot {
  return {
    projectName: 'demo-app',
    repository: 'acme/demo-app',
    repoPath: join(sandboxRoot, 'demo-app'),
    autopilotInstalled: true,
    autopilotRunning: true,
    defaultAgent: 'codex',
    allowedAgents: ['codex', 'claude'],
    installedAgents: [
      { id: 'codex', name: 'Codex', isDefault: true },
      { id: 'claude', name: 'Claude', isDefault: false }
    ],
    preferredAgent: 'codex',
    syncedAt: new Date().toISOString(),
    error: null,
    needsYou: [
      {
        id: 'agent-1',
        kind: 'agent-question',
        title: '确认是否修改数据库',
        question: '是否需要同时迁移历史数据？',
        terminalId: 'term-1',
        workspaceId: 'ws-1',
        agentName: 'codex',
        state: 'waiting',
        updatedAt: new Date().toISOString()
      }
    ],
    inProgress: [
      {
        id: 'issue-12',
        issueNumber: 12,
        title: '支持终端鼠标点击',
        url: 'https://github.com/acme/demo-app/issues/12',
        statusLabel: '处理中',
        updatedAt: new Date().toISOString()
      }
    ],
    completed: [],
    pullRequests: [
      {
        number: 18,
        title: 'feat: terminal TUI',
        state: 'OPEN',
        isDraft: false,
        url: 'https://github.com/acme/demo-app/pull/18',
        headRefName: 'feat/tui',
        baseRefName: 'main',
        author: 'alice',
        mergeable: 'MERGEABLE',
        reviewDecision: null,
        ciStatus: 'passing',
        updatedAt: new Date().toISOString(),
        mergedAt: null
      }
    ]
  }
}

function makeBaseState(text = ''): TuiState {
  return {
    snapshot: makeSampleSnapshot(),
    loading: false,
    activeTab: 'issues',
    activePane: 'main',
    selectedIndex: 1,
    scrollOffset: 0,
    attentionIndex: 0,
    attentionScroll: 0,
    busyIds: new Set(),
    composer: {
      text,
      mode: DEFAULT_SUBMIT_MODE,
      kind: 'feature',
      followUpOf: null,
      attachments: [],
      submitting: false,
      slashIndex: 0
    },
    modal: { type: 'none' },
    errorNotice: null
  }
}

test('screen utilities compute CJK double-width accurately', () => {
  assert.equal(stringDisplayWidth('abc'), 3)
  assert.equal(stringDisplayWidth('看板'), 4)
  assert.equal(stringDisplayWidth('Issue 看板'), 10)
  assert.equal(truncateToWidth('中文标题很长需要截断', 9), '中文标题…')
})

test('screen utilities wrap mixed CJK and ASCII text within width', () => {
  const lines = wrapTextToWidth('测试第一行内容超过宽度会自动换行', 12, 4)
  assert.ok(lines.length > 1)
  for (const line of lines) {
    assert.ok(stringDisplayWidth(line) <= 12)
  }
})

test('ScreenBuffer hitTest resolves topmost overlay hit-box first', () => {
  const buf = new ScreenBuffer(60, 20)
  buf.addHitBox(0, 0, 60, 20, 'bg')
  buf.addHitBox(10, 5, 12, 1, 'modal-btn', { id: 1 })
  const hit = buf.hitTest(12, 5)
  assert.equal(hit?.action, 'modal-btn')
  assert.deepEqual(hit?.payload, { id: 1 })
  assert.equal(buf.hitTest(2, 2)?.action, 'bg')
})

test('InputParser parses SGR 1006 mouse clicks and wheel events', () => {
  const parser = new InputParser()
  const events = parser.feed('\x1b[<0;15;4M\x1b[<0;15;4m\x1b[<64;10;10M\x1b[<65;10;10M')
  assert.deepEqual(events, [
    { type: 'mouse', kind: 'press', button: 'left', x: 14, y: 3 },
    { type: 'mouse', kind: 'release', button: 'left', x: 14, y: 3 },
    { type: 'mouse', kind: 'scrollUp', button: 'other', x: 9, y: 9 },
    { type: 'mouse', kind: 'scrollDown', button: 'other', x: 9, y: 9 }
  ])
})

test('InputParser parses bracketed paste split across chunks', () => {
  const parser = new InputParser()
  const e1 = parser.feed('\x1b[200~/fixtures/demo')
  const e2 = parser.feed(' shot.png\x1b[201~')
  assert.deepEqual(e1, [])
  assert.deepEqual(e2, [{ type: 'paste', text: '/fixtures/demo shot.png' }])
})

test('InputParser parses arrow keys, shift+enter, shift+tab, ctrl shortcuts and CJK text', () => {
  const parser = new InputParser()
  const events = parser.feed('\x1b[A\x1b[B\x1b[13;2u\x1b[Z\x1b[9;2u\x16你好\r')
  assert.deepEqual(events, [
    { type: 'key', key: 'up', raw: '\x1b[A' },
    { type: 'key', key: 'down', raw: '\x1b[B' },
    { type: 'key', key: 'enter', shift: true, raw: '\x1b[13;2u' },
    { type: 'key', key: 'tab', shift: true, raw: '\x1b[Z' },
    { type: 'key', key: 'tab', shift: true, raw: '\x1b[9;2u' },
    { type: 'key', key: 'v', ctrl: true, raw: '\x16' },
    { type: 'text', text: '你好' },
    { type: 'key', key: 'enter', raw: '\r' }
  ])
})

test('slash command filtering and parsing handle commands, aliases, and arguments', () => {
  assert.equal(isSlashMenuOpen('/'), true)
  assert.equal(isSlashMenuOpen('/bu'), true)
  assert.equal(isSlashMenuOpen('/bug 修复登录'), false)
  assert.equal(isSlashMenuOpen('普通需求'), false)

  const bugMatches = filterSlashCommands('/bu')
  assert.equal(bugMatches[0]?.id, 'bug')

  const parsedInline = parseSlashCommand('/bug 登录按钮点击无响应')
  assert.equal(parsedInline?.kind, 'command')
  if (parsedInline?.kind === 'command') {
    assert.equal(parsedInline.command.id, 'bug')
    assert.equal(parsedInline.arg, '登录按钮点击无响应')
  }

  const parsedAlias = parseSlashCommand('/settings')
  assert.equal(parsedAlias?.kind, 'command')
  if (parsedAlias?.kind === 'command') {
    assert.equal(parsedAlias.command.id, 'agent')
  }

  const parsedUnknown = parseSlashCommand('/doesnotexist')
  assert.deepEqual(parsedUnknown, { kind: 'unknown', name: '/doesnotexist' })

  assert.deepEqual(splitComposerText('第一行标题\n第二行补充说明\n第三行'), {
    title: '第一行标题',
    details: '第二行补充说明\n第三行'
  })
})

test('renderTui renders bottom composer, clickable rows, and inline Claude Code-style slash menu', () => {
  const state = makeBaseState('')
  const rows = buildMainRows(state.snapshot, 'issues')
  assert.equal(rows.length, 2)

  const buf = renderTui(state, 110, 30)
  const actions = new Set(buf.hitBoxes.map((h) => h.action))
  assert.equal(actions.has('focus-composer'), true)
  assert.equal(actions.has('open-settings'), true)
  assert.equal(actions.has('switch-tab'), true)
  assert.equal(actions.has('select-main-row'), true)
  assert.equal(actions.has('approve-agent'), true)
  assert.equal(actions.has('open-reply'), true)
  assert.equal(actions.has('exec-slash'), false)

  // Typing "/" opens the borderless inline slash command list directly above the composer
  const slashState = makeBaseState('/')
  slashState.composer.slashIndex = 1
  const slashBuf = renderTui(slashState, 110, 30)
  const slashHits = slashBuf.hitBoxes.filter((h) => h.action === 'exec-slash')
  assert.ok(slashHits.length >= 5)
  assert.equal(slashHits[0]?.payload, 'bug')
  assert.equal(slashHits[0]?.x, 0)
  assert.equal(slashHits[0]?.w, 110)

  const stripAnsi = (s: string) => s.replace(/\x1b\[[0-9;]*m/g, '')
  const lines = slashBuf.renderLines().map(stripAnsi)
  const selectedRow = lines[slashHits[1]!.y]
  const unselectedRow = lines[slashHits[0]!.y]
  assert.ok(selectedRow.includes('❯ /feature'))
  assert.ok(!selectedRow.includes('│'))
  assert.ok(unselectedRow.includes('  /bug'))
  assert.ok(!unselectedRow.includes('│'))
  // Hairline divider immediately above the first inline command row
  assert.equal(lines[slashHits[0]!.y - 1], '─'.repeat(110))
})

test('inline attachment tokens support insertion, atomic Backspace, click removal, and clean submit stripping', () => {
  const img1: SavedAttachment = {
    name: 'orca-paste-1.png',
    mimeType: 'image/png',
    size: 1024,
    path: join(sandboxRoot, 'orca-paste-1.png')
  }
  const pdf2: SavedAttachment = {
    name: 'spec.pdf',
    mimeType: 'application/pdf',
    size: 2048,
    path: join(sandboxRoot, 'spec.pdf')
  }
  const img3: SavedAttachment = {
    name: 'orca-paste-3.png',
    mimeType: 'image/png',
    size: 512,
    path: join(sandboxRoot, 'orca-paste-3.png')
  }

  // Insert into empty text -> [Image #1]
  const s1 = appendInlineAttachment('', [], img1)
  assert.equal(s1.text, '[Image #1]')
  assert.equal(s1.added.token, '[Image #1]')
  assert.equal(s1.attachments.length, 1)

  // Immediate Backspace deletes entire [Image #1] token and removes attachment
  const bsEmpty = backspaceWithInlineAttachments(s1.text, s1.attachments)
  assert.equal(bsEmpty.text, '')
  assert.equal(bsEmpty.attachments.length, 0)
  assert.equal(bsEmpty.removed?.token, '[Image #1]')

  // Insert after text + second non-image attachment
  const s2 = appendInlineAttachment('看看这个报错', [], img1)
  assert.equal(s2.text, '看看这个报错 [Image #1]')
  const s3 = appendInlineAttachment(s2.text, s2.attachments, pdf2)
  assert.equal(s3.text, '看看这个报错 [Image #1] [File #2]')
  assert.equal(s3.attachments.length, 2)

  // Click-remove #1 from the middle without leaving double spaces
  const removedMid = removeInlineAttachmentById(s3.text, s3.attachments, 1)
  assert.equal(removedMid.text, '看看这个报错 [File #2]')
  assert.deepEqual(
    removedMid.attachments.map((a) => a.token),
    ['[File #2]']
  )

  // Next attachment gets monotonic id #3
  const s4 = appendInlineAttachment(removedMid.text, removedMid.attachments, img3)
  assert.equal(s4.text, '看看这个报错 [File #2] [Image #3]')

  // Backspace deletes [Image #3] atomically, then space, then [File #2]
  const bs1 = backspaceWithInlineAttachments(s4.text, s4.attachments)
  assert.equal(bs1.text, '看看这个报错 [File #2] ')
  assert.deepEqual(
    bs1.attachments.map((a) => a.token),
    ['[File #2]']
  )
  const bs2 = backspaceWithInlineAttachments(bs1.text, bs1.attachments)
  assert.equal(bs2.text, '看看这个报错 [File #2]')
  const bs3 = backspaceWithInlineAttachments(bs2.text, bs2.attachments)
  assert.equal(bs3.text, '看看这个报错 ')
  assert.equal(bs3.attachments.length, 0)

  // Stripping tokens before submit yields clean title & details
  const cleaned = stripInlineAttachmentTokens('[Image #1] 修复按钮样式 [File #2]\n补充说明', s3.attachments)
  assert.deepEqual(splitComposerText(cleaned), {
    title: '修复按钮样式',
    details: '补充说明'
  })
})

test('renderTui keeps inline [Image #1] on a single composer line without duplicate attachment rows or toast banners', () => {
  const saved: SavedAttachment = {
    name: 'orca-paste-123.png',
    mimeType: 'image/png',
    size: 4096,
    path: join(sandboxRoot, 'orca-paste-123.png')
  }
  const inserted = appendInlineAttachment('修复这个界面', [], saved)
  const state = makeBaseState(inserted.text)
  state.composer.attachments = inserted.attachments

  const stripAnsi = (s: string) => s.replace(/\x1b\[[0-9;]*m/g, '')
  const buf = renderTui(state, 110, 30)
  const plainLines = buf.renderLines().map(stripAnsi)
  const fullText = plainLines.join('\n')

  assert.ok(fullText.includes('[Image #1]'))
  assert.ok(!fullText.includes('📎'))
  assert.ok(!fullText.includes('Backspace 或点击 × 删除'))
  assert.equal(buf.hitBoxes.filter((h) => h.action === 'remove-composer-attachment').length, 0)
  assert.equal(buf.hitBoxes.some((h) => h.action === 'cycle-issue-kind'), true)
  assert.equal(buf.hitBoxes.some((h) => h.action === 'cycle-submit-mode'), true)

  // Footer shows active kind & default handoff mode, and inline error notice replaces right hint without a banner
  const footerLine = plainLines[plainLines.length - 1]
  assert.ok(footerLine.includes('● 新功能'))
  assert.ok(footerLine.includes('✓ handoff 规范提单'))
  assert.ok(!footerLine.includes('○ direct 快速直提'))

  state.errorNotice = '剪贴板中未检测到截图'
  const errBuf = renderTui(state, 110, 30)
  const errFooter = stripAnsi(errBuf.renderLines()[29])
  assert.ok(errFooter.includes('⚠ 剪贴板中未检测到截图'))

  // Reply modal also keeps [Image #1] inline without duplicate attachment chips
  const snap = state.snapshot!
  const questionItem = snap.needsYou[0]
  assert.equal(questionItem.kind, 'agent-question')
  if (questionItem.kind === 'agent-question') {
    state.modal = {
      type: 'reply',
      item: questionItem,
      text: inserted.text,
      attachments: inserted.attachments,
      sending: false
    }
    const modalBuf = renderTui(state, 110, 30)
    const modalText = modalBuf.renderLines().map(stripAnsi).join('\n')
    assert.ok(modalText.includes('[Image #1]'))
    assert.equal(modalBuf.hitBoxes.filter((h) => h.action === 'remove-reply-attachment').length, 0)
  }
})

test('Codex-style footer defaults to handoff and switches distinct labels/styles cleanly with hit-boxes and slash menu sync', () => {
  assert.equal(DEFAULT_SUBMIT_MODE, 'handoff')
  assert.equal(nextIssueKind('feature'), 'bug')
  assert.equal(nextIssueKind('bug'), 'polish')
  assert.equal(nextIssueKind('polish'), 'feature')
  assert.equal(nextSubmitMode('handoff'), 'direct')
  assert.equal(nextSubmitMode('direct'), 'local')
  assert.equal(nextSubmitMode('local'), 'handoff')

  // IssueBoardTui initializes with 'handoff' by default
  const app = new IssueBoardTui(join(sandboxRoot, 'demo-app'), { writeOutput: () => {} })
  const initialComposer = (app as unknown as { state: TuiState }).state.composer
  assert.equal(initialComposer.mode, 'handoff')

  const stripAnsi = (s: string) => s.replace(/\x1b\[[0-9;]*m/g, '')

  // 1. Default state ('handoff'): highlighted handoff label
  const state = makeBaseState('')
  const buf = renderTui(state, 110, 30)
  const rawFooterHandoff = buf.renderLines()[29]!
  const footerHandoff = stripAnsi(rawFooterHandoff)
  assert.ok(footerHandoff.includes('● 新功能'))
  assert.ok(footerHandoff.includes('✓ handoff 规范提单'))
  assert.ok(!footerHandoff.includes('○ direct 快速直提'))
  assert.ok(rawFooterHandoff.includes(`${PALETTE.accentBold}✓ handoff 规范提单`))
  assert.ok(footerHandoff.includes('⇧Tab 切换'))
  assert.ok(!footerHandoff.includes('Enter 提交/执行'))

  const kindHits = buf.hitBoxes.filter((h) => h.action === 'cycle-issue-kind')
  const modeHitsHandoff = buf.hitBoxes.filter((h) => h.action === 'cycle-submit-mode')
  assert.equal(kindHits.length, 1)
  assert.equal(kindHits[0]?.y, 29)
  assert.equal(modeHitsHandoff.length, 1)
  assert.equal(modeHitsHandoff[0]?.y, 29)
  assert.equal(modeHitsHandoff[0]?.w, stringDisplayWidth('✓ handoff 规范提单'))

  // Slash menu reflects default 'handoff' active checkmark
  const slashHandoffState = makeBaseState('/')
  const slashHandoffLines = renderTui(slashHandoffState, 110, 30).renderLines().map(stripAnsi)
  const directRowHandoff = slashHandoffLines.find((l) => l.includes('/direct'))!
  const handoffRowHandoff = slashHandoffLines.find((l) => l.includes('/handoff'))!
  assert.ok(handoffRowHandoff.trimEnd().endsWith('✓'))
  assert.ok(!directRowHandoff.trimEnd().endsWith('✓'))

  // 2. Toggle to 'direct': clearly distinct dimmed direct label and updated hit-box width
  state.composer.kind = nextIssueKind(state.composer.kind)
  state.composer.mode = nextSubmitMode(state.composer.mode)
  state.composer.followUpOf = 42
  assert.equal(state.composer.mode, 'direct')
  const directBuf = renderTui(state, 110, 30)
  const rawFooterDirect = directBuf.renderLines()[29]!
  const footerDirect = stripAnsi(rawFooterDirect)
  assert.ok(footerDirect.includes('● 修 Bug'))
  assert.ok(footerDirect.includes('○ direct 快速直提'))
  assert.ok(!footerDirect.includes('✓ handoff 规范提单'))
  assert.ok(rawFooterDirect.includes(`${PALETTE.dim} · ○ direct 快速直提`))
  assert.ok(footerDirect.includes('追提 #42'))

  const modeHitsDirect = directBuf.hitBoxes.filter((h) => h.action === 'cycle-submit-mode')
  assert.equal(modeHitsDirect.length, 1)
  assert.equal(modeHitsDirect[0]?.y, 29)
  assert.equal(modeHitsDirect[0]?.x, modeHitsHandoff[0]?.x)
  assert.equal(modeHitsDirect[0]?.w, stringDisplayWidth('○ direct 快速直提'))

  // Slash menu reflects 'direct' active checkmark
  const slashDirectState = makeBaseState('/')
  slashDirectState.composer.mode = 'direct'
  const slashDirectLines = renderTui(slashDirectState, 110, 30).renderLines().map(stripAnsi)
  const directRowDirect = slashDirectLines.find((l) => l.includes('/direct'))!
  const handoffRowDirect = slashDirectLines.find((l) => l.includes('/handoff'))!
  assert.ok(directRowDirect.trimEnd().endsWith('✓'))
  assert.ok(!handoffRowDirect.trimEnd().endsWith('✓'))

  // 3. Toggle back to 'handoff' via IssueBoardTui actions (/direct -> /handoff -> click cycle-submit-mode)
  const internalApp = app as unknown as {
    state: TuiState
    dispatchAction: (action: string, payload?: unknown) => void
  }
  internalApp.dispatchAction('exec-slash', 'direct')
  assert.equal(internalApp.state.composer.mode, 'direct')
  internalApp.dispatchAction('exec-slash', 'handoff')
  assert.equal(internalApp.state.composer.mode, 'handoff')
  internalApp.dispatchAction('cycle-submit-mode')
  assert.equal(internalApp.state.composer.mode, 'direct')
  internalApp.dispatchAction('cycle-submit-mode')
  assert.equal(internalApp.state.composer.mode, 'local')
  internalApp.dispatchAction('cycle-submit-mode')
  assert.equal(internalApp.state.composer.mode, 'handoff')

  // 4. Toggle through 'local' and back to 'handoff' in render state restores highlighted handoff label
  state.composer.mode = nextSubmitMode(state.composer.mode)
  assert.equal(state.composer.mode, 'local')
  state.composer.mode = nextSubmitMode(state.composer.mode)
  assert.equal(state.composer.mode, 'handoff')
  const backHandoffBuf = renderTui(state, 110, 30)
  const backHandoffFooter = stripAnsi(backHandoffBuf.renderLines()[29]!)
  assert.ok(backHandoffFooter.includes('✓ handoff 规范提单'))
  assert.ok(!backHandoffFooter.includes('○ direct 快速直提'))
  assert.equal(backHandoffBuf.hitBoxes.filter((h) => h.action === 'cycle-submit-mode').length, 1)

  // 5. Narrow terminal width stays within bounds and preserves error/hint budget for both modes
  const narrowHandoff = makeBaseState('')
  narrowHandoff.composer.mode = 'handoff'
  narrowHandoff.errorNotice = '网络异常'
  const narrowHandoffFooter = stripAnsi(renderTui(narrowHandoff, 46, 20).renderLines()[19]!)
  assert.ok(stringDisplayWidth(narrowHandoffFooter) <= 46)
  assert.ok(narrowHandoffFooter.includes('✓ handoff 规范提单'))
  assert.ok(narrowHandoffFooter.includes('⚠ 网络异常'))

  const narrowDirect = makeBaseState('')
  narrowDirect.composer.mode = 'direct'
  const narrowDirectFooter = stripAnsi(renderTui(narrowDirect, 46, 20).renderLines()[19]!)
  assert.ok(stringDisplayWidth(narrowDirectFooter) <= 46)
  assert.ok(narrowDirectFooter.includes('○ direct 快速直提'))
  assert.ok(narrowDirectFooter.includes('⇧Tab 切换'))
})

test('extractTerminalQuestion strips CLI chrome and handoff issue detection matches created URLs', () => {
  const raw = [
    '为避免理解偏差，请确认方案：',
    '1. 默认关闭 Skill 规范提单',
    '2. 新增第 3 个独立开关',
    '您直接回复编号即可。',
    '> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)',
    '? for shortcuts',
    '剩余 80% 3d 16h'
  ].join('\n')
  const question = extractTerminalQuestion(raw)
  assert.ok(question.includes('1. 默认关闭 Skill 规范提单'))
  assert.ok(question.includes('您直接回复编号即可。'))
  assert.ok(!question.includes('Auto mode'))
  assert.ok(!question.includes('for shortcuts'))
  assert.ok(!question.includes('剩余 80%'))

  assert.equal(isHandoffSessionTitle('请严格按照 github issue handoff Skill'), true)
  assert.equal(isHandoffSessionTitle('普通终端任务'), false)
  assert.deepEqual(
    extractGithubIssueNumbers(
      '已创建 Issue: https://github.com/acme/demo-app/issues/12',
      'acme/demo-app'
    ),
    [12]
  )

  const startedMs = Date.parse('2026-11-26T08:40:00Z')
  assert.equal(
    hasHandoffCreatedIssue({
      output: '已创建 https://github.com/acme/demo-app/issues/12',
      repository: 'acme/demo-app',
      githubIssues: [
        {
          number: 12,
          title: '[Feature] 新开关',
          state: 'OPEN',
          url: 'https://github.com/acme/demo-app/issues/12',
          createdAt: '2026-11-26T08:42:00Z',
          updatedAt: '2026-11-26T08:42:00Z',
          closedAt: null,
          labels: []
        }
      ],
      startedMs
    }),
    true
  )
  // Mentioning an old issue from days ago does not count as creating a new issue
  assert.equal(
    hasHandoffCreatedIssue({
      output: '发现可能与历史单 https://github.com/acme/demo-app/issues/3 相关，请确认是否继续？',
      repository: 'acme/demo-app',
      githubIssues: [
        {
          number: 3,
          title: '[Feature] 旧单',
          state: 'CLOSED',
          url: 'https://github.com/acme/demo-app/issues/3',
          createdAt: '2026-11-20T08:00:00Z',
          updatedAt: '2026-11-20T08:00:00Z',
          closedAt: '2026-11-20T09:00:00Z',
          labels: []
        }
      ],
      startedMs
    }),
    false
  )
})

test('collectOrcaAgentState resolves real term_ handle via paneKey and surfaces handoff questions when agent stops in done state', async () => {
  const repoPath = join(sandboxRoot, 'demo-handoff-repo')
  const nowMs = Date.now()
  const startedMs = nowMs - 60_000 // Past 25s boot grace window!

  const makeRunner = (opts: {
    agentState: string
    preview: string
    githubIssues?: Array<Record<string, unknown>>
  }): CommandRunner => {
    return async (cmd, args) => {
      if (cmd === 'git' && args.includes('--show-toplevel')) {
        return { stdout: `${repoPath}\n`, stderr: '', exitCode: 0 }
      }
      if (cmd === 'git' && args.includes('get-url')) {
        return { stdout: 'https://github.com/acme/demo-handoff-repo.git\n', stderr: '', exitCode: 0 }
      }
      if (cmd === 'gh' && args[0] === 'issue') {
        return { stdout: JSON.stringify(opts.githubIssues ?? []), stderr: '', exitCode: 0 }
      }
      if (cmd === 'gh' && args[0] === 'pr') {
        return { stdout: '[]', stderr: '', exitCode: 0 }
      }
      if (cmd === 'orca' && args[0] === 'agent' && args[1] === 'installed') {
        return { stdout: JSON.stringify({ result: { agents: [{ id: 'antigravity', default: true }] } }), stderr: '', exitCode: 0 }
      }
      if (cmd === 'orca' && args[0] === 'agent' && args[1] === 'list') {
        return {
          stdout: JSON.stringify({
            result: {
              agents: [
                {
                  orcaSessionId: 'sess-1',
                  kind: 'terminal',
                  agent: 'antigravity',
                  state: opts.agentState,
                  worktreeId: `wt::${repoPath}`,
                  workspace: 'main',
                  repo: 'demo-handoff-repo',
                  paneKey: 'tab-1:leaf-1',
                  title: '请严格按照 github issue handoff Skill',
                  lastAssistantMessage: null,
                  updatedAt: nowMs
                }
              ]
            }
          }),
          stderr: '',
          exitCode: 0
        }
      }
      if (cmd === 'orca' && args[0] === 'terminal' && args[1] === 'list') {
        return {
          stdout: JSON.stringify({
            result: {
              terminals: [
                {
                  handle: 'term_real_123',
                  worktreeId: `wt::${repoPath}`,
                  worktreePath: repoPath,
                  tabId: 'tab-1',
                  leafId: 'leaf-1',
                  title: '请严格按照 github issue handoff Skill',
                  connected: true,
                  writable: true,
                  lastOutputAt: nowMs,
                  preview: opts.preview,
                  agentIdentity: 'antigravity'
                }
              ]
            }
          }),
          stderr: '',
          exitCode: 0
        }
      }
      if (cmd === 'orca' && args[0] === 'terminal' && args[1] === 'read') {
        return {
          stdout: JSON.stringify({ result: { terminal: { tail: opts.preview.split('\n') } } }),
          stderr: '',
          exitCode: 0
        }
      }
      return { stdout: '', stderr: '', exitCode: 1 }
    }
  }

  // 1. Agent still working after 60s: matched via term_real_123 <-> paneKey, stays in inProgress
  const pending = new Map<string, PendingHandoff>([
    [
      'term_real_123',
      {
        terminalId: 'term_real_123',
        repoPath,
        title: '支持配置 Skill 提单开关',
        agent: 'antigravity',
        startedAt: new Date(startedMs).toISOString(),
        startedMs
      }
    ]
  ])

  const workingSnap = await loadBoardSnapshot(
    repoPath,
    pending,
    makeRunner({ agentState: 'working', preview: 'Reading repo files...' })
  )
  assert.equal(workingSnap.inProgress.length, 1)
  assert.equal(workingSnap.inProgress[0]?.title, '支持配置 Skill 提单开关')
  assert.equal(workingSnap.inProgress[0]?.statusLabel, 'Skill 整理提单中 (antigravity)')
  assert.equal(workingSnap.needsYou.length, 0)
  assert.equal(pending.has('term_real_123'), true)

  // 2. Agent finishes turn (state: "done") with a clarifying question and no Issue URL:
  //    stays visible in inProgress as "Skill 等待确认" AND appears in needsYou with real term_ handle!
  const questionPreview =
    '请确认您的期望更接近哪种方案：\n1. 默认关闭 Skill 提单\n2. 新增第 3 个独立开关\n> Auto mode: edits\n? for shortcuts'
  const waitingSnap = await loadBoardSnapshot(
    repoPath,
    pending,
    makeRunner({ agentState: 'done', preview: questionPreview })
  )
  assert.equal(waitingSnap.inProgress.length, 1)
  assert.equal(waitingSnap.inProgress[0]?.statusLabel, 'Skill 等待确认 (antigravity)')
  assert.equal(waitingSnap.needsYou.length, 1)
  const qItem = waitingSnap.needsYou[0]
  assert.equal(qItem?.kind, 'agent-question')
  if (qItem?.kind === 'agent-question') {
    assert.equal(qItem.terminalId, 'term_real_123')
    assert.equal(qItem.title, '支持配置 Skill 提单开关')
    assert.ok(qItem.question.includes('1. 默认关闭 Skill 提单'))
    assert.ok(!qItem.question.includes('for shortcuts'))
  }
  assert.equal(pending.has('term_real_123'), true)

  // 3. Even if pendingHandoffs is empty (e.g. TUI restarted), unanswered handoff is still discovered
  const discoveredSnap = await loadBoardSnapshot(
    repoPath,
    new Map(),
    makeRunner({ agentState: 'done', preview: questionPreview })
  )
  assert.equal(discoveredSnap.inProgress.length, 1)
  assert.equal(discoveredSnap.inProgress[0]?.statusLabel, 'Skill 等待确认 (antigravity)')
  assert.equal(discoveredSnap.needsYou.length, 1)

  // 4. Once the agent creates the GitHub Issue and finishes, pendingHandoff is cleared
  const createdSnap = await loadBoardSnapshot(
    repoPath,
    pending,
    makeRunner({
      agentState: 'done',
      preview: '已创建 Issue：https://github.com/acme/demo-handoff-repo/issues/15',
      githubIssues: [
        {
          number: 15,
          title: '[Feature] 支持配置 Skill 提单开关',
          state: 'OPEN',
          url: 'https://github.com/acme/demo-handoff-repo/issues/15',
          createdAt: new Date(nowMs - 5_000).toISOString(),
          updatedAt: new Date(nowMs - 5_000).toISOString(),
          closedAt: null,
          labels: [{ name: 'agent-ready' }]
        }
      ]
    })
  )
  assert.equal(pending.has('term_real_123'), false)
  assert.equal(createdSnap.needsYou.length, 0)
  assert.equal(createdSnap.inProgress.some((it) => it.issueNumber === 15), true)

  // 5. Explicit waiting agent resolves real term_ handle instead of stale paneKey
  const explicitWait = await collectOrcaAgentState(
    repoPath,
    makeRunner({ agentState: 'waiting', preview: '是否允许执行数据库迁移？' })
  )
  assert.equal(explicitWait.questions.length, 1)
  assert.equal(
    explicitWait.questions[0]?.kind === 'agent-question' ? explicitWait.questions[0].terminalId : '',
    'term_real_123'
  )
})

test('resolveMainRowUrl and resolveSelectedMainRowAction handle issues, PRs, empty handoff URLs, sections, and attention pane', () => {
  const snap = makeSampleSnapshot()
  snap.inProgress.push({
    id: 'handoff-term-1',
    issueNumber: null,
    title: '本地整理中的需求',
    url: '',
    statusLabel: 'Skill 整理提单中',
    updatedAt: new Date().toISOString()
  })
  snap.completed.push({
    id: 'completed-9',
    issueNumber: 9,
    title: '已修复布局偏移',
    url: 'https://github.com/acme/demo-app/issues/9',
    prUrl: 'https://github.com/acme/demo-app/pull/19',
    summary: '已合并',
    completedAt: new Date().toISOString()
  })

  const issueRows = buildMainRows(snap, 'issues')
  // [0]: section 进行中, [1]: inProgress #12, [2]: handoff (empty url), [3]: section 已完成, [4]: completed #9
  assert.equal(resolveMainRowUrl(issueRows[0]), null)
  assert.equal(resolveMainRowUrl(issueRows[1]), 'https://github.com/acme/demo-app/issues/12')
  assert.equal(resolveMainRowUrl(issueRows[2]), null)
  assert.equal(resolveMainRowUrl(issueRows[3]), null)
  assert.equal(resolveMainRowUrl(issueRows[4]), 'https://github.com/acme/demo-app/issues/9')

  const base = makeBaseState('')
  base.snapshot = snap

  // Section header -> ignore
  base.selectedIndex = 0
  assert.deepEqual(resolveSelectedMainRowAction(base), { kind: 'ignore' })

  // inProgress with valid URL -> open
  base.selectedIndex = 1
  assert.deepEqual(resolveSelectedMainRowAction(base), {
    kind: 'open',
    url: 'https://github.com/acme/demo-app/issues/12'
  })

  // Local handoff with empty URL -> no-url
  base.selectedIndex = 2
  assert.deepEqual(resolveSelectedMainRowAction(base), { kind: 'no-url' })

  // Completed issue with valid URL -> open
  base.selectedIndex = 4
  assert.deepEqual(resolveSelectedMainRowAction(base), {
    kind: 'open',
    url: 'https://github.com/acme/demo-app/issues/9'
  })

  // Attention pane focused -> ignore (must not open main list item)
  base.activePane = 'attention'
  assert.deepEqual(resolveSelectedMainRowAction(base), { kind: 'ignore' })

  // PRs tab -> open PR URL
  base.activePane = 'main'
  base.activeTab = 'prs'
  base.selectedIndex = 1
  assert.deepEqual(resolveSelectedMainRowAction(base), {
    kind: 'open',
    url: 'https://github.com/acme/demo-app/pull/18'
  })
})

test('IssueBoardTui opens selected Issue/PR directly in browser on Enter or second click without detail modal', () => {
  const openedUrls: string[] = []
  const tui = new IssueBoardTui(join(sandboxRoot, 'demo-app'), {
    openUrl: (url) => {
      openedUrls.push(url)
    },
    writeOutput: () => {}
  })

  const snap = makeSampleSnapshot()
  snap.inProgress.push({
    id: 'handoff-local',
    issueNumber: null,
    title: '本地待提单',
    url: '',
    statusLabel: 'Skill 整理提单中',
    updatedAt: new Date().toISOString()
  })
  snap.completed.push({
    id: 'completed-9',
    issueNumber: 9,
    title: '已完成需求',
    url: 'https://github.com/acme/demo-app/issues/9',
    prUrl: null,
    summary: 'done',
    completedAt: new Date().toISOString()
  })

  const internal = tui as unknown as {
    state: TuiState
    handleEvent: (ev: { type: 'key'; key: string; raw: string; shift?: boolean; ctrl?: boolean }) => void
    dispatchAction: (action: string, payload?: unknown) => void
  }
  internal.state.snapshot = snap
  internal.state.loading = false
  internal.state.activeTab = 'issues'
  internal.state.activePane = 'main'
  internal.state.selectedIndex = 1

  // 1. Pressing Enter with empty composer on inProgress issue opens browser directly, no modal
  internal.handleEvent({ type: 'key', key: 'enter', raw: '\r' })
  assert.deepEqual(openedUrls, ['https://github.com/acme/demo-app/issues/12'])
  assert.equal(internal.state.modal.type, 'none')

  // 2. Clicking an unselected row (completed #9 at index 4) only selects it; second click opens browser
  internal.dispatchAction('select-main-row', 4)
  assert.equal(internal.state.selectedIndex, 4)
  assert.equal(openedUrls.length, 1)
  assert.equal(internal.state.modal.type, 'none')

  internal.dispatchAction('select-main-row', 4)
  assert.deepEqual(openedUrls, [
    'https://github.com/acme/demo-app/issues/12',
    'https://github.com/acme/demo-app/issues/9'
  ])
  assert.equal(internal.state.modal.type, 'none')

  // 3. Local handoff row (index 2, empty url) does not open browser or modal, sets errorNotice
  internal.state.selectedIndex = 2
  internal.handleEvent({ type: 'key', key: 'enter', raw: '\r' })
  assert.equal(openedUrls.length, 2)
  assert.equal(internal.state.modal.type, 'none')
  assert.equal(internal.state.errorNotice, '该条目尚未生成 GitHub 链接')

  // 4. Section header row (index 0) is safely ignored
  internal.state.selectedIndex = 0
  internal.handleEvent({ type: 'key', key: 'enter', raw: '\r' })
  assert.equal(openedUrls.length, 2)
  assert.equal(internal.state.modal.type, 'none')
  assert.equal(internal.state.errorNotice, null)

  // 5. Switching to PRs tab and pressing Enter opens PR URL directly
  internal.dispatchAction('switch-tab', 'prs')
  assert.equal(internal.state.selectedIndex, 1)
  internal.handleEvent({ type: 'key', key: 'enter', raw: '\r' })
  assert.deepEqual(openedUrls, [
    'https://github.com/acme/demo-app/issues/12',
    'https://github.com/acme/demo-app/issues/9',
    'https://github.com/acme/demo-app/pull/18'
  ])
  assert.equal(internal.state.modal.type, 'none')

  // 6. Focus on attention pane: pressing Enter does not open main list item
  internal.state.activePane = 'attention'
  internal.handleEvent({ type: 'key', key: 'enter', raw: '\r' })
  assert.equal(openedUrls.length, 3)
  assert.equal(internal.state.modal.type, 'none')

  // 7. Settings and reply modals remain functional and close on Escape
  const currentModalType = () => internal.state.modal.type
  internal.dispatchAction('open-settings')
  assert.equal(currentModalType(), 'settings')
  const settingsBuf = renderTui(internal.state, 110, 30)
  assert.equal(settingsBuf.hitBoxes.some((h) => h.action === 'settings-save'), true)
  internal.handleEvent({ type: 'key', key: 'escape', raw: '\x1b' })
  assert.equal(currentModalType(), 'none')

  const qItem = snap.needsYou[0]
  assert.equal(qItem?.kind, 'agent-question')
  internal.dispatchAction('open-reply', qItem)
  assert.equal(currentModalType(), 'reply')
  const replyBuf = renderTui(internal.state, 110, 30)
  assert.equal(replyBuf.hitBoxes.some((h) => h.action === 'reply-submit'), true)
  internal.handleEvent({ type: 'key', key: 'escape', raw: '\x1b' })
  assert.equal(currentModalType(), 'none')
})

test('/agent shows persisted launch settings and edits the highlighted agent', () => {
  const repoPath = join(sandboxRoot, 'agent-settings-repo')
  const stateDir = join(sandboxRoot, 'state', 'agent-settings-repo')
  const configPath = join(stateDir, 'autopilot.json')
  mkdirSync(stateDir, { recursive: true })
  const writeConfig = (model: string) => writeFileSync(configPath, JSON.stringify({
    orca: { agent_launch: { pi: { model }, codex: { model: 'gpt-5' } } },
    repositories: [{ repo_path: repoPath }]
  }), 'utf8')
  writeConfig('openai/gpt-5')
  const tui = new IssueBoardTui(repoPath, { writeOutput: () => {} })
  const internal = tui as unknown as {
    state: TuiState
    handleEvent: (event: ReturnType<InputParser['feed']>[number]) => void
    handleSettingsSave: () => Promise<void>
  }
  const snapshot = makeSampleSnapshot()
  snapshot.repoPath = repoPath
  snapshot.installedAgents = [{ id: 'pi', name: 'Pi', isDefault: false }]
  internal.state.snapshot = snapshot
  const parser = new InputParser()
  const send = (text: string) => {
    for (const event of parser.feed(text)) internal.handleEvent(event)
  }
  const settings = () => {
    const modal = internal.state.modal
    assert.equal(modal.type, 'settings')
    return modal
  }
  const open = () => {
    send('/agent')
    send('\r')
  }
  const launch = () => settings().agentLaunch.pi
  open()
  assert.deepEqual(launch(), { model: 'openai/gpt-5' })
  const output = renderTui(internal.state, 110, 30).diffOutput(null, null).output
  assert.match(output, /M 编辑模型 · E 切换 Effort · Ctrl\+S 保存/)
  assert.match(output, /pi  Effort: 默认  模型: openai\/gpt-5/)

  for (const effort of ['off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', undefined]) {
    send('e')
    assert.equal(launch().effort, effort)
  }
  send('M')
  assert.equal(settings().modelInput?.text, 'openai/gpt-5')
  assert.notEqual(renderTui(internal.state, 110, 30).cursor, null)
  send('\x15')
  send('\x1b[200~anthropic/claude-x\x1b[201~')
  send('\x7f')
  send('\r')
  assert.deepEqual(launch(), { model: 'anthropic/claude-' })
  assert.deepEqual(settings().agentLaunch.codex, { model: 'gpt-5' })

  send('m')
  send('\x15')
  internal.handleEvent({ type: 'key', key: 'escape', raw: '\x1b' })
  assert.equal(settings().modelInput, null)
  assert.equal(launch().model, 'anthropic/claude-')
  send('e')
  send('m')
  send('\x15')
  send('\r')
  assert.equal(launch(), undefined)

  let saved: unknown
  internal.handleSettingsSave = async () => {
    saved = { ...settings().agentLaunch }
  }
  send('\x13')
  assert.deepEqual(saved, { codex: { model: 'gpt-5' } })

  internal.handleEvent({ type: 'key', key: 'escape', raw: '\x1b' })
  writeConfig('openai/gpt-5-mini')
  open()
  assert.deepEqual(launch(), { model: 'openai/gpt-5-mini' })
})

test('/agent picks a Pi model and keeps free-text editing for other agents', () => {
  const repoPath = join(sandboxRoot, 'agent-model-picker-repo')
  const stateDir = join(sandboxRoot, 'state', 'agent-model-picker-repo')
  mkdirSync(stateDir, { recursive: true })
  writeFileSync(join(stateDir, 'autopilot.json'), JSON.stringify({
    orca: { agent_launch: { pi: { model: 'openai/saved-model', effort: 'high' } } },
    repositories: [{ repo_path: repoPath }]
  }))
  const tui = new IssueBoardTui(repoPath, { writeOutput: () => {} })
  const internal = tui as unknown as {
    state: TuiState
    handleEvent: (event: ReturnType<InputParser['feed']>[number]) => void
    handleSettingsSave: () => Promise<void>
  }
  const snapshot = makeSampleSnapshot()
  snapshot.repoPath = repoPath
  snapshot.installedAgents = [
    { id: 'pi', name: 'Pi', isDefault: false },
    { id: 'codex', name: 'Codex', isDefault: true }
  ]
  snapshot.piModels = ['magpie/codex/gpt-6.1-terra', 'openai/gpt-5']
  internal.state.snapshot = snapshot
  const parser = new InputParser()
  const send = (text: string) => {
    for (const event of parser.feed(text)) internal.handleEvent(event)
  }
  const cancelPicker = () => internal.handleEvent({ type: 'key', key: 'escape', raw: '\x1b' })
  const settings = () => {
    const modal = internal.state.modal
    assert.equal(modal.type, 'settings')
    return modal
  }

  send('/agent\r')
  const settingsOutput = renderTui(internal.state, 110, 30).diffOutput(null, null).output
  assert.match(settingsOutput, /M 选择模型/)
  send('M')
  const picker = renderTui(internal.state, 110, 30)
  assert.equal(picker.cursor, null)
  const output = picker.diffOutput(null, null).output
  assert.match(output, /預設 \/ default[\s\S]*magpie\/codex\/gpt-6\.1-terra[\s\S]*openai\/gpt-5[\s\S]*openai\/saved-model/)
  send('\x1b[A')
  cancelPicker()
  assert.deepEqual(settings().agentLaunch.pi, { model: 'openai/saved-model', effort: 'high' })
  send('m\x1b[A\r')
  assert.deepEqual(settings().agentLaunch.pi, { model: 'openai/gpt-5', effort: 'high' })

  let saved: unknown
  internal.handleSettingsSave = async () => {
    saved = { ...settings().agentLaunch }
  }
  send('\x13')
  assert.deepEqual(saved, { pi: { model: 'openai/gpt-5', effort: 'high' } })
  send('m\x1b[A\x1b[A\r')
  assert.equal(settings().agentLaunch.pi, undefined)

  send('\x1b[B')
  send('M')
  assert.deepEqual(settings().modelInput, { agent: 'codex', text: '' })
  send('gpt-5\r')
  assert.deepEqual(settings().agentLaunch.codex, { model: 'gpt-5' })
})

test('/agent pages edit overrides per work type and keep agent choices on the general page', async () => {
  const repoPath = join(sandboxRoot, 'agent-pages-repo')
  const stateDir = join(sandboxRoot, 'state', 'agent-pages-repo')
  mkdirSync(stateDir, { recursive: true })
  writeFileSync(join(stateDir, 'autopilot.json'), JSON.stringify({
    orca: {
      default_agent: 'pi',
      allowed_agents: ['pi'],
      agent_launch: { pi: { model: 'openai/general', effort: 'high' } },
      work_type_launch: { 'pr-conflict': { gemini: { model: 'gemini-x' } }, typo: { pi: { model: 'openai/typo' } } }
    },
    repositories: [{ repo_path: repoPath }]
  }))
  const saved: unknown[] = []
  const tui = new IssueBoardTui(repoPath, {
    writeOutput: () => {},
    resolveInstallRepositoryId: async () => 'R_agent_pages',
    saveAgentConfig: async ({ agentLaunch, workTypeLaunch }) => {
      saved.push(JSON.parse(JSON.stringify([agentLaunch, workTypeLaunch])))
      throw new Error('save rejected')
    }
  })
  const internal = tui as unknown as {
    state: TuiState
    handleEvent: (event: ReturnType<InputParser['feed']>[number]) => void
    dispatchAction: (action: string, payload?: unknown) => void
  }
  const snapshot = makeSampleSnapshot()
  snapshot.repoPath = repoPath
  snapshot.installedAgents = [
    { id: 'pi', name: 'Pi', isDefault: true },
    { id: 'codex', name: 'Codex', isDefault: false }
  ]
  snapshot.piModels = ['openai/gpt-5']
  const parser = new InputParser()
  const send = (text: string) => {
    for (const event of parser.feed(text)) internal.handleEvent(event)
  }
  const settings = () => {
    const modal = internal.state.modal
    assert.equal(modal.type, 'settings')
    return modal
  }
  const screen = () => renderTui(internal.state, 110, 30).diffOutput(null, null).output

  // Before the board loads, a linked worktree cannot find its config, so a save would clear it.
  send('/agent\r')
  assert.equal(internal.state.modal.type, 'none')
  assert.equal(internal.state.errorNotice, '看板仍在加载，请稍后再试')
  internal.state.snapshot = snapshot

  send('/agent\r')
  assert.deepEqual(settings().agentIds, ['pi', 'codex', 'gemini'])
  assert.match(screen(), /通用 \(1\/6\) · Tab 切换页面/)
  const pages = ['general', 'issue-repair', 'pr-conflict', 'issue-handoff', 'local-dev', 'branch-sync']
  const labels = ['通用', 'Issue 修复', 'PR 冲突解决', 'Issue 撰写', '本地直改', '分支同步']
  pages.forEach((page, i) => {
    assert.equal(settings().page, page)
    assert.ok(screen().includes(`${labels[i]} (${i + 1}/6)`))
    send('\t')
  })
  assert.equal(settings().page, 'general')
  send('\x1b[Z')
  assert.equal(settings().page, 'branch-sync')
  send('\t\t')
  assert.equal(settings().page, 'issue-repair')

  // Inherited row, then an override that never picks up the general effort.
  assert.match(screen(), /继承  pi  Effort: high  模型: openai\/general/)
  assert.match(screen(), /继承  codex  Effort: 默认  模型: 默认/)
  settings().agentLaunch.pi.model = 'openrouter/anthropic/claude-sonnet-4.6'
  assert.ok(renderTui(internal.state, 80, 30).diffOutput(null, null).output.includes('openrouter/anthropic/claude-sonnet-4.6'))
  settings().agentLaunch.pi.model = 'openai/general'
  const repair = () => settings().workTypeLaunch['issue-repair']
  send('e')
  assert.deepEqual(repair().pi, { model: 'openai/general', effort: 'off' })
  assert.match(screen(), /专属  pi  Effort: off  模型: openai\/general/)
  for (let i = 0; i < 7; i += 1) send('e')
  assert.deepEqual(repair().pi, { model: 'openai/general' })
  assert.match(screen(), /专属  pi  Effort: 默认  模型: openai\/general/)

  // The blank model clears the override, and cancelling keeps the inherited row.
  send('m')
  assert.match(screen(), /继承 \/ inherit[\s\S]*openai\/gpt-5[\s\S]*openai\/general/)
  send('\x1b[A\x1b[A\r')
  assert.equal(repair().pi, undefined)
  assert.match(screen(), /继承  pi  Effort: high/)
  send('m\x1b[B\r')
  assert.deepEqual(repair().pi, { model: 'openai/gpt-5' })

  // Default agent and the allowlist only change on the general page.
  send('\x1b[B\r ')
  const row = renderTui(internal.state, 110, 30).hitBoxes.find((h) => h.action === 'settings-click-agent' && h.payload === 2)
  assert.ok(row)
  internal.dispatchAction(row.action, row.payload)
  assert.equal(settings().cursor, 2)
  assert.equal(settings().defaultAgent, 'pi')
  assert.deepEqual(settings().allowedAgents, ['pi'])
  assert.ok(!screen().includes('Enter 设为默认'))

  send('\x1b[A')
  send('e')
  assert.equal(internal.state.errorNotice, '请先设置模型，再选择 Effort')
  assert.equal(repair().codex, undefined)
  send('m')
  send('gpt-5\r')
  send('e')
  assert.deepEqual(repair().codex, { model: 'gpt-5', effort: 'off' })
  send('m')
  send('\x15\r')
  assert.equal(repair().codex, undefined)

  send('\x13')
  await new Promise((done) => setImmediate(done))
  assert.equal(internal.state.errorNotice, 'save rejected')
  assert.deepEqual(saved, [[
    { pi: { model: 'openai/general', effort: 'high' } },
    {
      'issue-repair': { pi: { model: 'openai/gpt-5' } },
      'pr-conflict': { gemini: { model: 'gemini-x' } },
      'issue-handoff': {},
      'local-dev': {},
      'branch-sync': {},
      typo: { pi: { model: 'openai/typo' } }
    }
  ]])

  send('\x1b[Z \r')
  assert.equal(settings().page, 'general')
  assert.equal(settings().defaultAgent, 'codex')
  assert.deepEqual(settings().allowedAgents, ['pi', 'codex'])

  // Nothing loaded means nothing to clear; clearing loaded overrides still sends the empty pages.
  for (const [launch, expected] of [
    [undefined, undefined],
    [{ 'issue-repair': { pi: { model: 'openai/repair' } } }, 'sent']
  ] as const) {
    writeFileSync(join(stateDir, 'autopilot.json'), JSON.stringify({
      orca: { default_agent: 'pi', work_type_launch: launch },
      repositories: [{ repo_path: repoPath }]
    }))
    internal.state.modal = { type: 'none' }
    send('/agent\r')
    settings().workTypeLaunch['issue-repair'] = {}
    saved.length = 0
    send('\x13')
    await new Promise((done) => setImmediate(done))
    const sent: unknown = (saved[0] as unknown[])[1]
    if (expected) assert.deepEqual((sent as Record<string, unknown>)['issue-repair'], {})
    else assert.equal(sent, null)
  }

  // Settings added elsewhere while the modal is open survive; only edited rows change.
  const own = { pi: { model: 'openai/own' } }
  const added = { codex: { model: 'gpt-added' } }
  const write = (launch: unknown) => writeFileSync(join(stateDir, 'autopilot.json'), JSON.stringify({
    orca: { default_agent: 'pi', work_type_launch: launch },
    repositories: [{ repo_path: repoPath }]
  }))
  const saveAfter = async (before: unknown, edit: () => void, after: unknown) => {
    write(before)
    internal.state.modal = { type: 'none' }
    send('/agent\r')
    edit()
    write(after)
    saved.length = 0
    internal.state.errorNotice = null
    send('\x13')
    await new Promise((done) => setImmediate(done))
    return (saved[0] as unknown[] | undefined)?.[1]
  }
  const empty = { 'pr-conflict': {}, 'issue-handoff': {}, 'local-dev': {}, 'branch-sync': {} }
  const none = () => {}
  assert.equal(await saveAfter(undefined, none, { 'local-dev': own }), null)
  assert.equal(await saveAfter({ 'issue-repair': own }, none, { 'issue-repair': own, 'local-dev': own }), null)
  assert.deepEqual(
    await saveAfter(
      { 'issue-repair': own },
      () => { settings().workTypeLaunch['issue-repair'].pi = { model: 'openai/edited' } },
      { 'issue-repair': { ...own, ...added }, 'local-dev': own }
    ),
    { ...empty, 'issue-repair': { pi: { model: 'openai/edited' }, ...added }, 'local-dev': own }
  )
  assert.deepEqual(
    await saveAfter(
      { 'issue-repair': own },
      () => { delete settings().workTypeLaunch['issue-repair'].pi },
      { 'issue-repair': { ...own, ...added } }
    ),
    { ...empty, 'issue-repair': added }
  )
  const addRow = () => { settings().workTypeLaunch['issue-repair'].pi = { model: 'openai/edited' } }
  // Even a __proto__ type must reach the save, which rejects unknown types.
  const proto: unknown = JSON.parse('{"__proto__":{}}')
  assert.ok(Object.keys(await saveAfter(proto, addRow, proto) as object).includes('__proto__'))
  // An unknown type fixed on disk while the modal is open must not come back.
  for (const unknown of [proto, { typo: own }]) {
    assert.deepEqual(await saveAfter(unknown, addRow, {}), {
      ...empty, 'issue-repair': { pi: { model: 'openai/edited' } }
    })
  }
  assert.equal(await saveAfter(undefined, addRow, { 'local-dev': null }), undefined)
  assert.match(String(internal.state.errorNotice), /必须是对象/)

  // A linked worktree matches by slug; a malformed container must not open as empty and save as a clear.
  snapshot.repository = 'owner/agent-pages'
  for (const launch of [null, [], { 'issue-repair': null }, { 'issue-repair': [] }]) {
    writeFileSync(join(stateDir, 'autopilot.json'), JSON.stringify({
      orca: { default_agent: 'pi', work_type_launch: launch },
      repositories: [{ repository: 'owner/agent-pages', repo_path: join(sandboxRoot, 'main-checkout') }]
    }))
    internal.state.modal = { type: 'none' }
    internal.state.errorNotice = null
    send('/agent\r')
    assert.equal(internal.state.modal.type, 'none')
    assert.match(String(internal.state.errorNotice), /必须是对象/)
  }
})

test('console launches read work-type, general, then agent-default settings on every launch', async () => {
  const root = mkdtempSync(join(sandboxRoot, 'launch-settings-'))
  mkdirSync(join(root, '.git'), { recursive: true })
  const stateDir = join(sandboxRoot, 'state', 'launch-settings')
  const lockPath = join(root, '.git', 'autopilot-local-dev.lock.json')
  const launches: string[][] = []
  let launchExit = 0
  const runner: CommandRunner = async (cmd, args) => {
    if (cmd === 'git' && args.includes('--git-common-dir')) return { exitCode: 0, stdout: '.git\n', stderr: '' }
    if (cmd === 'orca' && args[1] === 'launch') {
      launches.push(args.slice(args.indexOf('--agent') + 2, args.indexOf('--worktree')))
      return { exitCode: launchExit, stdout: '{}', stderr: launchExit ? 'unknown model' : '' }
    }
    return { exitCode: 0, stdout: '', stderr: '' }
  }
  const submit = (mode: 'handoff' | 'local') => submitIssueFromTui({
    repoPath: root, repository: null, autopilotInstalled: existsSync(stateDir), defaultAgent: 'pi', mode, kind: 'bug',
    title: 'launch settings', pendingHandoffs: new Map<string, PendingHandoff>(), runner
  })
  const entries = {
    'issue-handoff': () => submit('handoff'),
    'local-dev': () => submit('local'),
    'branch-sync': () => syncDivergedBranchFromTui({
      repoPath: root, defaultAgent: 'pi', runner,
      syncBranch: { branch: 'main', ahead: 1, behind: 1, hasConflict: true, dirty: false }
    })
  }
  const configure = (orca: unknown) => {
    mkdirSync(stateDir, { recursive: true })
    writeFileSync(join(stateDir, 'autopilot.json'), JSON.stringify({ orca, repositories: [{ repo_path: root }] }))
  }
  const general = { pi: { model: 'openai/general', effort: 'low' } }
  const override = { pi: { model: 'openai/own' } }

  for (const [type, launch] of Object.entries(entries)) {
    launches.length = 0
    rmSync(stateDir, { recursive: true, force: true })
    await launch()
    configure({})
    await launch()
    configure({ agent_launch: general })
    await launch()
    configure({ agent_launch: general, work_type_launch: { [type]: override } })
    await launch()
    configure({ work_type_launch: { [type]: { pi: { model: 'openai/own', effort: 'high' } } } })
    await launch()
    configure({ agent_launch: general, work_type_launch: { 'issue-repair': override, [type]: { codex: { model: 'x' } } } })
    await launch()
    assert.deepEqual(launches, [
      [],
      [],
      ['--model', 'openai/general', '--effort', 'low'],
      ['--model', 'openai/own'],
      ['--model', 'openai/own', '--effort', 'high'],
      ['--model', 'openai/general', '--effort', 'low']
    ], type)

    // A rejected model surfaces the error and never falls back to another model.
    configure({ agent_launch: general, work_type_launch: { [type]: override } })
    launches.length = 0
    launchExit = 1
    await assert.rejects(launch(), /unknown model/)
    launchExit = 0
    assert.deepEqual(launches, [['--model', 'openai/own']])

    configure({ agent_launch: general, work_type_launch: { [type]: { pi: { effort: 'high' } } } })
    launches.length = 0
    await assert.rejects(launch(), /缺少模型/)
    configure({ agent_launch: general, work_type_launch: { typo: override } })
    await assert.rejects(launch(), /未知的工作类型：typo/)
    configure({ agent_launch: general, work_type_launch: { '': {} } })
    await assert.rejects(launch(), /未知的工作类型/)
    configure({ work_type_launch: { [type]: { pi: { model: 'openai/own', effort: '' } } } })
    await assert.rejects(launch(), /effort 无效/)
    for (const [value, message] of [
      [null, /必须是对象/],
      [[], /必须是对象/],
      [{ [type]: { pi: { model: 'model-without-provider' } } }, /provider\/id/],
      [{ [type]: { pi: { model: 'openai/own', effort: 'bogus' } } }, /effort 无效/]
    ] as const) {
      configure({ agent_launch: general, work_type_launch: value })
      await assert.rejects(launch(), message)
    }
    configure({ agent_launch: { pi: { model: 'model-without-provider' } } })
    await assert.rejects(launch(), /agent_launch\.pi\.model/)
    assert.deepEqual(launches, [])
    assert.equal(existsSync(lockPath), false)
  }
})

test('a linked worktree uses the config install writes when gh and origin resolve different repos', async (t) => {
  const stateRoot = join(sandboxRoot, 'state')
  const worktree = join(sandboxRoot, 'fork-linked-worktree')
  mkdirSync(join(worktree, '.git'), { recursive: true })
  const keyOf = (id: string) => createHash('sha256').update(id).digest('hex').slice(0, 12)
  const installDir = join(stateRoot, keyOf('R_upstream'))
  const originDir = join(stateRoot, '000-origin-config')
  t.after(() => {
    for (const dir of [installDir, originDir]) rmSync(dir, { recursive: true, force: true })
  })
  const own = {
    'issue-handoff': { pi: { model: 'openai/handoff', effort: 'high' } },
    'local-dev': { pi: { model: 'openai/local', effort: 'medium' } },
    'branch-sync': { pi: { model: 'openai/sync', effort: 'low' } }
  }
  const write = (dir: string, repository: string, orca: unknown, policy = {}) => {
    mkdirSync(dir, { recursive: true })
    writeFileSync(join(dir, 'autopilot.json'), JSON.stringify({
      orca, policy, repositories: [{ repository, repo_path: join(sandboxRoot, 'fork-main-checkout'), labels: ['custom'] }]
    }))
  }
  let repositoryId: string | null = 'R_upstream'
  const launches: string[][] = []
  const runner: CommandRunner = async (cmd, args) => {
    if (cmd === 'git' && args.includes('--show-toplevel')) return commandResult(worktree)
    if (cmd === 'git' && args.includes('get-url')) return commandResult('https://github.com/fork/demo.git')
    if (cmd === 'git' && args.includes('--git-common-dir')) return commandResult('.git')
    if (cmd === 'gh' && args[0] === 'repo') {
      return repositoryId
        ? commandResult(JSON.stringify({ id: repositoryId }))
        : { exitCode: 1, stdout: '', stderr: 'offline' }
    }
    if (cmd === 'gh') return commandResult('[]')
    if (cmd === 'orca' && args[1] === 'launch') {
      launches.push(args.slice(args.indexOf('--agent') + 1, args.indexOf('--worktree')))
      return commandResult('{}')
    }
    return { exitCode: 1, stdout: '', stderr: '' }
  }
  const saved: Array<Parameters<typeof saveAgentConfig>[0]> = []
  const tui = new IssueBoardTui(worktree, {
    writeOutput: () => {},
    launchRunner: runner,
    resolveInstallRepositoryId: async () => repositoryId,
    saveAgentConfig: async (params) => {
      saved.push(params)
      throw new Error('save stubbed')
    }
  })
  const internal = tui as unknown as {
    state: TuiState
    refresh: () => Promise<void>
    handleComposerSubmit: (text: string) => Promise<void>
    handleSyncDivergedBranch: (item: unknown) => Promise<void>
    handleToggleWorkerMode: (arg: string) => Promise<void>
    handleEnableAutopilot: () => Promise<void>
    handleEvent: (event: ReturnType<InputParser['feed']>[number]) => void
  }
  const parser = new InputParser()
  const send = (text: string) => {
    for (const event of parser.feed(text)) internal.handleEvent(event)
  }
  const settings = () => {
    const modal = internal.state.modal
    assert.equal(modal.type, 'settings')
    return modal
  }
  const open = async () => {
    internal.state.snapshot = await loadBoardSnapshot(worktree, new Map<string, PendingHandoff>(), runner)
    internal.state.modal = { type: 'none' }
    send('/agent\r')
  }
  const addAndSave = async () => {
    settings().workTypeLaunch['pr-conflict'].pi = { model: 'openai/new' }
    saved.length = 0
    internal.state.errorNotice = null
    send('\x13')
    await new Promise((done) => setImmediate(done))
  }

  // A config that only matches origin must not win over the one install writes.
  for (const withOriginConfig of [false, true]) {
    write(installDir, 'owner/upstream', { default_agent: 'pi', allowed_agents: ['pi'], work_type_launch: own })
    if (withOriginConfig) {
      write(originDir, 'fork/demo', { default_agent: 'codex', work_type_launch: { 'local-dev': { pi: { model: 'openai/wrong' } } } })
    }
    await open()
    const snap = internal.state.snapshot
    assert.ok(snap)
    assert.equal(snap.repository, 'fork/demo')
    assert.equal(snap.defaultAgent, 'pi')
    assert.deepEqual(settings().workTypeLaunch['local-dev'].pi, own['local-dev'].pi)
    await addAndSave()
    assert.deepEqual(JSON.parse(JSON.stringify(saved[0]?.workTypeLaunch)), {
      ...own, 'issue-repair': {}, 'pr-conflict': { pi: { model: 'openai/new' } }
    })

    launches.length = 0
    const common = { repoPath: worktree, repository: snap.repository, installRepositoryId: snap.installRepositoryId, defaultAgent: snap.defaultAgent, runner }
    for (const mode of ['handoff', 'local'] as const) {
      await submitIssueFromTui({
        ...common, autopilotInstalled: true, mode, kind: 'bug', title: 'fork launch',
        pendingHandoffs: new Map<string, PendingHandoff>()
      })
    }
    await syncDivergedBranchFromTui({
      ...common, syncBranch: { branch: 'main', ahead: 1, behind: 1, hasConflict: true, dirty: false }
    })
    assert.deepEqual(launches, [
      ['pi', '--model', 'openai/handoff', '--effort', 'high'],
      ['pi', '--model', 'openai/local', '--effort', 'medium'],
      ['pi', '--model', 'openai/sync', '--effort', 'low']
    ])
  }

  // install resolves the repo again, so the save must tell it which one was checked.
  const checked = saved[0]
  assert.ok(checked)
  // install resets every option it is not given, so they must come from the config it replaces.
  write(installDir, 'owner/upstream', { default_agent: 'pi', work_type_launch: own }, { publication: 'never', worker_mode: 'lite' })
  let installArgs: string[] = []
  await saveAgentConfig({
    ...checked,
    findExecutable: () => process.execPath,
    runner: async (_cmd, args) => {
      if (args.includes('install')) installArgs = args
      return commandResult('{}')
    }
  })
  for (const [flag, value] of [['--expect-repository-id', 'R_upstream'], ['--publication', 'never'], ['--label', 'custom'], ['--worker-mode', 'lite']]) {
    assert.equal(installArgs[installArgs.indexOf(flag) + 1], value, flag)
  }
  await assert.rejects(saveAgentConfig({
    ...checked,
    findExecutable: () => process.execPath,
    runner: async () => ({ exitCode: 2, stdout: '', stderr: 'error: unrecognized arguments: --expect-repository-id R_upstream' })
  }), /github-issue-autopilot 版本过旧/)

  // The console's own handlers must carry the ID, not only the helpers they call.
  internal.refresh = async () => {}
  launches.length = 0
  for (const mode of ['handoff', 'local'] as const) {
    internal.state.composer.mode = mode
    await internal.handleComposerSubmit('fork launch')
  }
  await internal.handleSyncDivergedBranch({
    id: 'sync', syncBranch: { branch: 'main', ahead: 1, behind: 1, hasConflict: true, dirty: false }
  })
  assert.deepEqual(launches, [
    ['pi', '--model', 'openai/handoff', '--effort', 'high'],
    ['pi', '--model', 'openai/local', '--effort', 'medium'],
    ['pi', '--model', 'openai/sync', '--effort', 'low']
  ])
  saved.length = 0
  await internal.handleToggleWorkerMode('on')
  await internal.handleEnableAutopilot()
  assert.deepEqual(saved.map((params) => params.repositoryId), ['R_upstream', 'R_upstream'])

  // A board that is stale or still loading must neither replace the agents on disk nor block a save.
  assert.ok(internal.state.snapshot)
  const staleBoard = internal.state.snapshot
  for (const snapshot of [{ ...internal.state.snapshot, installRepositoryId: null, defaultAgent: 'codex', allowedAgents: ['codex'] }, null]) {
    internal.state.snapshot = snapshot
    saved.length = 0
    await internal.handleToggleWorkerMode('on')
    await internal.handleEnableAutopilot()
    const pick = saved.map((params) => [params.repositoryId, params.defaultAgent, params.allowedAgents])
    assert.deepEqual(pick, [['R_upstream', 'pi', ['pi']], ['R_upstream', 'pi', ['pi']]])
  }
  // Another repo's agents, whether from the same checkout path or an older board, must not reach a new repo.
  mkdirSync(originDir, { recursive: true })
  writeFileSync(join(originDir, 'autopilot.json'), JSON.stringify({
    orca: { default_agent: 'pi', allowed_agents: ['pi', 'claude'] }, repositories: [{ repository: 'fork/demo', repo_path: worktree }]
  }))
  repositoryId = 'R_new'
  for (const snapshot of [null, staleBoard]) {
    internal.state.snapshot = snapshot
    saved.length = 0
    await internal.handleToggleWorkerMode('on')
    await internal.handleEnableAutopilot()
    const pick = saved.map((params) => [params.repositoryId, params.defaultAgent, params.allowedAgents])
    assert.deepEqual(pick, [['R_new', 'codex', ['codex']], ['R_new', 'codex', ['codex']]])
  }
  repositoryId = null
  saved.length = 0
  await internal.handleToggleWorkerMode('on')
  await internal.handleEnableAutopilot()
  assert.equal(saved.length, 0)
  assert.match(String(internal.state.errorNotice), /无法通过 gh 确认/)
  repositoryId = 'R_upstream'

  // Any save without an ID, or over a config the console cannot use, stops before install runs.
  installArgs = []
  const refused = (id: string | null) => saveAgentConfig({
    ...checked,
    repositoryId: id,
    findExecutable: () => process.execPath,
    runner: async (_cmd, args) => {
      installArgs = args
      return commandResult('{}')
    }
  })
  await assert.rejects(refused(null), /无法通过 gh 确认/)
  writeFileSync(join(installDir, 'autopilot.json'), JSON.stringify({ repositories: [] }))
  await assert.rejects(refused('R_upstream'), /无法读取/)
  assert.deepEqual(installArgs, [])
  write(installDir, 'owner/upstream', { default_agent: 'pi', work_type_launch: own })

  // The installer retries a dropped connection, so one must not block a save it would complete.
  let attempts = 0
  const flaky = async () => ++attempts < 3 ? { exitCode: 1, stdout: '', stderr: 'unexpected EOF' } : commandResult('{"id":"R_upstream"}')
  assert.equal(await resolveInstallRepositoryId(worktree, flaky), 'R_upstream')
  assert.equal(attempts, 3)
  attempts = 0
  assert.equal(await resolveInstallRepositoryId(worktree, async () => { attempts += 1; return { exitCode: 1, stdout: '', stderr: 'not found' } }), null)
  assert.equal(attempts, 1)

  // An unresolved repo, or one that resolves differently by save time, must not overwrite unseen settings.
  rmSync(originDir, { recursive: true, force: true })
  repositoryId = null
  await open()
  assert.deepEqual(settings().workTypeLaunch['local-dev'], Object.create(null))
  await addAndSave()
  assert.equal(saved.length, 0)
  assert.match(String(internal.state.errorNotice), /无法通过 gh 确认/)
  repositoryId = 'R_upstream'
  await addAndSave()
  assert.equal(saved.length, 0)
  assert.match(String(internal.state.errorNotice), /仓库已变化/)

  // install would replace a config the console cannot use, so neither a blank page nor origin's config may be saved.
  for (const withOriginConfig of [false, true]) {
    writeFileSync(join(installDir, 'autopilot.json'), JSON.stringify({ orca: { work_type_launch: own }, repositories: [] }))
    if (withOriginConfig) write(originDir, 'fork/demo', { default_agent: 'pi', work_type_launch: own })
    await open()
    await addAndSave()
    assert.equal(saved.length, 0)
    assert.match(String(internal.state.errorNotice), /仓库已变化|无法读取/)
  }
  rmSync(originDir, { recursive: true, force: true })

  // Without Autopilot, a first save still installs; an ID with no directory keeps the slug match.
  rmSync(installDir, { recursive: true, force: true })
  await open()
  await addAndSave()
  assert.deepEqual({ ...saved[0]?.workTypeLaunch?.['pr-conflict'] }, { pi: { model: 'openai/new' } })
  assert.equal(saved[0]?.agentLaunch, undefined, 'nothing was loaded, so nothing may be cleared')
  write(originDir, 'fork/demo', { default_agent: 'pi', work_type_launch: own })
  await open()
  assert.deepEqual(settings().workTypeLaunch['local-dev'].pi, own['local-dev'].pi)
})

test('loadBoardSnapshot surfaces handoff unexpected exit, handoff stall, and system-alert rendering', async () => {
  const repoPath = join(sandboxRoot, 'demo-fallback-repo')
  const nowMs = Date.parse('2026-11-26T17:30:00Z')
  const startedMs = nowMs - 12 * 60_000

  const makeRunner = (opts: {
    agents: unknown[]
    terminals: unknown[]
    ghExitCode?: number
    ghStderr?: string
  }): CommandRunner => {
    return async (cmd, args) => {
      if (cmd === 'git' && args.includes('--show-toplevel')) {
        return { stdout: `${repoPath}\n`, stderr: '', exitCode: 0 }
      }
      if (cmd === 'git' && args.includes('get-url')) {
        return { stdout: 'https://github.com/acme/demo-fallback-repo.git\n', stderr: '', exitCode: 0 }
      }
      if (cmd === 'gh' && args[0] === 'issue') {
        return {
          stdout: opts.ghExitCode ? '' : '[]',
          stderr: opts.ghStderr || '',
          exitCode: opts.ghExitCode ?? 0
        }
      }
      if (cmd === 'gh' && args[0] === 'pr') {
        return { stdout: '[]', stderr: '', exitCode: 0 }
      }
      if (cmd === 'orca' && args[0] === 'agent' && args[1] === 'installed') {
        return { stdout: JSON.stringify({ result: { agents: [] } }), stderr: '', exitCode: 0 }
      }
      if (cmd === 'orca' && args[0] === 'agent' && args[1] === 'list') {
        return { stdout: JSON.stringify({ result: { agents: opts.agents } }), stderr: '', exitCode: 0 }
      }
      if (cmd === 'orca' && args[0] === 'terminal' && args[1] === 'list') {
        return { stdout: JSON.stringify({ result: { terminals: opts.terminals } }), stderr: '', exitCode: 0 }
      }
      return { stdout: '', stderr: '', exitCode: 1 }
    }
  }

  // 1. Handoff terminal exited unexpectedly without creating an Issue -> surfaces system-alert instead of vanishing
  const exitedPending = new Map<string, PendingHandoff>([
    [
      'term_crashed',
      {
        terminalId: 'term_crashed',
        repoPath,
        title: '修复崩溃提单任务',
        agent: 'codex',
        startedAt: new Date(startedMs).toISOString(),
        startedMs
      }
    ]
  ])
  const exitedSnap = await loadBoardSnapshot(
    repoPath,
    exitedPending,
    makeRunner({ agents: [], terminals: [] }),
    { nowMs }
  )
  assert.equal(exitedSnap.needsYou.length, 1)
  assert.equal(exitedSnap.needsYou[0]?.kind, 'system-alert')
  if (exitedSnap.needsYou[0]?.kind === 'system-alert') {
    assert.equal(exitedSnap.needsYou[0].badge, '提单中断')
    assert.equal(exitedSnap.needsYou[0].retryTitle, '修复崩溃提单任务')
  }

  // Verify renderTui renders system-alert buttons cleanly
  const state = makeBaseState()
  state.snapshot = exitedSnap
  const buf = renderTui(state, 120, 32)
  const actions = new Set(buf.hitBoxes.map((h) => h.action))
  assert.equal(actions.has('retry-handoff-alert'), true)
  assert.equal(actions.has('dismiss-alert'), true)

  // 2. Handoff stalled in working state for > 10 minutes -> surfaces agent-question & Skill 可能卡住
  const stalledPending = new Map<string, PendingHandoff>([
    [
      'term_stalled',
      {
        terminalId: 'term_stalled',
        repoPath,
        title: '卡住的提单任务',
        agent: 'codex',
        startedAt: new Date(startedMs).toISOString(),
        startedMs,
        lastActivityMs: startedMs
      }
    ]
  ])
  const stalledSnap = await loadBoardSnapshot(
    repoPath,
    stalledPending,
    makeRunner({
      agents: [
        {
          agent: 'codex',
          state: 'working',
          worktreeId: `wt::${repoPath}`,
          paneKey: 'tab-9:leaf-9',
          title: 'github-issue-handoff',
          updatedAt: startedMs
        }
      ],
      terminals: [
        {
          handle: 'term_stalled',
          worktreeId: `wt::${repoPath}`,
          worktreePath: repoPath,
          tabId: 'tab-9',
          leafId: 'leaf-9',
          title: 'github-issue-handoff',
          connected: true,
          lastOutputAt: startedMs,
          preview: 'Running git status...'
        }
      ]
    }),
    { nowMs }
  )
  assert.equal(stalledSnap.inProgress[0]?.statusLabel, 'Skill 可能卡住 (codex)')
  assert.equal(stalledSnap.needsYou.length, 1)
  assert.equal(stalledSnap.needsYou[0]?.kind, 'agent-question')
  if (stalledSnap.needsYou[0]?.kind === 'agent-question') {
    assert.ok(stalledSnap.needsYou[0].question.includes('无新输出'))
  }

  // 3. gh auth failure surfaces system-alert
  const ghErrSnap = await loadBoardSnapshot(
    repoPath,
    new Map(),
    makeRunner({
      agents: [],
      terminals: [],
      ghExitCode: 4,
      ghStderr: 'not logged into any GitHub hosts. Run gh auth login'
    }),
    { nowMs }
  )
  assert.equal(ghErrSnap.needsYou.some((i) => i.kind === 'system-alert' && i.badge === 'GitHub 鉴权失效'), true)
})

test('bottom composer keeps its borders fixed and the native cursor at the visible end of the draft', () => {
  const stripAnsi = (s: string) => s.replace(/\x1b\[[0-9;]*m/g, '')

  // Empty composer: cursor at (textAreaX=3, composerTop+1=27)
  const emptyState = makeBaseState('')
  const emptyBuf = renderTui(emptyState, 100, 30)
  assert.deepEqual(emptyBuf.cursor, { x: 3, y: 27 })
  assert.ok(!emptyBuf.renderLines().map(stripAnsi).join('\n').includes('▏'))
  const emptyDiff = emptyBuf.diffOutput(null, null)
  assert.ok(emptyDiff.output.startsWith(ANSI.cursorHide))
  assert.ok(emptyDiff.output.endsWith(`\x1b[28;4H${ANSI.cursorShow}`))

  // Mixed CJK + ASCII: "修复 Bug 123" has display width 12 -> cursor x = 3 + 12 = 15
  const mixedState = makeBaseState('修复 Bug 123')
  const mixedBuf = renderTui(mixedState, 100, 30)
  assert.deepEqual(mixedBuf.cursor, { x: 15, y: 27 })
  assert.ok(!mixedBuf.renderLines().map(stripAnsi).join('\n').includes('▏'))

  // Keep both dividers, the prompt and the status bar fixed throughout editing.
  const width = 24
  const height = 30
  const empty = renderTui(makeBaseState(''), width, height)
  const bounds = empty.hitBoxes.find((box) => box.action === 'focus-composer')!
  const original = empty.renderLines()
  for (const [draft, visible] of [
    ['a'.repeat(20), 'a'.repeat(20)],
    ['a'.repeat(19) + '中', 'a'.repeat(18) + '中'],
    ['中' + 'a'.repeat(19), 'a'.repeat(19)],
    ['a'.repeat(80) + '最新abc', 'a'.repeat(13) + '最新abc'],
    ['第一行\n第二行\n第三行\n第四行', '第四行'],
    ['第一行\n', ''],
    ['/', '/']
  ]) {
    const frame = renderTui(makeBaseState(draft), width, height)
    const lines = frame.renderLines()
    assert.deepEqual(frame.hitBoxes.find((box) => box.action === 'focus-composer'), bounds)
    assert.equal(lines[bounds.y], original[bounds.y])
    assert.equal(lines[bounds.y + 2], original[bounds.y + 2])
    assert.equal(lines[height - 1], original[height - 1])
    assert.equal(stripAnsi(lines[bounds.y + 1]).trimEnd(), (' ❯ ' + visible).trimEnd())
    const caret = { x: 3 + stringDisplayWidth(visible), y: bounds.y + 1 }
    assert.deepEqual(frame.cursor, caret)
    assert.ok(frame.diffOutput(original, empty.cursor).output.endsWith(
      `\x1b[${caret.y + 1};${caret.x + 1}H${ANSI.cursorShow}`
    ))
  }
})

test('renderTui positions native cursor in reply modal and hides cursor in non-editable states', () => {
  const stripAnsi = (s: string) => s.replace(/\x1b\[[0-9;]*m/g, '')
  const state = makeBaseState('')
  const questionItem = state.snapshot!.needsYou[0]
  assert.equal(questionItem.kind, 'agent-question')

  if (questionItem.kind === 'agent-question') {
    // Empty reply modal
    state.modal = {
      type: 'reply',
      item: questionItem,
      text: '',
      attachments: [],
      sending: false
    }
    const emptyReplyBuf = renderTui(state, 100, 30)
    assert.ok(emptyReplyBuf.cursor !== null)
    const emptyPos = emptyReplyBuf.cursor!
    assert.ok(!emptyReplyBuf.renderLines().map(stripAnsi).join('\n').includes('▏'))
    const emptyReplyDiff = emptyReplyBuf.diffOutput(null, null)
    assert.ok(
      emptyReplyDiff.output.endsWith(`\x1b[${emptyPos.y + 1};${emptyPos.x + 1}H${ANSI.cursorShow}`)
    )

    // Mixed CJK reply text shifts cursor by display width (10)
    state.modal.text = '收到，继续'
    const cjkReplyBuf = renderTui(state, 100, 30)
    assert.deepEqual(cjkReplyBuf.cursor, { x: emptyPos.x + 10, y: emptyPos.y })
    assert.ok(!cjkReplyBuf.renderLines().map(stripAnsi).join('\n').includes('▏'))

    // Sending reply hides cursor
    state.modal.sending = true
    const sendingReplyBuf = renderTui(state, 100, 30)
    assert.equal(sendingReplyBuf.cursor, null)
    const sendingDiff = sendingReplyBuf.diffOutput(null, emptyPos)
    assert.ok(sendingDiff.output.includes(ANSI.cursorHide))
    assert.ok(!sendingDiff.output.includes(ANSI.cursorShow))
  }

  // Submitting bottom composer hides cursor
  const submittingState = makeBaseState('提交中测试')
  submittingState.composer.submitting = true
  const submittingBuf = renderTui(submittingState, 100, 30)
  assert.equal(submittingBuf.cursor, null)
  const submittingDiff = submittingBuf.diffOutput(null, null)
  assert.ok(submittingDiff.output.includes(ANSI.cursorHide))
  assert.ok(!submittingDiff.output.includes(ANSI.cursorShow))

  // Settings modal hides cursor
  const settingsState = makeBaseState('')
  settingsState.modal = {
    type: 'settings',
    page: 'general',
    defaultAgent: 'codex',
    allowedAgents: ['codex', 'claude'],
    agentIds: ['codex', 'claude'],
    agentLaunch: {},
    workTypeLaunch: {
      'issue-repair': {}, 'pr-conflict': {}, 'issue-handoff': {}, 'local-dev': {}, 'branch-sync': {}
    },
    loadedWorkTypeLaunch: {},
    loadedConfigPath: null,
    modelInput: null,
    modelPicker: null,
    cursor: 0,
    saving: false
  }
  const settingsBuf = renderTui(settingsState, 100, 30)
  assert.equal(settingsBuf.cursor, null)
})

test('ScreenBuffer diffOutput keeps cursor accurate across partial updates, unchanged frames, and cursor-only changes', () => {
  const buf1 = new ScreenBuffer(40, 12)
  buf1.writeText(0, 0, 'Header 1')
  buf1.setCursor(5, 10)
  const f1 = buf1.diffOutput(null, null)
  assert.ok(f1.output.startsWith(ANSI.cursorHide))
  assert.ok(f1.output.endsWith(`\x1b[11;6H${ANSI.cursorShow}`))

  // Identical frame and identical cursor -> no output
  const f2 = buf1.diffOutput(f1.lines, f1.cursor)
  assert.equal(f2.output, '')

  // Background partial row update while cursor stays at (5, 10)
  const buf3 = new ScreenBuffer(40, 12)
  buf3.writeText(0, 0, 'Header 2')
  buf3.setCursor(5, 10)
  const f3 = buf3.diffOutput(f2.lines, f2.cursor)
  assert.ok(f3.output.startsWith(ANSI.cursorHide))
  assert.ok(f3.output.includes('\x1b[1;1H'))
  assert.ok(f3.output.endsWith(`\x1b[11;6H${ANSI.cursorShow}`))

  // Same lines, cursor hidden -> only ANSI.cursorHide
  buf3.clearCursor()
  const f4 = buf3.diffOutput(f3.lines, f3.cursor)
  assert.equal(f4.output, ANSI.cursorHide)

  // Same lines, cursor restored -> move + show
  buf3.setCursor(8, 10)
  const f5 = buf3.diffOutput(f4.lines, f4.cursor)
  assert.equal(f5.output, `\x1b[11;9H${ANSI.cursorShow}`)
})

test('ScreenBuffer diffOutput avoids bottom-right corner writes with CSI K to prevent wrap scrolling', () => {
  const stripAnsi = (s: string) => s.replace(/\x1b\[[0-9;?]*[A-Za-z]/g, '')
  const width = 100
  const height = 30

  for (const errorNotice of [null, '剪贴板中未检测到截图']) {
    const state = makeBaseState('')
    state.errorNotice = errorNotice
    const buf = renderTui(state, width, height)
    const { output } = buf.diffOutput(null, null)

    const lastRowMarker = `\x1b[${height};1H`
    const startIdx = output.indexOf(lastRowMarker)
    assert.ok(startIdx >= 0, 'expected last row output')
    const afterMarker = output.slice(startIdx + lastRowMarker.length)
    const nextCursorMove = afterMarker.indexOf('\x1b[28;')
    assert.ok(nextCursorMove > 0, 'expected cursor restore after last row')
    const lastRowChunk = afterMarker.slice(0, nextCursorMove)

    assert.ok(
      lastRowChunk.endsWith(ANSI.clearToLineEnd),
      'last row should end with CSI K instead of padding to bottom-right corner'
    )
    const visibleWidth = stringDisplayWidth(stripAnsi(lastRowChunk))
    assert.ok(
      visibleWidth < width,
      `last row visible width (${visibleWidth}) must stay strictly below terminal width (${width})`
    )
  }
})

test('IssueBoardTui emits atomic synchronized frames on initial render and keeps composer fixed on image paste', () => {
  const tmpDir = mkdtempSync(join(tmpdir(), 'orca-tui-paste-test-'))
  const prevStateRoot = process.env.GITHUB_ISSUE_AUTOPILOT_STATE_ROOT
  process.env.GITHUB_ISSUE_AUTOPILOT_STATE_ROOT = join(tmpDir, 'state')

  try {
    const sampleImg = join(tmpDir, 'shot.png')
    writeFileSync(sampleImg, Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]))

    const chunks: string[] = []
    const app = new IssueBoardTui(tmpDir, {
      writeOutput: (chunk) => chunks.push(chunk)
    })
    const internal = app as unknown as {
      state: TuiState
      lastBuffer: ScreenBuffer | null
      render: (forceClear?: boolean) => void
      handleEvent: (ev: { type: 'paste'; text: string }) => void
      showError: (text: string) => void
    }
    internal.state.snapshot = makeSampleSnapshot()
    internal.state.loading = false

    // 1. Initial forceClear render must be a single atomic synchronized write (no split clearScreen)
    internal.render(true)
    assert.equal(chunks.length, 1)
    assert.ok(chunks[0].startsWith(ANSI.syncStart))
    assert.ok(chunks[0].endsWith(ANSI.syncEnd))
    assert.ok(chunks[0].includes(ANSI.clearScreen))
    const initialBounds = internal.lastBuffer!.hitBoxes.find((b) => b.action === 'focus-composer')
    const initialCursor = internal.lastBuffer!.cursor
    assert.ok(initialBounds)
    assert.ok(initialCursor)
    const composerInputRow1Based = initialBounds.y + 2

    // 2. Bracketed paste (Cmd+V local image path) inserts [Image #1] and only updates the composer input row
    chunks.length = 0
    internal.handleEvent({ type: 'paste', text: sampleImg })
    assert.equal(internal.state.composer.text, '[Image #1]')
    assert.equal(internal.state.composer.attachments.length, 1)
    assert.equal(chunks.length, 1)
    assert.ok(chunks[0].startsWith(ANSI.syncStart))
    assert.ok(chunks[0].endsWith(ANSI.syncEnd))
    assert.ok(!chunks[0].includes(ANSI.clearScreen))
    assert.ok(chunks[0].includes(`\x1b[${composerInputRow1Based};1H`))
    assert.ok(!chunks[0].includes(`\x1b[${initialBounds.y + 1};1H`))
    assert.ok(!chunks[0].includes(`\x1b[${initialBounds.y + 3};1H`))
    assert.deepEqual(
      internal.lastBuffer!.hitBoxes.find((b) => b.action === 'focus-composer'),
      initialBounds
    )
    assert.equal(internal.lastBuffer!.cursor?.y, initialCursor.y)
    assert.equal(
      internal.lastBuffer!.cursor?.x,
      initialCursor.x + stringDisplayWidth('[Image #1]')
    )

    // 3. An attachment error updates only the footer safely with CSI K.
    chunks.length = 0
    internal.showError('附件超過大小限制')
    assert.equal(chunks.length, 1)
    assert.ok(chunks[0].startsWith(ANSI.syncStart))
    assert.ok(chunks[0].endsWith(ANSI.syncEnd))
    assert.ok(chunks[0].includes(ANSI.clearToLineEnd))
    assert.deepEqual(
      internal.lastBuffer!.hitBoxes.find((b) => b.action === 'focus-composer'),
      initialBounds
    )
    assert.equal(internal.lastBuffer!.cursor?.y, initialCursor.y)
  } finally {
    if (prevStateRoot === undefined) {
      delete process.env.GITHUB_ISSUE_AUTOPILOT_STATE_ROOT
    } else {
      process.env.GITHUB_ISSUE_AUTOPILOT_STATE_ROOT = prevStateRoot
    }
    rmSync(tmpDir, { recursive: true, force: true })
  }
})

test('parseAgentLaunchResult handles modern outcome.handle, nested launch.outcome, and legacy shapes', () => {
  assert.deepEqual(
    parseAgentLaunchResult(
      JSON.stringify({
        ok: true,
        result: {
          outcome: {
            kind: 'terminal',
            handle: 'term_modern_1',
            paneKey: 'tab-1:leaf-1',
            orcaSessionId: 'sess-1'
          }
        }
      })
    ),
    {
      terminalId: 'term_modern_1',
      paneKey: 'tab-1:leaf-1',
      orcaSessionId: 'sess-1'
    }
  )

  assert.deepEqual(
    parseAgentLaunchResult(
      JSON.stringify({
        ok: true,
        result: {
          launch: {
            outcome: {
              kind: 'terminal',
              handle: 'term_nested_2'
            },
            terminal: { tabId: 'tab-2', leafId: 'leaf-2' }
          }
        }
      })
    ),
    {
      terminalId: 'term_nested_2',
      paneKey: 'tab-2:leaf-2',
      orcaSessionId: undefined
    }
  )

  assert.deepEqual(
    parseAgentLaunchResult(
      JSON.stringify({
        ok: true,
        result: { agentTerminalHandle: 'term_legacy_3' }
      })
    ),
    {
      terminalId: 'term_legacy_3',
      paneKey: undefined,
      orcaSessionId: undefined
    }
  )

  assert.deepEqual(parseAgentLaunchResult('not-json'), {})
})

test('handoff tracking avoids false exit alert for outcome.handle launches, synthetic fallback adoption, and transient Orca CLI errors', async () => {
  const repoPath = join(sandboxRoot, 'demo-handoff-tracking')
  const pendingHandoffs = new Map<string, PendingHandoff>()
  const launchedHandle = 'term_live_handoff'
  const launchedPaneKey = 'tab-live:leaf-live'
  const launchedSessionId = 'sess-live-handoff'

  const baseRunner = (opts: { orcaReachable?: boolean; includeLiveAgent?: boolean }): CommandRunner => {
    return async (cmd, args) => {
      if (cmd === 'git' && args.includes('--show-toplevel')) {
        return { stdout: `${repoPath}\n`, stderr: '', exitCode: 0 }
      }
      if (cmd === 'git' && args.includes('get-url')) {
        return { stdout: 'https://github.com/acme/demo-handoff-tracking.git\n', stderr: '', exitCode: 0 }
      }
      if (cmd === 'gh' && (args[0] === 'issue' || args[0] === 'pr')) {
        return { stdout: '[]', stderr: '', exitCode: 0 }
      }
      if (cmd === 'orca' && args[0] === 'agent' && args[1] === 'installed') {
        return {
          stdout: JSON.stringify({ result: { agents: [{ id: 'antigravity', default: true }] } }),
          stderr: '',
          exitCode: 0
        }
      }
      if (cmd === 'orca' && args[0] === 'agent' && args[1] === 'launch') {
        return {
          stdout: JSON.stringify({
            ok: true,
            result: {
              outcome: {
                kind: 'terminal',
                handle: launchedHandle
              },
              receipt: { detail: 'started terminal' }
            }
          }),
          stderr: '',
          exitCode: 0
        }
      }
      if (cmd === 'orca' && args[0] === 'agent' && args[1] === 'list') {
        if (opts.orcaReachable === false) {
          return { stdout: '', stderr: 'runtime_unavailable', exitCode: 1 }
        }
        return {
          stdout: JSON.stringify({
            result: {
              agents:
                opts.includeLiveAgent === false
                  ? []
                  : [
                      {
                        orcaSessionId: launchedSessionId,
                        kind: 'terminal',
                        agent: 'antigravity',
                        state: 'working',
                        worktreeId: `wt::${repoPath}`,
                        repo: 'demo-handoff-tracking',
                        paneKey: launchedPaneKey,
                        title: '请严格按照 github issue handoff Skill',
                        updatedAt: Date.now()
                      }
                    ]
            }
          }),
          stderr: '',
          exitCode: 0
        }
      }
      if (cmd === 'orca' && args[0] === 'terminal' && args[1] === 'list') {
        if (opts.orcaReachable === false) {
          return { stdout: '', stderr: 'runtime_unavailable', exitCode: 1 }
        }
        return {
          stdout: JSON.stringify({
            result: {
              terminals:
                opts.includeLiveAgent === false
                  ? []
                  : [
                      {
                        handle: launchedHandle,
                        worktreeId: `wt::${repoPath}`,
                        worktreePath: repoPath,
                        tabId: 'tab-live',
                        leafId: 'leaf-live',
                        title: '请严格按照 github issue handoff Skill',
                        connected: true,
                        lastOutputAt: Date.now(),
                        preview: 'Running gh issue list...'
                      }
                    ]
            }
          }),
          stderr: '',
          exitCode: 0
        }
      }
      return { stdout: '', stderr: '', exitCode: 1 }
    }
  }

  // 1. Launch with outcome.handle -> tracked cleanly even past 25s grace window
  const created = await submitIssueFromTui({
    repoPath,
    repository: 'acme/demo-handoff-tracking',
    autopilotInstalled: true,
    defaultAgent: 'antigravity',
    mode: 'handoff',
    kind: 'bug',
    title: '切换为 handoff 没有任何下方变化',
    pendingHandoffs,
    runner: baseRunner({})
  })
  assert.equal(created.terminalId, launchedHandle)
  const entry = pendingHandoffs.get(launchedHandle)
  assert.ok(entry)

  const snapAfterGrace = await loadBoardSnapshot(
    repoPath,
    pendingHandoffs,
    baseRunner({}),
    { nowMs: entry.startedMs + 60_000 }
  )
  assert.equal(
    snapAfterGrace.needsYou.some((i) => i.kind === 'system-alert' && i.badge === '提单中断'),
    false
  )
  assert.equal(snapAfterGrace.inProgress.length, 1)
  assert.equal(snapAfterGrace.inProgress[0]?.title, '切换为 handoff 没有任何下方变化')
  assert.equal(snapAfterGrace.inProgress[0]?.statusLabel, 'Skill 整理提单中 (antigravity)')

  // 2. Transient Orca CLI failure past 25s grace window -> must not falsely mark exited
  const snapDuringOutage = await loadBoardSnapshot(
    repoPath,
    pendingHandoffs,
    baseRunner({ orcaReachable: false }),
    { nowMs: entry.startedMs + 90_000 }
  )
  assert.equal(
    snapDuringOutage.needsYou.some((i) => i.kind === 'system-alert' && i.badge === '提单中断'),
    false
  )
  assert.equal(entry.exitedWithoutIssue, undefined)

  // 3. Synthetic handoff-* fallback adopts an unclaimed live handoff agent instead of false-alarming
  const syntheticPending = new Map<string, PendingHandoff>([
    [
      'handoff-synthetic-1',
      {
        terminalId: 'handoff-synthetic-1',
        repoPath,
        title: '兜底认领正在运行的提单任务',
        agent: 'antigravity',
        startedAt: new Date(Date.now() - 60_000).toISOString(),
        startedMs: Date.now() - 60_000
      }
    ]
  ])
  const adoptedSnap = await loadBoardSnapshot(
    repoPath,
    syntheticPending,
    baseRunner({}),
    { nowMs: Date.now() }
  )
  assert.equal(
    adoptedSnap.needsYou.some((i) => i.kind === 'system-alert' && i.badge === '提单中断'),
    false
  )
  assert.equal(adoptedSnap.inProgress.length, 1)
  assert.equal(adoptedSnap.inProgress[0]?.title, '兜底认领正在运行的提单任务')
  assert.equal(syntheticPending.get('handoff-synthetic-1')?.terminalId, launchedHandle)
})

test('stop slash command and header autopilot toggle button hitboxes', () => {
  const stopCmd = parseSlashCommand('/stop')
  assert.equal(stopCmd?.kind, 'command')
  if (stopCmd?.kind === 'command') {
    assert.equal(stopCmd.command.id, 'stop')
  }

  const pauseAlias = parseSlashCommand('/pause')
  assert.equal(pauseAlias?.kind, 'command')
  if (pauseAlias?.kind === 'command') {
    assert.equal(pauseAlias.command.id, 'stop')
  }

  const offArg = parseSlashCommand('/autopilot off')
  assert.equal(offArg?.kind, 'command')
  if (offArg?.kind === 'command') {
    assert.equal(offArg.command.id, 'autopilot')
    assert.equal(offArg.arg, 'off')
  }

  const strip = (line: string) => line.replace(/\x1b\[[0-9;]*m/g, '')
  const runningState = makeBaseState()
  runningState.snapshot = { ...makeSampleSnapshot(), autopilotInstalled: true, autopilotRunning: true }
  const runningBuf = renderTui(runningState, 120, 30)
  const runningHeader = strip(runningBuf.renderLines()[0] ?? '')
  assert.match(runningHeader, /● 自动处理 \[关闭\]/)
  const stopHit = runningBuf.hitBoxes.find((h) => h.action === 'stop-autopilot')
  assert.ok(stopHit, 'running header should expose clickable stop-autopilot hitbox')

  const pausedState = makeBaseState()
  pausedState.snapshot = { ...makeSampleSnapshot(), autopilotInstalled: true, autopilotRunning: false }
  const pausedBuf = renderTui(pausedState, 120, 30)
  const pausedHeader = strip(pausedBuf.renderLines()[0] ?? '')
  assert.match(pausedHeader, /○ 已暂停自动处理 \[开启\]/)
  const resumeHit = pausedBuf.hitBoxes.find((h) => h.action === 'enable-autopilot')
  assert.ok(resumeHit, 'paused header should expose clickable enable-autopilot hitbox')
})

test('detectAutopilotRunning and stopAutopilot call orca automation and admin stop', async () => {
  const baseConfig = {
    configPath: join(sandboxRoot, 'autopilot.json'),
    dbPath: join(sandboxRoot, 'state.sqlite3'),
    repository: 'acme/demo-app',
    repoPath: join(sandboxRoot, 'demo-app'),
    runtimeAdminPath: join(sandboxRoot, 'autopilot_admin.py'),
    defaultAgent: 'codex',
    allowedAgents: ['codex'],
    label: 'agent-ready',
    maxConcurrentWorkers: 3,
    maxAttempts: 2,
    pollIntervalSeconds: 60,
    workerTimeoutSeconds: 2700,
    heartbeatTimeoutSeconds: 900,
    publication: 'auto-merge' as const,
    mergeMethod: 'squash' as const,
    preMergeCommands: [],
    requireCi: true,
    automationId: 'auto-123'
  }

  const pausedRunner: CommandRunner = async (cmd, args) => {
    if (cmd === 'orca' && args[0] === 'automations' && args[1] === 'show') {
      return {
        exitCode: 0,
        stdout: JSON.stringify({ result: { automation: { id: 'auto-123', enabled: false } } }),
        stderr: ''
      }
    }
    return { exitCode: 1, stdout: '', stderr: 'unexpected' }
  }
  assert.equal(await detectAutopilotRunning(baseConfig, pausedRunner), false)

  const enabledRunner: CommandRunner = async (cmd, args) => {
    if (cmd === 'orca' && args[0] === 'automations' && args[1] === 'show') {
      return {
        exitCode: 0,
        stdout: JSON.stringify({ result: { automation: { id: 'auto-123', enabled: true } } }),
        stderr: ''
      }
    }
    return { exitCode: 1, stdout: '', stderr: 'unexpected' }
  }
  assert.equal(await detectAutopilotRunning(baseConfig, enabledRunner), true)

  const calls: Array<{ cmd: string; args: string[] }> = []
  const stopRunner: CommandRunner = async (cmd, args) => {
    calls.push({ cmd, args })
    return { exitCode: 0, stdout: '{"status":"stopped"}', stderr: '' }
  }
  const repoPath = join(sandboxRoot, 'demo-app')
  const python = join(sandboxRoot, 'fake-python')
  const flags = process.platform === 'win32' ? ['-3'] : []
  const msg = await stopAutopilot({ repoPath, runner: stopRunner, findExecutable: () => python })
  assert.match(msg, /已暂停自动处理循环/)
  assert.equal(calls.length, 1)
  assert.equal(calls[0]?.cmd, python)
  assert.deepEqual(calls[0]?.args.slice(0, flags.length), flags)
  assert.equal(basename(calls[0].args[flags.length]), 'autopilot_admin.py')
  assert.deepEqual(calls[0]?.args.slice(flags.length + 1), ['stop', '--repo-path', repoPath])
})

test('inspectLocalBranchSync and diverged branch alert render one-click sync button and launch agent on conflict', async () => {
  const divergedRunner: CommandRunner = async (cmd, args) => {
    if (cmd === 'git' && args.includes('--show-current')) {
      return { exitCode: 0, stdout: 'main\n', stderr: '' }
    }
    if (cmd === 'git' && args.includes('--verify')) {
      return { exitCode: 0, stdout: 'abc123\n', stderr: '' }
    }
    if (cmd === 'git' && args.includes('--left-right')) {
      return { exitCode: 0, stdout: '2\t2\n', stderr: '' }
    }
    if (cmd === 'git' && args.includes('merge-tree')) {
      return { exitCode: 1, stdout: 'CONFLICT (content): Merge conflict in README.md\n', stderr: '' }
    }
    if (cmd === 'git' && args.includes('--porcelain')) {
      return { exitCode: 0, stdout: '', stderr: '' }
    }
    return { exitCode: 1, stdout: '', stderr: 'unexpected' }
  }

  const sync = await inspectLocalBranchSync(join(sandboxRoot, 'demo-app'), divergedRunner)
  assert.deepEqual(sync, {
    branch: 'main',
    ahead: 2,
    behind: 2,
    hasConflict: true,
    dirty: false
  })

  const alerts = buildSystemHealthAlerts({
    repository: 'owner/demo-app',
    autopilotInstalled: true,
    branchSync: sync,
    ledgerRows: [],
    githubIssues: []
  })
  const branchAlert = alerts.find((a) => a.id === 'alert-branch-diverged')
  assert.ok(branchAlert)
  assert.equal(branchAlert.badge, '分支冲突')
  assert.deepEqual(branchAlert.syncBranch, sync)

  const state = makeBaseState('')
  state.snapshot = {
    ...makeSampleSnapshot(),
    needsYou: [branchAlert]
  }
  const buf = renderTui(state, 120, 30)
  const syncBox = buf.hitBoxes.find((b) => b.action === 'sync-diverged-branch')
  assert.ok(syncBox, 'expected 一键自动合并 hitbox for diverged branch alert')

  // Conflict-free clean branch uses deterministic rebase directly without launching an agent
  const rebaseCalls: string[] = []
  const cleanRes = await syncDivergedBranchFromTui({
    repoPath: join(sandboxRoot, 'demo-app'),
    syncBranch: { branch: 'main', ahead: 1, behind: 1, hasConflict: false, dirty: false },
    defaultAgent: 'codex',
    runner: async (cmd, args) => {
      rebaseCalls.push(`${cmd} ${args.join(' ')}`)
      return { exitCode: 0, stdout: '', stderr: '' }
    }
  })
  assert.equal(cleanRes.mode, 'auto-rebase')
  assert.ok(rebaseCalls.includes(['git', '-C', join(sandboxRoot, 'demo-app'), 'rebase', 'origin/main'].join(' ')))

  // Conflicting branch launches an Orca agent to resolve conflicts and push
  const agentCalls: Array<{ cmd: string; args: string[] }> = []
  const conflictRes = await syncDivergedBranchFromTui({
    repoPath: join(sandboxRoot, 'demo-app'),
    syncBranch: sync!,
    defaultAgent: 'codex',
    runner: async (cmd, args) => {
      agentCalls.push({ cmd, args })
      if (cmd === 'orca' && args[0] === 'agent' && args[1] === 'launch') {
        return { exitCode: 0, stdout: '{"ok":true}', stderr: '' }
      }
      return { exitCode: 0, stdout: '', stderr: '' }
    }
  })
  assert.equal(conflictRes.mode, 'agent-launched')
  const launch = agentCalls.find((c) => c.cmd === 'orca' && c.args[1] === 'launch')
  assert.ok(launch)
  assert.ok(launch.args.includes('--agent'))
  assert.ok(launch.args.includes('codex'))
})

test('local direct mode and /lite command render badges, manage lock file, and track local sessions', async () => {
  const localCmd = parseSlashCommand('/local 修复状态栏样式')
  assert.equal(localCmd?.kind, 'command')
  if (localCmd?.kind === 'command') {
    assert.equal(localCmd.command.id, 'local')
    assert.equal(localCmd.arg, '修复状态栏样式')
  }

  const liteCmd = parseSlashCommand('/lite on')
  assert.equal(liteCmd?.kind, 'command')
  if (liteCmd?.kind === 'command') {
    assert.equal(liteCmd.command.id, 'lite')
    assert.equal(liteCmd.arg, 'on')
  }

  const strip = (line: string) => line.replace(/\x1b\[[0-9;]*m/g, '')
  const liteState = makeBaseState('')
  liteState.composer.mode = 'local'
  liteState.snapshot = {
    ...makeSampleSnapshot(),
    autopilotInstalled: true,
    autopilotRunning: true,
    workerMode: 'lite'
  }
  const buf = renderTui(liteState, 120, 30)
  const header = strip(buf.renderLines()[0] ?? '')
  const footer = strip(buf.renderLines()[29] ?? '')
  assert.match(header, /● 自动处理·Lite/)
  assert.ok(footer.includes('⚡ local 本地直改'))
  assert.ok(!footer.includes('● 新功能'))
  assert.ok(!footer.includes('● 修 Bug'))
  assert.ok(!footer.includes('● 体验优化'))
  assert.ok(!footer.includes('⇧Tab 切换'))
  assert.equal(buf.hitBoxes.filter((h) => h.action === 'cycle-issue-kind').length, 0)
  const localModeHits = buf.hitBoxes.filter((h) => h.action === 'cycle-submit-mode')
  assert.equal(localModeHits.length, 1)
  assert.equal(localModeHits[0]?.x, 1)

  // In local mode, slash menu marks /local active and does not mark Issue kind commands active
  const slashLocalState = makeBaseState('/')
  slashLocalState.composer.mode = 'local'
  const slashLocalLines = renderTui(slashLocalState, 120, 30).renderLines().map(strip)
  const featureRowLocal = slashLocalLines.find((l) => l.includes('/feature'))!
  const localRowLocal = slashLocalLines.find((l) => l.includes('/local'))!
  assert.ok(localRowLocal.trimEnd().endsWith('✓'))
  assert.ok(!featureRowLocal.trimEnd().endsWith('✓'))

  // In local mode, cycle-issue-kind is ignored and explicit /bug exits local mode to handoff
  const localApp = new IssueBoardTui(join(sandboxRoot, 'demo-local'), { writeOutput: () => {} }) as unknown as {
    state: TuiState
    dispatchAction: (action: string, payload?: unknown) => void
  }
  localApp.dispatchAction('exec-slash', 'local')
  assert.equal(localApp.state.composer.mode, 'local')
  assert.equal(localApp.state.composer.kind, 'feature')
  localApp.dispatchAction('cycle-issue-kind')
  assert.equal(localApp.state.composer.kind, 'feature')
  localApp.dispatchAction('exec-slash', 'bug')
  assert.equal(localApp.state.composer.kind, 'bug')
  assert.equal(localApp.state.composer.mode, 'handoff')

  const root = mkdtempSync(join(tmpdir(), 'tui-local-dev-'))
  try {
    mkdirSync(join(root, '.git'), { recursive: true })
    const pending = new Map<string, PendingHandoff>()
    let launchedPrompt = ''
    const result = await submitIssueFromTui({
      repoPath: root,
      repository: 'acme/demo',
      autopilotInstalled: true,
      defaultAgent: 'codex',
      mode: 'local',
      kind: 'bug',
      title: '直接在 main 修一个小样式',
      pendingHandoffs: pending,
      runner: async (cmd, args) => {
        if (cmd === 'git' && args.includes('branch')) {
          return { exitCode: 0, stdout: 'main\n', stderr: '' }
        }
        if (cmd === 'git' && args.includes('--git-common-dir')) {
          return { exitCode: 0, stdout: '.git\n', stderr: '' }
        }
        if (cmd === 'orca' && args[0] === 'agent' && args[1] === 'launch') {
          const pIdx = args.indexOf('--prompt')
          launchedPrompt = pIdx >= 0 ? args[pIdx + 1] ?? '' : ''
          return {
            exitCode: 0,
            stdout: JSON.stringify({
              result: {
                outcome: { kind: 'terminal', handle: 'term_local_1' }
              }
            }),
            stderr: ''
          }
        }
        return { exitCode: 0, stdout: '', stderr: '' }
      }
    })
    assert.equal(result.mode, 'local')
    assert.equal(result.terminalId, 'term_local_1')
    assert.ok(launchedPrompt.includes('单会话本地直改模式'))
    const lockPath = join(root, '.git', 'autopilot-local-dev.lock.json')
    assert.equal(existsSync(lockPath), true)
    assert.equal(pending.get('term_local_1')?.sessionKind, 'local')

    // Once the local session exits past boot grace while lock still exists,
    // loadBoardSnapshot cleans up the stale lock file and surfaces a local-exited alert
    const exitedSnap = await loadBoardSnapshot(
      root,
      pending,
      async (cmd, args) => {
        if (cmd === 'orca' && args[0] === 'agent' && args[1] === 'list') {
          return { exitCode: 0, stdout: JSON.stringify({ result: { agents: [] } }), stderr: '' }
        }
        if (cmd === 'orca' && args[0] === 'terminal' && args[1] === 'list') {
          return { exitCode: 0, stdout: JSON.stringify({ result: { terminals: [] } }), stderr: '' }
        }
        return { exitCode: 1, stdout: '', stderr: '' }
      },
      { nowMs: Date.now() + 60_000 }
    )
    assert.equal(existsSync(lockPath), false)
    const exitAlert = exitedSnap.needsYou.find((i) => i.id === 'local-exited-term_local_1')
    assert.ok(exitAlert && exitAlert.kind === 'system-alert')
    if (exitAlert && exitAlert.kind === 'system-alert') {
      assert.equal(exitAlert.badge, '本地直改中断')
      assert.equal(exitAlert.retryMode, 'local')
      assert.equal(exitAlert.retryTitle, '直接在 main 修一个小样式')
    }
  } finally {
    rmSync(root, { recursive: true, force: true })
  }
})

test('terminal title helpers sanitize control chars, format OSC 0, and call orca terminal rename', async () => {
  assert.equal(sanitizeTerminalTitle('  My\x1b[31m\nBoard\tName  '), 'My [31m Board Name')
  assert.equal(formatDefaultTerminalTitle('orca-autopilot'), 'Autopilot')
  assert.equal(formatDefaultTerminalTitle(''), 'Autopilot')
  assert.equal(formatOscTitleSequence('Autopilot\nTab'), '\x1b]0;Autopilot Tab\x07')

  const calls: Array<{ cmd: string; args: string[] }> = []
  const runner: CommandRunner = async (cmd, args) => {
    calls.push({ cmd, args })
    return { exitCode: 0, stdout: '{"ok":true}', stderr: '' }
  }

  const ok = await setOrcaTerminalTitle('Autopilot', {
    terminalHandle: 'term_abc',
    runner
  })
  assert.equal(ok, true)
  assert.deepEqual(calls[0], {
    cmd: 'orca',
    args: ['terminal', 'rename', '--terminal', 'term_abc', '--title', 'Autopilot', '--json']
  })

  const resetOk = await setOrcaTerminalTitle('', {
    terminalHandle: 'term_abc',
    runner
  })
  assert.equal(resetOk, true)
  assert.deepEqual(calls[1], {
    cmd: 'orca',
    args: ['terminal', 'rename', '--terminal', 'term_abc', '--json']
  })

  const noHandle = await setOrcaTerminalTitle('No Handle', {
    terminalHandle: '',
    runner
  })
  assert.equal(noHandle, false)
  assert.equal(calls.length, 2)
})

test('parseTuiCliArgs and /title slash command support custom terminal tab titles', async () => {
  assert.deepEqual(parseTuiCliArgs(['/repo/app', '--title', '我的看板'], '/cwd'), {
    targetPath: '/repo/app',
    title: '我的看板'
  })
  assert.deepEqual(parseTuiCliArgs(['--title=开发控制台'], '/cwd'), {
    targetPath: '/cwd',
    title: '开发控制台'
  })

  const parsedTitle = parseSlashCommand('/title 项目看板')
  assert.equal(parsedTitle?.kind, 'command')
  if (parsedTitle?.kind === 'command') {
    assert.equal(parsedTitle.command.id, 'title')
    assert.equal(parsedTitle.arg, '项目看板')
  }

  const parsedAlias = parseSlashCommand('/rename 需求台')
  assert.equal(parsedAlias?.kind, 'command')
  if (parsedAlias?.kind === 'command') {
    assert.equal(parsedAlias.command.id, 'title')
    assert.equal(parsedAlias.arg, '需求台')
  }

  const chunks: string[] = []
  const renamedTitles: string[] = []
  const tui = new IssueBoardTui(join(sandboxRoot, 'demo-app'), {
    writeOutput: (chunk) => chunks.push(chunk),
    setTerminalTitle: async (title) => {
      renamedTitles.push(title)
      return true
    }
  })

  await (tui as unknown as { handleRenameTerminal(arg: string): Promise<void> }).handleRenameTerminal(
    '我的 Autopilot'
  )
  assert.deepEqual(renamedTitles, ['我的 Autopilot'])
  assert.ok(chunks.some((c) => c.includes('\x1b]0;我的 Autopilot\x07')))

  await (tui as unknown as { handleRenameTerminal(arg: string): Promise<void> }).handleRenameTerminal(
    ''
  )
  assert.deepEqual(renamedTitles, ['我的 Autopilot', 'Autopilot'])
  assert.ok(chunks.some((c) => c.includes('\x1b]0;Autopilot\x07')))
})

test('local direct sessions recover from lock, surface done/stalled/exit issues in needsYou, and discover manual local agents', async () => {
  // 1. looksLikeLocalAttentionNeeded distinguishes questions/failures from clean completion
  assert.equal(looksLikeLocalAttentionNeeded('需要我顺便更新快照测试吗？请确认'), true)
  assert.equal(looksLikeLocalAttentionNeeded('git push rejected: failed to push some refs'), true)
  assert.equal(looksLikeLocalAttentionNeeded('已完成并推送到 origin/main，全部通过。'), false)

  const root = mkdtempSync(join(tmpdir(), 'tui-local-panel-'))
  try {
    mkdirSync(join(root, '.git'), { recursive: true })
    const lockPath = join(root, '.git', 'autopilot-local-dev.lock.json')
    const nowMs = Date.now()
    const startedMs = nowMs - 60_000

    writeFileSync(
      lockPath,
      JSON.stringify({
        title: '本地修复按钮对齐',
        branch: 'main',
        repo_path: root,
        agent: 'codex',
        started_at: new Date(startedMs).toISOString(),
        terminal_id: 'term_local_rec'
      }),
      'utf8'
    )

    const lockInfo = readLocalDevLock(root)
    assert.equal(lockInfo?.title, '本地修复按钮对齐')
    assert.equal(lockInfo?.terminalId, 'term_local_rec')

    const makeRunner = (opts: {
      agents: Array<Record<string, unknown>>
      terminals: Array<Record<string, unknown>>
    }): CommandRunner => {
      return async (cmd, args) => {
        if (cmd === 'git' && args.includes('--show-toplevel')) {
          return { exitCode: 0, stdout: `${root}\n`, stderr: '' }
        }
        if (cmd === 'git' && args.includes('get-url')) {
          return { exitCode: 0, stdout: 'https://github.com/acme/demo-local.git\n', stderr: '' }
        }
        if (cmd === 'gh' && args[0] === 'issue') {
          return { exitCode: 0, stdout: '[]', stderr: '' }
        }
        if (cmd === 'gh' && args[0] === 'pr') {
          return { exitCode: 0, stdout: '[]', stderr: '' }
        }
        if (cmd === 'orca' && args[0] === 'agent' && args[1] === 'installed') {
          return { exitCode: 0, stdout: JSON.stringify({ result: { agents: [{ id: 'codex', default: true }] } }), stderr: '' }
        }
        if (cmd === 'orca' && args[0] === 'agent' && args[1] === 'list') {
          return { exitCode: 0, stdout: JSON.stringify({ result: { agents: opts.agents } }), stderr: '' }
        }
        if (cmd === 'orca' && args[0] === 'terminal' && args[1] === 'list') {
          return { exitCode: 0, stdout: JSON.stringify({ result: { terminals: opts.terminals } }), stderr: '' }
        }
        return { exitCode: 1, stdout: '', stderr: '' }
      }
    }

    // 2. After TUI restart (empty pendingHandoffs), lock file hydrates /local session into inProgress
    const pending = new Map<string, PendingHandoff>()
    const hydratedSnap = await loadBoardSnapshot(
      root,
      pending,
      makeRunner({
        agents: [
          {
            orcaSessionId: 'sess-local',
            agent: 'codex',
            state: 'working',
            worktreeId: `wt::${root}`,
            workspace: 'main',
            paneKey: 't1:l1',
            title: '本地修复按钮对齐',
            updatedAt: nowMs
          }
        ],
        terminals: [
          {
            handle: 'term_local_rec',
            worktreeId: `wt::${root}`,
            worktreePath: root,
            tabId: 't1',
            leafId: 'l1',
            connected: true,
            lastOutputAt: nowMs,
            preview: 'Running tests...'
          }
        ]
      }),
      { nowMs }
    )
    assert.equal(hydratedSnap.inProgress.length, 1)
    assert.equal(hydratedSnap.inProgress[0]?.title, '本地修复按钮对齐')
    assert.equal(hydratedSnap.inProgress[0]?.statusLabel, '本地直改中 (codex)')
    assert.equal(hydratedSnap.needsYou.length, 0)

    // 3. When /local stops in done while lock still exists (e.g., tests failed), surface in needsYou
    const doneWithLockSnap = await loadBoardSnapshot(
      root,
      pending,
      makeRunner({
        agents: [
          {
            orcaSessionId: 'sess-local',
            agent: 'codex',
            state: 'done',
            worktreeId: `wt::${root}`,
            workspace: 'main',
            paneKey: 't1:l1',
            title: '本地修复按钮对齐',
            lastAssistantMessage: '测试失败：render.test.ts 报错，是否跳过快照检查？',
            updatedAt: nowMs + 5_000
          }
        ],
        terminals: [
          {
            handle: 'term_local_rec',
            worktreeId: `wt::${root}`,
            worktreePath: root,
            tabId: 't1',
            leafId: 'l1',
            connected: true,
            lastOutputAt: nowMs + 5_000,
            preview: '测试失败：render.test.ts 报错，是否跳过快照检查？'
          }
        ]
      }),
      { nowMs: nowMs + 5_000 }
    )
    assert.equal(doneWithLockSnap.inProgress[0]?.statusLabel, '本地直改等待确认 (codex)')
    assert.equal(doneWithLockSnap.needsYou.length, 1)
    assert.equal(doneWithLockSnap.needsYou[0]?.kind, 'agent-question')
    assert.equal(doneWithLockSnap.needsYou[0]?.title, '本地修复按钮对齐')

    // 4. Stalled /local session (11 minutes no output) surfaces in needsYou
    const stalledSnap = await loadBoardSnapshot(
      root,
      pending,
      makeRunner({
        agents: [
          {
            orcaSessionId: 'sess-local',
            agent: 'codex',
            state: 'working',
            worktreeId: `wt::${root}`,
            workspace: 'main',
            paneKey: 't1:l1',
            title: '本地修复按钮对齐',
            updatedAt: nowMs
          }
        ],
        terminals: [
          {
            handle: 'term_local_rec',
            worktreeId: `wt::${root}`,
            worktreePath: root,
            tabId: 't1',
            leafId: 'l1',
            connected: true,
            lastOutputAt: nowMs,
            preview: 'Running tests...'
          }
        ]
      }),
      { nowMs: nowMs + 11 * 60 * 1000 }
    )
    assert.equal(stalledSnap.inProgress[0]?.statusLabel, '本地直改可能卡住 (codex)')
    assert.equal(stalledSnap.needsYou.length, 1)
    assert.equal(stalledSnap.needsYou[0]?.kind, 'agent-question')

    // 5. Once lock is removed and agent finishes cleanly, /local clears without false alarm
    rmSync(lockPath, { force: true })
    const cleanDoneSnap = await loadBoardSnapshot(
      root,
      pending,
      makeRunner({
        agents: [
          {
            orcaSessionId: 'sess-local',
            agent: 'codex',
            state: 'done',
            worktreeId: `wt::${root}`,
            workspace: 'main',
            paneKey: 't1:l1',
            title: '本地修复按钮对齐',
            lastAssistantMessage: '已完成并推送到 origin/main，全部通过。',
            updatedAt: nowMs + 12 * 60 * 1000
          }
        ],
        terminals: [
          {
            handle: 'term_local_rec',
            worktreeId: `wt::${root}`,
            worktreePath: root,
            tabId: 't1',
            leafId: 'l1',
            connected: true,
            lastOutputAt: nowMs + 12 * 60 * 1000,
            preview: '已完成并推送到 origin/main，全部通过。'
          }
        ]
      }),
      { nowMs: nowMs + 12 * 60 * 1000 }
    )
    assert.equal(pending.size, 0)
    assert.equal(cleanDoneSnap.inProgress.length, 0)
    assert.equal(cleanDoneSnap.needsYou.length, 0)

    // 6. Manually opened local Agent sessions in primary repoPath appear in inProgress & surface errors in needsYou
    const manualSnap = await loadBoardSnapshot(
      root,
      new Map(),
      makeRunner({
        agents: [
          {
            orcaSessionId: 'sess-manual-work',
            agent: 'claude',
            state: 'working',
            worktreeId: `wt::${root}`,
            workspace: 'main',
            paneKey: 't2:l1',
            title: '重构配置加载逻辑',
            updatedAt: nowMs
          },
          {
            orcaSessionId: 'sess-manual-err',
            agent: 'codex',
            state: 'done',
            worktreeId: `wt::${root}`,
            workspace: 'main',
            paneKey: 't2:l2',
            title: '修复本地单测',
            lastAssistantMessage: '测试失败：3 个用例未通过，请确认是否继续修改？',
            updatedAt: nowMs
          },
          {
            orcaSessionId: 'sess-manual-clean-done',
            agent: 'codex',
            state: 'done',
            worktreeId: `wt::${root}`,
            workspace: 'main',
            paneKey: 't2:l3',
            title: '已完成的本地改动',
            lastAssistantMessage: '已完成并推送到 origin/main',
            updatedAt: nowMs
          },
          {
            orcaSessionId: 'sess-child-wt',
            agent: 'codex',
            state: 'working',
            worktreeId: 'wt::child',
            workspace: 'issue-99',
            paneKey: 't3:l1',
            title: '子 worktree 任务',
            updatedAt: nowMs
          }
        ],
        terminals: [
          {
            handle: 'term_manual_work',
            worktreeId: `wt::${root}`,
            worktreePath: root,
            tabId: 't2',
            leafId: 'l1',
            connected: true,
            lastOutputAt: nowMs
          },
          {
            handle: 'term_manual_err',
            worktreeId: `wt::${root}`,
            worktreePath: root,
            tabId: 't2',
            leafId: 'l2',
            connected: true,
            lastOutputAt: nowMs
          },
          {
            handle: 'term_manual_clean',
            worktreeId: `wt::${root}`,
            worktreePath: root,
            tabId: 't2',
            leafId: 'l3',
            connected: true,
            lastOutputAt: nowMs
          },
          {
            handle: 'term_child_wt',
            worktreeId: 'wt::child',
            worktreePath: `${root}-child`,
            tabId: 't3',
            leafId: 'l1',
            connected: true,
            lastOutputAt: nowMs
          }
        ]
      }),
      { nowMs }
    )
    assert.equal(manualSnap.inProgress.length, 2)
    assert.ok(manualSnap.inProgress.some((i) => i.title === '重构配置加载逻辑' && i.statusLabel === '本地会话中 (claude)'))
    assert.ok(manualSnap.inProgress.some((i) => i.title === '修复本地单测' && i.statusLabel === '本地会话需确认 (codex)'))
    assert.equal(manualSnap.needsYou.length, 1)
    assert.equal(manualSnap.needsYou[0]?.title, '修复本地单测')

    // 7. renderTui shows "重新直改" for local-exited alert and retry action switches composer to local mode
    const localAlert = {
      id: 'local-exited-term_x',
      kind: 'system-alert' as const,
      severity: 'error' as const,
      badge: '本地直改中断',
      title: '修一下本地样式',
      reason: '本地直改终端已提前关闭',
      updatedAt: new Date(nowMs).toISOString(),
      canDismiss: true,
      retryTitle: '修一下本地样式',
      retryMode: 'local' as const
    }
    const alertState = makeBaseState('')
    alertState.snapshot = { ...makeSampleSnapshot(), needsYou: [localAlert] }
    const alertBuf = renderTui(alertState, 120, 30)
    const strip = (line: string) => line.replace(/\x1b\[[0-9;]*m/g, '')
    const renderedText = alertBuf.renderLines().map(strip).join('\n')
    assert.ok(renderedText.includes('本地直改中断'))
    assert.ok(renderedText.includes('重新直改'))

    const app = new IssueBoardTui(root, { writeOutput: () => {} }) as unknown as {
      state: TuiState
      dispatchAction: (action: string, payload?: unknown) => void
    }
    app.state.snapshot = alertState.snapshot
    app.dispatchAction('retry-handoff-alert', localAlert)
    assert.equal(app.state.composer.mode, 'local')
    assert.equal(app.state.composer.text, '修一下本地样式')
  } finally {
    rmSync(root, { recursive: true, force: true })
  }
})

test('parseLocalFilePaths and attachLocalFilePaths support multi-file, shell-escaped, and file:// pastes without hijacking prose', () => {
  const tmpDir = mkdtempSync(join(tmpdir(), 'orca-tui-multi-attach-'))
  const stateRoot = join(tmpDir, 'state')
  const repoPath = join(tmpDir, 'demo-repo')
  const dirA = join(tmpDir, 'dir a')
  const dirB = join(tmpDir, 'dir b')
  mkdirSync(repoPath, { recursive: true })
  mkdirSync(dirA, { recursive: true })
  mkdirSync(dirB, { recursive: true })

  try {
    const img1 = join(dirA, 'shot (1).png')
    const img2 = join(dirB, 'shot (1).png')
    const doc1 = join(dirA, 'notes.pdf')
    writeFileSync(img1, Buffer.from([0x89, 0x50, 0x4e, 0x47, 1, 2, 3]))
    writeFileSync(img2, Buffer.from([0x89, 0x50, 0x4e, 0x47, 4, 5, 6]))
    writeFileSync(doc1, Buffer.from('%PDF-1.4\n'))

    // Shell-escaped single path with parentheses & spaces
    const escapedSingle = img1.replace(/([ ()])/g, '\\$1')
    assert.deepEqual(parseLocalFilePaths(escapedSingle), [img1])

    // file:// URI
    const fileUri = pathToFileURL(img1).href
    assert.deepEqual(parseLocalFilePaths(fileUri), [img1])

    // Multiple quoted paths (including duplicate basenames across directories)
    const multiInput = `'${img1}' '${img2}' '${doc1}'`
    const saved = attachLocalFilePaths(repoPath, multiInput, stateRoot)
    assert.equal(saved.length, 3)
    assert.equal(saved[0].mimeType, 'image/png')
    assert.equal(saved[1].mimeType, 'image/png')
    assert.equal(saved[2].mimeType, 'application/pdf')
    assert.notEqual(saved[0].path, saved[1].path)
    assert.equal(existsSync(saved[0].path), true)
    assert.equal(existsSync(saved[1].path), true)
    assert.equal(existsSync(saved[2].path), true)

    // Newline-separated paths
    assert.deepEqual(parseLocalFilePaths(`${img1}\n${doc1}\n`), [img1, doc1])

    // Normal text or mixed text + path must NOT be misclassified as attachments
    assert.deepEqual(parseLocalFilePaths('为啥这里的 readme 没透出'), [])
    assert.deepEqual(parseLocalFilePaths(`${img1} 请看一下这个图`), [])
  } finally {
    rmSync(tmpDir, { recursive: true, force: true })
  }
})

test('clipboard-only slash commands are unavailable', () => {
  assert.deepEqual(filterSlashCommands('/paste'), [])
  assert.deepEqual(filterSlashCommands('/img'), [])
})

test('IssueBoardTui preserves inline attachments across multi-file paste and slash command mode switches', () => {
  const tmpDir = mkdtempSync(join(tmpdir(), 'orca-tui-slash-attach-'))
  const img = join(tmpDir, 'screen.png')
  const doc = join(tmpDir, 'readme.md')
  writeFileSync(img, Buffer.from([0x89, 0x50, 0x4e, 0x47, 1, 2]))
  writeFileSync(doc, '# hello\n')

  try {
    const tui = new IssueBoardTui(tmpDir, { writeOutput: () => {} })
    const internal = tui as unknown as {
      state: TuiState
      handleEvent: (
        ev:
          | { type: 'paste'; text: string }
          | { type: 'text'; text: string }
          | { type: 'key'; key: string; raw: string }
      ) => void
    }

    // Type "/local " then paste multiple files -> both [Image #1] and [File #2] attached
    internal.handleEvent({ type: 'text', text: '/local ' })
    internal.handleEvent({ type: 'paste', text: `'${img}' '${doc}'` })
    assert.equal(internal.state.composer.attachments.length, 2)
    assert.equal(internal.state.composer.text, '/local [Image #1] [File #2]')

    // Pressing Enter with only attachment tokens switches to local mode WITHOUT wiping tokens or attachments
    internal.handleEvent({ type: 'key', key: 'enter', raw: '\r' })
    assert.equal(internal.state.composer.mode, 'local')
    assert.equal(internal.state.composer.text, '[Image #1] [File #2]')
    assert.equal(internal.state.composer.attachments.length, 2)

    // Typing description and fixing a typo with Backspace keeps both attachments intact
    internal.handleEvent({ type: 'text', text: ' 看下这两个附件a' })
    internal.handleEvent({ type: 'key', key: 'backspace', raw: '\x7f' })
    assert.equal(internal.state.composer.text, '[Image #1] [File #2] 看下这两个附件')
    assert.equal(internal.state.composer.attachments.length, 2)
  } finally {
    rmSync(tmpDir, { recursive: true, force: true })
  }
})

test('console launches prepend the workflow-skill preamble only for pi', async () => {
  const root = mkdtempSync(join(tmpdir(), 'tui-pi-preamble-'))
  try {
    mkdirSync(join(root, '.git'), { recursive: true })
    const launches: Array<{ agent: string; prompt: string }> = []
    const runner = async (cmd: string, args: string[]) => {
      if (cmd === 'git' && args.includes('branch')) return { exitCode: 0, stdout: 'main\n', stderr: '' }
      if (cmd === 'git' && args.includes('--git-common-dir')) return { exitCode: 0, stdout: '.git\n', stderr: '' }
      if (cmd === 'git' && args.includes('rebase')) return { exitCode: 1, stdout: '', stderr: 'conflict' }
      if (cmd === 'orca' && args[0] === 'agent' && args[1] === 'launch') {
        launches.push({
          agent: args[args.indexOf('--agent') + 1] ?? '',
          prompt: args[args.indexOf('--prompt') + 1] ?? ''
        })
        return {
          exitCode: 0,
          stdout: JSON.stringify({ result: { outcome: { kind: 'terminal', handle: 'term_' + launches.length } } }),
          stderr: ''
        }
      }
      return { exitCode: 0, stdout: '', stderr: '' }
    }
    for (const agent of ['pi', 'codex']) {
      rmSync(join(root, '.git', 'autopilot-local-dev.lock.json'), { force: true })
      for (const mode of ['local', 'handoff'] as const) {
        await submitIssueFromTui({
          repoPath: root,
          repository: 'acme/demo',
          autopilotInstalled: true,
          defaultAgent: agent,
          mode,
          kind: 'bug',
          title: 'fix ' + mode,
          pendingHandoffs: new Map<string, PendingHandoff>(),
          runner
        })
      }
      await syncDivergedBranchFromTui({
        repoPath: root,
        syncBranch: { branch: 'main', ahead: 1, behind: 1, hasConflict: true, dirty: false },
        defaultAgent: agent,
        runner
      })
    }
    assert.equal(launches.length, 6)
    const [piLocal, piHandoff, piSync, codexLocal, codexHandoff, codexSync] = launches
    for (const [pi, codex] of [[piLocal, codexLocal], [piHandoff, codexHandoff], [piSync, codexSync]]) {
      assert.equal(pi.agent, 'pi')
      assert.equal(codex.agent, 'codex')
      assert.ok(pi.prompt.includes('/skill:dynamic-work-flow-guide'))
      assert.equal(codex.prompt.includes('dynamic-work-flow-guide'), false)
      assert.equal(pi.prompt, PI_WORKFLOW_PREAMBLE + codex.prompt)
    }
    assert.ok(piLocal.prompt.includes('单会话本地直改模式'))
  } finally {
    rmSync(root, { recursive: true, force: true })
  }
})
