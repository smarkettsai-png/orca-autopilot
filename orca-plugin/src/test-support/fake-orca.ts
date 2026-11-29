import type { CommandRunner } from '../board-data'

interface RunnerCall {
  cmd: string
  args: string[]
  options?: Parameters<CommandRunner>[2]
}

interface RunnerFixture extends RunnerCall {
  result: Awaited<ReturnType<CommandRunner>>
}

export function fakeOrcaRunner(fixtures: readonly RunnerFixture[]) {
  const calls: RunnerCall[] = []
  const runner: CommandRunner = async (cmd, args, options) => {
    calls.push({ cmd, args: [...args], options: options && { ...options } })
    const fixture = fixtures.find((row) => row.cmd === cmd && row.args.length === args.length &&
      row.args.every((arg, index) => arg === args[index]) &&
      (!row.options || (row.options.cwd === options?.cwd && row.options.timeoutMs === options?.timeoutMs)))
    if (!fixture) throw new Error(`Unexpected runner call: ${JSON.stringify([cmd, args])}`)
    return fixture.result
  }
  return Object.assign(runner, { calls })
}

interface WorkspaceRow {
  id: string
  path: string
  hostId?: string | null
  projectId?: string | null
}

interface WorkerFixtures {
  workspaceId?: string | null
  workspaces: readonly WorkspaceRow[]
  disconnectedHostIds?: readonly string[]
}

interface HostParams {
  'workspace.readContext': []
  'workspace.list': [params?: { includeStatus?: boolean }]
  'terminal.create': [params: { workspaceId: string; title?: string; command: string }]
  'terminal.focus': [params: { terminalId: string }]
}

interface HostResults {
  'workspace.readContext': { workspaceId: string | null }
  'workspace.list': { workspaces: WorkspaceRow[] }
  'terminal.create': { terminalId: string }
  'terminal.focus': { focused: boolean }
}

type HostMethods = { [Method in keyof HostParams]: (...args: HostParams[Method]) => HostResults[Method] }

export function fakeWorkerHost(fixtures: WorkerFixtures) {
  const calls: { method: keyof HostParams; params: HostParams[keyof HostParams][0] }[] = []
  const terminals = new Map<string, WorkspaceRow>()
  const replies: HostMethods = {
    'workspace.readContext': () => ({ workspaceId: fixtures.workspaceId ?? null }),
    'workspace.list': () => ({ workspaces: [...fixtures.workspaces] }),
    'terminal.create': ({ workspaceId, command }) => {
      if (typeof command !== 'string') throw new Error('Expected a terminal command string')
      const workspace = fixtures.workspaces.find((row) => row.id === workspaceId)
      if (!workspace) throw new Error(`Unknown workspace: ${workspaceId}`)
      if (workspace.hostId && fixtures.disconnectedHostIds?.includes(workspace.hostId)) {
        throw new Error(`Host disconnected: ${workspace.hostId}`)
      }
      const terminalId = `terminal-${terminals.size + 1}`
      terminals.set(terminalId, workspace)
      return { terminalId }
    },
    'terminal.focus': ({ terminalId }) => {
      const hostId = terminals.get(terminalId)?.hostId
      if (hostId && fixtures.disconnectedHostIds?.includes(hostId)) throw new Error(`Host disconnected: ${hostId}`)
      return { focused: terminals.has(terminalId) }
    }
  }

  async function call<Method extends keyof HostParams>(method: Method, ...args: HostParams[Method]): Promise<HostResults[Method]> {
    calls.push({ method, params: args[0] })
    return replies[method](...args)
  }

  return { host: { call }, calls }
}
