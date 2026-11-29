import assert from 'node:assert/strict'
import { homedir } from 'node:os'
import test from 'node:test'
import type { CommandRunner } from '../board-data'
import { submitIssueFromTui } from './orca-cli'

test('Direct Issue sends a path-free body and targets both gh writes with array argv', async () => {
  const repository = 'example/target-repo'
  const repoPath = 'D:\\repos\\local checkout'
  const worktreePath = '/worktrees/direct-issue checkout'
  const title = 'Keep title with spaces and "quotes"'
  const details = 'Keep the user’s first line.\nKeep `code` and $HOME as literal text.'
  const url = `https://github.com/${repository}/issues/42`
  const calls: { cmd: string; args: string[] }[] = []
  const runner: CommandRunner = async (cmd, args) => {
    assert.ok(Array.isArray(args), 'CommandRunner must receive argv as an array')
    calls.push({ cmd, args: [...args] })
    return { exitCode: 0, stdout: args[0] === 'issue' ? `${url}\n` : '', stderr: '' }
  }

  const result = await submitIssueFromTui({
    repoPath,
    repository,
    autopilotInstalled: false,
    defaultAgent: null,
    mode: 'direct',
    kind: 'bug',
    title,
    details,
    savedAttachments: [{
      name: `${worktreePath}/capture.png`,
      mimeType: 'image/png',
      size: 12,
      path: `${repoPath}\\capture.png`
    }],
    pendingHandoffs: new Map(),
    runner
  })

  assert.equal(result.issueNumber, 42)
  const issueArgs = calls.find(({ cmd, args }) => cmd === 'gh' && args[0] === 'issue' && args[1] === 'create')?.args
  assert.ok(issueArgs, 'Expected an actual gh issue create call')
  const bodyIndex = issueArgs.indexOf('--body')
  const body = issueArgs[bodyIndex + 1]
  assert.ok(bodyIndex >= 0 && body, 'Expected issue body as one argv item after --body')
  assert.ok(body.includes(details), 'Published issue body must preserve the user’s multiline text')
  assert.ok(body.includes('capture.png'), 'Published issue body must include the attachment filename')
  for (const localPath of [repoPath, homedir(), worktreePath]) {
    const normalizedPath = localPath.replaceAll('\\', '/').toLowerCase()
    assert.ok(!body.replaceAll('\\', '/').toLowerCase().includes(normalizedPath), `Published issue body leaked a local path: ${localPath}`)
  }
  assert.doesNotMatch(body, /\b[a-z]:/i, 'Published issue body leaked a Windows drive letter')
  assert.deepEqual(calls, [
    { cmd: 'gh', args: ['label', 'create', 'agent-ready', '--color', '0E8A16', '--description', 'Ready for automated agent execution', '--repo', repository] },
    { cmd: 'gh', args: ['issue', 'create', '--title', title, '--body', body, '--label', 'agent-ready', '--repo', repository] }
  ], 'Both gh writes must target the requested repository using separate argv items')
})
