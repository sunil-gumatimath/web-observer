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
});
