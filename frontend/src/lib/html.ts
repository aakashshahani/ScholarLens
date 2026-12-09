/**
 * Escape text for interpolation into an HTML string. Use it for every value
 * that originates from the backend before building markup by hand — analysis
 * text, claims and hypotheses are LLM output derived from user-uploaded PDFs,
 * so they must be treated as untrusted.
 */
export function escapeHtml(s: string | null | undefined): string {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

/**
 * A link target from an outside source (paper search results, monitor
 * alerts), or undefined unless it is plain http(s). Blocks javascript: and
 * data: URLs that a hostile metadata record could carry.
 */
export function safeHref(url: string | null | undefined): string | undefined {
  return url && /^https?:\/\//i.test(url.trim()) ? url.trim() : undefined;
}
