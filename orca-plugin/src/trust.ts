import type { WorkspaceRef } from './platform'

function localWorkspaceKey(ref: WorkspaceRef): string | null {
  return ref.host.kind === 'local' ? JSON.stringify([ref.workspaceId, ref.path]) : null
}

export class TrustedWorkspaces {
  private readonly entries = new Set<string>()

  trust(ref: WorkspaceRef): boolean {
    const key = localWorkspaceKey(ref)
    if (key === null) return false
    this.entries.add(key)
    return true
  }

  isTrusted(ref: WorkspaceRef): boolean {
    const key = localWorkspaceKey(ref)
    return key !== null && this.entries.has(key)
  }

  sync(registered: readonly WorkspaceRef[]): void {
    const registeredKeys = new Set(registered.map(localWorkspaceKey))
    for (const key of this.entries) {
      if (!registeredKeys.has(key)) this.entries.delete(key)
    }
  }
}
