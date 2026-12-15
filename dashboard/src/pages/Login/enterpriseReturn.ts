/** Server-side pages that may resume after signing in. */
export function enterpriseReturn(path: string | null): string | null {
  if (!path) return null;
  if (path.startsWith("/enterprise-oauth/authorize?")) return path;
  if (/^\/monitoring\/(query|targets|alerts)(?:\?|$)/.test(path)) return path;
  return null;
}
