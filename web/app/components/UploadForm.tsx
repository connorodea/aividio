"use client";

import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { previewUrl, type CaptionStyleOption } from "@/lib/captionStyles";
import { formatBytes } from "@/lib/format";
import type { Account } from "@/lib/types";
import { UploadError, uploadFile, type UploadInfo } from "@/lib/upload";
import { Icon } from "./Icon";
import { useToast } from "./Toast";
import { Notice, button, input } from "./ui";

const ACCEPT = ".mp4,.mov,.m4v,.webm,.mkv,video/mp4,video/quicktime,video/webm,video/x-matroska";
const EXTENSIONS = [".mp4", ".mov", ".m4v", ".webm", ".mkv"];
const FALLBACK_STYLES: CaptionStyleOption[] = [
  { id: "pop", name: "Pop", description: "Word by word with a bounce.", animation: "pop", accent_color: "#FFE14D" },
];

type Phase = "idle" | "uploading" | "checking" | "ready" | "failed";

function minutes(seconds: number): string {
  return seconds % 60 === 0 ? `${seconds / 60} min` : `${Math.round(seconds)} s`;
}

/** Plan caps are whole MB/GB numbers; show them that way ("250 MB", "3 GB"). */
function capBytes(n: number): string {
  const gb = n / 1024 ** 3;
  return gb >= 1 ? `${Number.isInteger(gb) ? gb : gb.toFixed(1)} GB` : `${Math.round(n / 1024 ** 2)} MB`;
}

function clock(ms: number): string {
  const s = Math.round(ms / 1000);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

export function UploadForm({ styles, account }: { styles: CaptionStyleOption[]; account: Account | null }) {
  const router = useRouter();
  const notify = useToast();
  const options = styles.length > 0 ? styles : FALLBACK_STYLES;
  const maxBytes = account?.limits.max_upload_bytes ?? null;
  const maxSeconds = account?.limits.max_upload_seconds ?? null;

  const [file, setFile] = useState<File | null>(null);
  const [localUrl, setLocalUrl] = useState<string | null>(null);
  const [phase, setPhase] = useState<Phase>("idle");
  const [sent, setSent] = useState(0);
  const [upload, setUpload] = useState<UploadInfo | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [dragging, setDragging] = useState(false);
  const [style, setStyle] = useState(options[0].id);
  const [cutPauses, setCutPauses] = useState(true);
  const [zoom, setZoom] = useState(true);
  const [hook, setHook] = useState(true);
  const [hookText, setHookText] = useState("");
  const [busy, setBusy] = useState(false);
  const abort = useRef<AbortController | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => () => abort.current?.abort(), []);
  useEffect(() => {
    if (!file) return;
    const url = URL.createObjectURL(file);
    // The object URL must be created and revoked together in one effect; storing it is the sync step.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    setLocalUrl(url);
    return () => URL.revokeObjectURL(url);
  }, [file]);

  function reject(message: string) {
    setPhase("failed");
    setError(message);
  }

  async function start(picked: File) {
    abort.current?.abort();
    setFile(picked);
    setUpload(null);
    setError(null);
    setSent(0);
    const name = picked.name.toLowerCase();
    if (!EXTENSIONS.some((ext) => name.endsWith(ext))) {
      return reject(`This file type is not supported. Upload ${EXTENSIONS.join(", ")}.`);
    }
    if (maxBytes && picked.size > maxBytes) {
      return reject(`This file is ${formatBytes(picked.size)}. Your plan allows up to ${capBytes(maxBytes)} per video.`);
    }
    const controller = new AbortController();
    abort.current = controller;
    setPhase("uploading");
    try {
      const done = await uploadFile(
        picked,
        (n, total) => {
          setSent(n);
          if (n >= total) setPhase("checking");
        },
        controller.signal,
      );
      setUpload(done);
      setPhase("ready");
    } catch (err) {
      if (controller.signal.aborted) return;
      const msg = err instanceof UploadError && err.message !== "network" ? err.message : "The upload stopped. Check your connection and try again.";
      reject(msg.charAt(0).toUpperCase() + msg.slice(1));
    }
  }

  function onDrop(e: React.DragEvent) {
    e.preventDefault();
    setDragging(false);
    const picked = e.dataTransfer.files?.[0];
    if (picked) start(picked);
  }

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!upload) return;
    setBusy(true);
    setError(null);
    try {
      const res = await fetch("/api/jobs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          source_upload_id: upload.id,
          captions: {
            style,
            remove_silences: cutPauses,
            remove_fillers: cutPauses,
            zoom,
            hook_title: hook,
            hook_text: hook && hookText.trim() ? hookText.trim() : null,
          },
        }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        const msg = typeof body.detail === "string" ? body.detail : typeof body.error === "string" ? body.error : null;
        setError(res.status === 429 ? `${msg ?? "You have reached a limit."} Wait a moment, then try again.` : (msg ?? `The server answered with error ${res.status}.`));
        return;
      }
      notify("Your short is being made.", "success");
      if (typeof body.id === "string") router.push(`/jobs/${body.id}`);
    } catch {
      setError("Could not reach the server. Check your connection and try again.");
    } finally {
      setBusy(false);
    }
  }

  const pct = file && file.size > 0 ? Math.min(100, Math.round((sent / file.size) * 100)) : 0;
  const selected = options.find((s) => s.id === style) ?? options[0];
  const limits = [
    "MP4, MOV, WebM or MKV with sound",
    maxBytes ? `up to ${capBytes(maxBytes)}` : null,
    maxSeconds ? `up to ${minutes(maxSeconds)} long` : null,
  ]
    .filter(Boolean)
    .join(" · ");

  return (
    <form onSubmit={submit} className="space-y-10" noValidate>
      <div className="grid gap-6 lg:grid-cols-[minmax(0,1fr)_280px] lg:items-start">
        <div className="space-y-4">
          <label
            htmlFor="video-file"
            onDragOver={(e) => {
              e.preventDefault();
              setDragging(true);
            }}
            onDragLeave={() => setDragging(false)}
            onDrop={onDrop}
            data-testid="dropzone"
            className={`flex cursor-pointer flex-col items-center justify-center gap-3 rounded-3xl border-2 border-dashed px-6 py-12 text-center transition-colors ${
              dragging ? "border-accent bg-accent/5" : "border-line-strong bg-surface hover:border-ink/40"
            }`}
          >
            <span className="grid size-12 place-items-center rounded-2xl bg-sunken text-ink">
              <Icon name="upload" className="size-6" />
            </span>
            <span className="font-display text-xl font-semibold tracking-[-0.01em]">
              {file ? "Upload a different video" : "Drop your video here"}
            </span>
            <span className="text-sm text-muted">or click to choose a file</span>
            <span className="text-xs text-faint" data-testid="upload-limits">
              {limits}
              {account ? ` (${account.plan} plan)` : ""}
            </span>
            <input
              ref={inputRef}
              id="video-file"
              type="file"
              accept={ACCEPT}
              aria-label="Video file"
              className="sr-only"
              onChange={(e) => {
                const picked = e.target.files?.[0];
                if (picked) start(picked);
                e.target.value = "";
              }}
            />
          </label>

          {file ? (
            <div className="rounded-2xl bg-surface p-4 ring-1 ring-line" aria-live="polite">
              <div className="flex items-center justify-between gap-3 text-sm">
                <span className="min-w-0 truncate font-medium">{file.name}</span>
                <span className="tabular shrink-0 text-muted">{formatBytes(file.size)}</span>
              </div>
              <div
                role="progressbar"
                aria-label="Upload progress"
                aria-valuenow={phase === "ready" ? 100 : pct}
                aria-valuemin={0}
                aria-valuemax={100}
                className="mt-3 h-2 w-full overflow-hidden rounded-full bg-sunken"
              >
                <div
                  className={`h-full rounded-full transition-[width] duration-300 ${phase === "failed" ? "bg-danger" : "bg-accent"}`}
                  style={{ width: `${phase === "ready" ? 100 : pct}%` }}
                />
              </div>
              <p className="mt-2 text-[13px] text-muted" data-testid="upload-status">
                {phase === "uploading"
                  ? `Uploading ${pct}% · ${sent > 0 ? formatBytes(sent) : "0 KB"} of ${formatBytes(file.size)}`
                  : phase === "checking"
                    ? "Checking the video…"
                    : phase === "ready" && upload
                      ? `Ready · ${clock(upload.duration_ms ?? 0)} · ${upload.width}×${upload.height}`
                      : phase === "failed"
                        ? "Upload not accepted"
                        : ""}
              </p>
            </div>
          ) : null}
        </div>

        {/* Live preview: the chosen caption style over the creator's own footage, cropped to 9:16. */}
        <div className="mx-auto w-full max-w-[280px]">
          <div className="relative aspect-[9/16] overflow-hidden rounded-[var(--radius-frame)] bg-[#0b0d12] shadow-xl shadow-black/15 ring-1 ring-line">
            {localUrl ? (
              <video src={localUrl} muted playsInline autoPlay loop className="absolute inset-0 size-full object-cover" aria-label="Your video, cropped to 9:16" />
            ) : (
              <div className="absolute inset-0 bg-[radial-gradient(120%_80%_at_30%_20%,#3b4a6b_0%,#161b2b_55%,#07090f_100%)]" />
            )}
            {/* eslint-disable-next-line @next/next/no-img-element */}
            <img src={previewUrl(selected.id)} alt="" className="pointer-events-none absolute inset-0 size-full" />
          </div>
          <p className="mt-2 text-center text-xs text-muted">Preview · {selected.name}</p>
        </div>
      </div>

      <fieldset>
        <legend className="font-display text-xl font-semibold tracking-[-0.01em]">Caption style</legend>
        <p className="mt-1 text-sm text-muted">Animated captions, timed to every word you say.</p>
        <div className="mt-5 grid max-w-[920px] grid-cols-2 gap-4 sm:grid-cols-5">
          {options.map((s) => {
            const checked = s.id === style;
            return (
              <label
                key={s.id}
                data-testid={`style-${s.id}`}
                className={`group relative cursor-pointer rounded-[20px] p-2 transition-colors has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-offset-2 has-[:focus-visible]:outline-ring ${
                  checked ? "bg-surface ring-2 ring-ink" : "ring-1 ring-transparent hover:bg-surface hover:ring-line"
                }`}
              >
                <input
                  type="radio"
                  name="caption-style"
                  value={s.id}
                  checked={checked}
                  onChange={() => setStyle(s.id)}
                  aria-label={s.name}
                  aria-describedby={`style-${s.id}-desc`}
                  className="sr-only"
                />
                <span className="relative block aspect-[9/16] overflow-hidden rounded-xl bg-[radial-gradient(120%_80%_at_30%_20%,#3b4a6b_0%,#161b2b_55%,#07090f_100%)]">
                  {/* eslint-disable-next-line @next/next/no-img-element */}
                  <img src={previewUrl(s.id)} alt="" className="absolute inset-0 size-full" />
                  {checked ? (
                    <span className="absolute right-2 top-2 grid size-6 place-items-center rounded-full bg-white text-[#12141a] shadow">
                      <Icon name="check" className="size-4" />
                    </span>
                  ) : null}
                </span>
                <span className="mt-3 block px-1 text-[15px] font-semibold">{s.name}</span>
                <span id={`style-${s.id}-desc`} className="mt-0.5 block px-1 pb-1 text-[13px] leading-snug text-muted max-sm:line-clamp-2">
                  {s.description}
                </span>
              </label>
            );
          })}
        </div>
      </fieldset>

      <fieldset className="max-w-[640px] space-y-3">
        <legend className="font-display text-xl font-semibold tracking-[-0.01em]">Edits</legend>
        <label className="flex items-start gap-3 rounded-xl bg-surface p-3 ring-1 ring-line">
          <input type="checkbox" checked={cutPauses} onChange={(e) => setCutPauses(e.target.checked)} className="mt-1 size-4 accent-[var(--color-accent)]" />
          <span>
            <span className="block text-sm font-semibold">Remove pauses and filler words</span>
            <span className="block text-[13px] text-muted">Cuts silences, “um”s and restarted sentences.</span>
          </span>
        </label>
        <label className="flex items-start gap-3 rounded-xl bg-surface p-3 ring-1 ring-line">
          <input type="checkbox" checked={zoom} onChange={(e) => setZoom(e.target.checked)} className="mt-1 size-4 accent-[var(--color-accent)]" />
          <span>
            <span className="block text-sm font-semibold">Auto zoom</span>
            <span className="block text-[13px] text-muted">Punch-ins on key words and a new framing at every cut.</span>
          </span>
        </label>
        <div className="rounded-xl bg-surface p-3 ring-1 ring-line">
          <label className="flex items-start gap-3">
            <input type="checkbox" checked={hook} onChange={(e) => setHook(e.target.checked)} className="mt-1 size-4 accent-[var(--color-accent)]" />
            <span>
              <span className="block text-sm font-semibold">Hook title</span>
              <span className="block text-[13px] text-muted">A title card for the first 2 seconds.</span>
            </span>
          </label>
          {hook ? (
            <div className="mt-3 pl-7">
              <label htmlFor="hook-text" className="block text-[13px] font-medium">
                Hook text (optional)
              </label>
              <input
                id="hook-text"
                type="text"
                maxLength={80}
                value={hookText}
                onChange={(e) => setHookText(e.target.value)}
                placeholder="Written from your first sentence if empty"
                className={`${input} mt-1`}
              />
            </div>
          ) : null}
        </div>
      </fieldset>

      {error ? <Notice title={phase === "failed" ? "Video not accepted" : "Short not created"}>{error}</Notice> : null}

      <div className="sticky bottom-0 z-10 -mx-4 border-t border-line bg-canvas/90 px-4 py-3 backdrop-blur sm:static sm:mx-0 sm:border-0 sm:bg-transparent sm:p-0 sm:backdrop-blur-none">
        <div className="flex items-center justify-between gap-4 sm:justify-start">
          <button type="submit" disabled={busy || phase !== "ready"} className={`${button.primary} w-full sm:w-auto sm:min-w-48`}>
            {busy ? (
              <>
                <span aria-hidden className="size-4 animate-spin rounded-full border-2 border-current border-t-transparent" />
                Starting…
              </>
            ) : (
              <>
                <Icon name="spark" className="size-[18px]" />
                Make my short
              </>
            )}
          </button>
          <p className="hidden text-sm text-muted sm:block">
            <span className="font-medium text-ink">{selected.name}</span> · 9:16 · 1080×1920
          </p>
        </div>
      </div>
    </form>
  );
}
