// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ReadableContent } from "./readable-content";

describe("ReadableContent polish (#135)", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("decodes astral-plane numeric HTML entities without surrogate corruption", () => {
    render(<ReadableContent text="Launch &#128512; and &#x1F680; done" />);
    expect(screen.getByText(/Launch 😀 and 🚀 done/)).toBeTruthy();
  });

  it("handles clipboard rejection cleanly and shows Copy failed", async () => {
    const writeText = vi.fn().mockRejectedValue(new Error("Permission denied"));
    vi.stubGlobal("navigator", { clipboard: { writeText } });

    render(<ReadableContent text="Hello world" />);
    fireEvent.click(screen.getByRole("button", { name: "Copy" }));

    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Copy failed" })).toBeTruthy();
    });
  });

  it("renders a Markdown link wrapping a nested image and title as one link", () => {
    render(
      <ReadableContent
        text={"[![Cover](https://example.test/cover.png) Joint statement](/index/post-1/)\n\nSecurity Dec 5, 2026"}
        baseUrl="https://example.test/news/"
      />,
    );
    const link = screen.getByRole("link", { name: /Joint statement/ });
    expect(link.getAttribute("href")).toBe("https://example.test/index/post-1/");
    const img = link.querySelector("img");
    expect(img).toBeTruthy();
    expect(img?.getAttribute("src")).toBe("https://example.test/cover.png");
    expect(screen.getByText("Security Dec 5, 2026")).toBeTruthy();
  });
});
