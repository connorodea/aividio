import Link from "next/link";
import type { ReactNode } from "react";
import { LogoMark } from "./Logo";
import { TemplateFrame } from "./TemplateFrame";
import { ThemeToggle } from "./ThemeToggle";

const SHOWCASE = [
  { id: "bold", text: "Tides follow the moon", style: { font_size: 68, text_color: "#FFFFFF", stroke_color: "#000000", stroke_width: 6, box_color: "#000000A0", max_width_ratio: 0.86, y_ratio: 0.72 } },
  { id: "calm", text: "Slow mornings, better days", style: { font_size: 60, text_color: "#F5F5F0", stroke_color: "#000000", stroke_width: 4, box_color: "#00000066", max_width_ratio: 0.86, y_ratio: 0.78 } },
];

export function AuthFrame({ children }: { children: ReactNode }) {
  return (
    <div className="studio-entry min-h-dvh px-4 py-4 sm:px-8 sm:py-6">
      <header className="mx-auto flex max-w-[76rem] items-center justify-between gap-3 rounded-2xl border border-white/25 bg-surface px-4 py-2 text-ink shadow-lg shadow-black/15 sm:px-5">
        <Link href="/" className="flex items-center gap-2.5 rounded-lg font-display text-sm font-semibold tracking-tight">
          <LogoMark className="size-7" />
          Video Studio
        </Link>
        <nav aria-label="Website" className="flex items-center gap-2 sm:gap-3">
          <Link href="/help" className="rounded-lg px-2 py-2 text-sm font-medium text-muted hover:text-ink">
            Help
          </Link>
          <ThemeToggle />
        </nav>
      </header>

      <main className="mx-auto grid max-w-[76rem] items-center gap-6 py-9 sm:gap-10 sm:py-12 lg:grid-cols-[minmax(0,1fr)_minmax(20rem,27rem)] lg:gap-14 lg:py-16">
        <div className="min-w-0 space-y-5 text-white sm:space-y-6">
          <p className="max-w-[14ch] font-display text-[clamp(2.65rem,6.8vw,5.5rem)] leading-[.98] font-semibold tracking-[-.055em]">
            Create videos.<br />
            <em className="studio-entry-serif font-normal tracking-[-.045em]">Add captions.</em>
          </p>
          <p className="max-w-md text-sm leading-relaxed text-white/90 sm:text-base">
            Turn a topic into a narrated video, or caption footage you already have.
          </p>
          <div aria-hidden className="hidden max-w-[28rem] gap-3 rounded-[1.75rem] border border-white/35 bg-white/15 p-3 backdrop-blur-lg lg:flex">
            {SHOWCASE.map(({ id, style, text }) => (
              <TemplateFrame key={id} templateId={id} style={style} text={text} className="min-w-0 flex-1 ring-1 ring-white/25" />
            ))}
          </div>
        </div>
        <div className="min-w-0 self-start rounded-[1.5rem] border border-white/30 bg-surface p-5 text-ink shadow-[0_24px_65px_-30px_rgba(8,25,78,0.55)] sm:p-8 lg:mt-8">
          {children}
        </div>
      </main>
    </div>
  );
}
