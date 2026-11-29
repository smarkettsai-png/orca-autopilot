import assert from 'node:assert/strict'
import { test } from 'node:test'
import { parseRepositorySlug } from './issue-input'
import {
  localBoardCommand,
  openUrlCommand,
  parseWorkspaceHost,
  remoteBoardCommand,
  resolvePythonCommand,
  samePath
} from './platform'

test('only recognized host IDs can target a workspace', () => {
  assert.deepEqual(parseWorkspaceHost('local'), { kind: 'local' })
  for (const hostId of ['ssh:build', 'runtime:build']) {
    assert.deepEqual(parseWorkspaceHost(hostId), { kind: 'remote', hostId })
  }
  for (const hostId of [null, undefined, '', 'ssh:', 'runtime:', 'other']) {
    assert.deepEqual(parseWorkspaceHost(hostId), { kind: 'unknown' })
  }
})

test('board startup quotes paths for the target shell', () => {
  const ref = {
    workspaceId: 'ws',
    host: parseWorkspaceHost('runtime:build'),
    path: "/srv/王 小明/it's here"
  }
  assert.equal(remoteBoardCommand(ref), "exec orca-autopilot '/srv/王 小明/it'\\''s here'")
  assert.throws(() => remoteBoardCommand({ ...ref, host: { kind: 'local' } }), /remote/i)
  assert.throws(() => remoteBoardCommand({ ...ref, host: { kind: 'unknown' } }), /remote/i)
  assert.equal(localBoardCommand("/app/it's here.ts", ref.path, 'linux'),
    "exec bun '/app/it'\\''s here.ts' '/srv/王 小明/it'\\''s here'")
  assert.equal(localBoardCommand('D:\\Program Files\\app.ts', 'D:\\王 小明', 'win32'),
    'bun "D:\\Program Files\\app.ts" "D:\\王 小明"')
  assert.equal(localBoardCommand('D:\\app.ts', 'D:\\', 'win32'), 'bun "D:\\app.ts" "D:/"')
  for (const path of ['broken"path', 'D:\\$(Get-Location)', 'D:\\smart”quote']) {
    assert.throws(() => localBoardCommand('app.ts', path, 'win32'), /unsafe/i)
  }
})

test('Python resolution selects a launcher or executable for the host', () => {
  assert.deepEqual(resolvePythonCommand((name) => name === 'py' ? 'D:/Python/py.exe' : null, 'win32'),
    ['D:/Python/py.exe', '-3'])
  assert.deepEqual(resolvePythonCommand((name) => name === 'python' ? 'D:/Python/python.exe' : null, 'win32'),
    ['D:/Python/python.exe'])
  assert.deepEqual(resolvePythonCommand(() => '/usr/bin/python3', 'linux'), ['/usr/bin/python3'])
  assert.throws(() => resolvePythonCommand(() => null, 'darwin'), /python/i)
})

test('URL opening uses platform argv and only permits HTTP(S)', () => {
  const url = 'https://example.org/issues?q=one&sort=new'
  assert.deepEqual(openUrlCommand(url, 'win32'), { cmd: 'rundll32', args: ['url.dll,FileProtocolHandler', url] })
  assert.deepEqual(openUrlCommand(url, 'darwin'), { cmd: 'open', args: [url] })
  assert.deepEqual(openUrlCommand(url, 'linux'), { cmd: 'xdg-open', args: [url] })
  for (const bad of ['file:///tmp/file', 'javascript:alert(1)', 'https://', 'example.org']) {
    assert.throws(() => openUrlCommand(bad, 'win32'), /http/i)
  }
})

test('path equality follows the requested filesystem style', () => {
  assert.ok(samePath('D:\\Repo\\', 'd:/repo', 'windows'))
  assert.ok(samePath('/srv/repo/../Repo/', '/srv/Repo', 'posix'))
  assert.equal(samePath('/srv/repo', '/srv/Repo', 'posix'), false)
  assert.equal(samePath('D:repo', 'D:/repo', 'windows'), false)
  assert.equal(samePath('/', '.', 'posix'), false)
})

test('repository slugs accept only an owner and repository name', () => {
  assert.equal(parseRepositorySlug('some-owner/project_1.2'), 'some-owner/project_1.2')
  for (const bad of ['https://example.org/owner/repo', 'owner/repo/extra', 'owner_/repo', 'owner/repo\n']) {
    assert.throws(() => parseRepositorySlug(bad), /repository/i)
  }
})
