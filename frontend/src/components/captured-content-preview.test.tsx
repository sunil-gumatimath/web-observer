// @vitest-environment jsdom
import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Monitor, SnapshotAccess } from "@/lib/types";
import { CapturedContentPreview } from "./captured-content-preview";

const monitor = {
  id: "m-1",
  name: "Example",
  url: "https://example.com/",
  mode: "html_meta",
  js_required: false,
} as unknown as Monitor;

const snapshot = {
  normalized_text: "- title: Example\n- meta robots: index\n",
} as unknown as SnapshotAccess;

describe("CapturedContentPreview html_meta", () => {
  const originalClipboard = Object.getOwnPropertyDescriptor(navigator, "clipboard");

  afterEach(() => {
    cleanup();
    if (originalClipboard) {
      Object.defineProperty(navigator, "clipboard", originalClipboard);
    } else {
      delete (navigator as { clipboard?: Clipboard }).clipboard;
    }
  });

  it("renders stored facts without the '- ' prefix", () => {
    const { container } = render(
      <CapturedContentPreview monitor={monitor} snapshot={snapshot} />,
    );
    expect(container.textContent).toContain("meta robots: index");
    expect(container.textContent).not.toContain("- meta robots: index");
  });

  it("strips internal mtw-id markers from rss_feed previews and clipboard copy", () => {
    const rssMonitor = {
      ...monitor,
      mode: "rss_feed",
    } as unknown as Monitor;
    const rssSnapshot = {
      normalized_text:
        "- [Release v1.2](https://example.com/v1.2)<!--mtw-id:tag%3Av1.2-->\n" +
        "- [Release v1.1](https://example.com/v1.1)<!--mtw-id:tag%3Av1.1-->\n",
    } as unknown as SnapshotAccess;

    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    const { container, getByRole } = render(
      <CapturedContentPreview monitor={rssMonitor} snapshot={rssSnapshot} />,
    );
    expect(container.textContent).toContain("Release v1.2");
    expect(container.textContent).not.toContain("mtw-id");

    getByRole("button", { name: "Copy feed" }).click();
    expect(writeText).toHaveBeenCalledWith(
      "[Release v1.2](https://example.com/v1.2)\n[Release v1.1](https://example.com/v1.1)",
    );
  });
});
