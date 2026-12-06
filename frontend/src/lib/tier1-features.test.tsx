// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { WaitSelectorField } from "@/components/monitor-form-fields";
import { SelectorPicker } from "@/components/selector-picker";

const mocks = vi.hoisted(() => ({
  selectorPreview: vi.fn(),
  ensureWorkspace: vi.fn(async () => "ws-1"),
}));

vi.mock("@/lib/api", () => ({
  api: {
    selectorPreview: mocks.selectorPreview,
  },
}));

vi.mock("@/lib/workspace", () => ({
  ensureWorkspace: mocks.ensureWorkspace,
  getActiveWorkspaceId: vi.fn(() => "ws-1"),
  setActiveWorkspaceId: vi.fn(),
}));

describe("Tier 1 frontend controls", () => {
  afterEach(() => {
    cleanup();
    mocks.selectorPreview.mockReset();
    mocks.ensureWorkspace.mockClear();
  });

  it("SelectorPicker sends js_required when Render with JavaScript is checked", async () => {
    mocks.selectorPreview.mockResolvedValue({
      final_url: "https://example.com/spa",
      html: "<html><body><main><h1>SPA</h1></main></body></html>",
      truncated: false,
    });

    render(
      <SelectorPicker
        open
        initialUrl="https://example.com/spa"
        mode="page_content"
        onPick={vi.fn()}
        onClose={vi.fn()}
      />,
    );

    const jsToggle = screen.getByLabelText(/Render with JavaScript/i) as HTMLInputElement;
    expect(jsToggle.checked).toBe(false);
    fireEvent.click(jsToggle);
    expect(jsToggle.checked).toBe(true);

    fireEvent.click(screen.getByRole("button", { name: /Load preview|Reload/i }));
    await waitFor(() =>
      expect(mocks.selectorPreview).toHaveBeenCalledWith("ws-1", "https://example.com/spa", true),
    );
  });

  it("WaitSelectorField renders label and fires change handler", () => {
    const onChange = vi.fn();
    render(<WaitSelectorField value=".ready" onChange={onChange} />);
    const input = screen.getByLabelText(/Wait for selector/i) as HTMLInputElement;
    expect(input.value).toBe(".ready");
    fireEvent.change(input, { target: { value: "#price-loaded" } });
    expect(onChange).toHaveBeenCalledWith("#price-loaded");
  });
});
