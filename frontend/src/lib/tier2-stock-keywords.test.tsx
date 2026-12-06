// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ThresholdEditor } from "@/components/threshold-editor";
import { keysForMode } from "@/lib/thresholds";

describe("Tier 2.1 stock tracking and keyword alert controls", () => {
  afterEach(() => {
    cleanup();
  });

  it("exposes keyword rules for text modes (not visual) and track_stock for product_price", () => {
    expect(keysForMode("page_content")).toContain("keyword_must_include");
    expect(keysForMode("page_content")).toContain("keyword_must_exclude");
    expect(keysForMode("product_price")).toContain("track_stock");
    expect(keysForMode("visual")).not.toContain("track_stock");
    expect(keysForMode("visual")).not.toContain("keyword_must_include");
  });

  it("renders Track stock availability toggle on product_price and updates alert_config", () => {
    const onChange = vi.fn();
    render(<ThresholdEditor mode="product_price" value={null} onChange={onChange} />);

    const stockCheckbox = screen.getByLabelText(/Track stock availability/i) as HTMLInputElement;
    expect(stockCheckbox.checked).toBe(false);
    fireEvent.click(stockCheckbox);
    expect(onChange).toHaveBeenCalledWith({ track_stock: true });
  });

  it("allows plain keyword strings without requiring valid regex syntax", () => {
    const onChange = vi.fn();
    render(<ThresholdEditor mode="page_content" value={null} onChange={onChange} />);

    const includeInput = screen.getByLabelText(/Must include keywords/i);
    // Contains unclosed bracket '[' — valid plain keyword, would fail RegExp compilation
    fireEvent.change(includeInput, { target: { value: "[in stock], pre-order" } });
    expect(onChange).toHaveBeenCalledWith({
      keyword_must_include: "[in stock], pre-order",
    });
  });
});
