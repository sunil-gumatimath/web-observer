"use client";

type LogoIconProps = {
  size?: number;
  className?: string;
};

function LogoIcon({ size = 28, className = "" }: LogoIconProps) {
  return (
    <span
      aria-hidden
      className={`inline-flex shrink-0 items-center justify-center ${className}`}
      style={{ width: size, height: size }}
    >
      <svg
        xmlns="http://www.w3.org/2000/svg"
        viewBox="0 0 32 32"
        width={size}
        height={size}
        fill="none"
        role="img"
        aria-label="Web Observer"
        className="h-full w-full"
      >
        {/* Top-left: baseline cell */}
        <rect x="4" y="4" width="10.5" height="10.5" fill="var(--fg)" />
        {/* Top-right: changed cell in Linear Indigo */}
        <rect x="17.5" y="4" width="10.5" height="10.5" fill="var(--primary-hover, #828fff)" />
        {/* Bottom-left: outlined cell */}
        <rect
          x="5.125"
          y="18.625"
          width="8.25"
          height="8.25"
          stroke="var(--fg)"
          strokeWidth="2.25"
        />
        {/* Bottom-right: subtle history cell */}
        <rect x="17.5" y="17.5" width="10.5" height="10.5" fill="var(--fg)" fillOpacity="0.25" />
      </svg>
    </span>
  );
}

type LogoProps = {
  compact?: boolean;
  iconSize?: number;
  className?: string;
  responsiveWordmark?: boolean;
};

export function Logo({
  compact = false,
  iconSize = 32,
  className = "",
  responsiveWordmark = false,
}: LogoProps) {
  return (
    <span
      className={`inline-flex items-center gap-2.5 ${className}`}
    >
      <LogoIcon size={iconSize} />
      {compact ? <span className="sr-only">Web Observer</span> : (
        <span
          translate="no"
          className={`inline-flex items-baseline gap-1.5 select-none ${
            responsiveWordmark ? "hidden sm:inline-flex" : ""
          }`}
          style={{
            fontFamily:
              'var(--font-display), "Linear Display", "SF Pro Display", Inter, -apple-system, sans-serif',
            letterSpacing: "-0.02em",
          }}
        >
          {responsiveWordmark ? <span className="sr-only sm:hidden">Web Observer</span> : null}
          <span className="text-[16px] font-[600] leading-none text-[var(--fg)]">
            web
          </span>
          <span
            className="text-[13px] font-mono leading-none text-[var(--ink-tertiary)]"
            aria-hidden
          >
            /
          </span>
          <span className="text-[16px] font-[400] leading-none text-[var(--ink-subtle)]">
            observer
          </span>
        </span>
      )}
    </span>
  );
}
