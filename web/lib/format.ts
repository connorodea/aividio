export function formatDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return "—";
  if (seconds < 90) return `${Math.round(seconds)}s`;
  const m = seconds / 60;
  if (m < 90) return `${m.toFixed(1)}m`;
  return `${(m / 60).toFixed(1)}h`;
}

export function formatClock(ms: number): string {
  const total = Math.max(0, Math.round(ms / 1000));
  const m = Math.floor(total / 60);
  const s = total % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}

export function formatBytes(bytes: number | undefined): string {
  if (!bytes || bytes <= 0) return "—";
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

const rtf = new Intl.RelativeTimeFormat("en", { numeric: "auto" });

export function relativeTime(iso: string, now: number = Date.now()): string {
  const t = new Date(iso).getTime();
  if (!Number.isFinite(t)) return "";
  const diff = (t - now) / 1000;
  const abs = Math.abs(diff);
  if (abs < 45) return "just now";
  if (abs < 3600) return rtf.format(Math.round(diff / 60), "minute");
  if (abs < 86400) return rtf.format(Math.round(diff / 3600), "hour");
  if (abs < 86400 * 7) return rtf.format(Math.round(diff / 86400), "day");
  return new Date(iso).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
}

export function aspectLabel(width?: number, height?: number): string | null {
  if (!width || !height) return null;
  if (width === height) return "1:1";
  return width > height ? "16:9" : "9:16";
}

/** Shows the first 3 and last 4 characters only. */
export function maskKey(key: string): string {
  if (key.length <= 10) return "•".repeat(key.length);
  return `${key.slice(0, 3)}${"•".repeat(12)}${key.slice(-4)}`;
}

export interface LinkNavigationCheck {
  rawHref: string | null;
  targetAttr?: string | null;
  hasDownload?: boolean;
  defaultPrevented?: boolean;
  button?: number;
  metaKey?: boolean;
  ctrlKey?: boolean;
  shiftKey?: boolean;
  altKey?: boolean;
  origin: string;
  currentHref: string;
  committedPathname: string;
  currentSearch: string;
  inFlightPaths: ReadonlySet<string>;
}

/**
 * Classifies an internal `<Link>` click inside `AppShell` so duplicate
 * clicks to an already-in-flight or already-committed route are suppressed
 * before Next.js can dispatch overlapping unknown-route + same-page
 * `DeferredRsc` transitions on the same mounting `InnerLayoutRouter` fiber.
 */
export function resolveGuardedLinkNavigation(
  check: LinkNavigationCheck,
): { action: "ignore" } | { action: "suppress" } | { action: "track"; targetKey: string } {
  if (
    check.defaultPrevented ||
    (check.button ?? 0) !== 0 ||
    check.metaKey ||
    check.ctrlKey ||
    check.shiftKey ||
    check.altKey
  ) {
    return { action: "ignore" };
  }
  const rawHref = check.rawHref;
  if (!rawHref || rawHref.startsWith("#")) return { action: "ignore" };
  if ((check.targetAttr && check.targetAttr !== "_self") || check.hasDownload) {
    return { action: "ignore" };
  }

  let url: URL;
  try {
    url = new URL(rawHref, check.currentHref);
  } catch {
    return { action: "ignore" };
  }
  if (url.origin !== check.origin) return { action: "ignore" };

  const targetKey = `${url.pathname}${url.search}`;
  const currentKey = `${check.committedPathname}${check.currentSearch}`;
  if (url.hash && targetKey === currentKey) return { action: "ignore" };

  if (
    check.inFlightPaths.has(targetKey) ||
    (targetKey === currentKey && check.inFlightPaths.size === 0)
  ) {
    return { action: "suppress" };
  }

  return { action: "track", targetKey };
}
