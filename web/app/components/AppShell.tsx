"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useState, type ReactNode } from "react";
import { Icon, type IconName } from "./Icon";
import { LogoMark } from "./Logo";
import { ThemeToggle } from "./ThemeToggle";

const NAV: { href: string; label: string; icon: IconName }[] = [
  { href: "/", label: "Create", icon: "create" },
  { href: "/agent", label: "Agent", icon: "spark" },
  { href: "/library", label: "Library", icon: "library" },
  { href: "/stats", label: "Stats", icon: "stats" },
  { href: "/settings", label: "Settings", icon: "settings" },
];

function isActive(pathname: string, href: string): boolean {
  if (href === "/") return pathname === "/";
  return pathname === href || pathname.startsWith(`${href}/`);
}

export function AppShell({ keyHint, children }: { keyHint: string; children: ReactNode }) {
  const pathname = usePathname();
  // The menu belongs to the page it was opened on, so navigating closes it.
  const [openOn, setOpenOn] = useState<string | null>(null);
  const open = openOn === pathname;
  const setOpen = (value: boolean) => setOpenOn(value ? pathname : null);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && setOpenOn(null);
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open]);

  // Job pages belong to the library.
  const current = pathname.startsWith("/jobs/") ? "/library" : pathname;

  return (
    <div className="min-h-dvh lg:grid lg:grid-cols-[16rem_minmax(0,1fr)]">
      <a
        href="#main"
        className="sr-only z-50 rounded-lg bg-accent px-4 py-2 font-medium text-on-accent focus:not-sr-only focus:fixed focus:left-4 focus:top-4"
      >
        Skip to content
      </a>

      {open ? (
        <div aria-hidden className="fixed inset-0 z-30 bg-scrim lg:hidden" onClick={() => setOpen(false)} />
      ) : null}

      <aside
        id="sidebar"
        aria-label="Main"
        className={`fixed inset-y-0 left-0 z-40 w-64 border-r border-line bg-surface transition-transform duration-200 lg:relative lg:inset-auto lg:w-auto lg:translate-x-0 ${
          open ? "translate-x-0" : "max-lg:invisible max-lg:-translate-x-full"
        }`}
      >
        <div className="flex h-full flex-col lg:sticky lg:top-0 lg:h-dvh">
        <div className="flex h-16 items-center justify-between px-5">
          <Link href="/" className="flex items-center gap-2.5 rounded-lg">
            <LogoMark />
            <span className="font-display text-[17px] font-semibold tracking-[-0.01em]">Video Studio</span>
          </Link>
          <button
            type="button"
            onClick={() => setOpen(false)}
            aria-label="Close menu"
            className="inline-flex size-9 items-center justify-center rounded-lg text-muted hover:bg-sunken hover:text-ink lg:hidden"
          >
            <Icon name="close" />
          </button>
        </div>

        <nav className="flex-1 px-3 py-2">
          <ul className="space-y-0.5">
            {NAV.map((item) => {
              const active = isActive(current, item.href);
              return (
                <li key={item.href}>
                  <Link
                    href={item.href}
                    aria-current={active ? "page" : undefined}
                    className={`group flex h-10 items-center gap-3 rounded-lg px-3 text-[15px] transition-colors ${
                      active ? "bg-sunken font-semibold text-ink" : "text-muted hover:bg-sunken hover:text-ink"
                    }`}
                  >
                    <span
                      aria-hidden
                      className={`h-5 w-1 -ml-3 mr-0 rounded-r-full ${active ? "bg-accent" : "bg-transparent"}`}
                    />
                    <Icon name={item.icon} className="size-[18px]" />
                    {item.label}
                  </Link>
                </li>
              );
            })}
          </ul>
        </nav>

        <div className="border-t border-line p-3">
          <div className="flex items-center gap-3 rounded-lg px-2 py-2">
            <span className="grid size-9 shrink-0 place-items-center rounded-full bg-sunken text-muted">
              <Icon name="key" className="size-4" />
            </span>
            <div className="min-w-0 flex-1">
              <p className="truncate text-sm font-medium">Workspace</p>
              <p className="truncate font-mono text-xs text-muted" title="API key in use">
                {keyHint}
              </p>
            </div>
            <form action="/logout" method="post">
              <button
                type="submit"
                aria-label="Log out"
                title="Log out"
                className="inline-flex size-9 items-center justify-center rounded-lg text-muted hover:bg-sunken hover:text-ink"
              >
                <Icon name="logout" className="size-[18px]" />
              </button>
            </form>
          </div>
        </div>
        </div>
      </aside>

      <div className="min-w-0">
      <header className="sticky top-0 z-20 flex h-16 items-center gap-2 border-b border-line bg-canvas/85 px-4 backdrop-blur sm:px-6 lg:px-10">
        <button
          type="button"
          onClick={() => setOpen(true)}
          aria-label="Open menu"
          aria-expanded={open}
          aria-controls="sidebar"
          className="inline-flex size-10 items-center justify-center rounded-lg text-muted hover:bg-sunken hover:text-ink lg:hidden"
        >
          <Icon name="menu" />
        </button>
        <Link href="/" className="flex items-center gap-2 lg:hidden">
          <LogoMark className="size-7" />
          <span className="font-display font-semibold">Video Studio</span>
        </Link>
        <div className="ml-auto flex items-center gap-1">
          <ThemeToggle />
          <Link
            href="/settings"
            aria-label="Account settings"
            className="ml-1 inline-flex h-10 items-center gap-2 rounded-full py-1 pl-1 pr-3 ring-1 ring-line hover:bg-sunken"
          >
            <span className="grid size-8 place-items-center rounded-full bg-ink text-xs font-semibold text-canvas">
              VS
            </span>
            <span className="hidden font-mono text-xs text-muted sm:inline">{keyHint}</span>
          </Link>
        </div>
      </header>

      <main id="main" className="mx-auto w-full max-w-[1200px] px-4 py-8 sm:px-6 lg:px-10 lg:py-10">
        {children}
      </main>
      </div>
    </div>
  );
}
