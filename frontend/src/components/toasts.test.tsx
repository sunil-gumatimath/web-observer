// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ToastProvider, useToast } from "./toasts";

function Pusher() {
	const toast = useToast();
	return (
		<button
			type="button"
			onClick={() => {
				toast.success("Saved", "Monitor updated");
				toast.error("Failed", "Upstream returned 500");
			}}
		>
			Push
		</button>
	);
}

beforeEach(() => {
	vi.useFakeTimers();
});

afterEach(() => {
	vi.useRealTimers();
	cleanup();
});

describe("ToastProvider", () => {
	it("shows pushed toasts with their title, body and tone", () => {
		render(
			<ToastProvider>
				<Pusher />
			</ToastProvider>,
		);

		fireEvent.click(screen.getByRole("button", { name: "Push" }));

		const statuses = screen.getAllByRole("status");
		expect(statuses).toHaveLength(2);
		expect(statuses[0].textContent).toContain("Saved");
		expect(statuses[0].textContent).toContain("Monitor updated");
		expect(statuses[1].textContent).toContain("Failed");
		expect(statuses[1].textContent).toContain("Upstream returned 500");
	});

	it("auto-dismisses a toast after its lifetime", () => {
		render(
			<ToastProvider>
				<Pusher />
			</ToastProvider>,
		);

		fireEvent.click(screen.getByRole("button", { name: "Push" }));
		expect(screen.getAllByRole("status")).toHaveLength(2);

		act(() => {
			vi.advanceTimersByTime(4300);
		});

		expect(screen.queryAllByRole("status")).toHaveLength(0);
	});

	it("dismisses a single toast from its close button", () => {
		render(
			<ToastProvider>
				<Pusher />
			</ToastProvider>,
		);

		fireEvent.click(screen.getByRole("button", { name: "Push" }));
		fireEvent.click(screen.getAllByRole("button", { name: "Dismiss notification" })[0]);

		const statuses = screen.getAllByRole("status");
		expect(statuses).toHaveLength(1);
		expect(statuses[0].textContent).toContain("Failed");
	});

	it("keeps at most four toasts on screen", () => {
		function Many() {
			const toast = useToast();
			return (
				<button
					type="button"
					onClick={() => {
						for (const label of ["one", "two", "three", "four", "five"]) {
							toast.info(label);
						}
					}}
				>
					Push many
				</button>
			);
		}

		render(
			<ToastProvider>
				<Many />
			</ToastProvider>,
		);

		fireEvent.click(screen.getByRole("button", { name: "Push many" }));

		const statuses = screen.getAllByRole("status");
		expect(statuses).toHaveLength(4);
		expect(statuses.map((s) => s.textContent).join(" ")).not.toContain("one");
	});
});

describe("useToast outside a provider", () => {
	it("is a no-op instead of throwing", () => {
		render(<Pusher />);

		expect(() => fireEvent.click(screen.getByRole("button", { name: "Push" }))).not.toThrow();
		expect(screen.queryAllByRole("status")).toHaveLength(0);
	});
});
