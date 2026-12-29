// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const themeState = vi.hoisted(() => ({
	theme: "light" as string | undefined,
	setTheme: vi.fn((next: string) => {
		themeState.theme = next;
	}),
}));

vi.mock("next-themes", () => ({
	useTheme: () => ({ theme: themeState.theme, setTheme: themeState.setTheme }),
}));

const { ThemeToggle } = await import("./theme-toggle");

beforeEach(() => {
	themeState.theme = "light";
	themeState.setTheme.mockClear();
});

afterEach(cleanup);

describe("ThemeToggle", () => {
	it("advances light → dark → system → light", () => {
		const { rerender } = render(<ThemeToggle />);

		const button = screen.getByRole("button", { name: "Toggle color theme" });
		expect(button.getAttribute("title")).toBe("Light mode — click for dark");

		fireEvent.click(button);
		expect(themeState.setTheme).toHaveBeenLastCalledWith("dark");

		themeState.theme = "dark";
		rerender(<ThemeToggle />);
		expect(screen.getByRole("button", { name: "Toggle color theme" }).getAttribute("title")).toBe(
			"Dark mode — click for system",
		);
		fireEvent.click(screen.getByRole("button", { name: "Toggle color theme" }));
		expect(themeState.setTheme).toHaveBeenLastCalledWith("system");

		themeState.theme = "system";
		rerender(<ThemeToggle />);
		expect(screen.getByRole("button", { name: "Toggle color theme" }).getAttribute("title")).toBe(
			"Following system theme — click for light",
		);
		fireEvent.click(screen.getByRole("button", { name: "Toggle color theme" }));
		expect(themeState.setTheme).toHaveBeenLastCalledWith("light");
	});

	it("treats an unresolved theme as system until mounted", () => {
		themeState.theme = undefined;
		render(<ThemeToggle />);

		const button = screen.getByRole("button", { name: "Toggle color theme" });
		expect(button.getAttribute("title")).toBe("Following system theme — click for light");
		fireEvent.click(button);
		expect(themeState.setTheme).toHaveBeenCalledWith("light");
	});
});
