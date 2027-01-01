/**
 * The WhyGraph mark on its tile: a question mark drawn as a path through graph
 * nodes. The source files are in `docs/assets/brand`; this is the small version,
 * without the background graph. Decorative, so the name or an `aria-label`
 * stands beside it.
 */
export function BrandMark() {
  return (
    <span
      aria-hidden
      className="flex size-[22px] shrink-0 items-center justify-center rounded-md bg-primary p-0.5 text-primary-foreground"
    >
      <svg viewBox="0 0 96 96" className="size-full">
        <path
          d="M15.96 32.5 L48 14 L80.04 32.5 L48 51"
          fill="none"
          stroke="currentColor"
          strokeWidth="8.5"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
        <circle cx="15.96" cy="32.5" r="10.5" fill="currentColor" />
        <circle cx="48" cy="14" r="10.5" fill="currentColor" />
        <circle cx="80.04" cy="32.5" r="10.5" fill="currentColor" />
        <circle cx="48" cy="51" r="10.5" fill="currentColor" />
        <circle cx="48" cy="81" r="12.5" fill="currentColor" />
      </svg>
    </span>
  );
}
