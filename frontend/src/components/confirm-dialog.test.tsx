// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ConfirmButton } from "./confirm-dialog";

afterEach(() => {
	cleanup();
	document.body.style.overflow = "";
});

describe("ConfirmButton", () => {
	it("opens a modal dialog and cancels without confirming", () => {
		const onConfirm = vi.fn();
		render(
			<ConfirmButton onConfirm={onConfirm} title="Delete monitor?" body="This cannot be undone.">
				Delete
			</ConfirmButton>,
		);

		expect(screen.queryByRole("dialog")).toBeNull();
		fireEvent.click(screen.getByRole("button", { name: "Delete" }));

		const dialog = screen.getByRole("dialog", { name: "Delete monitor?" });
		expect(dialog.getAttribute("aria-modal")).toBe("true");
		expect(screen.getByText("This cannot be undone.")).toBeTruthy();
		// Focus lands on Cancel so a keyboard user can back out immediately.
		expect(document.activeElement).toBe(screen.getByRole("button", { name: "Cancel" }));
		expect(document.body.style.overflow).toBe("hidden");

		fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

		expect(screen.queryByRole("dialog")).toBeNull();
		expect(onConfirm).not.toHaveBeenCalled();
		expect(document.body.style.overflow).toBe("");
	});

	it("runs an async confirm once and closes on success", async () => {
		let resolveConfirm: (() => void) | undefined;
		const onConfirm = vi.fn(
			() =>
				new Promise<void>((resolve) => {
					resolveConfirm = resolve;
				}),
		);
		render(
			<ConfirmButton onConfirm={onConfirm} confirmLabel="Remove">
				Delete
			</ConfirmButton>,
		);

		fireEvent.click(screen.getByRole("button", { name: "Delete" }));
		fireEvent.click(screen.getByRole("button", { name: "Remove" }));

		expect(onConfirm).toHaveBeenCalledTimes(1);
		// The dialog stays open (and its actions disabled) while the work runs.
		expect(screen.getByRole("dialog")).toBeTruthy();
		expect((screen.getByRole("button", { name: "Cancel" }) as HTMLButtonElement).disabled).toBe(
			true,
		);

		resolveConfirm?.();
		await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
	});

	it("keeps the dialog open when confirm rejects", async () => {
		const onConfirm = vi.fn(() => Promise.reject(new Error("nope")));
		render(<ConfirmButton onConfirm={onConfirm}>Delete</ConfirmButton>);

		fireEvent.click(screen.getByRole("button", { name: "Delete" }));
		fireEvent.click(screen.getByRole("button", { name: "Confirm" }));

		expect(onConfirm).toHaveBeenCalledTimes(1);
		// A rejected confirm must leave the dialog and its actions usable.
		await waitFor(() =>
			expect((screen.getByRole("button", { name: "Cancel" }) as HTMLButtonElement).disabled).toBe(
				false,
			),
		);
		expect(screen.getByRole("dialog")).toBeTruthy();
	});

	it("shows a caller-supplied error inside the dialog", () => {
		render(
			<ConfirmButton onConfirm={vi.fn()} error="Could not delete the monitor">
				Delete
			</ConfirmButton>,
		);

		fireEvent.click(screen.getByRole("button", { name: "Delete" }));

		expect(screen.getByRole("alert").textContent).toContain("Could not delete the monitor");
		expect(screen.getByRole("dialog")).toBeTruthy();
	});

	it("closes on Escape and on a backdrop click", () => {
		const onConfirm = vi.fn();
		render(
			<ConfirmButton onConfirm={onConfirm} title="Pause everything?">
				Pause all
			</ConfirmButton>,
		);

		fireEvent.click(screen.getByRole("button", { name: "Pause all" }));
		fireEvent.keyDown(window, { key: "Escape" });
		expect(screen.queryByRole("dialog")).toBeNull();

		fireEvent.click(screen.getByRole("button", { name: "Pause all" }));
		fireEvent.click(screen.getByRole("dialog"));
		expect(screen.queryByRole("dialog")).toBeNull();
		expect(onConfirm).not.toHaveBeenCalled();
	});
});
