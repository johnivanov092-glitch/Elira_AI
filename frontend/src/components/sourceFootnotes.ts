// Owner 2026-12-01: a web answer repeated "[servethehome.com, 24.11.2026](…)" after every point.
// The backend keeps a link at each point (its checks read the cited page per point), so the answer
// itself stays as it is; only the view turns those code-made links into small numbers and lists
// every source once under the answer. A link with its own words ("[обзор ASUS](…)") is left alone.

export type SourceFootnote = { n: number; url: string; label: string };
export type SourceNumbers = ReadonlyMap<string, SourceFootnote>;

const LINK_RE = /(?<!!)\[([^\]\n]+)\]\((https?:\/\/[^)\s]+)\)/g;
const CODE_RE = /```[\s\S]*?(?:```|$)|`[^`\n]*`/g;
const DATE_SUFFIX_RE = /^,\s*\d{2}\.\d{2}\.\d{4}$/;

export function sourceKey(url: string): string {
  return url.trim().replace(/#.*$/, "").replace(/\/+$/, "");
}

function hostOf(url: string): string {
  try {
    const parsed = new URL(url);
    return parsed.protocol === "https:" || parsed.protocol === "http:" ? parsed.hostname.toLowerCase().replace(/^www\./, "") : "";
  } catch {
    return "";
  }
}

/** The label the backend writes for a read page: its host, optionally ", dd.mm.yyyy". */
export function isSourceLabel(label: string, url: string): boolean {
  const host = hostOf(url);
  if (!host) return false;
  const text = label.trim().toLowerCase().replace(/^www\./, "");
  if (!text.startsWith(host)) return false;
  const rest = text.slice(host.length);
  return rest === "" || DATE_SUFFIX_RE.test(rest);
}

/** Numbers every cited page by its first appearance in the answer (code spans are not citations). */
export function sourceFootnotes(text: string): SourceFootnote[] {
  const prose = String(text ?? "").replace(CODE_RE, (span) => " ".repeat(span.length));
  const found = new Map<string, SourceFootnote>();
  for (const match of prose.matchAll(LINK_RE)) {
    const [, label, url] = match;
    const key = sourceKey(url);
    if (!isSourceLabel(label, url) || found.has(key)) continue;
    found.set(key, { n: found.size + 1, url, label: label.trim() });
  }
  return [...found.values()];
}

export function sourceNumbers(footnotes: SourceFootnote[]): SourceNumbers {
  return new Map(footnotes.map((item) => [sourceKey(item.url), item]));
}
