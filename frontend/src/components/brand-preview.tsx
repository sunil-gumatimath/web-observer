"use client";

import { useEffect, useMemo, useRef, useState } from "react";

function BrandCoverImageInner({
  sources,
  alt,
  title,
  hostname,
  onError,
  imageClassName = "",
  compact = false,
}: {
  sources: string[];
  alt: string;
  title?: string | null;
  hostname?: string;
  onError?: () => void;
  imageClassName?: string;
  compact?: boolean;
}) {
  const [errStep, setErrStep] = useState(0);
  const activeSrc = errStep < sources.length ? sources[errStep]! : null;

  return (
    <>
      {activeSrc ? (
        <img
          src={activeSrc}
          alt={alt}
          onError={() => {
            setErrStep((s) => s + 1);
            onError?.();
          }}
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

/**
 * WebDog-style cover banner for a monitor's web or brand preview.
 *
 * Accepts either a single `src` or prioritized `sources` that cascade on load
 * failure before falling back to a subtle gradient brand card.
 */
export function BrandCoverImage({
  src,
  sources,
  alt,
  title,
  hostname,
  onError,
  imageClassName = "",
  compact = false,
}: {
  src?: string | null;
  sources?: Array<string | null | undefined>;
  alt: string;
  title?: string | null;
  hostname?: string;
  onError?: () => void;
  imageClassName?: string;
  compact?: boolean;
}) {
  const sourceKey = [src, ...(sources ?? [])].filter(Boolean).join("|");
  const validSources = useMemo(() => {
    const seen = new Set<string>();
    const out: string[] = [];
    for (const candidate of [src, ...(sources ?? [])]) {
      if (candidate && !seen.has(candidate)) {
        seen.add(candidate);
        out.push(candidate);
      }
    }
    return out;
  }, [sourceKey]); // eslint-disable-line react-hooks/exhaustive-deps

  return (
    <BrandCoverImageInner
      key={validSources.join("|")}
      sources={validSources}
      alt={alt}
      title={title}
      hostname={hostname}
      onError={onError}
      imageClassName={imageClassName}
      compact={compact}
    />
  );
}

/**
 * Expandable website description matching WebDog AI's "View more" pattern,
 * driven by actual rendered line-clamp overflow at the current width.
 */
export function ExpandableDescription({
  text,
  className = "",
}: {
  text: string;
  className?: string;
}) {
  const [expanded, setExpanded] = useState(false);
  const [overflows, setOverflows] = useState(false);
  const textRef = useRef<HTMLParagraphElement | null>(null);

  useEffect(() => {
    const el = textRef.current;
    if (!el || expanded) return;
    const measure = () => {
      setOverflows(el.scrollHeight > el.clientHeight + 1);
    };
    const frame = window.requestAnimationFrame(measure);
    if (typeof ResizeObserver === "undefined") {
      return () => window.cancelAnimationFrame(frame);
    }
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => {
      window.cancelAnimationFrame(frame);
      observer.disconnect();
    };
  }, [text, expanded]);

  return (
    <div className={className}>
      <p
        ref={textRef}
        className={`text-xs sm:text-sm leading-relaxed text-[var(--ink-muted)] ${
          !expanded ? "line-clamp-2" : ""
        }`}
      >
        {text}
      </p>
      {expanded || overflows ? (
        <button
          type="button"
          aria-expanded={expanded}
          onClick={() => setExpanded((v) => !v)}
          className="mt-1 rounded text-xs font-medium text-[var(--primary)] hover:opacity-80 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--ring-focus)]"
        >
          {expanded ? "Show less" : "View more"}
        </button>
      ) : null}
    </div>
  );
}
