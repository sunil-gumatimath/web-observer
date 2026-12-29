// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CapturedContentPreview } from "@/components/captured-content-preview";
import type { Monitor, MonitorRun, SnapshotAccess } from "@/lib/types";

function makeMonitor(overrides: Partial<Monitor> = {}): Monitor {
  return {
    id: "m-1",
    workspace_id: "ws-1",
    name: "Example Monitor",
    url: "https://example.com/",
    mode: "page_content",
    css_selector: null,
    schedule_interval_minutes: 60,
    timezone: "UTC",
    next_run_at: "2026-12-01T01:00:00Z",
    enabled: true,
    config_version: 1,
    js_required: false,
    created_at: "2026-12-01T00:00:00Z",
    latest_change: null,
    ...overrides,
  };
}

function makeSnapshot(overrides: Partial<SnapshotAccess> = {}): SnapshotAccess {
  return {
    id: "snap-1",
    content_hash: "hash-1",
    normalized_text: "",
    created_at: "2026-12-01T00:00:00Z",
    ...overrides,
  };
}

describe("CapturedContentPreview mode-specific rendering", () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  describe("visual mode", () => {
    it("renders ahash, sha256 prefix, dimensions, and fallback state without image URL", () => {
      const { container } = render(
        <CapturedContentPreview
          monitor={makeMonitor({ mode: "visual", css_selector: ".hero" })}
          snapshot={makeSnapshot({
            normalized_text: "ahash:0000ffff0000ffff\nsha256:abc1234567890abcdef\nsize:1920x1080",
          })}
          run={{ id: "run-1" } as MonitorRun}
        />,
      );

      expect(container.textContent).toContain("1920 × 1080 px");
      expect(container.textContent).toContain("clip: .hero");
      expect(container.textContent).toContain("0000ffff0000ffff");
      expect(container.textContent).toContain("abc1234567890abc…");
      expect(screen.getByRole("button", { name: "Copy aHash" })).toBeTruthy();
      expect(screen.getByRole("img").getAttribute("src")).toContain("screenshots/m-1/run-1.png");
    });
  });

  describe("product_price mode", () => {
    it("renders detected price and Copy price action", () => {
      const { container } = render(
        <CapturedContentPreview
          monitor={makeMonitor({ mode: "product_price", css_selector: ".price" })}
          snapshot={makeSnapshot({ normalized_text: "USD 24.99" })}
        />,
      );

      expect(container.textContent).toContain("USD 24.99");
      expect(container.textContent).toContain("detected");
      expect(screen.getByRole("button", { name: "Copy price" })).toBeTruthy();
    });

    it.each(["[price removed]", "(price removed)", "price_removed"])(
      "renders removed warning for %s and hides Copy price",
      (marker) => {
        const { container } = render(
          <CapturedContentPreview
            monitor={makeMonitor({ mode: "product_price" })}
            snapshot={makeSnapshot({ normalized_text: marker })}
          />,
        );

        expect(container.textContent).toContain("Price removed or out of stock");
        expect(screen.queryByRole("button", { name: "Copy price" })).toBeNull();
      },
    );
  });

  describe("json_field mode", () => {
    it("pretty-prints structured JSON objects", () => {
      const { container } = render(
        <CapturedContentPreview
          monitor={makeMonitor({ mode: "json_field", css_selector: "$.health" })}
          snapshot={makeSnapshot({
            normalized_text: '{"status":"healthy","latency_ms":42}',
          })}
        />,
      );

      expect(container.textContent).toContain("Structured Result (4 lines)");
      expect(container.querySelector("pre code")?.textContent).toContain('  "status": "healthy"');
    });

    it("renders scalar values and empty strings distinctly", () => {
      const { container, rerender } = render(
        <CapturedContentPreview
          monitor={makeMonitor({ mode: "json_field", css_selector: "$.count" })}
          snapshot={makeSnapshot({ normalized_text: "42" })}
        />,
      );
      expect(container.textContent).toContain("Resolved Value");
      expect(container.textContent).toContain("42");

      rerender(
        <CapturedContentPreview
          monitor={makeMonitor({ mode: "json_field", css_selector: "$.empty" })}
          snapshot={makeSnapshot({ normalized_text: "" })}
        />,
      );
      expect(container.textContent).toContain("Empty JSON field value.");
      expect(container.textContent).not.toContain("Resolved Value");
    });
  });

  describe("site_links mode", () => {
    it("resolves valid relative URLs, rejects protocol-relative and backslash URLs, and filters", () => {
      const rawText = [
        "- https://example.com/",
        "- https://example.com/about",
        "- /pricing",
        "- https://example.com/blog",
        "- https://example.com/docs",
        "- https://example.com/status",
        "- //evil.example/phish",
        "- /\\evil.example/bypass",
        "- /bad\\path",
      ].join("\n");

      const { container } = render(
        <CapturedContentPreview
          monitor={makeMonitor({ mode: "site_links", url: "https://example.com/" })}
          snapshot={makeSnapshot({ normalized_text: rawText })}
        />,
      );

      expect(container.textContent).toContain("6 URLs");
      expect(screen.getByRole("link", { name: "https://example.com/pricing" })).toBeTruthy();
      expect(container.textContent).not.toContain("evil.example");
      expect(container.textContent).not.toContain("bad\\path");

      fireEvent.change(screen.getByLabelText("Filter 6 URLs"), {
        target: { value: "pricing" },
      });
      expect(screen.getByRole("link", { name: "https://example.com/pricing" })).toBeTruthy();
      expect(screen.queryByRole("link", { name: "https://example.com/about" })).toBeNull();
    });
  });

  describe("list_items mode", () => {
    it("renders matched item count and content items", () => {
      const { container } = render(
        <CapturedContentPreview
          monitor={makeMonitor({ mode: "list_items", css_selector: ".item" })}
          snapshot={makeSnapshot({
            normalized_text:
              "- [Changelog 1.0](https://example.com/v1)\n" +
              "- [Changelog 2.0](https://example.com/v2)\n" +
              "- Plain announcement item",
          })}
        />,
      );

      expect(container.textContent).toContain("3 items");
      expect(container.textContent).toContain("Changelog 1.0");
      expect(container.textContent).toContain("Plain announcement item");
    });
  });

  describe("rss_feed mode", () => {
    it("renders entry count and strips internal mtw-id markers", () => {
      const { container } = render(
        <CapturedContentPreview
          monitor={makeMonitor({ mode: "rss_feed" })}
          snapshot={makeSnapshot({
            normalized_text:
              "- [Release v1.2](https://github.com/org/repo/releases/tag/v1.2)<!--mtw-id:v12-->\n" +
              "- [Release v1.1](https://github.com/org/repo/releases/tag/v1.1)<!--mtw-id:v11-->",
          })}
        />,
      );

      expect(container.textContent).toContain("2 entries");
      expect(container.textContent).toContain("Release v1.2");
      expect(container.textContent).not.toContain("mtw-id");
    });
  });

  describe("readme mode", () => {
    it("renders markdown and toggles to raw markdown view", async () => {
      const rawText = "# Project Documentation\n\n```python\nprint('hello')\n```";
      const { container } = render(
        <CapturedContentPreview
          monitor={makeMonitor({
            mode: "readme",
            url: "https://github.com/org/repo",
          })}
          snapshot={makeSnapshot({ normalized_text: rawText })}
        />,
      );

      expect(
        await screen.findByRole("heading", { name: "Project Documentation" }, { timeout: 10000 }),
      ).toBeTruthy();

      fireEvent.click(screen.getByRole("button", { name: "Raw markdown" }));
      expect(container.querySelector("pre")?.textContent).toContain("# Project Documentation");
      expect(container.querySelector("pre")?.textContent).toContain("```python");
    });
  });

  describe("security_scan mode", () => {
    it("renders clean verdict, tech stack, certificates, ASN, and categories", () => {
      const { container } = render(
        <CapturedContentPreview
          monitor={makeMonitor({ mode: "security_scan" })}
          snapshot={makeSnapshot({
            normalized_text:
              "- malicious=false\n" +
              "- categories=business\n" +
              "- tech=nginx\n" +
              "- tech=React\n" +
              "- certificate=example.com issuer=Let's Encrypt\n" +
              "- asn=13335",
          })}
        />,
      );

      expect(container.textContent).toContain("Clean Verdict");
      expect(container.textContent).toContain("nginx");
      expect(container.textContent).toContain("React");
      expect(container.textContent).toContain("example.com issuer=Let's Encrypt");
      expect(container.textContent).toContain("13335");
      expect(container.textContent).toContain("business");
    });

    it("renders malicious verdict when malicious=true is present", () => {
      const { container } = render(
        <CapturedContentPreview
          monitor={makeMonitor({ mode: "security_scan" })}
          snapshot={makeSnapshot({ normalized_text: "- malicious=true" })}
        />,
      );

      expect(container.textContent).toContain("Malicious Detected");
    });
  });

  describe("loading and empty states", () => {
    it("blocks with loading indicator only when no snapshot is in memory", () => {
      const { container, rerender } = render(
        <CapturedContentPreview monitor={makeMonitor()} snapshot={null} loading />,
      );
      expect(container.textContent).toContain("Loading captured content…");

      rerender(
        <CapturedContentPreview
          monitor={makeMonitor()}
          snapshot={makeSnapshot({ normalized_text: "A".repeat(120) })}
          loading
        />,
      );
      expect(container.textContent).not.toContain("Loading captured content…");
      expect(container.textContent).toContain("A".repeat(120));

      rerender(
        <CapturedContentPreview monitor={makeMonitor()} snapshot={null} loading={false} />,
      );
      expect(container.textContent).toContain("No text preview available yet.");
    });
  });

  describe("JavaScript rendering warning", () => {
    it.each([
      ["product_price", "$19.99"],
      ["json_field", "200"],
      ["visual", "ahash:0000\nsize:1280x720"],
      ["site_links", "https://ex.co/"],
      ["rss_feed", "- [Hi](https://ex.co/1)"],
      ["readme", "# Hi"],
      ["security_scan", "malicious=false"],
    ] as const)("does not warn on short %s content", (mode, text) => {
      render(
        <CapturedContentPreview
          monitor={makeMonitor({ mode, js_required: false })}
          snapshot={makeSnapshot({ normalized_text: text })}
          onEnableJs={vi.fn()}
        />,
      );

      expect(screen.queryByRole("button", { name: "Enable JS rendering" })).toBeNull();
    });

    it("warns on page_content when short or JS-gated unless long or js_required", () => {
      const { rerender } = render(
        <CapturedContentPreview
          monitor={makeMonitor({ mode: "page_content", js_required: false })}
          snapshot={makeSnapshot({
            normalized_text: "Please enable javascript to run this app.",
          })}
          onEnableJs={vi.fn()}
        />,
      );
      expect(screen.getByRole("button", { name: "Enable JS rendering" })).toBeTruthy();

      rerender(
        <CapturedContentPreview
          monitor={makeMonitor({ mode: "page_content", js_required: false })}
          snapshot={makeSnapshot({ normalized_text: "Short text" })}
          onEnableJs={vi.fn()}
        />,
      );
      expect(screen.getByRole("button", { name: "Enable JS rendering" })).toBeTruthy();

      rerender(
        <CapturedContentPreview
          monitor={makeMonitor({ mode: "page_content", js_required: false })}
          snapshot={makeSnapshot({ normalized_text: "A".repeat(120) })}
          onEnableJs={vi.fn()}
        />,
      );
      expect(screen.queryByRole("button", { name: "Enable JS rendering" })).toBeNull();

      rerender(
        <CapturedContentPreview
          monitor={makeMonitor({ mode: "page_content", js_required: true })}
          snapshot={makeSnapshot({ normalized_text: "Short" })}
          onEnableJs={vi.fn()}
        />,
      );
      expect(screen.queryByRole("button", { name: "Enable JS rendering" })).toBeNull();
    });
  });
});
