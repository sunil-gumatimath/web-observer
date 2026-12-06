// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { VisualDiff } from "@/components/visual-diff";
import { showsIgnore, showsIgnoreRegexes } from "@/lib/modes";

describe("Tier 2.3 visual ignore masks and diff highlight overlay", () => {
  afterEach(() => {
    cleanup();
  });

  it("enables ignore_selectors on visual monitors while keeping text regexes off", () => {
    expect(showsIgnore("visual")).toBe(true);
    expect(showsIgnoreRegexes("visual")).toBe(false);
  });

  it("VisualDiff renders Diff highlight toggle when diffOverlay is supplied and omits it otherwise", () => {
    const { rerender } = render(
      <VisualDiff before="https://cdn.example/before.png" after="https://cdn.example/after.png" />,
    );
    expect(screen.queryByRole("button", { name: /Diff highlight/i })).toBeNull();

    rerender(
      <VisualDiff
        before="https://cdn.example/before.png"
        after="https://cdn.example/after.png"
        diffOverlay="https://cdn.example/diff.png"
      />,
    );
    const toggle = screen.getByRole("button", { name: /Diff highlight/i });
    fireEvent.click(toggle);
    const img = screen.getByAltText(/Visual pixel-diff highlight/i) as HTMLImageElement;
    expect(img.src).toContain("https://cdn.example/diff.png");

    // Failed diff overlay image shows recovery UI instead of a broken icon
    fireEvent.error(img);
    expect(screen.getByText(/pixel-diff highlight image could not be loaded/i)).toBeTruthy();
    expect(screen.getByRole("button", { name: /Back to slider/i })).toBeTruthy();
  });
});
