"use client";

import { useEffect } from "react";
import Link from "next/link";
import "./globals.css";

export default function GlobalError({
  error,
  reset,
}: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  useEffect(() => {
    console.error(error);
  }, [error]);

  return (
    <html lang="en">
      <body className="min-h-screen bg-[#010102] text-[#f7f8f8] antialiased">
        <main id="main-content" className="relative flex min-h-screen flex-col items-center justify-center gap-6 overflow-hidden px-4 py-12 text-center">
          <div className="relative z-10">
            <p className="eyebrow">Something went wrong</p>
            <h1 className="mt-2 font-display text-3xl text-balance text-[#f7f8f8]">
              Application error
            </h1>
            <p className="mx-auto mt-2 max-w-md text-sm text-[#8a8f98]">
              An unexpected error occurred. You can retry or return to the home page.
            </p>
            <div className="mt-6 flex flex-wrap items-center justify-center gap-3">
              <button
                type="button"
                onClick={reset}
                className="btn-linear btn-linear-primary"
              >
                Try again
              </button>
              <Link
                href="/"
                className="btn-linear btn-linear-secondary"
              >
                Back home
              </Link>
            </div>
          </div>
        </main>
      </body>
    </html>
  );
}
