import type { Job } from "@/lib/types";
import { Icon } from "./Icon";

// Pipeline stage ids (src/video_studio/pipeline.py STAGES) with the names users see.
export const STAGES: { id: string; label: string; hint: string }[] = [
  { id: "script", label: "Script", hint: "Writing the narration" },
  { id: "media", label: "Visuals", hint: "Finding footage for each scene" },
  { id: "narration", label: "Voice", hint: "Recording the voice-over" },
  { id: "timeline", label: "Captions", hint: "Timing captions to the voice" },
  { id: "render", label: "Render", hint: "Encoding the 1080×1920 MP4" },
];

type StepState = "done" | "current" | "failed" | "todo";

export function stageStates(job: Job): StepState[] {
  if (job.status === "succeeded") return STAGES.map(() => "done");
  const idx = STAGES.findIndex((s) => s.id === job.stage);
  return STAGES.map((_, i) => {
    if (idx < 0) return "todo";
    if (i < idx) return "done";
    if (i > idx) return "todo";
    if (job.status === "failed") return "failed";
    if (job.status === "cancelled") return "todo";
    return "current";
  });
}

/** Strips the "stage: " prefix the worker adds to progress details. */
export function stageDetail(job: Job): string | null {
  if (!job.detail || job.detail === "done") return null;
  const m = /^[a-z]+:\s*(.*)$/.exec(job.detail);
  const text = (m ? m[1] : job.detail).trim();
  return text && text !== "started" ? text : null;
}

export function StageTimeline({ job }: { job: Job }) {
  const states = stageStates(job);
  const detail = stageDetail(job);
  return (
    <ol className="relative space-y-1" aria-label="Render stages">
      {STAGES.map((stage, i) => {
        const state = states[i];
        return (
          <li
            key={stage.id}
            aria-current={state === "current" ? "step" : undefined}
            className="relative flex gap-3 pb-3 last:pb-0"
          >
            {i < STAGES.length - 1 ? (
              <span
                aria-hidden
                className={`absolute left-[13px] top-7 h-[calc(100%-22px)] w-px ${state === "done" ? "bg-ink/40" : "bg-line-strong"}`}
              />
            ) : null}
            <span
              className={`relative z-[1] grid size-7 shrink-0 place-items-center rounded-full text-xs font-semibold ${
                state === "done"
                  ? "bg-ink text-canvas"
                  : state === "current"
                    ? "bg-accent text-on-accent"
                    : state === "failed"
                      ? "bg-danger text-white"
                      : "bg-sunken text-faint ring-1 ring-line-strong"
              }`}
            >
              {state === "done" ? (
                <Icon name="check" className="size-4" />
              ) : state === "failed" ? (
                <Icon name="close" className="size-3.5" />
              ) : state === "current" ? (
                <span className="size-3 animate-spin rounded-full border-2 border-current border-t-transparent motion-reduce:animate-none" />
              ) : (
                i + 1
              )}
            </span>
            <div className="min-w-0 pt-0.5">
              <p className={`text-sm ${state === "todo" ? "text-muted" : "font-semibold"}`}>
                {stage.label}
                <span className="sr-only">
                  {state === "done" ? " (done)" : state === "current" ? " (in progress)" : state === "failed" ? " (failed)" : ""}
                </span>
              </p>
              {state === "current" || state === "failed" ? (
                <p className="mt-0.5 truncate text-[13px] text-muted">{detail ?? stage.hint}</p>
              ) : null}
            </div>
          </li>
        );
      })}
    </ol>
  );
}
