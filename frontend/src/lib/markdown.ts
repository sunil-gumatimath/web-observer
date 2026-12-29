/**
 * Markdown helpers for the README renderer.
 *
 * Repository READMEs are plain markdown files, but many of them also embed
 * raw HTML for layout (badges in `<p align="center">`, centered logos,
 * `<sub>`/`<sup>` footnotes). GitHub renders that HTML; a markdown renderer
 * does not, so the tags would show up as literal text. This module converts
 * the common HTML constructs to their markdown equivalents — but only
 * *outside* fenced code blocks, where tags are literal content and must be
 * left untouched.
 */

const FENCE_RE = /^\s{0,3}(`{3,}|~{3,})/;
const COMMENT_RE = /<!--[\s\S]*?-->/g;
const IMG_TAG_RE = /<img\b[^>]*>/gi;
const ANCHOR_RE = /<a\b([^>]*)>([\s\S]*?)<\/a>/gi;
const BR_TAG_RE = /<br\s*\/?>/gi;
const OTHER_TAG_RE = /<\/?[a-zA-Z][^<>]*>/g;
const HREF_ATTR_RE = /href\s*=\s*["']([^"']*)["']/i;
const SRC_ATTR_RE = /src\s*=\s*["']([^"']*)["']/i;
const ALT_ATTR_RE = /alt\s*=\s*["']([^"']*)["']/i;

/** Split markdown into fenced-code and non-code segments. */
function splitFences(markdown: string): Array<{ code: boolean; text: string }> {
	const lines = markdown.split("\n");
	const segments: Array<{ code: boolean; text: string }> = [];
	let buffer: string[] = [];
	let inFence = false;
	let fenceMarker = "";

	const flush = (code: boolean) => {
		if (buffer.length === 0) return;
		segments.push({ code, text: buffer.join("\n") });
		buffer = [];
	};

	for (const line of lines) {
		const match = FENCE_RE.exec(line);
		if (match) {
			const marker = match[1][0];
			if (!inFence) {
				flush(false);
				inFence = true;
				fenceMarker = marker;
			} else if (marker === fenceMarker) {
				buffer.push(line);
				flush(true);
				inFence = false;
				fenceMarker = "";
				continue;
			}
		}
		buffer.push(line);
	}
	flush(inFence);
	return segments;
}

function makeSentinel(text: string): string {
	let sentinel = "\uE000WO_CODE_";
	while (text.includes(sentinel)) sentinel += "_";
	return sentinel;
}

/** Single-pass linear backtick scanner to protect inline code spans without ReDoS. */
function protectInlineCode(text: string, sentinel: string): { out: string; spans: string[] } {
	const runs: Array<{ start: number; len: number }> = [];
	for (let p = 0; p < text.length; ) {
		if (text[p] !== "`") {
			const next = text.indexOf("`", p);
			if (next === -1) break;
			p = next;
		}
		let end = p;
		while (end < text.length && text[end] === "`") end++;
		runs.push({ start: p, len: end - p });
		p = end;
	}
	if (runs.length < 2) return { out: text, spans: [] };

	const byLen = new Map<number, number[]>();
	for (let r = 0; r < runs.length; r++) {
		const len = runs[r]!.len;
		const list = byLen.get(len);
		if (list) list.push(r);
		else byLen.set(len, [r]);
	}
	const cursor = new Map<number, number>();
	const spans: string[] = [];
	let out = "";
	let outPos = 0;

	for (let r = 0; r < runs.length; r++) {
		const open = runs[r]!;
		if (open.start < outPos) continue;
		const list = byLen.get(open.len)!;
		let ci = cursor.get(open.len) ?? 0;
		while (ci < list.length && list[ci]! <= r) ci++;
		cursor.set(open.len, ci);
		if (ci >= list.length) continue;
		const close = runs[list[ci]!]!;
		cursor.set(open.len, ci + 1);
		const matchEnd = close.start + close.len;
		out += text.slice(outPos, open.start);
		spans.push(text.slice(open.start, matchEnd));
		out += `${sentinel}${spans.length - 1}${sentinel}`;
		outPos = matchEnd;
	}
	out += text.slice(outPos);
	return { out, spans };
}

/** Convert raw HTML inside a non-code segment to markdown. */
function convertSegment(text: string): string {
	// Inline code spans hold literal text (`<pkg>`) — protect them from the
	// tag stripping below and restore them afterwards.
	const sentinel = makeSentinel(text);
	const protectedCode = protectInlineCode(text, sentinel);
	const spans = protectedCode.spans;
	let out = protectedCode.out;

	out = out.replace(COMMENT_RE, "");
	out = out.replace(IMG_TAG_RE, (tag) => {
		const src = SRC_ATTR_RE.exec(tag)?.[1];
		if (!src) return "";
		const alt = ALT_ATTR_RE.exec(tag)?.[1] ?? "";
		return `![${alt}](${src})`;
	});
	out = out.replace(ANCHOR_RE, (_match, attrs: string, inner: string) => {
		const href = HREF_ATTR_RE.exec(attrs)?.[1];
		if (!href) return inner;
		return `[${inner}](${href})`;
	});
	out = out.replace(BR_TAG_RE, "\n");
	// Everything else (wrappers like <p align="center">, <div>, <b>, …) is
	// dropped while its text content is kept.
	out = out.replace(OTHER_TAG_RE, "");

	if (spans.length === 0) return out;
	const restoreRe = new RegExp(`${sentinel}(\\d+)${sentinel}`, "g");
	return out.replace(restoreRe, (_match, idx: string) => spans[Number(idx)] ?? "");
}

/**
 * Convert raw HTML in a markdown document to markdown, leaving fenced code
 * blocks untouched.
 */
export function htmlToMarkdown(markdown: string): string {
	if (!markdown) return "";
	return splitFences(markdown)
		.map((segment) => (segment.code ? segment.text : convertSegment(segment.text)))
		.join("\n");
}
