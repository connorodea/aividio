/** `onDark` forces a white tile for use on the always-black auth panel, whatever the page theme. */
export function LogoMark({ className = "size-8", onDark = false }: { className?: string; onDark?: boolean }) {
  return (
    <svg viewBox="0 0 32 32" className={className} aria-hidden focusable="false">
      <rect width="32" height="32" rx="8" className={onDark ? "fill-white" : "fill-ink"} />
      <rect x="10" y="5" width="12" height="22" rx="2.5" fill="none" className={onDark ? "stroke-black" : "stroke-canvas"} strokeWidth="2" />
      <rect x="12" y="18" width="8" height="3" rx="1" className={onDark ? "fill-black" : "fill-canvas"} />
    </svg>
  );
}
