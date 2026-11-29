import { posix, win32 } from 'node:path'

export type HostPlatform = 'win32' | 'linux' | 'darwin'

export type WorkspaceHost =
  | { kind: 'local' }
  | { kind: 'remote'; hostId: string }
  | { kind: 'unknown' }

export interface WorkspaceRef {
  workspaceId: string
  host: WorkspaceHost
  path: string
}

export function parseWorkspaceHost(hostId: string | null | undefined): WorkspaceHost {
  if (hostId === 'local') return { kind: 'local' }
  if (hostId && /^(ssh|runtime):\S+$/.test(hostId)) return { kind: 'remote', hostId }
  return { kind: 'unknown' }
}

function quotePosix(arg: string): string {
  return "'" + arg.replaceAll("'", "'\\''") + "'"
}

export function remoteBoardCommand(ref: WorkspaceRef): string {
  if (ref.host.kind !== 'remote') throw new Error('A remote workspace is required')
  return 'exec orca-autopilot ' + quotePosix(ref.path)
}

export function localBoardCommand(tuiEntry: string, path: string, platform = process.platform as HostPlatform): string {
  if (platform !== 'win32') return 'exec bun ' + quotePosix(tuiEntry) + ' ' + quotePosix(path)
  // Windows shells expand some characters inside double quotes.
  if ([tuiEntry, path].some((arg) => /["“”„‟%$!\x60\r\n]/.test(arg))) {
    throw new Error('Board paths contain a character unsafe in a Windows terminal command')
  }
  // A trailing backslash would escape cmd.exe's closing argument quote.
  return `bun "${tuiEntry.replace(/\\+$/, '/')}" "${path.replace(/\\+$/, '/')}"`
}

export function resolvePythonCommand(
  which: (name: string) => string | null,
  platform = process.platform as HostPlatform
): string[] {
  if (platform === 'win32') {
    const launcher = which('py')
    if (launcher) return [launcher, '-3']
  }
  const executable = platform === 'win32' ? which('python') : which('python3') ?? which('python')
  if (!executable) throw new Error('Python 3 is required. Install it from https://www.python.org/downloads/')
  return [executable]
}

export function openUrlCommand(url: string, platform = process.platform as HostPlatform): { cmd: string; args: string[] } {
  if (!/^https?:\/\//i.test(url) || !URL.canParse(url)) throw new Error('An HTTP or HTTPS URL is required')
  if (platform === 'win32') return { cmd: 'rundll32', args: ['url.dll,FileProtocolHandler', url] }
  return { cmd: platform === 'darwin' ? 'open' : 'xdg-open', args: [url] }
}

export function samePath(a: string, b: string, style: 'posix' | 'windows'): boolean {
  const path = style === 'windows' ? win32 : posix
  function normalize(value: string): string {
    const normalized = path.normalize(value)
    const withoutTrailingSeparator = normalized.length > path.parse(normalized).root.length &&
      normalized.endsWith(path.sep) ? normalized.slice(0, -1) : normalized
    return style === 'windows' ? withoutTrailingSeparator.toLowerCase() : withoutTrailingSeparator
  }
  return normalize(a) === normalize(b)
}

export const NULL_DEVICE: string = process.platform === 'win32' ? 'NUL' : '/dev/null'
export const SAFE_GIT_FLAGS: readonly string[] = ['-c', 'core.fsmonitor=false']
