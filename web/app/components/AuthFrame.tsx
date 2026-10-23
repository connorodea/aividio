import type { ReactNode } from "react";
import { LogoMark } from "./Logo";
import { TemplateFrame } from "./TemplateFrame";
import { ThemeToggle } from "./ThemeToggle";

// Caption styles mirror the server's built-in templates; this panel is decoration on public pages.
const SHOWCASE = [
  { id: "karaoke", text: "Octopuses have three hearts", style: { font_size: 96, text_color: "#FFE600", stroke_color: "#000000", stroke_width: 12, box_color: null, max_width_ratio: 0.86, y_ratio: 0.5 } },
  { id: "bold", text: "Tides follow the moon", style: { font_size: 68, text_color: "#FFFFFF", stroke_color: "#000000", stroke_width: 6, box_color: "#000000A0", max_width_ratio: 0.86, y_ratio: 0.72 } },
  { id: "calm", text: "Slow mornings, better days", style: { font_size: 60, text_color: "#F5F5F0", stroke_color: "#000000", stroke_width: 4, box_color: "#00000066", max_width_ratio: 0.86, y_ratio: 0.78 } },
];

export function AuthFrame({ children }: { children: ReactNode }) {
  return (
    <div className="grid min-h-dvh lg:grid-cols-[1.1fr_1fr]">
      <div className="relative hidden overflow-hidden bg-[#12141a] text-white lg:flex lg:flex-col lg:justify-between lg:p-12">
        <div className="flex items-center gap-2.5">
          <LogoMark />
          <span className="font-display text-lg font-semibold">Video Studio</span>
        </div>
        <div className="flex items-end justify-center gap-5 py-10" aria-hidden>
          {SHOWCASE.map((s, i) => (
            <div key={s.id} className={i === 1 ? "w-52" : "w-40 opacity-80"} style={{ transform: `translateY(${i === 1 ? 0 : 28}px)` }}>
              <TemplateFrame templateId={s.id} style={s.style} text={s.text} className="shadow-2xl shadow-black/50 ring-1 ring-white/10" />
            </div>
          ))}
        </div>
        <div className="max-w-md">
          <p className="font-display text-[32px] font-semibold leading-[1.1] tracking-[-0.02em]">
            Type a topic. Get a narrated, captioned short.
          </p>
          <p className="mt-3 text-white/65">Script, visuals, voice and captions in one 1080×1920 MP4, on your own server.</p>
        </div>
      </div>
      <div className="flex flex-col">
        <div className="flex items-center justify-between p-4 sm:p-6">
          <div className="flex items-center gap-2 lg:invisible">
            <LogoMark className="size-7" />
            <span className="font-display font-semibold">Video Studio</span>
          </div>
          <ThemeToggle />
        </div>
        <main className="flex flex-1 items-center justify-center px-5 pb-16 sm:px-8">{children}</main>
      </div>
    </div>
  );
}
