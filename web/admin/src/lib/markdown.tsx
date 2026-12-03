/**
 * A tiny, safe markdown renderer for project instructions (instructions_md, written by admins).
 * Same code as the labeler app (web/labeler/lib/markdown.tsx), so the admin preview matches what labelers see.
 * It only ever produces React elements and text nodes: no dangerouslySetInnerHTML, so raw HTML in
 * the source shows up as literal text and can never run. Supported: # / ## / ### headings,
 * paragraphs, "- " / "* " and "1. " lists, **bold**, *italic* / _italic_, `code`, and
 * [links](https://...) (http/https only; others render as plain text).
 */
import { Fragment, type ReactNode } from "react";

type Block =
  | { t: "h"; level: 1 | 2 | 3; text: string }
  | { t: "p"; text: string }
  | { t: "ul" | "ol"; items: string[] };

export function parseBlocks(src: string): Block[] {
  const lines = (src ?? "").replace(/\r\n?/g, "\n").split("\n");
  const out: Block[] = [];
  let para: string[] = [];
  let list: { t: "ul" | "ol"; items: string[] } | null = null;
  const flush = () => {
    if (para.length) { out.push({ t: "p", text: para.join(" ") }); para = []; }
    if (list) { out.push(list); list = null; }
  };
  for (const raw of lines) {
    const line = raw.trim();
    if (!line) { flush(); continue; }
    const h = /^(#{1,3})\s+(.*)$/.exec(line);
    if (h) { flush(); out.push({ t: "h", level: h[1].length as 1 | 2 | 3, text: h[2] }); continue; }
    const ul = /^[-*+]\s+(.*)$/.exec(line);
    const ol = /^\d{1,3}[.)]\s+(.*)$/.exec(line);
    if (ul || ol) {
      const kind = ul ? "ul" : "ol";
      if (para.length) { out.push({ t: "p", text: para.join(" ") }); para = []; }
      if (!list || list.t !== kind) { if (list) out.push(list); list = { t: kind, items: [] }; }
      list.items.push((ul ?? ol)![1]);
      continue;
    }
    if (list) {
      // continuation of the last list item
      list.items[list.items.length - 1] += ` ${line}`;
      continue;
    }
    para.push(line);
  }
  flush();
  return out;
}

const INLINE = /(\*\*[^*]+\*\*|__[^_]+__|\*[^*\s][^*]*\*|_[^_\s][^_]*_|`[^`]+`|\[[^\]]+\]\([^)\s]+\))/g;

export function renderInline(text: string, keyBase = "i"): ReactNode[] {
  const parts = text.split(INLINE);
  return parts.filter((p) => p !== "").map((p, i) => {
    const k = `${keyBase}-${i}`;
    if (/^(\*\*|__)/.test(p) && p.length > 4) return <strong key={k}>{renderInline(p.slice(2, -2), k)}</strong>;
    if (/^[*_]/.test(p) && p.length > 2 && /[*_]$/.test(p)) return <em key={k}>{renderInline(p.slice(1, -1), k)}</em>;
    if (p.startsWith("`") && p.endsWith("`") && p.length > 2) return <code key={k}>{p.slice(1, -1)}</code>;
    const link = /^\[([^\]]+)\]\(([^)\s]+)\)$/.exec(p);
    if (link) {
      const href = link[2];
      if (/^https?:\/\//i.test(href)) {
        return <a key={k} href={href} target="_blank" rel="noopener noreferrer nofollow">{link[1]}</a>;
      }
      return <Fragment key={k}>{link[1]}</Fragment>;
    }
    return <Fragment key={k}>{p}</Fragment>;
  });
}

export function Markdown({ source, className }: { source: string; className?: string }) {
  const blocks = parseBlocks(source);
  return (
    <div className={className} data-testid="markdown">
      {blocks.map((b, i) => {
        const k = `b${i}`;
        if (b.t === "h") {
          const H = (`h${b.level + 2}`) as "h3" | "h4" | "h5"; // nested inside the drawer's own heading
          return <H key={k}>{renderInline(b.text, k)}</H>;
        }
        if (b.t === "p") return <p key={k}>{renderInline(b.text, k)}</p>;
        const L = b.t;
        return <L key={k}>{b.items.map((it, j) => <li key={j}>{renderInline(it, `${k}-${j}`)}</li>)}</L>;
      })}
    </div>
  );
}
