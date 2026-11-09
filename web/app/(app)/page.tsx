import Link from "next/link";
import {
  getAccount,
  getCaptionFonts,
  getCaptionStyles,
  getJobs,
  getTemplates,
  getVisuals,
  getVoices,
} from "@/lib/server";
import { CreateForm } from "../components/CreateForm";
import { CreateTabs } from "../components/CreateTabs";
import { Icon } from "../components/Icon";
import { RecentStrip } from "../components/LibraryGrid";
import { UploadForm } from "../components/UploadForm";
import { Notice } from "../components/ui";

export const dynamic = "force-dynamic";

export default async function CreatePage() {
  const [templates, jobs, styles, account, catalog, fonts, visuals] = await Promise.all([
    getTemplates(),
    getJobs(5),
    getCaptionStyles(),
    getAccount(),
    getVoices(),
    getCaptionFonts(),
    getVisuals(),
  ]);

  const inProgressCount = jobs ? jobs.filter((j) => j.status === "queued" || j.status === "running").length : 0;
  const readyCount = jobs ? jobs.filter((j) => j.status === "succeeded").length : 0;
  const voiceCount = catalog.voices.length;

  return (
    <div className="space-y-10 pb-16">
      {/* Studio Header Banner */}
      <header className="relative overflow-hidden rounded-3xl border border-line bg-gradient-to-br from-surface via-raised to-sunken/40 p-6 sm:p-8">
        <div
          aria-hidden
          className="pointer-events-none absolute -right-20 -top-24 size-96 rounded-full bg-accent/5 blur-3xl"
        />

        <div className="relative flex flex-col gap-6 lg:flex-row lg:items-center lg:justify-between">
          <div className="max-w-2xl space-y-2">
            <div className="inline-flex items-center gap-2 rounded-full border border-line bg-surface/80 px-3 py-1 text-xs font-semibold uppercase tracking-wider text-muted backdrop-blur">
              <span className="size-2 rounded-full bg-accent" aria-hidden />
              Production Workspace
            </div>
            <h1 className="font-display text-2xl font-bold tracking-tight text-ink sm:text-3xl lg:text-4xl">
              Video Studio
            </h1>
            <p className="text-sm leading-relaxed text-muted sm:text-base">
              Turn a topic or script into a narrated 9:16 short with animated captions, or upload footage to auto-caption.
            </p>
          </div>

          {/* Quick Studio Telemetry & Navigation */}
          <div className="flex flex-wrap items-center gap-2 sm:gap-3">
            {account?.plan ? (
              <div className="flex items-center gap-2.5 rounded-2xl border border-line bg-surface/90 px-4 py-2.5 shadow-sm">
                <span className="grid size-8 place-items-center rounded-xl bg-sunken text-ink">
                  <Icon name="spark" className="size-4" />
                </span>
                <div>
                  <div className="text-[11px] font-medium uppercase tracking-wider text-muted">Plan</div>
                  <div className="text-sm font-semibold capitalize text-ink">{account.plan}</div>
                </div>
              </div>
            ) : null}

            <div className="flex items-center gap-2.5 rounded-2xl border border-line bg-surface/90 px-4 py-2.5 shadow-sm">
              <span className="grid size-8 place-items-center rounded-xl bg-sunken text-ink">
                <Icon name="film" className="size-4" />
              </span>
              <div>
                <div className="text-[11px] font-medium uppercase tracking-wider text-muted">Recent Queue</div>
                <div className="text-sm font-semibold text-ink">
                  {inProgressCount > 0 ? (
                    <span className="text-accent">{inProgressCount} active</span>
                  ) : (
                    <span>{readyCount} ready</span>
                  )}
                </div>
              </div>
            </div>

            <Link
              href="/library"
              className="inline-flex h-11 items-center gap-2 rounded-2xl border border-line bg-surface px-4 text-sm font-medium text-ink transition-colors hover:bg-raised"
            >
              <Icon name="library" className="size-4 text-muted" />
              <span>Library</span>
            </Link>
          </div>
        </div>

        {/* Studio Production Telemetry Strip */}
        <div className="relative mt-6 border-t border-line/70 pt-4">
          <dl className="grid grid-cols-2 gap-3 sm:grid-cols-4 sm:gap-4 text-xs">
            <div className="rounded-2xl border border-line/60 bg-surface/60 p-3">
              <dt className="text-muted">Narrator Voices</dt>
              <dd className="mt-1 font-display text-base font-semibold text-ink">
                {voiceCount}
                {catalog.voiceboxError ? (
                  <span className="ml-2 inline-block text-[11px] font-normal text-warn">Voicebox offline</span>
                ) : null}
              </dd>
            </div>
            <div className="rounded-2xl border border-line/60 bg-surface/60 p-3">
              <dt className="text-muted">Caption Styles</dt>
              <dd className="mt-1 font-display text-base font-semibold text-ink">{styles.length}</dd>
            </div>
            <div className="rounded-2xl border border-line/60 bg-surface/60 p-3">
              <dt className="text-muted">Custom Fonts</dt>
              <dd className="mt-1 font-display text-base font-semibold text-ink">{fonts.length}</dd>
            </div>
            <div className="rounded-2xl border border-line/60 bg-surface/60 p-3">
              <dt className="text-muted">Visual Catalogs</dt>
              <dd className="mt-1 font-display text-base font-semibold text-ink">{visuals.options.length}</dd>
            </div>
          </dl>
        </div>
      </header>

      {/* Main Studio Workspace: Single Clean Creation Workflow */}
      <section aria-label="Creation Workspace">
        <div className="rounded-3xl border border-line bg-surface p-6 shadow-sm sm:p-8">
          <CreateTabs
            topic={
              <CreateForm
                initialTemplates={templates}
                voices={catalog.voices}
                voiceboxError={catalog.voiceboxError}
                captionStyles={styles}
                fonts={fonts}
                visuals={visuals}
              />
            }
            upload={<UploadForm styles={styles} account={account} />}
          />
        </div>
      </section>

      {/* Production History Strip */}
      <section aria-labelledby="recent-heading" className="space-y-5 rounded-3xl border border-line bg-surface p-6 sm:p-8">
        <div className="flex items-end justify-between gap-4 border-b border-line pb-4">
          <div>
            <h2 id="recent-heading" className="font-display text-xl font-semibold tracking-[-0.01em] text-ink">
              Recent jobs
            </h2>
            <p className="mt-1 text-xs text-muted sm:text-sm">
              Live statuses and render outputs for your latest generation tasks.
            </p>
          </div>
          {jobs && jobs.length > 0 ? (
            <Link
              href="/library"
              className="text-sm font-medium text-muted underline-offset-4 hover:text-ink hover:underline"
            >
              Open library →
            </Link>
          ) : null}
        </div>

        {jobs === null ? (
          <Notice tone="warn" title="Your recent videos could not be loaded">
            The API did not answer. Creating a video may still work; refresh the page in a moment.
          </Notice>
        ) : jobs.length === 0 ? (
          <p className="rounded-2xl border border-dashed border-line-strong px-6 py-10 text-center text-sm text-muted">
            Your videos will show up here as soon as you generate the first one.
          </p>
        ) : (
          <RecentStrip initial={jobs} templates={templates} />
        )}
      </section>
    </div>
  );
}
