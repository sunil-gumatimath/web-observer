// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { DiffAiAssistant } from "./diff-ai-assistant";

const mocks = vi.hoisted(() => ({ askChangeAi: vi.fn() }));

vi.mock("@/lib/api", () => ({ api: { askChangeAi: mocks.askChangeAi } }));

describe("DiffAiAssistant", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    mocks.askChangeAi.mockReset();
  });

  it("shows a loading state, then renders the answer for a quick prompt", async () => {
    mocks.askChangeAi.mockResolvedValue({ text: "### Result\nPrice rose to $29." });
    render(<DiffAiAssistant workspaceId="ws-1" changeId="ch-2" />);

    fireEvent.click(screen.getByRole("button", { name: /Is there any pricing/ }));

    expect(screen.getByText(/preparing analysis/i)).toBeTruthy();
    await waitFor(() => expect(screen.getByText("Result")).toBeTruthy(), { timeout: 10000 });
    expect(mocks.askChangeAi).toHaveBeenCalledWith(
      "ws-1",
      "ch-2",
      "Is there any pricing or fee change?",
    );
  }, 15000);

  it("surfaces a rate-limit error and stops loading", async () => {
    mocks.askChangeAi.mockRejectedValue(new Error("429 Too Many Requests"));
    render(<DiffAiAssistant workspaceId="ws-1" changeId="ch-2" />);

    fireEvent.change(screen.getByPlaceholderText(/Ask anything about this diff/), {
      target: { value: "Summarise this" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Ask AI/ }));

    await waitFor(() =>
      expect(screen.getByText(/Rate limit reached — please wait a minute/)).toBeTruthy(),
    );
    expect(screen.queryByText(/preparing analysis/i)).toBeNull();
  });

  it("preserves daily AI quota errors instead of showing a 1-minute retry hint", async () => {
    const err = Object.assign(new Error("Daily AI token quota exceeded (100000 tokens/day)"), {
      status: 429,
    });
    mocks.askChangeAi.mockRejectedValue(err);
    render(<DiffAiAssistant workspaceId="ws-1" changeId="ch-2" />);

    fireEvent.change(screen.getByPlaceholderText(/Ask anything about this diff/), {
      target: { value: "Summarise this" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Ask AI/ }));

    await waitFor(() =>
      expect(screen.getByText(/Daily AI token quota exceeded/)).toBeTruthy(),
    );
    expect(screen.queryByText(/wait a minute/i)).toBeNull();
  });

  it("caps the question at the backend's 2000-character limit", () => {
    render(<DiffAiAssistant workspaceId="ws-1" changeId="ch-2" />);
    const input = screen.getByPlaceholderText(/Ask anything about this diff/);
    expect(input.getAttribute("maxlength")).toBe("2000");
  });

  it("shows Copy failed when clipboard write rejects", async () => {
    mocks.askChangeAi.mockResolvedValue({ text: "Summary result" });
    vi.stubGlobal("navigator", {
      clipboard: { writeText: vi.fn().mockRejectedValue(new Error("denied")) },
    });

    render(<DiffAiAssistant workspaceId="ws-1" changeId="ch-2" />);
    fireEvent.click(screen.getByRole("button", { name: /Is there any pricing/ }));
    await waitFor(() => expect(screen.getByText("Summary result")).toBeTruthy(), { timeout: 10000 });

    fireEvent.click(screen.getByRole("button", { name: "Copy" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Copy failed" })).toBeTruthy());
  }, 15000);

  it("clears previous completion and shows loading state on follow-up questions", async () => {
    mocks.askChangeAi.mockResolvedValueOnce({ text: "First answer" });
    render(<DiffAiAssistant workspaceId="ws-1" changeId="ch-2" />);

    fireEvent.click(screen.getByRole("button", { name: /Is there any pricing/ }));
    await waitFor(() => expect(screen.getByText("First answer")).toBeTruthy(), { timeout: 10000 });

    let resolveSecond!: (value: { text: string }) => void;
    mocks.askChangeAi.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveSecond = resolve;
        }),
    );

    fireEvent.click(screen.getByRole("button", { name: /What was deleted/ }));
    expect(screen.queryByText("First answer")).toBeNull();
    expect(screen.getByText(/preparing analysis/i)).toBeTruthy();

    resolveSecond({ text: "Second answer" });
    await waitFor(() => expect(screen.getByText("Second answer")).toBeTruthy(), { timeout: 10000 });
  }, 15000);
});
