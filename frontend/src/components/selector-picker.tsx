"use client";

import { useEffect, useRef, useState, type MouseEvent, type SyntheticEvent } from "react";
import { Button, ErrorBox, Input, Label } from "@/components/ui";
import { api } from "@/lib/api";
import { ensureWorkspace } from "@/lib/workspace";
import { fromDomElement, synthesizeSelector } from "@/lib/selector";
import { needsJs } from "@/lib/modes";
import type { MonitorMode } from "@/lib/types";

interface Picked {
	selector: string;
	matches: number;
	sample: string;
}

interface SelectorPickerProps {
	open: boolean;
	initialUrl: string;
	mode?: MonitorMode;
	initialJsRequired?: boolean;
	onClose: () => void;
	onPick: (selector: string) => void;
}

const DROP_SUBTREE_TAGS = new Set([
	"script",
	"style",
	"iframe",
	"frame",
	"frameset",
	"object",
	"embed",
	"applet",
	"base",
	"meta",
	"link",
	"noscript",
	"template",
	"portal",
	"svg",
	"math",
	"head",
	"title",
	"xmp",
	"plaintext",
	"noembed",
	"noframes",
	"listing",
]);

const ALLOWED_TAGS = new Set([
	"main",
	"header",
	"footer",
	"nav",
	"aside",
	"section",
	"article",
	"div",
	"span",
	"figure",
	"figcaption",
	"details",
	"summary",
	"address",
	"hgroup",
	"h1",
	"h2",
	"h3",
	"h4",
	"h5",
	"h6",
	"p",
	"br",
	"hr",
	"pre",
	"code",
	"blockquote",
	"q",
	"cite",
	"em",
	"strong",
	"b",
	"i",
	"u",
	"s",
	"small",
	"mark",
	"del",
	"ins",
	"sub",
	"sup",
	"abbr",
	"time",
	"kbd",
	"samp",
	"var",
	"ul",
	"ol",
	"li",
	"dl",
	"dt",
	"dd",
	"table",
	"thead",
	"tbody",
	"tfoot",
	"tr",
	"th",
	"td",
	"caption",
	"colgroup",
	"col",
	"a",
	"button",
	"label",
	"input",
	"select",
	"option",
	"optgroup",
	"textarea",
	"fieldset",
	"legend",
	"form",
	"img",
	"picture",
	"source",
]);

const GLOBAL_ALLOWED_ATTRS = new Set([
	"id",
	"class",
	"title",
	"role",
	"dir",
	"lang",
	"aria-label",
	"aria-hidden",
	"data-testid",
	"data-cy",
	"data-qa",
	"data-test",
]);

const TAG_ALLOWED_ATTRS: Record<string, Set<string>> = {
	a: new Set(["href"]),
	img: new Set(["src", "alt", "width", "height"]),
	input: new Set(["type", "name", "value", "placeholder", "checked", "disabled", "readonly", "alt"]),
	button: new Set(["type", "name", "disabled"]),
	select: new Set(["name", "disabled", "multiple"]),
	option: new Set(["value", "selected", "disabled"]),
	textarea: new Set(["name", "placeholder", "rows", "cols", "disabled", "readonly"]),
	label: new Set(["for"]),
	td: new Set(["colspan", "rowspan", "scope"]),
	th: new Set(["colspan", "rowspan", "scope"]),
	time: new Set(["datetime"]),
	ol: new Set(["start", "type"]),
};

const URL_ATTRS = new Set(["href", "src"]);

/** Allow only absolute http(s) URLs and same-document #fragments. */
export function isSafePreviewUrl(raw: string): boolean {
	const cleaned = raw.replace(/[\u0000-\u0020\u007f]+/g, "").trim();
	if (!cleaned) return false;
	if (cleaned.includes("\\") || cleaned.startsWith("//")) return false;
	if (cleaned.startsWith("#")) return true;
	if (!/^https?:\/\//i.test(cleaned)) return false;
	try {
		const parsed = new URL(cleaned);
		return parsed.protocol === "http:" || parsed.protocol === "https:";
	} catch {
		return false;
	}
}

function appendSanitizedChildren(
	sourceParent: Node,
	targetParent: Node,
	doc: Document,
	depth = 0,
) {
	if (depth > 64) return;
	for (const child of Array.from(sourceParent.childNodes)) {
		if (child.nodeType === 3) {
			targetParent.appendChild(doc.createTextNode(child.textContent ?? ""));
			continue;
		}
		if (child.nodeType !== 1) continue;
		const srcEl = child as Element;
		const tag = srcEl.tagName.toLowerCase();
		if (DROP_SUBTREE_TAGS.has(tag)) continue;

		if (tag === "html" || tag === "body") {
			appendSanitizedChildren(srcEl, targetParent, doc, depth + 1);
			continue;
		}

		const isAllowed = ALLOWED_TAGS.has(tag);
		const isInertCustomEl =
			!isAllowed &&
			/^[a-z][a-z0-9._-]*-[a-z0-9._-]*$/.test(tag) &&
			!(typeof customElements !== "undefined" && customElements.get(tag));
		const outTag = isAllowed || isInertCustomEl ? tag : "div";

		const cleanEl = doc.createElement(outTag);
		if (outTag === "img") {
			cleanEl.setAttribute("referrerpolicy", "no-referrer");
		}
		const tagAttrs = isAllowed ? TAG_ALLOWED_ATTRS[tag] : undefined;
		for (const attr of Array.from(srcEl.attributes)) {
			const name = attr.name.toLowerCase();
			if (name.startsWith("on") || name === "style") continue;
			if (!GLOBAL_ALLOWED_ATTRS.has(name) && !tagAttrs?.has(name)) continue;
			if (URL_ATTRS.has(name) && !isSafePreviewUrl(attr.value)) continue;
			cleanEl.setAttribute(name, attr.value);
		}
		appendSanitizedChildren(srcEl, cleanEl, doc, depth + 1);
		targetParent.appendChild(cleanEl);
	}
}

/**
 * Parse third-party preview HTML in an inert DOMParser document and build a
 * sanitized DocumentFragment using a strict tag/attribute allowlist (no raw
 * innerHTML assignment, no scripts/styles/iframes/objects/svg, no on* handlers,
 * and no javascript:/data: URLs).
 */
export function buildSanitizedPreviewFragment(html: string, doc: Document = document): DocumentFragment {
	const parsed = new DOMParser().parseFromString(html, "text/html");
	const fragment = doc.createDocumentFragment();
	if (parsed.body) {
		appendSanitizedChildren(parsed.body, fragment, doc);
	}
	return fragment;
}

/** Visual element picker: load a proxied page preview, click an element,
 *  get back a resilient CSS selector for selector-scoped monitors. */
export function SelectorPicker({
	open,
	initialUrl,
	mode = "list_items",
	initialJsRequired = false,
	onClose,
	onPick,
}: SelectorPickerProps) {
	const [url, setUrl] = useState(initialUrl);
	const [renderWithJs, setRenderWithJs] = useState(initialJsRequired);
	const [loading, setLoading] = useState(false);
	const [error, setError] = useState<string | null>(null);
	const [html, setHtml] = useState<string | null>(null);
	const [finalUrl, setFinalUrl] = useState<string | null>(null);
	const [truncated, setTruncated] = useState(false);
	const [picked, setPicked] = useState<Picked | null>(null);
	const previewRef = useRef<HTMLDivElement>(null);
	const shadowRootRef = useRef<ShadowRoot | null>(null);
	const panelRef = useRef<HTMLDivElement>(null);
	const hoveredRef = useRef<HTMLElement | null>(null);
	const onCloseRef = useRef(onClose);
	useEffect(() => {
		onCloseRef.current = onClose;
	}, [onClose]);

	// Reset the picker whenever it opens (or the source URL, mode, or JS mode changes). Adjusting
	// state during render avoids the cascading render an effect would cause.
	const pickerKey = open ? `${initialUrl}\0${mode}\0${initialJsRequired}` : null;
	const [lastPickerKey, setLastPickerKey] = useState<string | null>(pickerKey);
	if (pickerKey !== lastPickerKey) {
		setLastPickerKey(pickerKey);
		setUrl(initialUrl);
		setRenderWithJs(initialJsRequired);
		setHtml(null);
		setFinalUrl(null);
		setTruncated(false);
		setPicked(null);
		setError(null);
		setLoading(false);
	}

	useEffect(() => {
		if (!open) return;
		const panel = panelRef.current;
		const previousFocus = document.activeElement as HTMLElement | null;
		const FOCUSABLE =
			'a[href], button:not([disabled]), textarea, input, select, [tabindex]:not([tabindex="-1"])';

		const onKey = (e: KeyboardEvent) => {
			if (e.key === "Escape") {
				onCloseRef.current();
				return;
			}
			if (e.key !== "Tab" || !panel) return;
			// Keep Tab / Shift+Tab inside the dialog while it is open.
			const focusables = Array.from(
				panel.querySelectorAll<HTMLElement>(FOCUSABLE),
			).filter((el) => el.offsetParent !== null);
			if (focusables.length === 0) return;
			const first = focusables[0];
			const last = focusables[focusables.length - 1];
			const active = document.activeElement;
			if (e.shiftKey && (active === first || !panel.contains(active))) {
				e.preventDefault();
				last.focus();
			} else if (!e.shiftKey && (active === last || !panel.contains(active))) {
				e.preventDefault();
				first.focus();
			}
		};
		window.addEventListener("keydown", onKey);
		// Move focus into the dialog on open, and restore it to the trigger on close.
		panel?.querySelector<HTMLElement>(FOCUSABLE)?.focus();
		return () => {
			window.removeEventListener("keydown", onKey);
			previousFocus?.focus();
		};
	}, [open]);

	useEffect(() => {
		const host = previewRef.current;
		if (!host || !html) {
			shadowRootRef.current = null;
			return;
		}
		const shadow = host.shadowRoot ?? host.attachShadow({ mode: "open" });
		shadowRootRef.current = shadow;
		const styleEl = document.createElement("style");
		styleEl.textContent = ":host{display:block;all:initial;color:inherit;font:inherit;}";
		const fragment = buildSanitizedPreviewFragment(html, document);
		shadow.textContent = "";
		shadow.appendChild(styleEl);
		shadow.appendChild(fragment);
		const blockSubmit = (e: Event) => {
			e.preventDefault();
			e.stopPropagation();
		};
		// `submit` does not cross the shadow boundary (`composed: false`), so capture directly on shadowRoot.
		shadow.addEventListener("submit", blockSubmit, true);
		return () => {
			shadow.removeEventListener("submit", blockSubmit, true);
			hoveredRef.current = null;
			shadowRootRef.current = null;
		};
	}, [html]);

	const loadSeqRef = useRef(0);

	useEffect(() => {
		const seqRef = loadSeqRef;
		return () => {
			seqRef.current += 1;
			setLoading(false);
		};
	}, [open, url]);

	if (!open) return null;

	function clearHover() {
		const el = hoveredRef.current;
		if (el) {
			el.style.outline = "";
			el.style.cursor = "";
			hoveredRef.current = null;
		}
	}

	function resolveTarget(e: MouseEvent<HTMLDivElement>): HTMLElement | null {
		const raw = (e.nativeEvent.composedPath?.()[0] ?? e.target) as HTMLElement | null;
		const target = raw?.closest?.("a,button,p,h1,h2,h3,h4,li,article,div,span,td,img") as HTMLElement | null;
		const root = shadowRootRef.current ?? previewRef.current;
		if (!target || !root?.contains(target)) return null;
		return target;
	}

	function onHover(e: MouseEvent<HTMLDivElement>) {
		const target = resolveTarget(e);
		if (!target) return;
		if (hoveredRef.current === target) return;
		clearHover();
		hoveredRef.current = target;
		target.style.outline = "2px solid #5e69d1";
		target.style.cursor = "crosshair";
	}

	function countMatches(selector: string): number {
		const root = shadowRootRef.current ?? previewRef.current;
		if (!root) return 0;
		try {
			return root.querySelectorAll(selector).length;
		} catch {
			return 0;
		}
	}

	function onPreviewInteract(e: MouseEvent<HTMLDivElement>) {
		// Inert preview: intercept first, then treat the interaction as a pick.
		e.preventDefault();
		e.stopPropagation();
		if (e.type !== "click") return;
		const target = resolveTarget(e);
		if (!target) return;
		const { selector, matches } = synthesizeSelector(fromDomElement(target), countMatches);
		const sample = (target.textContent || target.getAttribute("alt") || target.tagName)
			.trim()
			.slice(0, 120);
		setPicked({ selector, matches, sample });
	}

	function stopSubmit(e: SyntheticEvent) {
		// Block form submits (Enter key) inside the inert preview.
		e.preventDefault();
		e.stopPropagation();
	}

	async function loadPreview() {
		const candidate = url.trim();
		if (!candidate) {
			setError("Enter the page URL first.");
			return;
		}
		const seq = ++loadSeqRef.current;
		setLoading(true);
		setError(null);
		setPicked(null);
		try {
			const ws = await ensureWorkspace();
			const preview = renderWithJs
				? await api.selectorPreview(ws, candidate, true)
				: await api.selectorPreview(ws, candidate);
			if (seq !== loadSeqRef.current) return;
			setHtml(preview.html);
			setFinalUrl(preview.final_url);
			setTruncated(preview.truncated);
		} catch (err) {
			if (seq !== loadSeqRef.current) return;
			setError(err instanceof Error ? err.message : "Failed to load preview");
			setHtml(null);
		} finally {
			if (seq === loadSeqRef.current) setLoading(false);
		}
	}

	return (
		<div
			className="fixed inset-0 z-50 flex items-center justify-center overscroll-contain bg-black/60 p-4"
			onClick={onClose}
			role="dialog"
			aria-modal="true"
			aria-label="Pick element visually"
		>
			<div
				ref={panelRef}
				className="flex max-h-[90vh] w-full max-w-3xl flex-col overflow-hidden rounded-[12px] border border-[var(--hairline-strong)] bg-[var(--surface-1)] text-[var(--fg)]"
				onClick={(e) => e.stopPropagation()}
			>
				<div className="flex items-center justify-between border-b border-[var(--hairline)] px-5 py-3">
					<h2 className="text-base font-semibold">Pick element visually</h2>
					<button
						type="button"
						onClick={onClose}
						aria-label="Close picker"
						className="rounded-[6px] px-2 py-1 text-xl leading-none text-[var(--ink-subtle)] hover:text-[var(--ink)] hover:bg-[var(--surface-2)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--ring-focus)]"
					>
						×
					</button>
				</div>

				<div className="space-y-3 overflow-y-auto overscroll-contain px-5 py-4">
					<div>
						<Label htmlFor="picker-url">Page URL</Label>
						<div className="flex gap-2">
							<Input
								id="picker-url"
								name="picker_url"
								type="url"
								autoComplete="off"
								spellCheck={false}
								value={url}
								onChange={(e) => setUrl(e.target.value)}
								onKeyDown={(e) => {
									if (e.key === "Enter") {
										e.preventDefault();
										if (!loading) void loadPreview();
									}
								}}
								placeholder="https://example.com/jobs"
							/>
							<Button type="button" onClick={loadPreview} disabled={loading}>
								{loading ? "Loading…" : html ? "Reload" : "Load preview"}
							</Button>
						</div>
						{needsJs(mode) || mode === "visual" ? (
							<label className="mt-2 flex cursor-pointer items-center gap-2 text-xs text-[var(--ink-subtle)]">
								<input
									type="checkbox"
									checked={renderWithJs}
									onChange={(e) => setRenderWithJs(e.target.checked)}
									className="h-3.5 w-3.5 rounded-[4px] border-[var(--hairline-strong)] bg-[var(--surface-1)] text-[var(--primary)] focus:ring-[var(--primary-focus)]"
								/>
								<span>Render with JavaScript (slower, for SPAs)</span>
							</label>
						) : null}
					</div>

					{error ? <ErrorBox message={error} /> : null}

					{html ? (
						<>
							<p className="text-xs text-[var(--ink-subtle)]">
								Hover to highlight, click to select. Preview of{" "}
								<code className="break-all">{finalUrl}</code>
								{truncated ? " (page truncated to first 1\u00A0MB)" : ""}.
							</p>
							<div
								ref={previewRef}
								tabIndex={0}
								role="group"
								aria-label="Rendered page preview for element selection"
								onMouseOver={onHover}
								onMouseOut={clearHover}
								onClickCapture={onPreviewInteract}
								onAuxClickCapture={onPreviewInteract}
								onSubmit={stopSubmit}
								className="max-h-[45vh] overflow-auto rounded-[8px] border border-[var(--hairline)] bg-[var(--canvas)] p-4 text-[var(--ink)]"
							/>
							{picked ? (
								<div className="rounded-lg border border-[var(--hairline)] bg-[var(--surface-2)] p-3">
									<div className="flex flex-wrap items-center gap-2">
										<code className="break-all text-sm font-medium">{picked.selector}</code>
										<span
											className={`rounded-full px-2 py-0.5 text-xs font-medium ${
												picked.matches === 1
													? "bg-[var(--semantic-success)]/10 text-[var(--semantic-success)]"
													: "bg-[var(--warning)]/10 text-[var(--warning)]"
											}`}
										>
											{picked.matches === 1
												? "matches 1 element"
												: `matches ${picked.matches} elements`}
										</span>
									</div>
									{picked.sample ? (
										<p className="mt-1 truncate text-xs text-[var(--ink-subtle)]">
											“{picked.sample}”
										</p>
									) : null}
									{picked.matches !== 1 ? (
										<p className="mt-1 text-xs text-amber-700 dark:text-amber-400">
											{mode === "list_items"
												? "Matches several elements — list mode watches all of them. Click a more specific element for a tighter selector."
												: "Matches several elements — extraction will combine or pick from all matching elements. Click a more specific element for a single target."}
										</p>
									) : null}
									<div className="mt-2 flex gap-2">
										<Button type="button" onClick={() => onPick(picked.selector)}>
											Use this selector
										</Button>
										<Button type="button" variant="secondary" onClick={() => setPicked(null)}>
											Clear
										</Button>
									</div>
								</div>
							) : null}
						</>
					) : (
						<p className="text-sm text-[var(--ink-subtle)]">
							{mode === "list_items"
								? "Load a preview of the page, then click the element holding the links you want to watch — the CSS selector fills in automatically."
								: "Load a preview of the page, then click the element or section you want to watch — the CSS selector fills in automatically."}
						</p>
					)}
				</div>
			</div>
		</div>
	);
}
