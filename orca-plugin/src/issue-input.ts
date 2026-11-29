export type RepositorySlug = string & { readonly __brand: 'RepositorySlug' }

export function parseRepositorySlug(s: string): RepositorySlug {
  if (!/^[A-Za-z0-9-]+\/[A-Za-z0-9._-]+$/.test(s)) throw new Error('Invalid repository slug. Expected owner/repository')
  return s as RepositorySlug
}

export interface PublicAttachment {
  name: string
  sizeBytes: number
  mime?: string
}

export interface DirectIssueInput {
  repository: RepositorySlug
  title: string
  body: string
  labels: string[]
  attachments: PublicAttachment[]
}
