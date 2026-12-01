"use client";

import { useState } from "react";

/**
 * WebDog-style cover banner for a monitor's web or brand preview.
 *
 * Renders the cover image (`object-cover object-top`) with a smooth bottom fade
 * into `--surface-1` so an overlapping `BrandLogo` blends cleanly into the card.
 * When no image is available yet, renders a subtle gradient brand card.
 */
export function BrandCoverImage({
  src,
  alt,
  title,
  hostname,
  onError,
  imageClassName = "",
  compact = false,
}: {
  src: string | null;
  alt: string;
  title?: string | null;
  hostname?: string;
  onError?: () => void;
  imageClassName?: string;
  compact?: boolean;
}) {
  return (
    <>
      {src ? (
        <img
          src={src}
          alt={alt}
          onError={onError}
          loading={compact ? "lazy" : undefined}
          referrerPolicy="no-referrer"
          className={`absolute inset-0 size-full object-cover object-top ${imageClassName}`}
        />
      ) : (
        <div
          className={`absolute inset-0 flex items-center bg-[linear-gradient(135deg,color-mix(in_srgb,var(--primary)_22%,var(--surface-2)),color-mix(in_srgb,var(--primary)_8%,var(--surface-1)))] ${compact ? "px-5" : "px-6"}`}
        >
          <div
            className="pointer-events-none absolute inset-0 opacity-20"
            style={{
              backgroundImage:
                "radial-gradient(circle at 1px 1px, currentColor 1px, transparent 0)",
              backgroundSize: "22px 22px",
            }}
          />
          {!compact && (title || hostname) ? (
            <div className="relative z-10 min-w-0">
              {title ? (
                <p className="truncate text-xl font-semibold tracking-tight text-[var(--fg)] sm:text-2xl">
                  {title}
                </p>
              ) : null}
              {hostname ? (
                <p className="mt-1 truncate font-mono text-xs text-[var(--ink-subtle)] sm:text-sm">
                  {hostname}
                </p>
              ) : null}
            </div>
          ) : null}
        </div>
      )}
      <div
        className={`pointer-events-none absolute inset-x-0 bottom-0 bg-gradient-to-t from-[var(--surface-1)] via-[var(--surface-1)]/50 to-transparent ${compact ? "h-1/2" : "h-20"}`}
        aria-hidden
      />
    </>
  );
}

const COLLAPSE_THRESHOLD = 180;

/**
 * Expandable website description matching WebDog AI's "View more" pattern.
 */
export function ExpandableDescription({
  text,
  className = "",
}: {
  text: string;
  className?: string;
}) {
  const [expanded, setExpanded] = useState(false);
  const long = text.trim().length > COLLAPSE_THRESHOLD;

  return (
    <div className={className}>
      <p
        className={`text-xs sm:text-sm leading-relaxed text-[var(--ink-muted)] ${
          !expanded && long ? "line-clamp-2" : ""
        }`}
      >
        {text}
      </p>
      {long ? (
        <button
          type="button"
          onClick={() => setExpanded((v) => !v)}
          className="mt-1 text-xs font-medium text-[var(--primary)] hover:opacity-80"
        >
          {expanded ? "Show less" : "View more"}
        </button>
      ) : null}
    </div>
  );
}
