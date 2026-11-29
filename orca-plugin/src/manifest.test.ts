import { expect, test } from 'bun:test'
import { readdirSync, readFileSync } from 'node:fs'
import { join } from 'node:path'

// Capability each host method needs, from
// `orca skills get orca-plugin-authoring --reference references/host-api.md`.
const CAPABILITY: Record<string, string | null> = {
  'agents.list': 'agent:read',
  'notifications.show': 'notifications:show',
  'statusBar.update': null,
  'terminal.create': 'terminal:send',
  'terminal.focus': 'workspace:write',
  'terminal.read': 'terminal:read',
  'workspace.list': 'workspace:read',
  'workspace.readContext': 'workspace:read'
}

test('manifest declares the capability of every host method the worker calls', () => {
  // A missing capability makes the call throw capability_denied, which callers may swallow.
  const manifest = JSON.parse(readFileSync(join(import.meta.dir, '..', '..', 'orca-plugin.json'), 'utf8'))
  const declared = new Set(manifest.capabilities.map((c: { kind: string }) => c.kind))
  const called = new Set<string>()
  for (const file of readdirSync(import.meta.dir, { recursive: true }) as string[]) {
    if (!file.endsWith('.ts') || file.endsWith('.test.ts') || file.includes('test-support')) continue
    for (const m of readFileSync(join(import.meta.dir, file), 'utf8').matchAll(/host\.call\('([\w.]+)'/g)) {
      called.add(m[1])
    }
  }
  expect(called.size).toBeGreaterThan(0)
  const missing = [...called].filter((method) => {
    if (!(method in CAPABILITY)) return true // new host method: add its capability above
    const capability = CAPABILITY[method]
    return capability !== null && !declared.has(capability)
  })
  expect(missing).toEqual([])
})
