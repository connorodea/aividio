import type { DirectorSummary, Job } from "@/lib/types";
import { Icon } from "./Icon";

// Pipeline stage ids (src/video_studio/pipeline.py STAGES) with the names users see.
export const STAGES: { id: string; label: string; hint: string }[] = [
  { id: "research", label: "Research", hint: "Checking medical topics against published evidence" },
  { id: "script", label: "Script", hint: "Writing the narration" },
  { id: "media", label: "Visuals", hint: "Finding footage for each scene" },
  { id: "narration", label: "Voice", hint: "Recording the voice-over" },
  { id: "timeline", label: "Captions", hint: "Timing captions to the voice" },
  { id: "render", label: "Render", hint: "Encoding the 1080×1920 MP4" },
];

// A job narrating the user's own script (POST /v1/jobs `script`): no research, the script stage only checks it.
export const SCRIPT_STAGES = STAGES.filter((s) => s.id !== "research").map((s) =>
  s.id === "script" ? { ...s, label: "Your script", hint: "Checking and splitting your script into scenes" } : s,
);

// Stages of a video made from an upload (src/video_studio/caption_pipeline.py STAGES).
export const UPLOAD_STAGES: { id: string; label: string; hint: string }[] = [
  { id: "upload", label: "Upload", hint: "Reading your video and finding pauses" },
  { id: "transcribe", label: "Transcribe", hint: "Listening to every word" },
  { id: "cut", label: "Cut", hint: "Removing pauses and filler words" },
  { id: "captions", label: "Captions", hint: "Animating captions and zooms" },
  { id: "render", label: "Render", hint: "Encoding the 1080×1920 MP4" },
];

// Director pipeline stages (src/video_studio/director/runner.py GROUPS), each with a quality gate.
export const DIRECTOR_STAGES: { id: string; label: string; hint: string }[] = [
  { id: "brief", label: "Brief", hint: "Choosing audience, goal, tone and length" },
  { id: "research", label: "Research", hint: "Checking medical topics against published evidence" },
  { id: "angle", label: "Angle & hook", hint: "Writing three hooks and picking the strongest" },
  { id: "outline", label: "Outline", hint: "Timing the beats" },
  { id: "script", label: "Script", hint: "Writing the narration" },
  { id: "critic", label: "Script critic", hint: "Scoring the script" },
  { id: "verify", label: "Fact check", hint: "Checking every line" },
  { id: "shots", label: "Shot list", hint: "Planning a picture for every line" },
  { id: "assets", label: "Visuals", hint: "Finding candidate footage" },
  { id: "vision", label: "Vision QA", hint: "Picking the clips that match each line" },
  { id: "voice", label: "Voice", hint: "Recording and pacing the voice-over" },
  { id: "timing", label: "Timing", hint: "Aligning captions and cuts to the words" },
  { id: "assembly", label: "Assembly", hint: "Encoding the 1080×1920 MP4" },
  { id: "final_qa", label: "Final QA", hint: "Checking loudness, frames and captions" },
  { id: "publish", label: "Publish", hint: "Saving your files" },
];
const DIRECTOR_ONLY = new Set(["brief", "angle", "outline", "critic", "verify", "shots", "assets", "vision", "voice",
  "assembly", "final_qa", "publish"]);

/** The stage list that matches how this job was made. */
export function stagesFor(job: Job) {
  if (job.source_upload_id) return UPLOAD_STAGES;
  if (job.result?.director || (job.stage && DIRECTOR_ONLY.has(job.stage))) return DIRECTOR_STAGES;
  // A job with the user's own script skips research and writing; it starts by checking the script.
  if (job.options?.script) return SCRIPT_STAGES;
  return STAGES;
}

/** Gate scores per stage of a finished (or failed) director job: score against its bar, retries, cost. */
export function QualityGates({ summary }: { summary: DirectorSummary }) {
  const ran = summary.stages.filter((s) => s.attempts > 0);
  return (
    <div className="space-y-2">
      <div className="flex items-baseline justify-between gap-3">
        <h3 className="text-sm font-semibold">Quality gates</h3>
        <p className="tabular text-xs text-muted">
          ${summary.cost_usd.toFixed(2)} of ${summary.cap_usd.toFixed(2)}
          {summary.degraded ? " · cost saver on" : ""}
        </p>
      </div>
      <ul className="divide-y divide-line rounded-lg ring-1 ring-line" aria-label="Quality gate results">
        {ran.map((s) => (
          <li key={s.id} className="flex items-center justify-between gap-3 px-3 py-2 text-sm">
            <span className={s.status === "failed" ? "font-semibold text-danger" : ""}>
              {s.label}
              {s.attempts > 1 ? <span className="ml-1.5 text-xs text-muted">×{s.attempts}</span> : null}
            </span>
            <span className="tabular text-xs text-muted" title={s.problems.join("\n") || undefined}>
              {s.score !== null
                ? `${s.score.toFixed(1)} / ${s.threshold?.toFixed(1) ?? "–"}`
                : s.status === "passed"
                  ? s.degraded
                    ? "checks passed (judge skipped)"
                    : "checks passed"
                  : s.status}
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}

type StepState = "done" | "current" | "failed" | "todo";

export function stageStates(job: Job): StepState[] {
  const stages = stagesFor(job);
  if (job.status === "succeeded") return stages.map(() => "done");
  const director = job.result?.director;
  if (director) {
    const byId = new Map(director.stages.map((s) => [s.id, s.status]));
    return stages.map((s) => {
      const st = byId.get(s.id);
      return st === "passed" ? "done" : st === "failed" ? "failed" : "todo";
    });
  }
  const idx = stages.findIndex((s) => s.id === job.stage);
  return stages.map((_, i) => {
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
  const stages = stagesFor(job);
  return (
    <ol className="relative space-y-1" aria-label="Render stages">
      {stages.map((stage, i) => {
        const state = states[i];
        return (
          <li
            key={stage.id}
            aria-current={state === "current" ? "step" : undefined}
            className="relative flex gap-3 pb-3 last:pb-0"
          >
            {i < stages.length - 1 ? (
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
