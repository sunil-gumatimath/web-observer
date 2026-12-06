"use client";

import { SignUp } from "@clerk/nextjs";
import { useSyncExternalStore } from "react";
import { useTheme } from "next-themes";
import Link from "next/link";
import { Logo } from "@/components/logo";
import { clerkAppearance } from "@/lib/clerk-appearance";
import { config } from "@/lib/config";

export default function SignUpPage() {
	const { resolvedTheme } = useTheme();
	const mounted = useSyncExternalStore(
		() => () => undefined,
		() => true,
		() => false,
	);
	const isDark = mounted && resolvedTheme === "dark";

	// No Clerk key configured (dev internal-token mode, or unconfigured prod):
	// there is no hosted sign-up to render without a ClerkProvider.
	if (!config.clerkEnabled) {
		return (
			<main id="main-content" className="relative flex min-h-screen flex-col items-center justify-center gap-6 overflow-hidden px-4 py-12 text-center">
				<div className="pointer-events-none absolute inset-0 hero-grid" />
				<div className="relative z-10">
					<h1 className="font-display text-2xl text-balance text-[var(--fg)]">Sign-up is disabled</h1>
					<p className="mx-auto mt-2 max-w-sm text-sm text-[var(--muted)]">
						{config.devModeEnabled
							? "This environment runs without Clerk (dev internal-token auth). Head straight to the dashboard."
							: "Clerk authentication is not configured in this environment (missing NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY)."}
					</p>
					{config.devModeEnabled ? (
						<Link
							href="/dashboard"
							className="btn-linear btn-linear-primary mt-6"
						>
							Go to dashboard
						</Link>
					) : (
						<Link
							href="/"
							className="btn-linear btn-linear-secondary mt-6"
						>
							Back home
						</Link>
					)}
				</div>
			</main>
		);
	}

	return (
		<main id="main-content" className="relative flex min-h-screen flex-col items-center justify-center gap-8 overflow-hidden px-4 py-12">
			<div className="pointer-events-none absolute inset-0 hero-grid" />
			<div className="relative z-10 text-center">
				<Link
					href="/"
					className="inline-flex items-center gap-2.5 tracking-tight text-[var(--fg)]"
				>
					<Logo iconSize={36} />
				</Link>
				<h1 className="mt-4 font-display text-2xl text-balance text-[var(--fg)]">
					Create your account
				</h1>
				<p className="mt-1 text-sm text-[var(--muted)]">Start monitoring pages in a few minutes</p>
			</div>
			<div className="relative z-10 w-full max-w-md">
				<SignUp
					routing="path"
					path="/sign-up"
					signInUrl="/sign-in"
					fallbackRedirectUrl="/dashboard"
					forceRedirectUrl="/dashboard"
					appearance={clerkAppearance(isDark)}
				/>
			</div>
		</main>
	);
}
