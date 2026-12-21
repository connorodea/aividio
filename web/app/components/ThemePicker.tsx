"use client";

import { Icon, type IconName } from "./Icon";
import { setTheme, useTheme, type ThemePref } from "./ThemeToggle";

const OPTIONS: { id: ThemePref; label: string; icon: IconName }[] = [
  { id: "system", label: "System", icon: "monitor" },
  { id: "light", label: "Light", icon: "sun" },
  { id: "dark", label: "Dark", icon: "moon" },
];

export function ThemePicker() {
  const pref = useTheme();
  return (
    <fieldset>
      <legend className="sr-only">Theme</legend>
      <div className="grid grid-cols-3 gap-2">
        {OPTIONS.map((o) => (
          <label
            key={o.id}
            className={`flex cursor-pointer flex-col items-center gap-2 rounded-xl px-3 py-3 text-sm ring-1 transition-colors has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-offset-2 has-[:focus-visible]:outline-ring ${
              pref === o.id ? "bg-sunken font-semibold ring-ink" : "text-muted ring-line hover:text-ink"
            }`}
          >
            <input
              type="radio"
              name="theme"
              value={o.id}
              checked={pref === o.id}
              onChange={() => setTheme(o.id)}
              className="sr-only"
            />
            <Icon name={o.icon} />
            {o.label}
          </label>
        ))}
      </div>
    </fieldset>
  );
}
