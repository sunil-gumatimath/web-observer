// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
	buildSanitizedPreviewFragment,
	isSafePreviewUrl,
	SelectorPicker,
} from "./selector-picker";

const mocks = vi.hoisted(() => ({
	ensureWorkspace: vi.fn().mockResolvedValue("ws-1"),
	selectorPreview: vi.fn(),
}));

vi.mock("@/lib/workspace", () => ({
	ensureWorkspace: mocks.ensureWorkspace,
}));

vi.mock("@/lib/api", () => ({
	api: {
		selectorPreview: mocks.selectorPreview,
	},
}));

describe("isSafePreviewUrl", () => {
	it("allows http, https, and fragments while blocking app-origin relative URLs", () => {
		expect(isSafePreviewUrl("https://example.com/post")).toBe(true);
		expect(isSafePreviewUrl("http://example.com")).toBe(true);
		expect(isSafePreviewUrl("#top")).toBe(true);
		expect(isSafePreviewUrl("/blog/post-1")).toBe(false);
		expect(isSafePreviewUrl("posts/item?a=1#top")).toBe(false);
		expect(isSafePreviewUrl("/\\evil.example")).toBe(false);
		expect(isSafePreviewUrl("\\\\evil.example")).toBe(false);
	});

	it("blocks javascript:, data:, and vbscript: URLs including obfuscated variants", () => {
		expect(isSafePreviewUrl("javascript:alert(1)")).toBe(false);
		expect(isSafePreviewUrl("  JaVa\nScRiPt:alert(1)")).toBe(false);
		expect(isSafePreviewUrl("\u0001javascript:alert(1)")).toBe(false);
		expect(isSafePreviewUrl("data:text/html,<script>alert(1)</script>")).toBe(false);
		expect(isSafePreviewUrl("DATA:image/svg+xml,<svg onload=alert(1)>")).toBe(false);
		expect(isSafePreviewUrl("vbscript:msgbox(1)")).toBe(false);
	});
});

describe("buildSanitizedPreviewFragment XSS protection (#113)", () => {
	function sanitizeToHtml(raw: string): string {
		const container = document.createElement("div");
		container.appendChild(buildSanitizedPreviewFragment(raw, document));
		return container.innerHTML;
	}

	it("strips script, style, iframe, object, embed, base, meta, and svg/math subtrees", () => {
		const dirty = `
			<base href="https://evil.test/">
			<meta http-equiv="refresh" content="0;url=https://evil.test/">
			<style>body { background: url(javascript:alert(1)); }</style>
			<script>window.__xss = 1;</script>
			<iframe src="https://evil.test/frame"></iframe>
			<object data="https://evil.test/obj"></object>
			<embed src="https://evil.test/emb">
			<svg onload="alert(1)"><script>alert(2)</script><circle /></svg>
			<math><mtext><style></style><img src=x onerror=alert(3)></mtext></math>
			<div class="safe-wrap"><p>Safe content</p></div>
		`;
		const clean = sanitizeToHtml(dirty);
		expect(clean).not.toContain("<script");
		expect(clean).not.toContain("window.__xss");
		expect(clean).not.toContain("<style");
		expect(clean).not.toContain("<iframe");
		expect(clean).not.toContain("<object");
		expect(clean).not.toContain("<embed");
		expect(clean).not.toContain("<base");
		expect(clean).not.toContain("<meta");
		expect(clean).not.toContain("<svg");
		expect(clean).not.toContain("<math");
		expect(clean).not.toContain("alert(");
		expect(clean).toContain('<div class="safe-wrap"><p>Safe content</p></div>');
	});

	it("strips all on* event handlers, inline styles, and unsafe href/src attributes", () => {
		const dirty = `
			<div id="card" class="post" onclick="alert(1)" ONMOUSEOVER="alert(2)" style="position:fixed;inset:0">
				<a href="javascript:alert(1)" data-testid="bad-link">Bad JS link</a>
				<a href="&#106;&#97;&#118;&#97;&#115;&#99;&#114;&#105;&#112;&#116;:alert(1)">Entity link</a>
				<a href="data:text/html,<script>alert(1)</script>">Data link</a>
				<a href="https://example.com/article" class="post-link">Good link</a>
				<img src="x" onerror="alert(1)" alt="Broken">
				<img src="data:image/svg+xml,<svg onload=alert(1)>" alt="Data img">
				<img src="/assets/logo.png" alt="Logo">
			</div>
		`;
		const container = document.createElement("div");
		container.appendChild(buildSanitizedPreviewFragment(dirty, document));

		const allElements = Array.from(container.querySelectorAll("*"));
		for (const el of allElements) {
			for (const attr of Array.from(el.attributes)) {
				expect(attr.name.toLowerCase().startsWith("on")).toBe(false);
				expect(attr.name.toLowerCase()).not.toBe("style");
			}
		}

		const links = container.querySelectorAll("a");
		expect(links).toHaveLength(4);
		expect(links[0].getAttribute("href")).toBeNull();
		expect(links[1].getAttribute("href")).toBeNull();
		expect(links[2].getAttribute("href")).toBeNull();
		expect(links[3].getAttribute("href")).toBe("https://example.com/article");
		expect(links[0].getAttribute("data-testid")).toBe("bad-link");

		const imgs = container.querySelectorAll("img");
		expect(imgs).toHaveLength(3);
		expect(imgs[1].getAttribute("src")).toBeNull();
		expect(imgs[2].getAttribute("src")).toBeNull();
	});

	it("preserves custom element wrappers so positional selectors stay accurate", () => {
		const raw = `<div id="posts"><x-card><a>First</a></x-card><x-card><a>Second</a></x-card></div>`;
		const container = document.createElement("div");
		container.appendChild(buildSanitizedPreviewFragment(raw, document));

		const cards = container.querySelectorAll("#posts > x-card");
		expect(cards).toHaveLength(2);
		expect(container.querySelectorAll("#posts > a")).toHaveLength(0);
		expect(container.querySelectorAll("x-card > a:nth-of-type(1)")).toHaveLength(2);
	});
});

describe("SelectorPicker component (#113, #123)", () => {
	afterEach(() => {
		cleanup();
		mocks.selectorPreview.mockReset();
	});

	it("renders sanitized shadow DOM preview and picks a CSS selector on click", async () => {
		mocks.selectorPreview.mockResolvedValue({
			final_url: "https://example.com/blog",
			truncated: false,
			html: `
				<script>window.__pwned = true;</script>
				<main>
					<article class="post-card">
						<h2><a class="post-link" href="javascript:alert(1)" onclick="alert(2)">Launch Post</a></h2>
					</article>
				</main>
			`,
		});
		const onPick = vi.fn();

		render(
			<SelectorPicker
				open={true}
				initialUrl="https://example.com/blog"
				onClose={vi.fn()}
				onPick={onPick}
			/>,
		);

		fireEvent.click(screen.getByRole("button", { name: "Load preview" }));

		const previewHost = await waitFor(() => {
			expect(screen.getByText(/Hover to highlight, click to select/i)).toBeTruthy();
			const host = document.querySelector(".max-h-\\[45vh\\]") as HTMLDivElement;
			expect(host).toBeTruthy();
			expect(host.shadowRoot).toBeTruthy();
			return host;
		});
		const shadow = previewHost.shadowRoot;
		expect(shadow!.querySelector("script")).toBeNull();

		const link = shadow!.querySelector("a.post-link") as HTMLAnchorElement;
		expect(link).toBeTruthy();
		expect(link.getAttribute("href")).toBeNull();
		expect(link.getAttribute("onclick")).toBeNull();

		fireEvent.click(link);

		await waitFor(() => {
			expect(screen.getByRole("button", { name: "Use this selector" })).toBeTruthy();
		});
		expect(screen.getByText("a.post-link")).toBeTruthy();

		fireEvent.click(screen.getByRole("button", { name: "Use this selector" }));
		expect(onPick).toHaveBeenCalledWith("a.post-link");
	});

	it("does not steal focus when parent re-renders with a new onClose reference (#123)", () => {
		function Wrapper({ tick }: { tick: number }) {
			return (
				<SelectorPicker
					open={true}
					initialUrl="https://example.com/"
					onClose={() => {
						void tick;
					}}
					onPick={vi.fn()}
				/>
			);
		}

		const { rerender } = render(<Wrapper tick={1} />);
		const urlInput = screen.getByLabelText("Page URL") as HTMLInputElement;
		urlInput.focus();
		expect(document.activeElement).toBe(urlInput);

		rerender(<Wrapper tick={2} />);
		expect(document.activeElement).toBe(urlInput);

		const latestClose = vi.fn();
		rerender(
			<SelectorPicker
				open={true}
				initialUrl="https://example.com/"
				onClose={latestClose}
				onPick={vi.fn()}
			/>,
		);
		fireEvent.keyDown(window, { key: "Escape" });
		expect(latestClose).toHaveBeenCalledTimes(1);
	});
});
