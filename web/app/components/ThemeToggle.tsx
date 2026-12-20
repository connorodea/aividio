"use client";

import { useEffect, useSyncExternalStore } from "react";
import { Icon, type IconName } from "./Icon";

export type ThemePref = "system" | "light" | "dark";

const ORDER: ThemePref[] = ["system", "light", "dark"];
const ICON: Record<ThemePref, IconName> = { system: "monitor", light: "sun", dark: "moon" };
const LABEL: Record<ThemePref, string> = { system: "System theme", light: "Light theme", dark: "Dark theme" };

export function applyTheme(pref: ThemePref) {
  const dark = pref === "dark" || (pref === "system" && window.matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.classList.toggle("dark", dark);
}

export function readTheme(): ThemePref {
  try {
    const v = localStorage.getItem("vs-theme");
    return v === "light" || v === "dark" ? v : "system";
  } catch {
    return "system";
  }
}

// The last choice on this page; it still holds when storage throws (private mode).
let chosen: ThemePref | null = null;

export function setTheme(pref: ThemePref) {
  chosen = pref;
  try {
    if (pref === "system") localStorage.removeItem("vs-theme");
    else localStorage.setItem("vs-theme", pref);
  } catch {
    // Private mode: the choice still applies for this page.
  }
  applyTheme(pref);
  window.dispatchEvent(new CustomEvent("vs-theme", { detail: pref }));
}

function subscribeTheme(onChange: () => void) {
  window.addEventListener("vs-theme", onChange);
  return () => window.removeEventListener("vs-theme", onChange);
}

export function useTheme(): ThemePref {
  const pref = useSyncExternalStore(subscribeTheme, () => chosen ?? readTheme(), (): ThemePref => "system");
  useEffect(() => {
    const media = window.matchMedia("(prefers-color-scheme: dark)");
    const onSystem = () => {
      if ((chosen ?? readTheme()) === "system") applyTheme("system");
    };
    media.addEventListener("change", onSystem);
    return () => media.removeEventListener("change", onSystem);
  }, []);
  return pref;
}

/** Cycles system → light → dark. The label names the current mode so screen readers hear state. */
export function ThemeToggle() {
  const pref = useTheme();
  const nextPref = ORDER[(ORDER.indexOf(pref) + 1) % ORDER.length];
  return (
    <button
      type="button"
      onClick={() => setTheme(nextPref)}
      aria-label={`${LABEL[pref]} (switch to ${LABEL[nextPref].toLowerCase()})`}
      title={LABEL[pref]}
      data-theme-pref={pref}
      className="inline-flex size-10 items-center justify-center rounded-lg text-muted hover:bg-sunken hover:text-ink"
    >
      <Icon name={ICON[pref]} />
    </button>
  );
}
