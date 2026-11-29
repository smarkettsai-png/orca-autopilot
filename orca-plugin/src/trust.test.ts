import assert from 'node:assert/strict'
import { test } from 'node:test'
import { parseWorkspaceHost, type WorkspaceRef } from './platform'
import { fakeOrcaRunner, fakeWorkerHost } from './test-support/fake-orca'
import { TrustedWorkspaces } from './trust'

const local: WorkspaceRef = { workspaceId: 'ws', path: '/repo', host: { kind: 'local' } }

test('trust grants apply only to the exact local workspace', () => {
  const trust = new TrustedWorkspaces()
  assert.equal(trust.isTrusted(local), false)
  assert.equal(trust.trust(local), true)
  assert.equal(trust.trust(local), true)
  assert.equal(trust.isTrusted({ ...local, host: { kind: 'local' } }), true)
  assert.equal(trust.isTrusted({ ...local, path: '/repo/.' }), false)
  assert.equal(trust.isTrusted({ ...local, workspaceId: 'other' }), false)
  for (const hostId of [null, 'ssh:build', 'runtime:build']) {
    const ref = { ...local, host: parseWorkspaceHost(hostId) }
    assert.equal(trust.trust(ref), false)
    assert.equal(trust.isTrusted(ref), false)
  }
  assert.equal(trust.isTrusted(local), true)
})

test('sync revokes missing or re-registered workspaces until explicitly trusted again', () => {
  const trust = new TrustedWorkspaces()
  const moved = { ...local, path: '/new/repo' }
  trust.trust(local)
  trust.sync([local])
  assert.equal(trust.isTrusted(local), true)
  trust.sync([moved])
  trust.sync([local, moved])
  assert.equal(trust.isTrusted(local), false)
  assert.equal(trust.isTrusted(moved), false)
  assert.equal(trust.trust(moved), true)
  trust.sync([{ ...moved, host: parseWorkspaceHost('runtime:build') }])
  trust.sync([moved])
  assert.equal(trust.isTrusted(moved), false)
  trust.trust(moved)
  trust.sync([])
  trust.sync([moved])
  assert.equal(trust.isTrusted(moved), false)
})

test('fake Orca records runner and host calls and rejects disconnected launches', async () => {
  const result = { stdout: '{}', stderr: '', exitCode: 0 }
  const runner = fakeOrcaRunner([{ cmd: 'orca', args: ['worktree', 'list'], result }])
  assert.deepEqual(await runner('orca', ['worktree', 'list'], { cwd: '/repo' }), result)
  assert.deepEqual(runner.calls, [{ cmd: 'orca', args: ['worktree', 'list'], options: { cwd: '/repo' } }])
  await assert.rejects(runner('git', ['status']), /unexpected/i)

  const row = { id: 'ws', path: '/repo', hostId: 'runtime:build' }
  const fake = fakeWorkerHost({ workspaceId: 'ws', workspaces: [row], disconnectedHostIds: ['runtime:build'] })
  assert.deepEqual(await fake.host.call('workspace.readContext'), { workspaceId: 'ws' })
  assert.deepEqual(await fake.host.call('workspace.list'), { workspaces: [row] })
  const params = { workspaceId: 'ws', command: "exec orca-autopilot '/repo'" }
  await assert.rejects(fake.host.call('terminal.create', params), /disconnected/i)
  assert.deepEqual(fake.calls.at(-1), { method: 'terminal.create', params })

  const connected = fakeWorkerHost({ workspaces: [row] })
  const created = await connected.host.call('terminal.create', params)
  assert.deepEqual(await connected.host.call('terminal.focus', { terminalId: created.terminalId }), { focused: true })
})
