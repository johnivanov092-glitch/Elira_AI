// Owner 2026-12-01/02: a web answer repeated "[servethehome.com, 24.11.2026](…)" after every point.
// The backend keeps a link at each point (its checks read the cited page per point), so the answer
// itself stays as it is; the view shows those code-made links as the site's icon (a globe when it has
// none), with the site and date on hover. A link with its own words ("[обзор ASUS](…)") stays a link.

const DATE_SUFFIX_RE = /^,\s*\d{2}\.\d{2}\.\d{4}$/;

export function sourceHost(url: string): string {
  try {
    const parsed = new URL(url);
    return parsed.protocol === "https:" || parsed.protocol === "http:" ? parsed.hostname.toLowerCase().replace(/^www\./, "") : "";
  } catch {
    return "";
  }
}

/** The label the backend writes for a read page: its host, optionally ", dd.mm.yyyy". */
export function isSourceLabel(label: string, url: string): boolean {
  const host = sourceHost(url);
  if (!host) return false;
  const text = label.trim().toLowerCase().replace(/^www\./, "");
  if (!text.startsWith(host)) return false;
  const rest = text.slice(host.length);
  return rest === "" || DATE_SUFFIX_RE.test(rest);
}
