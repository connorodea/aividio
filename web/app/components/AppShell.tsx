"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useRef, useState, type MouseEvent, type ReactNode } from "react";
import { resolveGuardedLinkNavigation } from "@/lib/format";
import { Icon, type IconName } from "./Icon";
import { LogoMark } from "./Logo";
import { ThemeToggle } from "./ThemeToggle";

const NAV: { href: string; label: string; icon: IconName }[] = [
  { href: "/", label: "Create", icon: "create" },
  { href: "/templates/from-url", label: "Style URL", icon: "spark" },
  { href: "/agent", label: "Agent", icon: "spark" },
  { href: "/library", label: "Library", icon: "library" },
  { href: "/clips", label: "Clips", icon: "film" },
  { href: "/stats", label: "Stats", icon: "stats" },
  { href: "/settings", label: "Settings", icon: "settings" },
];

function isActive(pathname: string, href: string): boolean {
  if (href === "/") return pathname === "/";
  return pathname === href || pathname.startsWith(`${href}/`);
}

/**
 * Human-readable label for the breadcrumb. Prefers the matching NAV label;
 * otherwise derives one from the first path segment only when it reads like
 * a word, so nested resource IDs are never shown.
 */
function breadcrumbLabel(current: string): string | null {
  const match = NAV.find((item) => isActive(current, item.href));
  if (match) return match.label;
  const segment = current.split("/").filter(Boolean)[0] ?? "";
  if (!/^[a-z]+(?:[-_][a-z]+)*$/i.test(segment)) return null;
  const words = segment.replace(/[-_]+/g, " ").toLowerCase();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

export function AppShell({ keyHint, children }: { keyHint: string; children: ReactNode }) {
  const pathname = usePathname();
  const menuButton = useRef<HTMLButtonElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  const sidebar = useRef<HTMLElement>(null);
  // The menu belongs to the page it was opened on, so navigating closes it.
  const [openOn, setOpenOn] = useState<string | null>(null);
  const [previousPathname, setPreviousPathname] = useState(pathname);
  if (pathname !== previousPathname) {
    setPreviousPathname(pathname);
    setOpenOn(null);
  }
  const open = openOn === pathname;
  const setOpen = (value: boolean) => setOpenOn(value ? pathname : null);
  const inFlightPathsRef = useRef<Set<string>>(new Set());

  useEffect(() => {
    inFlightPathsRef.current.clear();
  }, [pathname]);

  useEffect(() => {
    if (!open) return;
    const desktop = window.matchMedia("(min-width: 64rem)");
    if (desktop.matches) return;
    closeButton.current?.focus();
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        setOpenOn(null);
        requestAnimationFrame(() => menuButton.current?.focus());
      }
      if (event.key !== "Tab") return;
      const items = sidebar.current?.querySelectorAll<HTMLElement>("a[href], button:not([disabled])");
      if (!items?.length) return;
      const first = items[0];
      const last = items[items.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };
    const onResize = () => {
      if (desktop.matches) {
        setOpenOn(null);
        sidebar.current?.querySelector<HTMLAnchorElement>('a[aria-current="page"]')?.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    desktop.addEventListener("change", onResize);
    return () => {
      window.removeEventListener("keydown", onKey);
      desktop.removeEventListener("change", onResize);
    };
  }, [open]);

  const handleClickCapture = (e: MouseEvent<HTMLDivElement>) => {
    if (typeof window === "undefined") return;
    const target = e.target as Element | null;
    const anchor = target?.closest?.("a[href]") as HTMLAnchorElement | null;
    if (!anchor) return;

    const decision = resolveGuardedLinkNavigation({
      rawHref: anchor.getAttribute("href"),
      targetAttr: anchor.target,
      hasDownload: anchor.hasAttribute("download"),
      defaultPrevented: e.defaultPrevented,
      button: e.button,
      metaKey: e.metaKey,
      ctrlKey: e.ctrlKey,
      shiftKey: e.shiftKey,
      altKey: e.altKey,
      origin: window.location.origin,
      currentHref: window.location.href,
      committedPathname: pathname,
      currentSearch: window.location.search,
      inFlightPaths: inFlightPathsRef.current,
    });

    if (decision.action === "suppress") {
      e.preventDefault();
      if (open && sidebar.current?.contains(anchor)) {
        requestAnimationFrame(() => menuButton.current?.focus());
      }
      setOpenOn(null);
      return;
    }
    if (decision.action === "track") {
      const { targetKey } = decision;
      inFlightPathsRef.current.add(targetKey);
      window.setTimeout(() => {
        inFlightPathsRef.current.delete(targetKey);
      }, 2000);
    }
  };

  // Job pages belong to the library.
  const current = pathname.startsWith("/jobs/") ? "/library" : pathname;
  const currentLabel = breadcrumbLabel(current);

  return (
    <div
      className="relative min-h-dvh bg-canvas lg:grid lg:grid-cols-[13rem_minmax(0,1fr)]"
      onClickCapture={handleClickCapture}
    >
      <a
        inert={open ? true : undefined}
        href="#main"
        className="sr-only z-[60] rounded-md bg-accent px-4 py-2 text-xs font-semibold uppercase tracking-wider text-on-accent shadow-lg focus:not-sr-only focus:fixed focus:left-4 focus:top-4 focus:ring-2 focus:ring-ring"
      >
        Skip to content
      </a>

      {open ? (
        <div
          aria-hidden
          className="fixed inset-0 z-40 bg-scrim/80 transition-opacity lg:hidden"
          onClick={() => {
            setOpen(false);
            requestAnimationFrame(() => menuButton.current?.focus());
          }}
        />
      ) : null}

      {/* Studio Vertical Tool Sidebar */}
      <aside
        ref={sidebar}
        id="sidebar"
        role={open ? "dialog" : undefined}
        aria-modal={open ? true : undefined}
        aria-label="Main"
        className={`fixed inset-y-0 left-0 z-50 flex w-64 max-w-[calc(100%_-_2rem)] flex-col border-r border-line bg-canvas transition-transform duration-200 ease-out motion-reduce:transition-none lg:relative lg:inset-auto lg:w-auto lg:max-w-none lg:translate-x-0 lg:border-r-0 ${
          open ? "translate-x-0 shadow-2xl" : "max-lg:invisible max-lg:-translate-x-full"
        }`}
      >
        <div className="flex h-full flex-col overflow-y-auto lg:sticky lg:top-0 lg:h-dvh">
          {/* Header branding */}
          <div className="flex h-16 shrink-0 items-center justify-between px-3 lg:px-4">
            <Link
              href="/"
              onClick={() => {
                if (open) {
                  setOpen(false);
                  if (pathname === "/") requestAnimationFrame(() => menuButton.current?.focus());
                }
              }}
              className="flex min-h-11 items-center gap-2.5 rounded-lg px-2 text-ink transition-colors hover:bg-raised"
            >
              <LogoMark className="size-6 shrink-0" />
              <span className="font-display text-sm font-semibold tracking-tight">Video Studio</span>
            </Link>

            <button
              type="button"
              ref={closeButton}
              onClick={() => {
                setOpen(false);
                requestAnimationFrame(() => menuButton.current?.focus());
              }}
              aria-label="Close menu"
              className="inline-flex size-11 items-center justify-center rounded-lg text-muted transition-colors hover:bg-raised hover:text-ink lg:hidden"
            >
              <Icon name="close" className="size-4" />
            </button>
          </div>

          {/* Navigation Tools */}
          <nav aria-label="Studio tools" className="flex-1 px-3 pt-1 pb-4">
            <ul className="space-y-0.5">
              {NAV.map((item) => {
                const active = isActive(current, item.href);
                return (
                  <li key={item.href}>
                    <Link
                      href={item.href}
                      onClick={() => {
                        if (open) {
                          setOpen(false);
                          if (item.href === pathname) requestAnimationFrame(() => menuButton.current?.focus());
                        }
                      }}
                      aria-current={active ? "page" : undefined}
                      className={`flex min-h-11 items-center gap-2.5 rounded-lg border px-2.5 text-sm transition-colors lg:min-h-9 lg:text-[13px] ${
                        active
                          ? "border-line bg-surface font-semibold text-ink shadow-xs"
                          : "border-transparent font-medium text-muted hover:bg-raised hover:text-ink"
                      }`}
                    >
                      <Icon name={item.icon} className={`size-4 shrink-0 ${active ? "text-accent" : ""}`} />
                      <span>{item.label}</span>
                    </Link>
                  </li>
                );
              })}
            </ul>
          </nav>

          {/* Footer: Workspace Key & Session Actions */}
          <div className="shrink-0 px-3 py-3">
            <div className="flex items-center justify-between gap-2 border-t border-line pt-2 pl-2">
              <div className="flex min-w-0 items-center gap-2.5">
                <span className="flex size-7 shrink-0 items-center justify-center rounded-md bg-raised text-muted">
                  <Icon name="key" className="size-3.5" />
                </span>
                <div className="min-w-0">
                  <p className="truncate text-xs font-semibold text-ink leading-tight">Workspace</p>
                  <p className="truncate font-mono text-[10px] text-muted" title="API key in use">
                    {keyHint}
                  </p>
                </div>
              </div>
              <form action="/logout" method="post">
                <button
                  type="submit"
                  aria-label="Log out"
                  title="Log out"
                  className="inline-flex size-11 items-center justify-center rounded-lg text-muted transition-colors hover:bg-raised hover:text-ink lg:size-9"
                >
                  <Icon name="logout" className="size-3.5" />
                </button>
              </form>
            </div>
          </div>
        </div>
      </aside>

      {/* Main Studio Viewport Area */}
      <div
        className="flex min-h-dvh min-w-0 flex-col bg-surface lg:m-3 lg:ml-0 lg:min-h-[calc(100dvh_-_1.5rem)] lg:rounded-xl lg:border lg:border-line lg:shadow-xs"
        inert={open ? true : undefined}
      >
        {/* Studio Top Control Bar */}
        <header className="sticky top-0 z-30 flex h-14 items-center justify-between gap-3 border-b border-line bg-surface/95 px-4 backdrop-blur-sm sm:px-6 lg:top-3 lg:rounded-t-xl lg:px-7">
          <div className="flex items-center gap-3">
            <button
              type="button"
              ref={menuButton}
              onClick={() => setOpen(true)}
              aria-label="Open menu"
              aria-expanded={open}
              aria-controls="sidebar"
              className="inline-flex size-11 items-center justify-center rounded-lg text-muted transition-colors hover:bg-raised hover:text-ink lg:hidden"
            >
              <Icon name="menu" className="size-4" />
            </button>
            <Link href="/" className="flex items-center gap-2 lg:hidden">
              <LogoMark className="size-5.5" />
              <span className="font-display text-sm font-bold text-ink">Video Studio</span>
            </Link>

            {/* Desktop breadcrumb */}
            <div className="hidden min-w-0 items-center gap-2.5 text-[13px] lg:flex">
              <span className="text-muted">
                Video Studio
              </span>
              {currentLabel ? (
                <>
                  <span aria-hidden className="text-faint text-xs">
                    /
                  </span>
                  <span className="font-medium text-ink">
                    {currentLabel}
                  </span>
                </>
              ) : null}
            </div>
          </div>

          <div className="flex items-center gap-2">
            <ThemeToggle />

            <Link
              href="/settings"
              aria-label="Account settings"
              className="inline-flex size-11 items-center justify-center rounded-lg text-muted transition-colors hover:bg-raised hover:text-ink lg:size-9"
            >
              <Icon name="settings" className="size-4" />
            </Link>
          </div>
        </header>

        {/* Studio Content Viewport */}
        <main id="main" className="mx-auto w-full max-w-[1360px] flex-1 px-4 py-6 sm:px-6 lg:px-7 lg:py-7">
          {children}
        </main>
      </div>
    </div>
  );
}
