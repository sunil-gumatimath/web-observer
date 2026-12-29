"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { type ReactNode, useEffect, useRef, useState } from "react";
import { Logo } from "@/components/logo";
import { useSession } from "@/components/providers";
import { buttonClass, cn } from "@/components/ui";
import { ThemeToggle } from "@/components/theme-toggle";
import { NavClock } from "@/components/nav-clock";
import { api } from "@/lib/api";
import { config } from "@/lib/config";
import { fetchCached } from "@/lib/query-cache";
import { cacheKeys, prefetchRouteData } from "@/lib/route-prefetch";
import {
	getCachedMe,
	getStoredWorkspaceId,
	invalidateWorkspace,
	setStoredWorkspaceId,
} from "@/lib/workspace";

const nav = [
	{
		href: "/dashboard",
		label: "Overview",
		match: (p: string) => p === "/dashboard",
	},
	{
		href: "/monitors",
		label: "Monitors",
		match: (p: string) => p.startsWith("/monitors"),
	},
	{
		href: "/logs",
		label: "Logs",
		match: (p: string) => p.startsWith("/logs"),
	},
	{
		href: "/alerts",
		label: "Alerts",
		match: (p: string) => p.startsWith("/alerts"),
	},
	{
		href: "/import",
		label: "Import",
		match: (p: string) => p.startsWith("/import"),
	},
	{ href: "/docs", label: "Docs", match: (p: string) => p.startsWith("/docs") },
	{
		href: "/settings",
		label: "Settings",
		match: (p: string) => p.startsWith("/settings"),
	},
	{
		href: "/activity",
		label: "Activity",
		match: (p: string) => p.startsWith("/activity"),
	},
];

function HeaderLogo({ compact = false }: { compact?: boolean }) {
	return (
		<Link
			href="/dashboard"
			className="flex items-center gap-2.5 tracking-tight text-[var(--fg)]"
		>
			<Logo compact={compact} iconSize={32} />
		</Link>
	);
}

function AuthControls() {
	const router = useRouter();
	const { isLoaded, isSignedIn, githubOAuthEnabled, me, signOut } = useSession();
	const [menuOpen, setMenuOpen] = useState(false);
	const menuRef = useRef<HTMLDivElement | null>(null);

	useEffect(() => {
		if (!menuOpen) return;
		function onDocClick(e: MouseEvent) {
			if (menuRef.current && !menuRef.current.contains(e.target as Node)) {
				setMenuOpen(false);
			}
		}
		function onKey(e: KeyboardEvent) {
			if (e.key === "Escape") setMenuOpen(false);
		}
		document.addEventListener("mousedown", onDocClick);
		window.addEventListener("keydown", onKey);
		return () => {
			document.removeEventListener("mousedown", onDocClick);
			window.removeEventListener("keydown", onKey);
		};
	}, [menuOpen]);

	if (!isLoaded) {
		return (
			<span suppressHydrationWarning className="h-7 w-7 animate-pulse-soft rounded-full bg-[var(--surface-2)]" />
		);
	}

	if (config.devModeEnabled && !githubOAuthEnabled) {
		return (
			<span
				suppressHydrationWarning
				title="Dev mode — internal token auth"
				className="rounded-[8px] border border-[var(--hairline)] bg-[var(--surface-1)] px-2.5 py-1 text-xs font-medium text-[var(--muted)]"
			>
				Dev
			</span>
		);
	}

	if (!isSignedIn || !me) {
		return (
			<div className="flex items-center gap-2" suppressHydrationWarning>
				<Link
					href="/sign-in"
					className={buttonClass({ variant: "primary", size: "sm" })}
				>
					Sign in
				</Link>
			</div>
		);
	}

	const label = me.github_login ? `@${me.github_login}` : (me.email ?? "Account");
	const initial = (me.github_login ?? me.email ?? "U").charAt(0).toUpperCase();

	return (
		<div className="relative" ref={menuRef}>
			<button
				type="button"
				onClick={() => setMenuOpen((v) => !v)}
				aria-label="Account menu"
				aria-expanded={menuOpen}
				aria-haspopup="menu"
				className="inline-flex h-8 items-center gap-2 rounded-full border border-[var(--hairline)] bg-[var(--surface-1)] px-2 text-xs font-medium text-[var(--fg)] transition hover:bg-[var(--surface-2)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--ring-focus)]"
			>
				{me.avatar_url ? (
					// eslint-disable-next-line @next/next/no-img-element
					<img
						src={me.avatar_url}
						alt=""
						className="h-5 w-5 rounded-full object-cover"
					/>
				) : (
					<span className="inline-flex h-5 w-5 items-center justify-center rounded-full bg-[var(--surface-3)] text-[10px] font-semibold">
						{initial}
					</span>
				)}
				<span className="hidden max-w-[8rem] truncate sm:inline">{label}</span>
			</button>

			{menuOpen ? (
				<div
					role="menu"
					className="absolute right-0 mt-2 w-56 rounded-[10px] border border-[var(--hairline)] bg-[var(--surface-1)] p-2 shadow-lg"
				>
					<div className="border-b border-[var(--hairline)] px-2 pb-2 pt-1">
						<p className="truncate text-xs font-medium text-[var(--fg)]">{label}</p>
						{me.email ? (
							<p className="truncate text-[11px] text-[var(--ink-muted)]">{me.email}</p>
						) : null}
					</div>
					<button
						type="button"
						role="menuitem"
						onClick={async () => {
							setMenuOpen(false);
							await signOut();
							router.push("/sign-in");
						}}
						className="mt-1 flex w-full items-center rounded-[6px] px-2 py-1.5 text-left text-xs text-[var(--fg)] transition hover:bg-[var(--surface-2)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--ring-focus)]"
					>
						Sign out
					</button>
				</div>
			) : null}
		</div>
	);
}

/** Workspace switcher — switch between workspaces you belong to. */
function WorkspaceSwitcher({ className }: { className?: string }) {
	const [workspaces, setWorkspaces] = useState<Array<{ id: string; name: string }> | null>(null);
	const [current, setCurrent] = useState("");
	const { isLoaded, isSignedIn, githubOAuthEnabled } = useSession();

	useEffect(() => {
		if (!isLoaded || !isSignedIn) return;
		if (config.devModeEnabled && !githubOAuthEnabled) return;
		getCachedMe()
			.then((me) => {
				setWorkspaces(me.workspaces);
				let preferred: string | null = null;
				if (typeof window !== "undefined") {
					try {
						preferred = localStorage.getItem("web_observer_workspace_id");
					} catch {
						preferred = null;
					}
				}
				const first = me.workspaces[0]?.id ?? "";
				setCurrent(me.workspaces.some((w) => w.id === preferred) ? String(preferred) : first);
			})
			.catch(() => setWorkspaces(null));
	}, [isLoaded, isSignedIn, githubOAuthEnabled]);

	if (!workspaces || workspaces.length <= 1) return null;

	return (
		<select
			aria-label="Switch workspace"
			value={current}
			className={cn(
				"rounded-[8px] border border-[var(--hairline)] bg-[var(--surface-1)] px-2 py-1 text-xs text-[var(--fg)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--ring-focus)]",
				className ?? "hidden max-w-[10rem] sm:block",
			)}
			onChange={(e) => {
				const id = e.target.value;
				setCurrent(id);
				invalidateWorkspace();
				setStoredWorkspaceId(id);
				// Full reload is deliberate: workspace-scoped client caches
				// must be rebuilt from scratch after a switch.
				// eslint-disable-next-line @next/next/no-location-assign-relative-destination
				window.location.href = "/dashboard";
			}}
		>
			{workspaces.map((w) => (
				<option key={w.id} value={w.id}>
					{w.name}
				</option>
			))}
		</select>
	);
}

export function AppShell({ children }: { children: ReactNode }) {
	const pathname = usePathname() || "";
	const { isLoaded, isSignedIn } = useSession();
	const [open, setOpen] = useState(false);
	const [canViewActivity, setCanViewActivity] = useState(false);

	useEffect(() => {
		if (!isLoaded || !isSignedIn) {
			return;
		}
		let cancelled = false;
		async function checkActivityAccess() {
			try {
				const me = await getCachedMe();
				if (me.is_internal) {
					if (!cancelled) setCanViewActivity(true);
					return;
				}
				const stored = getStoredWorkspaceId();
				const workspaceId =
					stored && me.workspaces.some((w) => w.id === stored)
						? stored
						: me.workspaces[0]?.id;
				if (!workspaceId || !me.id) {
					if (!cancelled) setCanViewActivity(false);
					return;
				}
				const members = await fetchCached(
					cacheKeys.members(workspaceId),
					() => api.listMembers(workspaceId),
					{ maxAgeMs: 30_000 },
				);
				const role = members.find((member) => member.user_id === me.id)?.role;
				if (!cancelled) setCanViewActivity(role === "owner" || role === "admin");
			} catch {
				if (!cancelled) setCanViewActivity(false);
			}
		}
		void checkActivityAccess();
		const onStorage = (e: StorageEvent) => {
			if (e.key === "web_observer_workspace_id" || e.key === null) {
				void checkActivityAccess();
			}
		};
		window.addEventListener("storage", onStorage);
		return () => {
			cancelled = true;
			window.removeEventListener("storage", onStorage);
		};
	}, [isLoaded, isSignedIn, pathname]);

	const visibleNav = nav.filter(
		(item) => item.href !== "/activity" || (isSignedIn && canViewActivity),
	);


	// Close the mobile menu on route change and on Escape.
	useEffect(() => {
		const close = window.setTimeout(() => setOpen(false), 0);
		return () => window.clearTimeout(close);
	}, [pathname]);
	useEffect(() => {
		if (!open) return;
		function onKey(e: KeyboardEvent) {
			if (e.key === "Escape") setOpen(false);
		}
		window.addEventListener("keydown", onKey);
		return () => window.removeEventListener("keydown", onKey);
	}, [open]);

	return (
		<div className="min-h-screen bg-[var(--bg)] text-[var(--fg)]" suppressHydrationWarning>
			<header
				className="sticky top-0 z-40 h-14 border-b border-[var(--hairline)] bg-[var(--bg)]/90 backdrop-blur-md"
				suppressHydrationWarning
			>
				<div className="mx-auto flex h-full max-w-6xl items-center justify-between gap-4 px-4" suppressHydrationWarning>
					<div className="flex items-center gap-4" suppressHydrationWarning>
						<HeaderLogo />
						<nav aria-label="Primary" className="hidden items-center gap-1 lg:flex" suppressHydrationWarning>
							{visibleNav.map((item) => {
								const active = item.match(pathname);
								return (
									<Link
										key={item.href}
										href={item.href}
										aria-current={active ? "page" : undefined}
										onMouseEnter={() => prefetchRouteData(item.href)}
										onFocus={() => prefetchRouteData(item.href)}
										className={cn("nav-link", active && "nav-link-active")}
									>
										{item.label}
									</Link>
								);
							})}
						</nav>
					</div>

					<div className="flex items-center gap-2 sm:gap-2.5" suppressHydrationWarning>
						<WorkspaceSwitcher />
						<NavClock className="hidden lg:inline-flex px-1" />
						<ThemeToggle />
						<div className="hidden items-center border-l border-[var(--hairline)] pl-2.5 sm:flex" suppressHydrationWarning>
							<AuthControls />
						</div>
						<button
							type="button"
							className="inline-flex h-8 w-8 items-center justify-center rounded-[8px] border border-[var(--hairline)] bg-[var(--surface-1)] text-[var(--muted)] transition hover:text-[var(--fg)] hover:bg-[var(--surface-2)] active:bg-[var(--surface-3)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--ring-focus)] lg:hidden"
							onClick={() => setOpen((v) => !v)}
							aria-label="Toggle menu"
							aria-expanded={open}
							aria-controls="mobile-nav"
						>
							{open ? (
								<svg
									className="h-4 w-4"
									fill="none"
									viewBox="0 0 24 24"
									stroke="currentColor"
									strokeWidth={1.75}
									aria-hidden="true"
								>
									<path
										strokeLinecap="round"
										strokeLinejoin="round"
										d="M6 18 18 6M6 6l12 12"
									/>
								</svg>
							) : (
								<svg
									className="h-4 w-4"
									fill="none"
									viewBox="0 0 24 24"
									stroke="currentColor"
									strokeWidth={1.75}
									aria-hidden="true"
								>
									<path
										strokeLinecap="round"
										strokeLinejoin="round"
										d="M3.75 6.75h16.5M3.75 12h16.5m-16.5 5.25h16.5"
									/>
								</svg>
							)}
						</button>
					</div>
				</div>

				{open ? (
					<div
						id="mobile-nav"
						className="overscroll-contain border-b border-[var(--hairline)] bg-[var(--surface-1)] px-4 py-3 lg:hidden"
						suppressHydrationWarning
					>
						<nav aria-label="Mobile navigation" className="flex flex-col gap-1" suppressHydrationWarning>
							{visibleNav.map((item) => {
								const active = item.match(pathname);
								return (
									<Link
										key={item.href}
										href={item.href}
										aria-current={active ? "page" : undefined}
										onClick={() => setOpen(false)}
										className={cn(
											"nav-link flex min-h-[36px] items-center px-3",
											active && "nav-link-active",
										)}
									>
										{item.label}
									</Link>
								);
							})}
						</nav>
						<div className="mt-3 flex flex-col gap-2 border-t border-[var(--hairline)] pt-3 sm:hidden" suppressHydrationWarning>
							<WorkspaceSwitcher className="block w-full max-w-none" />
							<AuthControls />
						</div>
					</div>
				) : null}
			</header>

			<main
				id="main-content"
				className="mx-auto max-w-6xl px-4 py-8"
				suppressHydrationWarning
			>
				{children}
			</main>
		</div>
	);
}
