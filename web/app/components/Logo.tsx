export function LogoMark({ className = "size-8" }: { className?: string }) {
  return (
    <svg viewBox="0 0 32 32" className={className} aria-hidden focusable="false">
      <rect width="32" height="32" rx="8" className="fill-ink" />
      <rect x="10" y="5" width="12" height="22" rx="2.5" fill="none" stroke="#ffd60a" strokeWidth="2" />
      <rect x="12" y="18" width="8" height="3" rx="1" fill="#ffd60a" />
    </svg>
  );
}
