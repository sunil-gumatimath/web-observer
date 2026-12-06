// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TeamInvites } from "./team-invites";
import { ThresholdEditor } from "./threshold-editor";

vi.mock("@/lib/api", () => ({
  api: {
    listInvites: vi.fn().mockResolvedValue([]),
    createInvite: vi.fn(),
    revokeInvite: vi.fn(),
  },
}));

describe("TeamInvites role options (#63)", () => {
  afterEach(() => {
    cleanup();
  });

  it("does not offer owner in the invite role dropdown", async () => {
    render(<TeamInvites workspaceId="ws-1" />);
    const select = screen.getByRole("combobox");
    const values = Array.from(select.querySelectorAll("option")).map(
      (opt) => (opt as HTMLOptionElement).value,
    );
    expect(values).toEqual(["member", "admin", "viewer"]);
    expect(values).not.toContain("owner");
    await waitFor(() => {
      expect(screen.getByText("No invite links yet.")).toBeTruthy();
    });
  });
});

describe("ThresholdEditor flap_max_alerts (#64)", () => {
  afterEach(() => {
    cleanup();
  });

  it("sets min=1, shows an error for 0 without committing, and commits >= 1", () => {
    const onChange = vi.fn();
    render(<ThresholdEditor mode="page_content" value={null} onChange={onChange} />);

    const input = screen.getByLabelText("Max alerts in flap window") as HTMLInputElement;
    expect(input.min).toBe("1");

    fireEvent.change(input, { target: { value: "0" } });
    expect(onChange).not.toHaveBeenCalled();
    expect(screen.getByText("Enter a valid number (at least 1).")).toBeTruthy();
    expect(input.getAttribute("aria-invalid")).toBe("true");
    expect(
      document.getElementById(input.getAttribute("aria-describedby") ?? "")?.textContent,
    ).toContain("Enter a valid number (at least 1).");

    fireEvent.change(input, { target: { value: "2" } });
    expect(onChange).toHaveBeenCalledWith({ flap_max_alerts: 2 });
  });

  it("renders visual perceptual distance label and placeholder for visual mode", () => {
    render(<ThresholdEditor mode="visual" value={null} onChange={vi.fn()} />);

    const visualInput = screen.getByLabelText("Visual threshold (pHash distance)") as HTMLInputElement;
    expect(visualInput.placeholder).toBe("e.g. 8");
    expect(screen.queryByLabelText("Min. changed characters")).toBeNull();
  });

  it("renders Min. changed characters label and placeholder for text modes", () => {
    render(<ThresholdEditor mode="page_content" value={null} onChange={vi.fn()} />);

    const textInput = screen.getByLabelText("Min. changed characters") as HTMLInputElement;
    expect(textInput.placeholder).toBe("e.g. 50");
  });
});
