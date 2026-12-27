/**
 * Returns `url` only when it parses as an absolute http(s) URL, otherwise null.
 * Use for every href built from server or scraped data so `javascript:`, `data:` and other
 * script-bearing schemes can never reach the DOM.
 */
export function safeHref(url: string | null | undefined): string | null {
  if (!url) return null;
  try {
    const { protocol } = new URL(url);
    return protocol === 'http:' || protocol === 'https:' ? url : null;
  } catch {
    return null;
  }
}
