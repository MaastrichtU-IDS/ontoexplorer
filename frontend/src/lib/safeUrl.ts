// Remote catalogue values (federated landing URLs, IRIs) are UNTRUSTED: only an
// http(s) URL may become an href, so javascript:, data: and the like never do.
export function safeHttp(u?: string | null): string | null {
  if (!u) return null
  try {
    const p = new URL(u)
    return p.protocol === 'http:' || p.protocol === 'https:' ? u : null
  } catch {
    return null
  }
}
