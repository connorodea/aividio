import type { CSSProperties, ReactNode } from "react";
import { scene, type CaptionStyle } from "@/lib/templates";

const FALLBACK: CaptionStyle = {
  font_size: 68,
  text_color: "#FFFFFF",
  stroke_color: "#000000",
  stroke_width: 6,
  box_color: "#000000A0",
  max_width_ratio: 0.86,
  y_ratio: 0.72,
};

/**
 * A 9:16 frame that draws a caption the way the renderer would: the template's real font size, colours,
 * stroke, box and vertical position, scaled from the 1080px-wide output with container units.
 */
export function TemplateFrame({
  templateId,
  style,
  text,
  className = "",
  children,
}: {
  templateId: string;
  style: CaptionStyle | null;
  text: string;
  className?: string;
  children?: ReactNode;
}) {
  const s = style ?? FALLBACK;
  const unit = (px: number) => `calc(${px} / 1080 * 100cqw)`;
  const captionStyle: CSSProperties = {
    fontSize: unit(s.font_size),
    color: s.text_color,
    WebkitTextStroke: s.stroke_color && s.stroke_width > 0 ? `${unit(s.stroke_width * 2)} ${s.stroke_color}` : undefined,
    background: s.box_color ?? undefined,
    padding: s.box_color ? `${unit(14)} ${unit(26)}` : undefined,
    borderRadius: s.box_color ? unit(18) : undefined,
    boxDecorationBreak: "clone",
    WebkitBoxDecorationBreak: "clone",
  };
  return (
    <div
      className={`relative aspect-[9/16] w-full overflow-hidden rounded-[var(--radius-frame)] bg-[#0b0d12] [container-type:inline-size] ${className}`}
      style={{ background: scene(templateId) }}
    >
      {/* Soft light leak + vignette so the frame reads as footage, not a flat swatch. */}
      <div
        aria-hidden
        className="absolute inset-0"
        style={{
          background:
            "radial-gradient(60% 40% at 50% 38%, rgb(255 255 255 / 0.10), transparent 70%), linear-gradient(to bottom, transparent 55%, rgb(0 0 0 / 0.45))",
        }}
      />
      {text ? (
        <div
          aria-hidden
          className="absolute left-1/2 -translate-x-1/2 -translate-y-1/2 text-center"
          style={{ top: `${s.y_ratio * 100}%`, width: `${s.max_width_ratio * 100}%` }}
        >
          <span className="caption-sample" style={captionStyle}>
            {text}
          </span>
        </div>
      ) : null}
      {children}
    </div>
  );
}
