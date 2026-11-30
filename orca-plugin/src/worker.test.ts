import assert from 'node:assert/strict'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, win32 } from 'node:path'
import { test, type TestContext } from 'node:test'
import { fakeOrcaRunner, fakeWorkerHost } from './test-support/fake-orca'
import activate, { type WorkerApi, type WorkerHostMethods } from './worker'

type Fixtures = Parameters<typeof fakeWorkerHost>[0]
type Event = 'agent.status.changed' | 'workspace.changed'
const local = { id: 'local', path: win32.join(win32.parse(tmpdir()).root || '\\', 'Orca repos', '專案'), hostId: 'local' }
const remote = { id: 'remote', path: "/srv/團隊's projects/專案", hostId: 'ssh:server' }
const flags = ['-c', 'core.fsmonitor=false']
const serverWorkspace = { id: 'repo-1::/lan/team/專案', path: '/lan/team/專案' }
const serverEnv = 'env-1'
const serverCreateArgs = ['terminal', 'create', '--environment', serverEnv, '--worktree', 'id:' + serverWorkspace.id,
  '--title', 'Autopilot', '--command', "exec orca-autopilot '/lan/team/專案'", '--focus', '--json']

function setup(t: TestContext, fixtures: Fixtures, bunExitCode = 0) {
  const sandbox = mkdtempSync(join(tmpdir(), 'autopilot-worker-'))
  const host = fakeWorkerHost(fixtures)
  const notifications: Parameters<WorkerHostMethods['notifications.show']>[0][] = []
  const statusUpdates: Parameters<WorkerHostMethods['statusBar.update']>[0][] = []
  const events = new Map<Event, () => Promise<void>>()
  const agents: Awaited<ReturnType<WorkerHostMethods['agents.list']>>['agents'] = []
  let open: (() => Promise<string>) | undefined
  const runner = fakeOrcaRunner([
    { cmd: 'bun', args: ['--version'], result: { stdout: '1.4.2', stderr: '', exitCode: bunExitCode } },
    { cmd: 'git', args: [...flags, '-C', local.path, 'rev-parse', '--show-toplevel'], result: { stdout: '', stderr: '', exitCode: 1 } },
    { cmd: 'git', args: [...flags, '-C', local.path, 'remote', 'get-url', 'origin'], result: { stdout: 'git@github.com:owner/repo.git', stderr: '', exitCode: 0 } },
    { cmd: 'git', args: [...flags, '-C', local.path, 'branch', '--show-current'], result: { stdout: '', stderr: '', exitCode: 1 } },
    { cmd: 'gh', args: ['issue', 'list', '--state', 'all', '--limit', '40', '--json', 'number,title,state,url,createdAt,updatedAt,closedAt,labels'], result: { stdout: '[]', stderr: '', exitCode: 0 } },
    { cmd: 'orca', args: ['environment', 'list', '--json'], result: { stdout: JSON.stringify({ ok: true, result: { environments: [{ id: 'env-down' }, { id: serverEnv }] } }), stderr: '', exitCode: 0 } },
    { cmd: 'orca', args: ['worktree', 'list', '--environment', 'env-down', '--json'], result: { stdout: '', stderr: 'not connected', exitCode: 1 } },
    { cmd: 'orca', args: ['worktree', 'list', '--environment', serverEnv, '--json'], result: { stdout: JSON.stringify({ ok: true, result: { worktrees: [serverWorkspace] } }), stderr: '', exitCode: 0 } },
    { cmd: 'orca', args: serverCreateArgs, result: { stdout: JSON.stringify({ ok: true, result: { terminal: { handle: 'term-1' } } }), stderr: '', exitCode: 0 } }
  ])
  const methods: WorkerHostMethods = {
    'workspace.readContext': () => host.host.call('workspace.readContext'),
    'workspace.list': (params) => host.host.call('workspace.list', params),
    'terminal.create': (params) => host.host.call('terminal.create', params),
    'terminal.focus': (params) => host.host.call('terminal.focus', params),
    'agents.list': async () => ({ agents: [...agents] }),
    'terminal.read': async () => ({ lines: [] }),
    'notifications.show': async (params) => { notifications.push(params) },
    'statusBar.update': async (params) => { statusUpdates.push(params) }
  }
  const api: WorkerApi = {
    host: {
      call<M extends keyof WorkerHostMethods>(method: M, ...args: Parameters<WorkerHostMethods[M]>) {
        const invoke = methods[method] as (...params: Parameters<WorkerHostMethods[M]>) => ReturnType<WorkerHostMethods[M]>
        return invoke(...args)
      }
    },
    commands: { register: (_command, handler) => { open = handler } },
    events: { on: (event, handler) => { events.set(event, handler) } },
    log: () => {}
  }
  const dispose = activate(api, {
    runner, platform: 'win32', pluginRoot: join(sandbox, 'plugin'), stateRoot: join(sandbox, 'state')
  })
  t.after(() => {
    dispose()
    rmSync(sandbox, { recursive: true, force: true })
  })
  return {
    open: () => { assert.ok(open); return open() },
    async emit(event: Event) {
      const handler = events.get(event)
      assert.ok(handler)
      await handler()
    },
    createCalls: () => host.calls.flatMap((call) => call.method === 'terminal.create' ? [call.params] : []),
    calls: runner.calls,
    gitCalls: () => runner.calls.filter(({ cmd }) => cmd === 'git'),
    agents,
    notifications,
    statusUpdates
  }
}

test('background events run no git for untrusted workspace', async (t) => {
  const worker = setup(t, { workspaceId: local.id, workspaces: [local] })
  await worker.emit('agent.status.changed')
  await worker.emit('workspace.changed')
  assert.deepEqual(worker.calls, [])
  assert.deepEqual(worker.statusUpdates, [])
})

test('removed then re-registered path under same id is untrusted', async (t) => {
  const fixtures = { workspaceId: local.id, workspaces: [local] }
  const worker = setup(t, fixtures)
  await worker.open()
  await worker.emit('workspace.changed')
  const beforeRemoval = worker.gitCalls().length
  fixtures.workspaces = []
  await worker.emit('workspace.changed')
  fixtures.workspaces = [local]
  await worker.emit('workspace.changed')
  assert.ok(beforeRemoval > 0)
  assert.equal(worker.gitCalls().length, beforeRemoval)
})

test('remote workspace sends server command string with verbatim path, no local spawn', async (t) => {
  const worker = setup(t, { workspaceId: remote.id, workspaces: [remote] })
  await worker.open()
  await worker.emit('agent.status.changed')
  assert.deepEqual(worker.calls, [])
  assert.deepEqual(worker.createCalls(), [{
    workspaceId: remote.id, title: 'Autopilot', command: "exec orca-autopilot '/srv/團隊'\\''s projects/專案'"
  }])
})

test('paired-server workspace missing from workspace.list opens through the orca CLI', async (t) => {
  const worker = setup(t, { workspaceId: serverWorkspace.id, workspaces: [local] })
  assert.equal(await worker.open(), '已在終端開啟 專案 的 Orca Autopilot 控制台')
  assert.deepEqual(worker.createCalls(), [])
  assert.deepEqual(worker.calls.at(-1)?.args, serverCreateArgs)
  assert.deepEqual(worker.notifications, [])
})

test('workspace unknown to every paired server notifies', async (t) => {
  const worker = setup(t, { workspaceId: 'repo-9::/gone', workspaces: [local] })
  await worker.open()
  assert.equal(worker.notifications.length, 1)
  assert.ok(worker.calls.every(({ args }) => args[0] !== 'terminal'))
})

test('same basename on two hosts targets the right workspace id', async (t) => {
  const worker = setup(t, { workspaceId: remote.id, workspaces: [local, remote] })
  await worker.open()
  const [created] = worker.createCalls()
  assert.ok(created && 'workspaceId' in created && 'command' in created)
  assert.equal(created.workspaceId, remote.id)
  assert.match(created.command, /^exec orca-autopilot /)
})

test('null hostId denied', async (t) => {
  const worker = setup(t, { workspaceId: local.id, workspaces: [{ ...local, hostId: null }] })
  await worker.open()
  await worker.emit('workspace.changed')
  assert.deepEqual(worker.createCalls(), [])
  assert.deepEqual(worker.calls, [])
  assert.equal(worker.notifications.length, 1)
})

test('disconnected host notifies', async (t) => {
  const worker = setup(t, { workspaceId: remote.id, workspaces: [local, remote], disconnectedHostIds: [remote.hostId] })
  await worker.open()
  assert.equal(worker.notifications.length, 1)
  assert.equal(worker.createCalls().length, 1)
  assert.deepEqual(worker.calls, [])
})

test('trusted local workspace still refreshes with core.fsmonitor=false', async (t) => {
  const worker = setup(t, { workspaceId: local.id, workspaces: [local] })
  await worker.open()
  await worker.emit('agent.status.changed')
  assert.ok(worker.gitCalls().length > 0)
  assert.ok(worker.gitCalls().every(({ args }) => args[0] === '-c' && args[1] === 'core.fsmonitor=false'))
  assert.equal(worker.statusUpdates.length, 1)
})

test('a waiting agent notifies once per question, again after it was answered', async (t) => {
  const worker = setup(t, { workspaceId: local.id, workspaces: [local] })
  const questions = () => worker.notifications.filter(({ body }) => body === 'Pick a scope').length
  const agent = { terminalId: 'term-1', state: 'waiting', title: 'Pick a scope' } as (typeof worker.agents)[number]
  await worker.open()
  worker.agents.push(agent)
  await worker.emit('agent.status.changed')
  await worker.emit('agent.status.changed')
  assert.equal(questions(), 1)
  worker.agents.length = 0
  await worker.emit('agent.status.changed')
  worker.agents.push(agent)
  await worker.emit('agent.status.changed')
  assert.equal(questions(), 2)
})

test('windows local board command is a quoted string', async (t) => {
  const worker = setup(t, { workspaceId: local.id, workspaces: [local] })
  await worker.open()
  const [created] = worker.createCalls()
  assert.ok(created && 'command' in created)
  assert.match(created.command, /^bun "[^"]+[\\/]src[\\/]tui[\\/]app\.ts" /)
  assert.ok(created.command.endsWith(`"${local.path}"`))
})

test('missing Bun notifies with the install page and leaves local workspace untrusted', async (t) => {
  const worker = setup(t, { workspaceId: local.id, workspaces: [local] }, 1)
  await worker.open()
  await worker.emit('workspace.changed')
  assert.deepEqual(worker.createCalls(), [])
  assert.deepEqual(worker.gitCalls(), [])
  assert.match(worker.notifications[0]?.body ?? '', /https:\/\/bun\.sh\/docs\/installation/)
})
