// The Primer brand mark, inlined so it inherits the live theme tokens
// (--text flips with the theme, --accent is Primer signal green in both).
// The monochrome /console/brand/logo-mono.svg resolves currentColor to pure
// black inside an <img>, which is why the logo ships as a component instead.
// Geometry matches public/brand/logo-dark.svg / logo-light.svg.
export interface BrandLogoProps {
  /** Rendered edge length in px. */
  size?: number;
  className?: string;
  /** Decorative (default): aria-hidden. False: role="img" + aria-label. */
  decorative?: boolean;
}

export function BrandLogo({
  size = 24,
  className,
  decorative = true,
}: BrandLogoProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 24 24"
      width={size}
      height={size}
      className={className}
      aria-hidden={decorative || undefined}
      role={decorative ? undefined : "img"}
      aria-label={decorative ? undefined : "Primer"}
    >
      {/* Outer diamond, faint. */}
      <polygon
        points="12,3 21,12 12,21 3,12"
        fill="var(--text)"
        fillOpacity={0.16}
      />
      {/* Top diamond, solid. */}
      <polygon points="12,3 16.5,7.5 12,12 7.5,7.5" fill="var(--text)" />
      {/* Right diamond, mid tone. */}
      <polygon
        points="16.5,7.5 21,12 16.5,16.5 12,12"
        fill="var(--text)"
        fillOpacity={0.42}
      />
      {/* Bottom diamond: the Primer signal-green accent. */}
      <polygon points="12,12 16.5,16.5 12,21 7.5,16.5" fill="var(--accent)" />
      {/* Left diamond, mid tone. */}
      <polygon
        points="7.5,7.5 12,12 7.5,16.5 3,12"
        fill="var(--text)"
        fillOpacity={0.42}
      />
    </svg>
  );
}
